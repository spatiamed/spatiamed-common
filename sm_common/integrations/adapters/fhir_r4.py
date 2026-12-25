"""FHIR R4 (ABDM) adapter — one schema for all FHIR-compliant HMS vendors.

Reads operational resources (Appointment, Patient, Practitioner) directly with
hospital-issued credentials. Never uses the ABDM consent gateway.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, date, datetime, time as clock, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx

from sm_common.identity.dob import Dob, DobError, age_on, make_dob
from sm_common.integrations.appointment_types import (
    AppointmentRequest,
    BookResult,
    DayState,
    FreeTime,
    FreeTimes,
    ExistingPatient,
    LookupResult,
    NamePhone,
    safe_field_names,
)
from sm_common.integrations.auth import build_auth_headers, invalidate_token
from sm_common.integrations.canonical_types import (
    AdapterHealth,
    AppointmentWrite,
    CancelResult,
    CanonicalAppointment,
    CanonicalDoctor,
    CanonicalPatient,
    ExternalBooking,
    PatientCreate,
    PatientCreateResult,
    VisitCheckedIn,
    VisitConsultationStarted,
    VisitFinalized,
    WriteBackResult,
)
from sm_common.integrations.exceptions import (
    AuthError,
    ConflictError,
    TransientError,
    VendorRejected,
    WriteNotSupported,
)
from sm_common.integrations.hms_adapter import HmsAdapter
from sm_common.phone import hash_phone_for_lookup, phone_search_variants

logger = logging.getLogger(__name__)

# Our booking id travels on every Appointment we create, so a retry can find
# the one it already wrote. Changing this string orphans every earlier write.
BOOKING_IDENTIFIER_SYSTEM = "https://spatiamed.com/booking"

# Our patients.id travels on every Patient we create, so a retry finds the one it
# already made. Changing this string orphans every earlier create.
PATIENT_IDENTIFIER_SYSTEM = "https://spatiamed.com/patient"
_FHIR_GENDER = {"M": "male", "F": "female", "O": "other"}

# Slot.status -> free. entered-in-error is dropped; anything else is unknown.
_SLOT_FREE = {"free": True, "busy": False, "busy-unavailable": False, "busy-tentative": False}
_DEAD_APPOINTMENT = frozenset({"cancelled", "noshow", "entered-in-error"})
_UNCONFIRMED_APPOINTMENT = frozenset({"proposed", "pending", "waitlist"})
_MAX_PAGES = 30


class _ReadFailed(Exception):  # noqa: N818
    def __init__(self, state: DayState, detail: str, status: int | None = None) -> None:
        super().__init__(detail)
        self.state: DayState = state
        self.detail = detail
        self.status = status


def _refers_to(reference: object, resource_type: str, rid: str) -> bool:
    """A relative or absolute FHIR reference naming exactly this resource."""
    if not isinstance(reference, str):
        return False
    path = reference.split("/_history/")[0]
    target = f"{resource_type}/{rid}"
    return path == target or path.endswith("/" + target)


def _actor_refs(resource: dict) -> list[str]:  # type: ignore[type-arg]
    """References from Schedule.actor or Appointment.participant[].actor."""
    actors = resource.get("actor") or [
        p.get("actor") for p in resource.get("participant") or [] if isinstance(p, dict)
    ]
    return [str(a.get("reference") or "") for a in actors if isinstance(a, dict)]


def _issues(body: object) -> list[dict]:  # type: ignore[type-arg]
    if not isinstance(body, dict):
        return []
    return [i for i in body.get("issue") or [] if isinstance(i, dict)]


def _aware(value: object) -> datetime | None:
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def _e164_india(phone: str) -> str:
    """The `+`-prefixed shape most FHIR servers store (FINDINGS §5)."""
    variants = phone_search_variants(phone)
    plus = [v for v in variants if v.startswith("+")]
    return plus[0] if plus else phone.strip()


def _family_matches(name_token: str, family: str) -> bool:
    """Whole-token-run, case-insensitive exact match of ``family`` in ``name_token``.

    Fallback only, for a Patient with no structured ``name[*].family`` at
    all — see ``_resource_family_matches``. A substring or split-membership
    test drops every multi-word surname ("Van Der Berg"); this matches a
    contiguous run of whole tokens instead (preflight F8/F9).
    """
    fam_tokens = family.strip().casefold().split()
    if not fam_tokens:
        return False
    name_tokens = (name_token or "").casefold().split()
    m = len(fam_tokens)
    return any(name_tokens[i : i + m] == fam_tokens for i in range(len(name_tokens) - m + 1))


def _resource_family_matches(resource: dict, family: str, name_token: str) -> bool:  # type: ignore[type-arg]
    """True if ``family`` matches this Patient resource's surname.

    FINDINGS §14 P4: OpenEMR's ``family=`` is a case-insensitive starts-with
    match ("rao" also returns "Raorane"), so the caller must filter to an
    exact surname match itself. That filter must not run on the display token
    derived from ``name[0]`` alone: a "Family, Given" ``text`` form, an
    honorific glued to the surname, or the searched surname sitting on
    ``name[1+]`` (an old/maiden name first) would all be silently dropped —
    and an empty result unlocks Create in HMS, i.e. a duplicate chart. Any
    ``name[*].family`` is matched (exact, case-insensitive, whitespace-
    normalised — not a token-run: the structured field is the surname, not
    prose). Only when NO ``name[]`` entry carries a structured ``family`` at
    all does this fall back to a token-run match against the display token.
    """
    fam = " ".join(family.strip().casefold().split())
    names = [n for n in resource.get("name") or [] if isinstance(n, dict)]
    structured = [
        " ".join(str(n["family"]).strip().casefold().split()) for n in names if n.get("family")
    ]
    if structured:
        return fam in structured
    return _family_matches(name_token, family)


def _refusal(resp: httpx.Response) -> str:
    """A vendor refusal, PHI-safe: status code plus OperationOutcome issue codes.

    Never the body text — an OperationOutcome can echo the submitted resource
    (patient reference, reason), and these messages become job.last_error,
    booking error detail and log lines.
    """
    codes: list[str] = []
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        for issue in body.get("issue") or []:
            if isinstance(issue, dict) and isinstance(issue.get("code"), str):
                codes.append(issue["code"])
    return f"HTTP {resp.status_code} issue_codes={codes}"


def _ref_id(participant_actor_ref: str) -> str:
    return participant_actor_ref.split("/")[-1] if participant_actor_ref else ""


def _practitioner_display_name(resource: dict) -> str | None:  # type: ignore[type-arg]
    """First official/usual name, else the first that is not `old`.

    Its `text`, or prefix + given + family joined with spaces. None when there
    is no usable name — an admin then maps this practitioner by hand.
    """
    names = [n for n in resource.get("name") or [] if isinstance(n, dict)]
    chosen = next((n for n in names if n.get("use") in ("official", "usual")), None)
    if chosen is None:
        chosen = next((n for n in names if n.get("use") != "old"), None)
    if chosen is None:
        return None
    text = str(chosen.get("text") or "").strip()
    if text:
        return text
    parts = [
        *(chosen.get("prefix") or []),
        *(chosen.get("given") or []),
        chosen.get("family") or "",
    ]
    joined = " ".join(str(p).strip() for p in parts if p and str(p).strip())
    return joined or None


def _practitioner_identifiers(resource: dict) -> list[tuple[str, str]]:  # type: ignore[type-arg]
    """Every identifier with a non-empty value, as (system or "", value)."""
    out: list[tuple[str, str]] = []
    for ident in resource.get("identifier") or []:
        if not isinstance(ident, dict):
            continue
        value = str(ident.get("value") or "").strip()
        if value:
            out.append((str(ident.get("system") or ""), value))
    return out


class FhirR4Adapter(HmsAdapter):
    vendor_name = "fhir_r4"

    def __init__(
        self,
        *,
        base_url: str,
        auth_scheme: str,
        auth_cfg: dict,  # type: ignore[type-arg]
        hash_salt: str = "",
        timezone: str | None = None,
    ) -> None:
        # The hospital's IANA zone. Free times need it: "one day" means nothing
        # without it, so without it they are not offered.
        self._zone = ZoneInfo(timezone) if timezone else None
        self._base = base_url.rstrip("/")
        self._scheme = auth_scheme
        self._cfg = auth_cfg
        self._hash_salt = hash_salt
        self._client = httpx.AsyncClient(timeout=30.0)

    async def close(self) -> None:
        await self._client.aclose()

    async def _headers(self, body: str = "") -> dict[str, str]:
        return await build_auth_headers(self._client, self._scheme, self._cfg, body)

    async def _token_headers(self, what: str) -> dict[str, str]:
        """``_headers()`` with every token failure typed.

        ``build_auth_headers`` already raises AuthError/TransientError for what
        it classifies; anything else (a 404 token_url, a non-JSON or
        token-less body) must still be a typed error, never a raw one a caller
        turns into a bare 500.
        """
        try:
            return await self._headers()
        except httpx.HTTPError as exc:
            raise TransientError(f"FhirR4Adapter.{what}: token: {exc}") from exc
        except (ValueError, KeyError) as exc:
            raise TransientError(
                f"FhirR4Adapter.{what}: unreadable token response ({exc!r})"
            ) from exc

    def _actor(self, appt: dict, prefix: str) -> str:  # type: ignore[type-arg]
        for p in appt.get("participant", []):
            ref = p.get("actor", {}).get("reference", "")
            if ref.startswith(prefix + "/"):
                return _ref_id(ref)
        return ""

    def _appointment_instant(self, value: str) -> datetime:
        """Parse an Appointment.start/end as the instant it names.

        Standard FHIR: the value carries its own offset. Vendors whose offset
        label cannot be trusted override this (see OpenEmrAdapter).
        """
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    def _to_canonical(self, appt: dict) -> CanonicalAppointment:  # type: ignore[type-arg]
        meta = appt.get("meta", {})
        start = appt.get("start", "")
        # No fallback. Substituting datetime.now(UTC) placed the patient in
        # today's queue at the current moment rather than their real slot, and
        # nothing downstream could tell the time had been invented. A hosted
        # FHIR server returned two such values in 2111 appointments. Callers
        # skip the appointment instead — see list_appointments_modified_since.
        slot_start = self._appointment_instant(start)
        return CanonicalAppointment(
            appointment_id=str(appt.get("id", "")),
            hms_version=int(meta.get("versionId", 0) or 0),
            patient=CanonicalPatient(
                mrn=self._actor(appt, "Patient"),
                abha_id=None,
                phone_hash="",
                name_token="",
                age=None,
                gender=None,
            ),
            doctor_external_id=self._actor(appt, "Practitioner"),
            department_external_id=self._actor(appt, "Location"),
            slot_start=slot_start,
            slot_duration_min=int(appt.get("minutesDuration", 15) or 15),
            payer_type="CASH",
            reason_text=(appt.get("description") or None),
            status=str(appt.get("status", "")),
        )

    def _next_url(self, bundle: dict) -> str | None:  # type: ignore[type-arg]
        """Return the 'next' link URL from a FHIR searchset Bundle, or None."""
        for link in bundle.get("link", []):
            if link.get("relation") == "next":
                return str(link["url"])
        return None

    async def list_appointments_modified_since(
        self,
        cursor: str,
        until_date: date,
    ) -> tuple[list[CanonicalAppointment], str]:
        since = cursor or "1970-01-01T00:00:00+00:00"
        headers = await self._headers()

        # _lastUpdated carries only the cursor's lower bound. until_date is a
        # clinic-day horizon on the appointment itself, so it belongs on `date` —
        # as an upper bound on the MODIFICATION time it silently excluded
        # everything changed today, which is precisely what the poll exists to see.
        # No _count. A server that honours it without emitting next links (and
        # without honouring _offset) turns the cap into silent truncation with no
        # way to ask for the rest. Let the server pick its own page size and
        # advertise the remainder through link[relation=next], as FHIR requires.
        resp = await self._client.get(
            f"{self._base}/Appointment",
            params={
                "_lastUpdated": f"gt{since}",
                "date": f"le{until_date.isoformat()}",
                "_sort": "_lastUpdated",
            },
            headers=headers,
        )
        resp.raise_for_status()

        appts: list[CanonicalAppointment] = []
        new_cursor = cursor
        reported_total: int | None = None
        # Appointment resources the SERVER actually handed us, whether or not we
        # could use them. The truncation guard below must measure delivery, not
        # parseability — otherwise skipping one unreadable appointment looks
        # identical to the server withholding records.
        appointments_received = 0

        while True:
            bundle = resp.json()
            if reported_total is None and isinstance(bundle.get("total"), int):
                reported_total = bundle["total"]
            for entry in bundle.get("entry", []):
                res = entry.get("resource", {})
                if res.get("resourceType") != "Appointment":
                    continue
                appointments_received += 1
                try:
                    appts.append(self._to_canonical(res))
                except (ValueError, TypeError, AttributeError):
                    logger.warning(
                        "FhirR4Adapter: skipping appointment %s — unusable start %r",
                        res.get("id", "<unknown>"),
                        res.get("start"),
                    )
                    continue
                lu = res.get("meta", {}).get("lastUpdated", "")
                if lu > new_cursor:
                    new_cursor = lu

            next_url = self._next_url(bundle)
            if not next_url:
                break

            # Fetch the next page using the server-supplied URL (auth headers re-attached)
            resp = await self._client.get(next_url, headers=headers)
            resp.raise_for_status()

        # The server said how many matched. Coming up short with nowhere left to
        # page means it withheld records, and advancing the cursor would skip
        # them permanently — not every server honours _sort, so they would not
        # simply arrive late.
        if reported_total is not None and appointments_received < reported_total:
            raise TransientError(
                f"Vendor withheld records: bundle reported total={reported_total} "
                f"but returned {appointments_received} with no next link. "
                "Cannot advance the cursor without losing the remainder."
            )

        return appts, new_cursor

    async def health_check(self) -> AdapterHealth:
        t0 = time.monotonic()
        try:
            resp = await self._client.get(
                f"{self._base}/metadata",
                headers=await self._headers(),
            )
            latency = int((time.monotonic() - t0) * 1000)
            ok = resp.status_code == 200
            return AdapterHealth(
                healthy=ok,
                last_success_at=datetime.now(UTC) if ok else None,
                latency_ms=latency,
                message="ok" if ok else f"metadata returned {resp.status_code}",
            )
        except httpx.HTTPError as exc:
            return AdapterHealth(
                healthy=False,
                last_success_at=None,
                latency_ms=None,
                message=str(exc),
            )

    # --- Implemented in Task 3 ---

    def _gender_code(self, fhir_gender: str | None) -> str | None:
        """Map FHIR gender string to canonical M/F/O."""
        return {"male": "M", "female": "F", "other": "O", "unknown": None}.get(fhir_gender or "")

    def _birth_dob(self, birth_date: str | None) -> Dob | None:
        """FHIR birthDate (YYYY, YYYY-MM or YYYY-MM-DD) as a validated Dob, else None.

        Validated against the UTC day: the adapter has no clinic day, and a
        one-day skew on a DOB bound is noise.
        """
        if not birth_date:
            return None
        today = datetime.now(UTC).date()
        parts = birth_date.strip().split("-")
        try:
            if len(parts) == 3:
                return make_dob(
                    int(parts[0]), int(parts[1]), int(parts[2]), "exact", reference=today
                )
            if len(parts) == 2:
                return make_dob(int(parts[0]), int(parts[1]), None, "month", reference=today)
            if len(parts) == 1 and len(parts[0]) == 4:
                return make_dob(int(parts[0]), None, None, "year", reference=today)
        except (DobError, ValueError):
            return None
        return None

    def _patient_to_canonical(self, resource: dict) -> CanonicalPatient:  # type: ignore[type-arg]
        identifiers = resource.get("identifier", [])
        mrn = ""
        abha_id: str | None = None
        for ident in identifiers:
            system = ident.get("system", "")
            value = ident.get("value", "")
            if "ndhm" in system or "abha" in system.lower():
                abha_id = value
            else:
                if not mrn:
                    mrn = value

        names = resource.get("name", [])
        name_token = ""
        if names:
            name_token = names[0].get("text", "") or " ".join(
                filter(
                    None,
                    [
                        names[0].get("given", [""])[0] if names[0].get("given") else "",
                        names[0].get("family", ""),
                    ],
                )
            )

        # telecom carries the raw number. It has to be hashed into the shared
        # lookup space before it leaves this method — the field is named
        # phone_hash and every consumer compares it against stored hashes.
        phone_hash = ""
        for telecom in resource.get("telecom", []):
            if telecom.get("system") == "phone":
                raw_phone = telecom.get("value", "")
                phone_hash = hash_phone_for_lookup(raw_phone, self._hash_salt) if raw_phone else ""
                break

        dob = self._birth_dob(resource.get("birthDate"))
        return CanonicalPatient(
            mrn=mrn,
            abha_id=abha_id,
            phone_hash=phone_hash,
            name_token=name_token,
            age=age_on(dob.value, datetime.now(UTC).date()) if dob else None,
            gender=self._gender_code(resource.get("gender")),  # type: ignore[arg-type]
            resource_id=str(resource.get("id")) if resource.get("id") else None,
            birth_date=dob.value if dob else None,
            birth_date_precision=dob.precision if dob else None,
        )

    def _patient_query(
        self,
        phone_hash: str | None,
        mrn: str | None,
        abha_id: str | None,
        phone: str | None,
        family: str | None = None,
        birth_date: date | None = None,
    ) -> dict | None:  # type: ignore[type-arg]
        if family is not None or birth_date is not None:
            if not (family or "").strip() or birth_date is None:
                # A name-only search returns half a town (spec §8.2). A
                # whitespace-only family is the same "no name" case — sending
                # family="" would silently answer [] instead of refusing.
                raise ValueError("family and birth_date are searched together")
            if phone or mrn or abha_id:
                raise ValueError("one patient search per call")
            return {"family": family.strip(), "birthdate": f"eq{birth_date.isoformat()}"}
        # Preference order: MRN, then ABHA, then phone. A phone is the weakest
        # hint — one number commonly serves a whole household in India — so
        # callers MUST corroborate the result against name, age and gender.
        if mrn:
            return {"identifier": mrn}
        if abha_id:
            return {"identifier": abha_id}
        if phone:
            # `telecom` is a TOKEN search parameter: it matches EXACTLY. Comma is
            # OR in FHIR search, so ask for every shape the number plausibly takes.
            variants = phone_search_variants(phone)
            return {"telecom": ",".join(variants)} if variants else None
        # A hash matches nothing on any vendor system; asking would disclose
        # that we are looking for someone.
        return None

    async def search_patients(
        self,
        phone_hash: str | None = None,
        mrn: str | None = None,
        abha_id: str | None = None,
        phone: str | None = None,
        family: str | None = None,
        birth_date: date | None = None,
    ) -> list[CanonicalPatient]:
        params = self._patient_query(phone_hash, mrn, abha_id, phone, family, birth_date)
        if params is None:
            return []
        headers = await self._token_headers("search_patients")
        try:
            resp = await self._client.get(f"{self._base}/Patient", params=params, headers=headers)
        except httpx.HTTPError as exc:
            # SP3 §8.1: raised, never []. "No candidates" unlocks Create in HMS.
            raise TransientError(f"search_patients: {exc.__class__.__name__}") from exc
        if resp.status_code != 200:
            raise TransientError(f"search_patients {_refusal(resp)}")
        try:
            bundle = resp.json()
        except ValueError as exc:
            raise TransientError("search_patients: non-JSON body (HTTP 200)") from exc
        if not isinstance(bundle, dict) or bundle.get("resourceType", "Bundle") != "Bundle":
            raise TransientError("search_patients: body is not a Bundle")
        resources = [
            e["resource"]
            for e in bundle.get("entry", []) or []
            if isinstance(e, dict)
            and isinstance(e.get("resource"), dict)
            and e["resource"].get("resourceType", "Patient") == "Patient"
        ]
        found = [self._patient_to_canonical(r) for r in resources]
        if family is not None:
            # FINDINGS §14 P4: family= is a starts-with match on OpenEMR, not
            # exact — filter to the surname the caller actually asked for.
            found = [
                p
                for r, p in zip(resources, found, strict=True)
                if _resource_family_matches(r, family, p.name_token)
            ]
        return found

    async def find_patient(
        self,
        phone_hash: str | None = None,
        mrn: str | None = None,
        abha_id: str | None = None,
        phone: str | None = None,
    ) -> CanonicalPatient | None:
        # Exactly one or nothing. Returning entries[0] of several silently
        # picked one member of a household; callers that must see ambiguity
        # use search_patients.
        found = await self.search_patients(
            phone_hash=phone_hash, mrn=mrn, abha_id=abha_id, phone=phone
        )
        return found[0] if len(found) == 1 else None

    async def get_patient(self, external_id: str) -> CanonicalPatient | None:
        if not external_id:
            return None
        headers = await self._token_headers("get_patient")
        try:
            resp = await self._client.get(f"{self._base}/Patient/{external_id}", headers=headers)
        except httpx.HTTPError as exc:
            raise TransientError(f"get_patient: {exc.__class__.__name__}") from exc
        if resp.status_code in (404, 410):
            return None
        if resp.status_code != 200:
            raise TransientError(f"get_patient {_refusal(resp)}")
        try:
            resource = resp.json()
        except ValueError as exc:
            raise TransientError("get_patient: non-JSON body (HTTP 200)") from exc
        if not isinstance(resource, dict):
            raise TransientError("get_patient: body is not a JSON object (HTTP 200)")
        if resource.get("resourceType") != "Patient":
            return None
        return self._patient_to_canonical(resource)

    def _practitioner_to_canonical(self, resource: dict) -> CanonicalDoctor:  # type: ignore[type-arg]
        qualifications = resource.get("qualification", [])
        speciality_label = ""
        speciality_code = ""
        dept_code = ""
        dept_label = ""

        for qual in qualifications:
            code_obj = qual.get("code", {})
            codings = code_obj.get("coding", [])
            if codings:
                speciality_code = codings[0].get("code", "")
                speciality_label = codings[0].get("display", "")
            for ident in qual.get("identifier", []):
                if "dept" in ident.get("system", "").lower():
                    dept_code = ident.get("value", "")
                    dept_label = ident.get("display", dept_code)

        active = resource.get("active")

        return CanonicalDoctor(
            external_doctor_id=str(resource.get("id", "")),
            external_speciality_id=speciality_code or "unknown",
            external_department_id=dept_code or "unknown",
            external_sub_dept_id=None,
            speciality_label=speciality_label or "Unknown",
            department_label=dept_label or "Unknown",
            consultation_fee_inr=None,
            consultation_duration_min=15,
            languages=[],
            display_name=_practitioner_display_name(resource),
            identifiers=_practitioner_identifiers(resource),
            active=active if isinstance(active, bool) else None,
        )

    async def fetch_doctor_roster(self, as_of_date: date) -> list[CanonicalDoctor]:
        """Fetch all active Practitioners from the FHIR server.

        Note: ``as_of_date`` is accepted for interface compatibility but is NOT
        forwarded to the server — FHIR R4 Practitioner has no standard
        ``_lastUpdated`` date filter that is reliably implemented across vendors.
        A full roster is always returned.

        Raises TransientError on any HTTP error, failed page or non-JSON body —
        never returns a partial or empty roster for a failure.
        """
        logger.debug(
            "FhirR4Adapter.fetch_doctor_roster: as_of_date=%s is not applied "
            "(FHIR R4 Practitioner has no standard date filter); returning full roster.",
            as_of_date,
        )
        headers = await self._token_headers("fetch_doctor_roster")
        url: str | None = f"{self._base}/Practitioner"
        params: dict[str, str] | None = {"_count": "200"}
        doctors: list[CanonicalDoctor] = []
        while url:
            try:
                resp = await self._client.get(url, params=params, headers=headers)
                resp.raise_for_status()
                bundle = resp.json()
            except httpx.HTTPError as exc:
                raise TransientError(f"FhirR4Adapter.fetch_doctor_roster: {exc}") from exc
            except ValueError as exc:
                raise TransientError(
                    f"FhirR4Adapter.fetch_doctor_roster: non-JSON body (HTTP {resp.status_code})"
                ) from exc
            for entry in bundle.get("entry", []):
                resource = entry.get("resource", {})
                if resource.get("resourceType") != "Practitioner":
                    continue
                doctors.append(self._practitioner_to_canonical(resource))
            url = self._next_url(bundle)
            params = None  # the server-supplied next URL already carries its query
        return doctors

    def _booking_to_external(self, resource: dict) -> ExternalBooking:  # type: ignore[type-arg]
        doctor_id = ""
        for p in resource.get("participant", []):
            ref = p.get("actor", {}).get("reference", "")
            if ref.startswith("Practitioner/"):
                doctor_id = _ref_id(ref)
                break

        start_str = resource.get("start", "")
        # Same reasoning as _to_canonical: an invented time here would show up
        # as reconciliation drift against a slot that was never real.
        slot_start = self._appointment_instant(start_str)

        updated_str = resource.get("meta", {}).get("lastUpdated", "")
        try:
            updated_at = datetime.fromisoformat(updated_str.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            logger.warning(
                "FhirR4Adapter._booking_to_external: could not parse meta.lastUpdated %r "
                "for appointment %s; falling back to datetime.now(UTC).",
                updated_str,
                resource.get("id", "<unknown>"),
            )
            updated_at = datetime.now(UTC)

        return ExternalBooking(
            appointment_id=str(resource.get("id", "")),
            doctor_external_id=doctor_id,
            slot_start=slot_start,
            status=str(resource.get("status", "")),
            updated_at=updated_at,
        )

    async def fetch_recent_bookings(
        self,
        hospital_id: UUID,
        lookback_minutes: int,
    ) -> list[ExternalBooking]:
        from datetime import timedelta

        since = datetime.now(UTC) - timedelta(minutes=lookback_minutes)
        headers = await self._headers()

        try:
            resp = await self._client.get(
                f"{self._base}/Appointment",
                params={"_lastUpdated": f"gt{since.isoformat()}"},
                headers=headers,
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning("FhirR4Adapter.fetch_recent_bookings HTTP error: %s", exc)
            return []

        bookings: list[ExternalBooking] = []
        while True:
            bundle = resp.json()
            for entry in bundle.get("entry", []):
                resource = entry.get("resource", {})
                if resource.get("resourceType") != "Appointment":
                    continue
                try:
                    bookings.append(self._booking_to_external(resource))
                except (ValueError, TypeError, AttributeError):
                    logger.warning(
                        "FhirR4Adapter: skipping reconciliation booking %s — unusable start %r",
                        resource.get("id", "<unknown>"),
                        resource.get("start"),
                    )
                    continue

            next_url = self._next_url(bundle)
            if not next_url:
                break

            try:
                resp = await self._client.get(next_url, headers=headers)
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                logger.warning("FhirR4Adapter.fetch_recent_bookings pagination error: %s", exc)
                break

        return bookings

    def _appointment_resource(self, write: AppointmentWrite) -> dict:  # type: ignore[type-arg]
        participants = [
            {"actor": {"reference": f"Patient/{write.patient_ref}"}, "status": "accepted"}
        ]
        if write.practitioner_ref:
            participants.append(
                {
                    "actor": {"reference": f"Practitioner/{write.practitioner_ref}"},
                    "status": "accepted",
                }
            )
        resource: dict = {  # type: ignore[type-arg]
            "resourceType": "Appointment",
            "status": "booked",
            "start": write.start.isoformat(),
            "end": write.end.isoformat(),
            "participant": participants,
            "identifier": [{"system": BOOKING_IDENTIFIER_SYSTEM, "value": str(write.booking_id)}],
        }
        if write.reason:
            resource["description"] = write.reason
        return resource

    def _result_from_resource(self, resource: dict, *, created: bool) -> WriteBackResult:  # type: ignore[type-arg]
        appt_id = resource.get("id")
        if resource.get("resourceType") != "Appointment" or not appt_id:
            # FINDINGS §7.2: a 2xx is not evidence anything was created.
            # Keys only: a 2xx body can be the resource we sent, carrying PHI.
            raise VendorRejected(
                f"vendor response carries no Appointment id: resourceType="
                f"{resource.get('resourceType')!r} keys={sorted(resource)}"
            )
        start = resource.get("start")
        hms_start = datetime.fromisoformat(start.replace("Z", "+00:00")) if start else None
        return WriteBackResult(
            status="SUCCESS", hms_booking_id=str(appt_id), hms_start=hms_start, created=created
        )

    async def _find_our_appointment(self, token: str, headers: dict[str, str]) -> dict | None:  # type: ignore[type-arg]
        """The appointment we already wrote for this booking, if the server can say.

        A server that rejects `identifier` search (4xx) cannot answer; the
        If-None-Exist header on the create is then our only guard.
        """
        try:
            resp = await self._client.get(
                f"{self._base}/Appointment", params={"identifier": token}, headers=headers
            )
        except httpx.HTTPError as exc:
            raise TransientError(f"write_back pre-search HTTP error: {exc}") from exc
        if resp.status_code >= 500:
            raise TransientError(f"write_back pre-search HTTP {resp.status_code}")
        if resp.status_code >= 400:
            logger.warning(
                "FhirR4Adapter: server refused identifier search (HTTP %s)", resp.status_code
            )
            return None
        hits = [
            e["resource"]
            for e in resp.json().get("entry", [])
            if e.get("resource", {}).get("resourceType") == "Appointment"
        ]
        if len(hits) > 1:
            # Only we write this identifier: the HMS already holds it (twice).
            raise ConflictError(
                f"{len(hits)} appointments already carry {token} — a human must reconcile",
                landed=True,
            )
        return hits[0] if hits else None

    async def write_back_idempotent(self, write: AppointmentWrite) -> WriteBackResult:
        headers = await self._headers()
        token = f"{BOOKING_IDENTIFIER_SYSTEM}|{write.booking_id}"
        existing = await self._find_our_appointment(token, headers)
        if existing is not None:
            return self._result_from_resource(existing, created=False)

        try:
            resp = await self._client.post(
                f"{self._base}/Appointment",
                json=self._appointment_resource(write),
                headers={**headers, "If-None-Exist": f"identifier={token}"},
            )
        except httpx.HTTPError as exc:
            # Raised, not returned: WriteBackRouter only falls through on a raise.
            raise TransientError(f"write_back_idempotent HTTP error: {exc}") from exc

        if resp.status_code in (404, 405):
            raise WriteNotSupported(
                f"vendor has no Appointment create route (HTTP {resp.status_code})"
            )
        if resp.status_code == 409:
            raise ConflictError(f"write_back_idempotent {_refusal(resp)}")
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientError(f"write_back_idempotent {_refusal(resp)}")
        if resp.status_code >= 400:
            raise VendorRejected(f"write_back_idempotent {_refusal(resp)}")
        if resp.status_code == 200 and not resp.content:
            # Conditional create matched an existing resource and the server
            # returned no body — look it up rather than guess.
            existing = await self._find_our_appointment(token, headers)
            if existing is None:
                raise TransientError(
                    "conditional create returned 200 with no body and no match found"
                )
            return self._result_from_resource(existing, created=False)
        return self._result_from_resource(resp.json(), created=resp.status_code == 201)

    async def cancel(self, hms_booking_id: str, reason: str) -> CancelResult:
        base_headers = await self._headers()
        body = {
            "resourceType": "Appointment",
            "id": hms_booking_id,
            "status": "cancelled",
            "cancelationReason": {
                "text": reason,
            },
        }

        try:
            resp = await self._client.put(
                f"{self._base}/Appointment/{hms_booking_id}",
                json=body,
                headers=base_headers,
            )
        except httpx.HTTPError as exc:
            # A compensation step that reports failure and moves on leaves a
            # live booking here and nothing in the HMS. Raise so it retries.
            raise TransientError(f"cancel HTTP error: {exc}") from exc

        if resp.status_code == 200:
            return CancelResult(status="SUCCESS")
        if resp.status_code == 404:
            # Nothing to cancel is an answer, not a failure — do not retry.
            return CancelResult(status="NOT_FOUND", error_detail=resp.text)

        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientError(f"cancel {_refusal(resp)}")

        # A permanent 4xx needs a human, not another attempt (spec §1: cancel
        # raises on failure; only NOT_FOUND is a returned outcome).
        raise VendorRejected(f"cancel {_refusal(resp)}")

    def _visit_event_status(
        self,
        event: VisitCheckedIn | VisitConsultationStarted | VisitFinalized,
    ) -> str:
        if isinstance(event, VisitCheckedIn):
            return "arrived"
        if isinstance(event, VisitConsultationStarted):
            return "in-progress"
        if isinstance(event, VisitFinalized):
            status_map = {
                "completed": "finished",
                "no_show": "dnf",
                "cancelled_after_arrival": "cancelled",
            }
            return status_map.get(event.final_status, "finished")
        return "unknown"

    async def push_visit_event(
        self,
        event: VisitCheckedIn | VisitConsultationStarted | VisitFinalized,
    ) -> None:
        base_headers = await self._headers()
        headers = {**base_headers, "X-Idempotency-Key": str(event.event_uuid)}

        encounter_body = {
            "resourceType": "Encounter",
            "status": self._visit_event_status(event),
            "identifier": [{"value": str(event.event_uuid)}],
        }

        try:
            resp = await self._client.post(
                f"{self._base}/Encounter",
                json=encounter_body,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise TransientError(
                f"push_visit_event HTTP error for event {event.event_uuid}: {exc}"
            ) from exc

        if resp.status_code >= 300:
            # Silently dropping this made an event that never reached the HMS
            # indistinguishable from one that did.
            raise TransientError(
                f"push_visit_event HTTP {resp.status_code} for event {event.event_uuid}: "
                f"{resp.text[:200]}"
            )

    # --- Implemented in Task 5 ---

    def _name_text(self, patient: PatientCreate) -> str:
        # OpenEMR reads only `family`/`given` (FINDINGS §14 P2); `text` is
        # harmless to send and other FHIR servers may use it.
        return " ".join([*patient.given, patient.family])

    def _patient_create_resource(self, patient: PatientCreate) -> dict:  # type: ignore[type-arg]
        resource: dict = {  # type: ignore[type-arg]
            "resourceType": "Patient",
            "name": [
                {
                    "use": "official",
                    "text": self._name_text(patient),
                    "family": patient.family,
                    "given": list(patient.given),
                }
            ],
            "birthDate": patient.birth_date.isoformat(),
            "gender": _FHIR_GENDER[patient.gender],
            "identifier": [{"system": PATIENT_IDENTIFIER_SYSTEM, "value": str(patient.patient_marker)}],
        }
        if patient.phone:
            # FINDINGS §14 P5: a telecom phone with no `use` is silently dropped
            # by OpenEMR on create and read-back — `use: "mobile"` is required
            # for Task 6's phone fallback and Task 7's read-back check to find it.
            resource["telecom"] = [
                {"system": "phone", "use": "mobile", "value": _e164_india(patient.phone)}
            ]
        return resource

    @staticmethod
    def _mrn_of(resource: dict) -> str | None:  # type: ignore[type-arg]
        for ident in resource.get("identifier") or []:
            system = str(ident.get("system") or "")
            value = str(ident.get("value") or "").strip()
            if (
                value
                and system != PATIENT_IDENTIFIER_SYSTEM
                and "abha" not in system.lower()
                and "ndhm" not in system.lower()
            ):
                return value
        return None

    def _create_result(
        self, resource: dict, *, created: bool, location: str | None = None
    ) -> PatientCreateResult:  # type: ignore[type-arg]
        # FINDINGS §14 "Create response shape" / progress.md ruling: OpenEMR's
        # POST /Patient answers 201 {"pid", "uuid"} — no resourceType, no id,
        # no Location. `uuid` IS the FHIR id (GET /Patient/<uuid> reads it
        # back); reading only `id` made every OpenEMR create a VendorRejected.
        # A body with a resourceType that isn't Patient is still refused.
        if resource.get("resourceType") not in (None, "Patient"):
            raise VendorRejected(
                f"vendor response carries no Patient id: keys={sorted(resource)}", landed=True
            )
        rid = resource.get("uuid") or resource.get("id")
        if not rid and location:
            rid = location.rstrip("/").rsplit("/", 1)[-1] or None
        if not rid:
            # A 2xx is not evidence (FINDINGS §7.2). Keys only: the body may be PHI.
            raise VendorRejected(
                f"vendor response carries no Patient id: keys={sorted(resource)}", landed=True
            )
        mrn = self._mrn_of(resource) or (str(resource["pid"]) if resource.get("pid") else None)
        return PatientCreateResult(resource_id=str(rid), mrn=mrn, created=created)

    async def _find_existing_created(
        self, patient: PatientCreate, headers: dict[str, str]
    ) -> list[dict]:  # type: ignore[type-arg]
        token = f"{PATIENT_IDENTIFIER_SYSTEM}|{patient.patient_marker}"
        try:
            resp = await self._client.get(
                f"{self._base}/Patient", params={"identifier": token}, headers=headers
            )
        except httpx.HTTPError as exc:
            raise TransientError(f"create_patient pre-search: {exc.__class__.__name__}") from exc
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientError(f"create_patient pre-search {_refusal(resp)}")
        if resp.status_code >= 400:
            logger.warning(
                "FhirR4Adapter: server refused Patient identifier search (HTTP %s)",
                resp.status_code,
            )
            return []
        try:
            data = resp.json()
        except ValueError as exc:
            raise TransientError("create_patient pre-search: non-JSON body") from exc
        if not isinstance(data, dict):
            raise TransientError("create_patient pre-search: body is not a JSON object")
        entries = data.get("entry", []) or []
        marker = str(patient.patient_marker)
        resources = [
            e["resource"]
            for e in entries
            if isinstance(e, dict) and isinstance(e.get("resource"), dict)
        ]
        return [
            r
            for r in resources
            if r.get("resourceType") == "Patient"
            and any(
                isinstance(i, dict)
                and i.get("system") == PATIENT_IDENTIFIER_SYSTEM
                and i.get("value") == marker
                for i in r.get("identifier") or []
            )
        ]

    async def create_patient(self, patient: PatientCreate) -> PatientCreateResult:
        headers = await self._token_headers("create_patient")
        existing = await self._find_existing_created(patient, headers)
        if len(existing) > 1:
            raise ConflictError(
                f"{len(existing)} HMS patients already match our earlier create — a human must reconcile",
                landed=True,
            )
        if existing:
            return self._create_result(existing[0], created=False)

        token = f"{PATIENT_IDENTIFIER_SYSTEM}|{patient.patient_marker}"
        try:
            resp = await self._client.post(
                f"{self._base}/Patient",
                json=self._patient_create_resource(patient),
                headers={**headers, "If-None-Exist": f"identifier={token}"},
            )
        except httpx.HTTPError as exc:
            raise TransientError(f"create_patient: {exc.__class__.__name__}") from exc

        if resp.status_code in (404, 405):
            raise WriteNotSupported(f"vendor has no Patient create route (HTTP {resp.status_code})")
        if resp.status_code in (401, 403):
            raise AuthError(f"create_patient {_refusal(resp)}")
        if resp.status_code == 409:
            raise ConflictError(f"create_patient {_refusal(resp)}")
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientError(f"create_patient {_refusal(resp)}")
        if resp.status_code >= 400:
            raise VendorRejected(f"create_patient {_refusal(resp)}")
        if resp.status_code == 200 and not resp.content:
            again = await self._find_existing_created(patient, headers)
            if len(again) != 1:
                raise TransientError("conditional create returned 200 with no body and no single match")
            return self._create_result(again[0], created=False)
        try:
            body = resp.json()
        except ValueError as exc:
            raise VendorRejected("create_patient: non-JSON 2xx body", landed=True) from exc
        return self._create_result(
            body, created=resp.status_code == 201, location=resp.headers.get("Location")
        )

    # ─── Appointments by free time ────────────────────────────────────────

    @property
    def supports_free_times(self) -> bool:
        return self._zone is not None

    @property
    def supports_booking(self) -> bool:
        return True

    async def _read_all(
        self, resource_type: str, params: dict[str, str], headers: dict[str, str]
    ) -> list[dict]:  # type: ignore[type-arg]
        """Every page of a search, or _ReadFailed. Never a partial list."""
        url: str | None = f"{self._base}/{resource_type}"
        query: dict[str, str] | None = params
        out: list[dict] = []  # type: ignore[type-arg]
        for _ in range(_MAX_PAGES):
            try:
                resp = await self._client.get(str(url), params=query, headers=headers)
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                raise _ReadFailed("failed", f"transport_{type(exc).__name__}") from None
            if resp.status_code in (401, 403):
                invalidate_token(self._cfg)
                raise _ReadFailed("signed_out", f"http_{resp.status_code}", resp.status_code)
            if resp.status_code != 200:
                raise _ReadFailed("failed", f"http_{resp.status_code}", resp.status_code)
            try:
                bundle = resp.json()
                if bundle.get("resourceType") != "Bundle":
                    raise _ReadFailed("failed", "not_a_bundle")
                out += [
                    e["resource"]
                    for e in bundle.get("entry") or []
                    if e.get("resource", {}).get("resourceType") == resource_type
                ]
                url = self._next_url(bundle)
            except (ValueError, KeyError, TypeError, AttributeError):
                raise _ReadFailed("failed", "unreadable_body") from None
            query = None  # the next link carries its own query
            if not url:
                return out
        raise _ReadFailed("failed", "too_many_pages")

    async def _read_headers(self) -> dict[str, str]:
        try:
            return await self._token_headers("appointments")
        except AuthError:
            raise _ReadFailed("signed_out", "token_refused") from None
        except Exception:  # a bad key or config must not escape before a write
            raise _ReadFailed("failed", "token_unavailable") from None

    async def read_free_times(
        self, doctor_ref: str, day: date, *, department_ref: str | None = None
    ) -> FreeTimes:
        """Schedule (of this practitioner) then Slot.

        ``not_offered``: no zone configured, or the server has no live Schedule
        for this practitioner (and department). FHIR has no "closed": a closed
        day reads as ``ok`` with no free time.
        """

        def result(state: DayState, times: tuple[FreeTime, ...] = ()) -> FreeTimes:
            return FreeTimes(
                source="api",
                read_at=datetime.now(UTC),
                state=state,
                day=day,
                doctor_ref=doctor_ref,
                department_ref=department_ref,
                times=times,
            )

        if self._zone is None or not doctor_ref:
            return result("not_offered")
        try:
            headers = await self._read_headers()
            schedules = await self._read_all(
                "Schedule", {"actor": f"Practitioner/{doctor_ref}"}, headers
            )
            ids = [
                str(s["id"])
                for s in schedules
                if s.get("id") and self._schedule_is_for(s, doctor_ref, department_ref)
            ]
            if not ids:
                return result("not_offered")
            first = datetime.combine(day, clock(0), tzinfo=self._zone)
            following = datetime.combine(day + timedelta(days=1), clock(0), tzinfo=self._zone)
            slots = await self._read_all(
                "Slot",
                {
                    "schedule": ",".join(f"Schedule/{i}" for i in ids),
                    "start": [f"ge{first.isoformat()}", f"lt{following.isoformat()}"],  # type: ignore[dict-item]
                },
                headers,
            )
            times = self._slot_times(slots, ids, day)
        except _ReadFailed as exc:
            return result(exc.state)
        except (ValueError, TypeError, AttributeError, KeyError):
            return result("failed")
        return result("ok", times)

    def _schedule_is_for(
        self, schedule: dict, doctor_ref: str, department_ref: str | None
    ) -> bool:  # type: ignore[type-arg]
        # Checked here too: a server that ignores `actor` returns every doctor's.
        refs = _actor_refs(schedule)
        if schedule.get("active") is False:
            return False
        if not any(_refers_to(r, "Practitioner", doctor_ref) for r in refs):
            return False
        places = [r for r in refs if "Location/" in r or "HealthcareService/" in r]
        if not department_ref or not places:
            return True
        return any(
            _refers_to(r, kind, department_ref)
            for r in places
            for kind in ("Location", "HealthcareService")
        )

    def _slot_times(
        self, slots: list[dict], schedule_ids: list[str], day: date
    ) -> tuple[FreeTime, ...]:  # type: ignore[type-arg]
        assert self._zone is not None
        times: list[FreeTime] = []
        for slot in slots:
            status = slot.get("status")
            ref = (slot.get("schedule") or {}).get("reference")
            if status == "entered-in-error" or not any(
                _refers_to(ref, "Schedule", i) for i in schedule_ids
            ):
                continue
            start, end = _aware(slot.get("start")), _aware(slot.get("end"))
            if start is None:
                # Without an instant we cannot tell which day it belongs to.
                continue
            local = start.astimezone(self._zone)
            if local.date() != day:
                continue
            times.append(
                FreeTime(
                    label=local.strftime("%H:%M"),
                    start=local,
                    end=end.astimezone(self._zone) if end else None,
                    free=_SLOT_FREE.get(status),
                    ref=str(slot["id"]) if slot.get("id") else None,
                )
            )
        return tuple(sorted(times, key=lambda t: (t.start is None, t.start)))

    async def book_appointment(self, request: AppointmentRequest) -> BookResult:
        """One Appointment create for an existing patient.

        Name + phone is ``needs_patient``: FHIR lets a participant be a bare name,
        but no server we have seen says it books one without a patient record.
        """
        if isinstance(request.subject, NamePhone):
            return BookResult(outcome="needs_patient")
        missing = tuple(n for n in ("start", "end") if getattr(request, n) is None)
        if missing:
            return BookResult(outcome="needs_more", missing_fields=missing, detail="not_sent")
        assert request.start is not None and request.end is not None
        if self._zone and request.start.astimezone(self._zone).date() != request.day:
            return BookResult(outcome="not_started", detail="day_mismatch")

        # ── Before the write: any failure here means nothing was sent ────
        try:
            headers = await self._read_headers()
        except _ReadFailed as exc:
            outcome = "signed_out" if exc.state == "signed_out" else "not_started"
            return BookResult(outcome=outcome, detail=exc.detail)  # type: ignore[arg-type]
        token = f"{BOOKING_IDENTIFIER_SYSTEM}|{request.reference}"
        try:
            earlier = await self._ours(request.reference, headers)
        except _ReadFailed as exc:
            if exc.state == "signed_out":
                return BookResult(outcome="signed_out", detail=exc.detail)
            if exc.status is None or not 400 <= exc.status < 500:
                return BookResult(outcome="not_started", detail=exc.detail)
            earlier = []  # the server refuses identifier search; If-None-Exist is the guard
        except (ValueError, TypeError, AttributeError):
            return BookResult(outcome="not_started", detail="unreadable_body")
        if len(earlier) == 1:
            return self._booked(earlier[0], created=False)
        if earlier:
            return BookResult(outcome="unclear", detail="several_carry_reference", created=False)

        resource = self._appointment_resource(
            AppointmentWrite(
                booking_id=request.reference,
                patient_ref=request.subject.patient_ref,
                practitioner_ref=request.doctor_ref,
                start=request.start,
                end=request.end,
                reason=request.reason,
            )
        )
        if request.time_ref:
            resource["slot"] = [{"reference": f"Slot/{request.time_ref}"}]

        # ── The one write ─────────────────────────────────────────────────
        try:
            resp = await self._client.post(
                f"{self._base}/Appointment",
                json=resource,
                headers={**headers, "If-None-Exist": f"identifier={token}"},
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
                httpx.UnsupportedProtocol, httpx.InvalidURL) as exc:
            return BookResult(outcome="not_started", detail=type(exc).__name__)
        except Exception as exc:  # anything else may have happened after it left
            return BookResult(outcome="unclear", detail=type(exc).__name__)
        try:
            return await self._book_answer(resp, request.reference, headers)
        except Exception as exc:  # the request was sent: never anything but unclear
            return BookResult(outcome="unclear", detail=type(exc).__name__)

    async def _book_answer(
        self, resp: httpx.Response, reference: UUID, headers: dict[str, str]
    ) -> BookResult:
        status = resp.status_code
        detail = f"http_{status}"
        try:
            body = resp.json()
        except ValueError:
            body = None
        issues = _issues(body)
        codes = {i.get("code") for i in issues}
        if status in (401, 403):
            invalidate_token(self._cfg)  # for the next call; this one is not re-sent
            return BookResult(outcome="signed_out", detail=detail)
        if status == 409 or (status < 500 and "conflict" in codes):
            return BookResult(outcome="taken", detail=detail)
        if status in (404, 405, 429):
            return BookResult(outcome="not_started", detail=detail)
        if status in (400, 422):
            wanted = safe_field_names(
                name
                for i in issues
                if i.get("code") == "required"
                for name in [*(i.get("expression") or []), *(i.get("location") or [])]
            )
            return BookResult(outcome="needs_more", missing_fields=wanted, detail=detail)
        if status not in (200, 201):
            return BookResult(outcome="unclear", detail=detail)
        if isinstance(body, dict) and body.get("resourceType") == "Appointment" and body.get("id"):
            return self._booked(body, created=status == 201)
        if not resp.content:
            location = resp.headers.get("Location", "").split("/_history/")[0]
            if status == 201 and "Appointment/" in location:
                return BookResult(
                    outcome="booked", hms_booking_id=location.rsplit("/", 1)[-1], detail=detail
                )
            ours = await self._ours(reference, headers)
            if len(ours) == 1:
                return self._booked(ours[0], created=status == 201)
        return BookResult(outcome="unclear", detail=f"{detail}_no_reference")

    def _booked(self, resource: dict, *, created: bool) -> BookResult:  # type: ignore[type-arg]
        status = resource.get("status")
        if status in _DEAD_APPOINTMENT or status in _UNCONFIRMED_APPOINTMENT:
            return BookResult(outcome="unclear", detail="appointment_not_confirmed", created=created)
        start = _aware(resource.get("start"))
        return BookResult(
            outcome="booked",
            hms_booking_id=str(resource["id"]),
            hms_start=start,
            created=created,
        )

    async def _ours(self, reference: UUID, headers: dict[str, str]) -> list[dict]:  # type: ignore[type-arg]
        """Live appointments carrying our reference (checked here, not trusted)."""
        found = await self._read_all(
            "Appointment", {"identifier": f"{BOOKING_IDENTIFIER_SYSTEM}|{reference}"}, headers
        )
        return [
            r
            for r in found
            if r.get("id")
            and r.get("status") not in _DEAD_APPOINTMENT
            and any(
                i.get("system") == BOOKING_IDENTIFIER_SYSTEM and i.get("value") == str(reference)
                for i in r.get("identifier") or []
            )
        ]

    async def find_appointment(self, request: AppointmentRequest) -> LookupResult:
        """By our reference, else (existing patient) by patient + day + doctor + time."""

        def found(resource: dict) -> LookupResult:  # type: ignore[type-arg]
            if resource.get("status") in _UNCONFIRMED_APPOINTMENT:
                return LookupResult(state="cant_tell", detail="appointment_not_confirmed")
            return LookupResult(
                state="found",
                hms_booking_id=str(resource["id"]),
                hms_start=_aware(resource.get("start")),
            )

        try:
            headers = await self._read_headers()
            try:
                ours = await self._ours(request.reference, headers)
            except _ReadFailed as exc:
                if exc.status is None or not 400 <= exc.status < 500 or exc.state == "signed_out":
                    raise
                ours = []
            if len(ours) == 1:
                return found(ours[0])
            if ours:
                return LookupResult(state="cant_tell", detail="several_carry_reference")
            if not isinstance(request.subject, ExistingPatient) or request.start is None:
                return LookupResult(state="cant_tell", detail="nothing_to_match")
            patient_ref = request.subject.patient_ref
            # A day either side: the server cuts days in its own zone.
            rows = await self._read_all(
                "Appointment",
                {
                    "patient": f"Patient/{patient_ref}",
                    "date": [  # type: ignore[dict-item]
                        f"ge{(request.day - timedelta(days=1)).isoformat()}",
                        f"le{(request.day + timedelta(days=1)).isoformat()}",
                    ],
                },
                headers,
            )
            same: list[dict] = []  # type: ignore[type-arg]
            for r in rows:
                actors = _actor_refs(r)
                if r.get("status") in _DEAD_APPOINTMENT or not any(
                    _refers_to(a, "Patient", patient_ref) for a in actors
                ):
                    continue
                start = _aware(r.get("start"))
                if start is not None and start != request.start:
                    continue
                doctors = [a for a in actors if "Practitioner/" in a]
                if start is None or not doctors or not r.get("id"):
                    # It could be ours; we cannot say it is not.
                    return LookupResult(state="cant_tell", detail="incomplete_appointment")
                if any(_refers_to(a, "Practitioner", request.doctor_ref) for a in doctors):
                    same.append(r)
        except _ReadFailed as exc:
            return LookupResult(state="cant_tell", detail=exc.detail)
        except (ValueError, TypeError, AttributeError, KeyError):
            return LookupResult(state="cant_tell", detail="unreadable_body")
        if len(same) == 1:
            return found(same[0])
        if same:
            return LookupResult(state="cant_tell", detail="several_match")
        return LookupResult(state="not_found")
