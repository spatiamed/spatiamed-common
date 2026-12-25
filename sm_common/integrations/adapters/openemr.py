"""OpenEMR: reads through FHIR, appointment writes through the Standard API.

Measured against OpenEMR 8.3.0 (harness/openemr/FINDINGS.md):
- FHIR Appointment is read-only; the only create is
  POST /api/patient/:pid/appointment on the Standard API.
- The Standard API refuses system tokens, so writes carry a user-role
  password-grant token (auth scheme `oauth2_password`) for a dedicated,
  appointment-only service account the hospital issues.
- pc_eventDate / pc_startTime are server-local with no offset: every time is
  converted through the integration's configured IANA timezone.
- The create returns the numeric pc_eid, but ingest keys on the FHIR
  Appointment.id, which is pc_uuid. We always return pc_uuid.
- pc_hometext (our idempotency marker) is NOT in the per-patient list, only in
  the single-appointment GET — so the guard reads each live appointment at our
  slot or on/after today (a moved booking's original included), capped.
- The per-patient appointment list answers a bare 404 (not 200 + []) for a
  patient with zero appointments; `_list_appointments` treats that as empty.
"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from sm_common.integrations.adapters.fhir_r4 import FhirR4Adapter, _family_matches
from sm_common.integrations.appointment_types import (
    AppointmentRequest,
    BookResult,
    FreeTimes,
    LookupResult,
)
from sm_common.integrations.auth import build_auth_headers, invalidate_token
from sm_common.integrations.canonical_types import (
    AppointmentWrite,
    CancelResult,
    PatientCreate,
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


def _default_standard_base(fhir_base: str) -> str:
    base = fhir_base.rstrip("/")
    return base[: -len("/fhir")] + "/api" if base.endswith("/fhir") else base


# OpenEMR's own status vocabulary (`list_options` where `list_id='apptstat'`, as
# seeded into the harness/openemr instance — queried directly against the running
# container) defines exactly two option_id values whose title says "Canceled":
# 'x' ("x Canceled") and '%' ("% Canceled < 24h"). '?' ("? No show") is a
# separate terminal status — the patient had a live slot and didn't attend — so
# it must still guard the slot as an existing appointment, not be treated as free.
_CANCELLED_APPTSTATUS = frozenset({"x", "%"})

# The most appointments the marker scan reads one by one (a GET each). Beyond
# it the write is refused as transient rather than risk a partial scan.
MAX_MARKER_CANDIDATES = 25


class OpenEmrAdapter(FhirR4Adapter):
    vendor_name = "openemr"

    def __init__(
        self,
        *,
        base_url: str,
        auth_scheme: str,
        auth_cfg: dict,  # type: ignore[type-arg]
        openemr: dict,  # type: ignore[type-arg]
        hash_salt: str = "",
    ) -> None:
        super().__init__(
            base_url=base_url, auth_scheme=auth_scheme, auth_cfg=auth_cfg, hash_salt=hash_salt
        )
        for key in ("timezone", "pc_catid", "pc_facility", "pc_billing_location", "write_user"):
            if not openemr.get(key):
                raise ValueError(f"openemr integration config is missing {key!r}")
        self._std = (openemr.get("standard_base_url") or _default_standard_base(base_url)).rstrip(
            "/"
        )
        self._tz = ZoneInfo(openemr["timezone"])
        self._write_cfg: dict = dict(openemr["write_user"])  # type: ignore[type-arg]
        self._defaults = {
            "pc_catid": str(openemr["pc_catid"]),
            "pc_facility": str(openemr["pc_facility"]),
            "pc_billing_location": str(openemr["pc_billing_location"]),
            "pc_apptstatus": str(openemr.get("pc_apptstatus", "-")),
        }
        self._pid_cache: dict[str, str] = {}
        self._aid_cache: dict[str, str] = {}

    # ─── Appointments by free time: not supported ─────────────────────────
    # The inherited FHIR versions must not run here: OpenEMR's FHIR Appointment
    # is read-only, we have seen no Slot/Schedule, and its offsets are wrong
    # (see _appointment_instant). Its create needs a patient id.

    @property
    def supports_free_times(self) -> bool:
        return False

    @property
    def supports_booking(self) -> bool:
        return False

    async def read_free_times(
        self, doctor_ref: str, day: date, *, department_ref: str | None = None
    ) -> FreeTimes:
        return await HmsAdapter.read_free_times(
            self, doctor_ref, day, department_ref=department_ref
        )

    async def book_appointment(self, request: AppointmentRequest) -> BookResult:
        return await HmsAdapter.book_appointment(self, request)

    async def find_appointment(self, request: AppointmentRequest) -> LookupResult:
        return await HmsAdapter.find_appointment(self, request)

    # ─── Standard API plumbing ────────────────────────────────────────────

    async def _std_request(
        self, method: str, path: str, json_body: dict | None = None
    ) -> httpx.Response:  # type: ignore[type-arg]
        for attempt in (1, 2):
            headers = await build_auth_headers(self._client, "oauth2_password", self._write_cfg)
            try:
                resp = await self._client.request(
                    method, f"{self._std}{path}", json=json_body, headers=headers
                )
            except httpx.HTTPError as exc:
                raise TransientError(f"OpenEMR {method} {path}: {exc}") from exc
            if resp.status_code == 401 and attempt == 1:
                invalidate_token(self._write_cfg)
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                raise TransientError(f"OpenEMR {method} {path}: HTTP {resp.status_code}")
            return resp
        raise AssertionError  # unreachable: attempt=2 always returns or raises above

    @staticmethod
    def _data(resp: httpx.Response) -> Any:
        # Shared status check for every Standard-API read: a 401 that survived
        # _std_request's one re-mint, or a plain 403, means the credential is
        # bad — not something a caller should ever mistake for "record not
        # found" or iterate as if it were a row list. Any other 4xx that a
        # caller hasn't already special-cased (404 in _pid/_aid) is a vendor
        # rejection. Both are checked here, once, instead of at every call site.
        if resp.status_code in (401, 403):
            raise AuthError(f"OpenEMR Standard API refused with HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise VendorRejected(f"OpenEMR Standard API HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError as exc:
            raise VendorRejected(
                f"OpenEMR Standard API returned a non-JSON body (HTTP {resp.status_code})"
            ) from exc
        if isinstance(body, dict) and (body.get("validationErrors") or body.get("internalErrors")):
            # PHI-safe: only the top-level field names, never row/patient content.
            raise VendorRejected(
                f"OpenEMR refused (HTTP {resp.status_code}): keys={sorted(body.keys())}"
            )
        return body.get("data") if isinstance(body, dict) and "data" in body else body

    @staticmethod
    def _row(data: Any) -> dict:  # type: ignore[type-arg]
        return (
            data[0] if isinstance(data, list) and data else data if isinstance(data, dict) else {}
        )

    async def _pid(self, patient_ref: str) -> str:
        if not patient_ref:
            # An empty ref must never reach GET /patient/ (the patient LIST —
            # every patient's PHI) nor cache "" against whichever pid comes back first.
            raise VendorRejected("OpenEMR patient lookup requires a non-empty patient reference")
        if patient_ref not in self._pid_cache:
            resp = await self._std_request("GET", f"/patient/{patient_ref}")
            if resp.status_code == 404:
                raise VendorRejected(f"OpenEMR has no patient {patient_ref}")
            pid = self._row(self._data(resp)).get("pid")
            if not pid:
                raise VendorRejected(f"OpenEMR patient {patient_ref} has no pid")
            self._pid_cache[patient_ref] = str(pid)
        return self._pid_cache[patient_ref]

    async def _aid(self, practitioner_ref: str) -> str:
        if not practitioner_ref:
            raise VendorRejected(
                "OpenEMR practitioner lookup requires a non-empty practitioner reference"
            )
        if practitioner_ref not in self._aid_cache:
            resp = await self._std_request("GET", f"/practitioner/{practitioner_ref}")
            if resp.status_code == 404:
                raise VendorRejected(f"OpenEMR has no practitioner {practitioner_ref}")
            aid = self._row(self._data(resp)).get("id")
            if not aid:
                raise VendorRejected(f"OpenEMR practitioner {practitioner_ref} has no user id")
            self._aid_cache[practitioner_ref] = str(aid)
        return self._aid_cache[practitioner_ref]

    async def _list_appointments(self, pid: str) -> list[dict]:  # type: ignore[type-arg]
        # RestControllerHelper::responseHandler (OpenEMR core) treats a PHP
        # empty-array service result as falsy and answers with a bare 404
        # instead of 200 + [] — confirmed against the harness (FINDINGS.md
        # §12: a patient with zero appointments). A patient with no
        # appointments is not a vendor rejection.
        resp = await self._std_request("GET", f"/patient/{pid}/appointment")
        if resp.status_code == 404:
            return []
        rows = self._data(resp) or []
        if not isinstance(rows, list):
            raise VendorRejected(
                f"OpenEMR appointment list returned an unexpected shape (HTTP {resp.status_code})"
            )
        return rows

    async def _get_appt(self, eid: str) -> dict:  # type: ignore[type-arg]
        resp = await self._std_request("GET", f"/appointment/{eid}")
        row = self._row(self._data(resp))
        if not row:
            raise TransientError(f"OpenEMR appointment {eid} could not be read back")
        return row

    def _created_eid(self, resp: httpx.Response) -> str:
        data = self._data(resp)
        if isinstance(data, (int, str)) and str(data).isdigit():
            return str(data)
        row = self._row(data)
        eid = row.get("pc_eid") or row.get("id")
        if not eid:
            # FINDINGS §7.2: OpenEMR answers a failed create with HTTP 200 and a
            # validation map. A 200 is not evidence anything was created. Field
            # names only in the message (e.g. "pc_hometext") — never the row's
            # content, which carries PHI.
            keys = sorted(row.keys()) if isinstance(row, dict) else type(data).__name__
            raise VendorRejected(
                f"OpenEMR create returned no appointment id (HTTP {resp.status_code}): keys={keys}"
            )
        return str(eid)

    def _appointment_instant(self, value: str) -> datetime:
        """OpenEMR's FHIR times are clinic wall time; the offset label is not.

        OpenEMR stores appointments as wall time (pc_eventDate + pc_startTime,
        no zone) and ``UtilsService::getLocalDateAsUTC`` serves them by
        attaching PHP's CURRENT offset, ``date('P')`` — it never converts. The
        digits are therefore always the stored wall time, and the label is
        whatever the server happens to run in: ``+00:00`` on a container with
        ``gbl_time_zone`` unset (measured on the hosted demo — 10:00 IST read
        back as 10:00Z, 5h30 late), the right offset only when the global is
        set, and wrong across a DST change even then because it is today's
        offset, not that date's. So read the digits in the integration's
        configured zone — the same zone every write already uses — and ignore
        the label.
        """
        wall = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return wall.replace(tzinfo=self._tz)

    def _result(self, row: dict, *, created: bool) -> WriteBackResult:  # type: ignore[type-arg]
        uuid = row.get("pc_uuid")
        if not uuid:
            # pc_eid only — never the row itself, which carries fname/lname/DOB.
            raise VendorRejected(
                f"OpenEMR appointment {row.get('pc_eid', '?')} carries no pc_uuid", landed=True
            )
        for key in ("pc_eventDate", "pc_startTime"):
            if not row.get(key):
                # The row exists in the HMS (created or found): landed=True.
                # Terminal all the same — a retry reads the same row.
                raise VendorRejected(
                    f"OpenEMR appointment {row.get('pc_eid', '?')} read-back has no {key}",
                    landed=True,
                )
        local = datetime.combine(
            date.fromisoformat(str(row["pc_eventDate"])),
            time.fromisoformat(str(row["pc_startTime"])[:5]),
            tzinfo=self._tz,
        )
        return WriteBackResult(
            status="SUCCESS", hms_booking_id=str(uuid), hms_start=local, created=created
        )

    # ─── Writes ───────────────────────────────────────────────────────────

    def _today(self) -> date:
        """Today in the integration's zone — the lower bound of the marker scan."""
        return datetime.now(self._tz).date()

    async def _find_marked(
        self, pid: str, day: str, hhmm: str, aid: str | None, marker: str
    ) -> dict | None:  # type: ignore[type-arg]
        """Our appointment for this booking, wherever it sits; else None.

        The marker is searched across every live (not cancelled) appointment of
        the patient that is at our slot OR on/after today, whatever its time or
        provider. Staff can move a booking between attempts; a resend at the new
        slot must find the appointment we wrote at the old one, never create a
        second. That row comes back as-is: its own start differs from the write's,
        and QueueCare's time check turns it into manual_required.

        Only the single-appointment GET carries pc_hometext, so each candidate is
        read. More than MAX_MARKER_CANDIDATES candidates raises TransientError
        before any read: a partial scan could miss the marker and duplicate.

        Same slot, no marker anywhere → ConflictError (someone else's
        appointment; never double-book).
        """
        rows = await self._list_appointments(pid)
        today = self._today().isoformat()

        def at_our_slot(r: dict) -> bool:  # type: ignore[type-arg]
            return (
                str(r.get("pc_eventDate")) == day
                and str(r.get("pc_startTime", ""))[:5] == hhmm
                and (
                    str(r.get("pc_aid") or "") == (aid or "")
                    or (aid is None and not r.get("pc_aid"))
                )
            )

        live = [r for r in rows if str(r.get("pc_apptstatus") or "") not in _CANCELLED_APPTSTATUS]
        same_slot = [r for r in live if at_our_slot(r)]
        others = [
            r for r in live if not at_our_slot(r) and str(r.get("pc_eventDate") or "") >= today
        ]
        candidates = same_slot + others
        if len(candidates) > MAX_MARKER_CANDIDATES:
            raise TransientError(
                f"patient {pid} has {len(candidates)} live appointments to scan for our marker "
                f"(cap {MAX_MARKER_CANDIDATES}); not writing without a complete duplicate check"
            )
        for r in candidates:
            full = await self._get_appt(str(r["pc_eid"]))
            if marker in str(full.get("pc_hometext") or ""):
                return full
        if same_slot:
            raise ConflictError(
                f"patient {pid} already has an appointment at {day} {hhmm} that we did not write"
            )
        return None

    async def write_back_idempotent(self, write: AppointmentWrite) -> WriteBackResult:
        pid = await self._pid(write.patient_ref)
        aid = await self._aid(write.practitioner_ref) if write.practitioner_ref else None
        local = write.start.astimezone(self._tz)
        day, hhmm = local.strftime("%Y-%m-%d"), local.strftime("%H:%M")
        marker = f"[spatiamed:{write.booking_id}]"

        existing = await self._find_marked(pid, day, hhmm, aid, marker)
        if existing is not None:
            return self._result(existing, created=False)

        body = {
            **self._defaults,
            "pc_title": (write.reason or "SpatiaMed booking")[:150],
            "pc_duration": str(int((write.end - write.start).total_seconds())),
            "pc_hometext": f"{write.reason or ''} {marker}".strip(),
            "pc_eventDate": day,
            "pc_startTime": hhmm,
        }
        if aid is not None:
            body["pc_aid"] = aid
        resp = await self._std_request("POST", f"/patient/{pid}/appointment", body)
        if resp.status_code in (404, 405):
            raise WriteNotSupported(
                f"OpenEMR has no appointment create route (HTTP {resp.status_code})"
            )
        if resp.status_code >= 400:
            raise VendorRejected(f"OpenEMR create HTTP {resp.status_code}: {resp.text[:200]}")
        eid = self._created_eid(resp)
        return self._result(await self._get_appt(eid), created=True)

    async def cancel(self, hms_booking_id: str, reason: str) -> CancelResult:
        # hms_booking_id is pc_uuid (the FHIR id). The delete route wants pid +
        # pc_eid, so read the FHIR Appointment for its patient first.
        try:
            resp = await self._client.get(
                f"{self._base}/Appointment/{hms_booking_id}", headers=await self._headers()
            )
        except httpx.HTTPError as exc:
            raise TransientError(f"cancel lookup: {exc}") from exc
        if resp.status_code == 404:
            return CancelResult(status="NOT_FOUND")
        if resp.status_code in (401, 403):
            raise AuthError(f"cancel lookup HTTP {resp.status_code}")
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientError(f"cancel lookup HTTP {resp.status_code}")
        if resp.status_code >= 400:
            # A permanent 4xx (e.g. 400) needs a human, not another attempt.
            raise VendorRejected(f"cancel lookup HTTP {resp.status_code}")
        patient_ref = self._actor(resp.json(), "Patient")
        if not patient_ref:
            # No Patient participant on the FHIR Appointment: nothing to cancel
            # on the Standard API, and no reason to query it.
            return CancelResult(status="NOT_FOUND")
        pid = await self._pid(patient_ref)
        rows = await self._list_appointments(pid)
        match = [r for r in rows if str(r.get("pc_uuid")) == hms_booking_id]
        if not match:
            return CancelResult(status="NOT_FOUND")
        # _std_request already raised TransientError on 429/5xx; any 4xx left is
        # a permanent refusal. Status only — the body can carry PHI.
        d = await self._std_request("DELETE", f"/patient/{pid}/appointment/{match[0]['pc_eid']}")
        if d.status_code >= 400:
            raise VendorRejected(f"OpenEMR delete HTTP {d.status_code}")
        return CancelResult(status="SUCCESS")

    async def push_visit_event(
        self, event: VisitCheckedIn | VisitConsultationStarted | VisitFinalized
    ) -> None:
        raise WriteNotSupported("OpenEMR has no appointment status update route")

    # ─── Patient create ───────────────────────────────────────────────────

    async def _find_existing_created(
        self, patient: PatientCreate, headers: dict[str, str]
    ) -> list[dict]:  # type: ignore[type-arg]
        """OpenEMR drops our marker identifier on create (FINDINGS §14 P1), so an
        earlier attempt is recognised by exact phone + family + birthdate instead
        (family + birthdate for a phone-less patient). Ids in exclude_ids existed
        before our first POST, or staff confirmed them "not this patient": they are
        never "already created" — without that, twins on one phone with one surname
        and DOB would bind twin B to twin A's chart (spec §5.2).

        ``headers`` is unused: ``search_patients`` mints its own token via
        ``_headers()`` (the same token and scope the caller already holds),
        so the caller's headers must not be substituted in here."""
        if patient.phone:
            found = await self.search_patients(phone=patient.phone)
        else:
            found = await self.search_patients(family=patient.family, birth_date=patient.birth_date)
        out = []
        for c in found:
            if not c.resource_id or c.resource_id in patient.exclude_ids:
                continue
            if c.birth_date != patient.birth_date or c.birth_date_precision != "exact":
                continue
            # Same exact, case-insensitive, whole-token-run match search_patients
            # already applies to a raw Patient resource's family (progress.md:18) —
            # a substring test here let "Rao" match "Raorane" and bind a new
            # patient to a stranger's chart (review round 1, Important #1).
            if not _family_matches(c.name_token, patient.family):
                continue
            out.append({"resourceType": "Patient", "id": c.resource_id,
                        "identifier": [{"value": c.mrn}] if c.mrn else []})
        return out
