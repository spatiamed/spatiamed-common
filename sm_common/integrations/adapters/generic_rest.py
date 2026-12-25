from __future__ import annotations

import hashlib
import hmac
import json as _json
import re
import time
from datetime import date, datetime, timezone
from email.utils import formatdate
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx

from sm_common.integrations.appointment_types import (
    AppointmentRequest,
    BookResult,
    DayState,
    ExistingPatient,
    FreeTime,
    FreeTimes,
    LookupResult,
    NamePhone,
    parse_hms_time,
    safe_field_names,
)

from sm_common.integrations.canonical_types import (
    AdapterHealth,
    AppointmentWrite,
    CancelResult,
    CanonicalAppointment,
    CanonicalDoctor,
    CanonicalPatient,
    ExternalBooking,
    VisitCheckedIn,
    VisitConsultationStarted,
    VisitFinalized,
    WriteBackResult,
)
from sm_common.integrations.exceptions import AuthError, ConflictError, TransientError
from sm_common.integrations.hms_adapter import HmsAdapter
from sm_common.integrations.legacy_payload import legacy_payload
from sm_common.phone import phone_search_variants


_MAX_PAGES = 30


class _ReadFailed(Exception):  # noqa: N818
    def __init__(self, state: DayState, detail: str) -> None:
        super().__init__(detail)
        self.state: DayState = state
        self.detail = detail


def _dig(value: object, path: str) -> object:
    """``a.b.c`` into nested objects; None when any step is missing."""
    for key in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


class GenericRestAdapter(HmsAdapter):
    """Configurable REST adapter for Tier 2 HMS vendors without bespoke implementations.

    Driven by a field_mapping dict. Supports api_key and hmac auth schemes.
    Handles MediXcel, DocPulse, Halemind, Ezovion and similar REST APIs.
    """

    vendor_name = "generic_rest"

    def __init__(self, field_mapping: dict) -> None:  # type: ignore[type-arg]
        self._m = field_mapping
        zone = field_mapping.get("timezone")
        self._zone = ZoneInfo(zone) if zone else None
        self._client = httpx.AsyncClient(timeout=30.0)

    def _auth_headers(self, body: str = "") -> dict[str, str]:
        scheme = self._m.get("auth_scheme", "api_key")
        if scheme == "api_key":
            header_name = self._m.get("api_key_header", "X-Api-Key")
            return {header_name: self._m.get("api_key", ""), "Content-Type": "application/json"}
        if scheme == "hmac":
            date_str = formatdate(usegmt=True)
            secret = self._m.get("api_secret", "")
            sig = hmac.new(
                secret.encode(), f"{date_str}\n{body}".encode(), hashlib.sha256
            ).hexdigest()
            return {
                self._m.get("api_key_header", "X-Api-Key"): self._m.get("api_key", ""),
                "X-Signature": sig,
                "Date": date_str,
                "Content-Type": "application/json",
            }
        return {"Content-Type": "application/json"}

    def _get_field(self, obj: dict, canonical: str) -> object:  # type: ignore[type-arg]
        vendor_key = self._m.get("appointment_fields", {}).get(canonical, canonical)
        return obj.get(vendor_key)

    def _to_canonical(self, apt: dict) -> CanonicalAppointment:  # type: ignore[type-arg]
        slot_str = str(self._get_field(apt, "slot_start") or "")
        try:
            slot_start = datetime.fromisoformat(slot_str.replace("Z", "+00:00"))
        except ValueError:
            slot_start = datetime.now(timezone.utc)
        patient = CanonicalPatient(
            mrn=str(self._get_field(apt, "mrn") or ""),
            abha_id=None,
            phone_hash="",
            name_token="",
            age=None,
            gender=None,
        )
        duration = self._get_field(apt, "slot_duration_min")
        version = self._get_field(apt, "hms_version")
        return CanonicalAppointment(
            appointment_id=str(self._get_field(apt, "appointment_id") or ""),
            hms_version=int(version) if version else 0,
            patient=patient,
            doctor_external_id=str(self._get_field(apt, "doctor_external_id") or ""),
            department_external_id=str(self._get_field(apt, "department_external_id") or ""),
            slot_start=slot_start,
            slot_duration_min=int(duration) if duration else 15,
            payer_type=str(self._get_field(apt, "payer_type") or "CASH"),
            reason_text=None,
            status=str(self._get_field(apt, "status") or ""),
        )

    async def list_appointments_modified_since(
        self, cursor: str, until_date: date
    ) -> tuple[list[CanonicalAppointment], str]:
        params: dict[str, str] = {}
        if cursor:
            params["modified_since"] = cursor
        resp = await self._client.get(
            f"{self._m['base_url']}{self._m['list_appointments_path']}",
            headers=self._auth_headers(),
            params=params,
        )
        if resp.status_code in (401, 403):
            raise AuthError(f"GenericRest auth failed: {resp.status_code}")
        if resp.status_code >= 500:
            raise TransientError(f"GenericRest server error: {resp.status_code}")
        resp.raise_for_status()
        data = resp.json()
        list_key = self._m.get("appointments_list_key", "appointments")
        apts = [self._to_canonical(a) for a in data.get(list_key, [])]
        cursor_field = self._m.get("cursor_field", "cursor")
        return apts, data.get(cursor_field, cursor)

    async def find_patient(
        self,
        phone_hash: str | None = None,
        mrn: str | None = None,
        abha_id: str | None = None,
        phone: str | None = None,
    ) -> CanonicalPatient | None:
        path = self._m.get("patient_lookup_path", "/patients")
        param_name = self._m.get("patient_lookup_param", "mrn")
        # A real phone beats the hash: no vendor can match our join-space hash.
        variants = phone_search_variants(phone) if phone else []
        param_val = mrn or (variants[0] if variants else "") or phone_hash or ""
        resp = await self._client.get(
            f"{self._m['base_url']}{path}",
            headers=self._auth_headers(),
            params={param_name: param_val},
        )
        if resp.status_code == 404:
            return None
        if resp.status_code >= 500:
            raise TransientError(f"GenericRest error: {resp.status_code}")
        resp.raise_for_status()
        patients = resp.json().get("patients", [])
        if not patients:
            return None
        p = patients[0]
        return CanonicalPatient(
            mrn=p.get("mrn", ""),
            abha_id=None,
            phone_hash=phone_hash or "",
            name_token="",
            age=None,
            gender=None,
        )

    async def fetch_doctor_roster(self, as_of_date: date) -> list[CanonicalDoctor]:
        path = self._m.get("doctor_roster_path", "/doctors")
        resp = await self._client.get(
            f"{self._m['base_url']}{path}",
            headers=self._auth_headers(),
        )
        if resp.status_code >= 500:
            raise TransientError(f"GenericRest error: {resp.status_code}")
        resp.raise_for_status()
        list_key = self._m.get("doctors_list_key", "doctors")
        df = self._m.get("doctor_fields", {})

        def _df(d: dict, canon: str) -> str:  # type: ignore[type-arg]
            return str(d.get(df.get(canon, canon), ""))

        return [
            CanonicalDoctor(
                external_doctor_id=_df(d, "external_doctor_id"),
                external_speciality_id=_df(d, "external_speciality_id"),
                external_department_id=_df(d, "external_department_id"),
                external_sub_dept_id=None,
                speciality_label=_df(d, "speciality_label"),
                department_label=_df(d, "department_label"),
                consultation_fee_inr=None,
                consultation_duration_min=int(
                    d.get(df.get("consultation_duration_min", "consultDuration"), 15) or 15
                ),
            )
            for d in resp.json().get(list_key, [])
        ]

    async def fetch_recent_bookings(
        self, hospital_id: UUID, lookback_minutes: int
    ) -> list[ExternalBooking]:
        path = self._m.get("list_appointments_path", "/appointments")
        resp = await self._client.get(
            f"{self._m['base_url']}{path}",
            headers=self._auth_headers(),
            params={"lookback_minutes": str(lookback_minutes)},
        )
        if resp.status_code >= 500:
            raise TransientError(f"GenericRest error: {resp.status_code}")
        resp.raise_for_status()
        list_key = self._m.get("appointments_list_key", "appointments")
        bookings = []
        for b in resp.json().get(list_key, []):
            try:
                slot_str = str(self._get_field(b, "slot_start") or "")
                slot = datetime.fromisoformat(slot_str.replace("Z", "+00:00"))
                updated_at = datetime.now(timezone.utc)
            except ValueError:
                continue
            bookings.append(
                ExternalBooking(
                    appointment_id=str(self._get_field(b, "appointment_id") or ""),
                    doctor_external_id=str(self._get_field(b, "doctor_external_id") or ""),
                    slot_start=slot,
                    status=str(self._get_field(b, "status") or ""),
                    updated_at=updated_at,
                )
            )
        return bookings

    async def write_back_idempotent(self, write: AppointmentWrite) -> WriteBackResult:
        payload = legacy_payload(write)
        idempotency_key = str(write.booking_id)
        idem_field = self._m.get("idempotency_field", "idempotencyKey")
        body = {**payload, idem_field: idempotency_key}
        body_str = _json.dumps(body, separators=(",", ":"))
        path = self._m.get("write_back_path", "/appointments")
        conflict_code = self._m.get("conflict_status_code", 409)
        resp = await self._client.post(
            f"{self._m['base_url']}{path}",
            headers=self._auth_headers(body_str),
            content=body_str,
        )
        if resp.status_code == conflict_code:
            raise ConflictError(f"conflict: HTTP {resp.status_code}")
        if resp.status_code >= 500:
            raise TransientError(f"GenericRest server error: {resp.status_code}")
        resp.raise_for_status()
        data = resp.json()
        apt_id_field = self._m.get("appointment_fields", {}).get("appointment_id", "id")
        booking_id = data.get(apt_id_field)
        if not booking_id:
            # Some vendors answer a rejected payload with 2xx and put the
            # validation errors in the body, so the status line cannot be
            # trusted on its own. Without an id there is nothing to reconcile
            # or cancel later, so this is not a write we can call successful.
            raise TransientError(
                f"Write-back returned HTTP {resp.status_code} but no booking id "
                f"in field {apt_id_field!r}: {resp.text[:200]}"
            )
        return WriteBackResult(status="SUCCESS", hms_booking_id=booking_id)

    async def cancel(self, hms_booking_id: str, reason: str) -> CancelResult:
        path = self._m.get("write_back_path", "/appointments")
        resp = await self._client.delete(
            f"{self._m['base_url']}{path}/{hms_booking_id}",
            headers=self._auth_headers(),
            params={"reason": reason},
        )
        if resp.status_code == 404:
            return CancelResult(status="NOT_FOUND")
        if resp.status_code >= 500:
            return CancelResult(status="FAILED", error_detail=f"HTTP {resp.status_code}")
        resp.raise_for_status()
        return CancelResult(status="SUCCESS")

    async def push_visit_event(
        self,
        event: VisitCheckedIn | VisitConsultationStarted | VisitFinalized,
    ) -> None:
        if isinstance(event, VisitCheckedIn):
            status = "arrived"
        elif isinstance(event, VisitConsultationStarted):
            status = "in_consultation"
        else:
            status = event.final_status
        body = {"status": status, "idempotencyKey": str(event.event_uuid)}
        body_str = _json.dumps(body, separators=(",", ":"))
        path = self._m.get("write_back_path", "/appointments")
        resp = await self._client.patch(
            f"{self._m['base_url']}{path}/{event.appointment_id}/status",
            headers=self._auth_headers(body_str),
            content=body_str,
        )
        if resp.status_code >= 500:
            raise TransientError(f"GenericRest error: {resp.status_code}")
        resp.raise_for_status()

    # ─── Appointments by free time ───────────────────────────────────────
    #
    # Both are off until the hospital's set-up fills the mapping:
    #
    #   "timezone": "Asia/Kolkata",
    #   "free_times": {
    #       "path": "/slots", "doctor_param": "doctorId", "date_param": "date",
    #       "department_param": "departmentId", "date_format": "%Y-%m-%d",
    #       "list_key": "slots", "next_key": "next", "closed_key": "closed",
    #       "fields": {"start", "end", "label", "free", "places_left", "ref",
    #                  "doctor", "date"},          # our name -> theirs
    #       "free_values": ["free"], "busy_values": ["booked"],
    #       "listed_are_free": False,              # the HMS lists free times only
    #   },
    #   "booking": {
    #       "path": "/appointments",
    #       "fields": {"reference", "doctor", "department", "date", "start", "end",
    #                  "time_label", "time_ref", "reason"},  # our name -> theirs
    #       "fixed": {...},                        # values the hospital fixed
    #       "patient_ref_field": "patientId",
    #       # ONLY for an HMS that takes an appointment without creating a patient:
    #       "name_phone": {"name_field": "patientName", "phone_field": "mobile"},
    #       "start_format": "%I:%M %p",            # default ISO 8601
    #       "booking_id_field": "id",
    #       "taken_status": [409],
    #       "taken_when": {"key": "error.code", "values": ["SLOT_TAKEN"]},
    #       "missing_fields_key": "error.missing",
    #       "lookup": {"path", "reference_param", "reference_field", "doctor_param",
    #                  "date_param", "list_key", "next_key", "booking_id_field",
    #                  "doctor_field", "start_field", "status_field",
    #                  "cancelled_values", "patient_ref_field", "name_field",
    #                  "phone_field"},
    #   }

    @property
    def supports_free_times(self) -> bool:
        return self._zone is not None and bool(self._m.get("free_times", {}).get("path"))

    @property
    def supports_booking(self) -> bool:
        return bool(self._m.get("booking", {}).get("path"))

    async def _read_list(
        self, path: str, params: dict[str, str], list_key: str, next_key: str | None
    ) -> tuple[list[dict], object]:  # type: ignore[type-arg]
        """Every page's items and the first page's body. Never a partial list.

        A next link is followed only on the same origin: the API key goes with it.
        """
        url = httpx.URL(f"{self._m['base_url']}{path}", params=params)
        origin = (url.scheme, url.host, url.port)
        items: list[dict] = []  # type: ignore[type-arg]
        first: object = None
        for page in range(_MAX_PAGES):
            try:
                resp = await self._client.get(url, headers=self._auth_headers())
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                raise _ReadFailed("failed", f"transport_{type(exc).__name__}") from None
            if resp.status_code in (401, 403):
                raise _ReadFailed("signed_out", f"http_{resp.status_code}")
            if resp.status_code != 200:
                raise _ReadFailed("failed", f"http_{resp.status_code}")
            try:
                body = resp.json()
            except ValueError:
                raise _ReadFailed("failed", "unreadable_body") from None
            rows = _dig(body, list_key) if list_key else body
            closed_key = self._m.get("free_times", {}).get("closed_key")
            if page == 0:
                first = body
                if rows is None and closed_key and _dig(body, closed_key):
                    rows = []
            if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
                raise _ReadFailed("failed", "no_list")
            items += rows
            following = _dig(body, next_key) if next_key else None
            if not following:
                return items, first
            url = url.join(str(following))
            if (url.scheme, url.host, url.port) != origin:
                raise _ReadFailed("failed", "next_page_elsewhere")
        raise _ReadFailed("failed", "too_many_pages")

    async def read_free_times(
        self, doctor_ref: str, day: date, *, department_ref: str | None = None
    ) -> FreeTimes:
        def result(state: DayState, times: tuple[FreeTime, ...] = ()) -> FreeTimes:
            return FreeTimes(
                source="api",
                read_at=datetime.now(timezone.utc),
                state=state,
                day=day,
                doctor_ref=doctor_ref,
                department_ref=department_ref,
                times=times,
            )

        if not self.supports_free_times or not doctor_ref:
            return result("not_offered")
        cfg = self._m["free_times"]
        params = {
            cfg.get("doctor_param", "doctor"): doctor_ref,
            cfg.get("date_param", "date"): day.strftime(cfg.get("date_format", "%Y-%m-%d")),
        }
        if department_ref and cfg.get("department_param"):
            params[cfg["department_param"]] = department_ref
        try:
            rows, first = await self._read_list(
                cfg["path"], params, cfg.get("list_key", "slots"), cfg.get("next_key")
            )
            if cfg.get("closed_key") and _dig(first, cfg["closed_key"]) is True:
                return result("closed")
            times = [t for row in rows if (t := self._free_time(row, doctor_ref, day))]
        except _ReadFailed as exc:
            return result(exc.state)
        except (ValueError, TypeError, AttributeError, KeyError):
            return result("failed")
        # Stable: times with no clock keep the HMS's own order.
        times.sort(key=lambda t: (t.start is None, t.start or datetime.min))
        return result("ok", tuple(times))

    def _free_time(self, row: dict, doctor_ref: str, day: date) -> FreeTime | None:  # type: ignore[type-arg]
        """One row, or None when it is for another doctor or day or has no label."""
        assert self._zone is not None
        cfg = self._m["free_times"]
        names = cfg.get("fields", {})

        def value(canon: str) -> object:
            return _dig(row, names.get(canon, canon))

        if "doctor" in names and str(value("doctor")) != doctor_ref:
            return None
        wanted_date = day.strftime(cfg.get("date_format", "%Y-%m-%d"))
        if "date" in names and str(value("date")) != wanted_date:
            return None
        start_text = str(value("start") or "").strip()
        end_text = str(value("end") or "").strip()
        label = str(value("label") or "").strip() or (
            f"{start_text} - {end_text}" if start_text and end_text else start_text
        )
        if not label:
            return None
        if start_text and not end_text:
            # "9:00 AM - 9:15 AM" in one field. ISO dates have no spaced hyphen.
            parts = re.split(r"\s+(?:-|–|to)\s+|(?<=[\dMm])\s*[-–]\s*(?=\d{1,2}[:.])", start_text)
            if len(parts) == 2 and not re.match(r"\d{4}-", start_text):
                start_text, end_text = parts
        start = parse_hms_time(start_text, day, self._zone)
        if start is None and re.search(r"\d{1,4}[-/]\d{1,2}[-/]\d{2,4}", start_text):
            return None  # it names a date we cannot check against the day asked for
        end = parse_hms_time(end_text, day, self._zone)
        if start is not None:
            start = start.astimezone(self._zone)
            if start.date() != day:
                return None
        end = end.astimezone(self._zone) if end is not None and start is not None else None

        places = value("places_left")
        left = int(places) if isinstance(places, int | str) and str(places).isdigit() else None
        free: bool | None = None
        state = value("free")
        if state is not None:
            text = str(state).strip().casefold()
            if state is True or text in {str(v).casefold() for v in cfg.get("free_values", [])}:
                free = True
            elif state is False or text in {str(v).casefold() for v in cfg.get("busy_values", [])}:
                free = False
        elif "free" not in names and (left is not None or cfg.get("listed_are_free") is True):
            free = True
        if left == 0:
            free = False
        ref = value("ref")
        return FreeTime(
            label=label,
            start=start,
            end=end,
            free=free,
            places_left=left,
            ref=str(ref) if ref not in (None, "") else None,
        )

    def _booking_body(self, request: AppointmentRequest) -> dict | BookResult:  # type: ignore[type-arg]
        cfg = self._m.get("booking", {})
        subject = request.subject
        if isinstance(subject, NamePhone):
            names = cfg.get("name_phone") or {}
            if not (names.get("name_field") and names.get("phone_field")):
                return BookResult(outcome="needs_patient")
            who = {names["name_field"]: subject.name, names["phone_field"]: subject.phone}
        else:
            if not cfg.get("patient_ref_field"):
                return BookResult(outcome="not_started", detail="not_supported")
            who = {cfg["patient_ref_field"]: subject.patient_ref}
        if not self.supports_booking:
            return BookResult(outcome="not_started", detail="not_supported")

        fields: dict[str, str] = cfg.get("fields", {})
        start, end = request.start, request.end
        if start is not None:
            # Without the hospital's zone we would write another zone's clock time.
            if self._zone is None:
                return BookResult(outcome="not_started", detail="mapping_has_no_timezone")
            start = start.astimezone(self._zone)
            if start.date() != request.day:
                return BookResult(outcome="not_started", detail="day_mismatch")
        if end is not None and self._zone is not None:
            end = end.astimezone(self._zone)
        fmt = cfg.get("start_format")

        def clock_text(at: datetime | None) -> str | None:
            if at is None:
                return None
            return at.strftime(fmt) if fmt else at.isoformat()

        values: dict[str, str | None] = {
            "reference": str(request.reference),
            "doctor": request.doctor_ref,
            "department": request.department_ref,
            "date": request.day.strftime(cfg.get("date_format", "%Y-%m-%d")),
            "start": clock_text(start),
            "end": clock_text(end),
            "time_label": request.time_label,
            "time_ref": request.time_ref,
            "reason": request.reason,
        }
        if "doctor" not in fields:
            return BookResult(outcome="not_started", detail="mapping_has_no_doctor")
        # An appointment must say when: never leave the HMS to pick a time.
        times = [n for n in ("start", "time_label", "time_ref") if n in fields]
        if not any(values[n] for n in times):
            return BookResult(
                outcome="needs_more",
                missing_fields=tuple(fields[n] for n in times) or ("time",),
                detail="not_sent",
            )
        body = dict(cfg.get("fixed", {}))
        body.update({theirs: values[ours] for ours, theirs in fields.items() if values.get(ours)})
        body.update(who)
        return body

    async def book_appointment(self, request: AppointmentRequest) -> BookResult:
        # ── Before the write ──────────────────────────────────────────────
        try:
            body = self._booking_body(request)
            if isinstance(body, BookResult):
                return body
            cfg = self._m["booking"]
            body_str = _json.dumps(body, separators=(",", ":"))
            headers = self._auth_headers(body_str)
            url = f"{self._m['base_url']}{cfg['path']}"
        except Exception as exc:
            return BookResult(outcome="not_started", detail=type(exc).__name__)
        # ── The one write ─────────────────────────────────────────────────
        try:
            resp = await self._client.post(url, headers=headers, content=body_str)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
                httpx.UnsupportedProtocol, httpx.InvalidURL) as exc:
            return BookResult(outcome="not_started", detail=type(exc).__name__)
        except Exception as exc:  # anything else may have happened after it left
            return BookResult(outcome="unclear", detail=type(exc).__name__)
        try:
            return self._book_answer(resp, cfg)
        except Exception as exc:  # the request was sent: never anything but unclear
            return BookResult(outcome="unclear", detail=type(exc).__name__)

    def _book_answer(self, resp: httpx.Response, cfg: dict) -> BookResult:  # type: ignore[type-arg]
        status = resp.status_code
        detail = f"http_{status}"
        try:
            data = resp.json()
        except ValueError:
            data = None
        if status in (401, 403):
            return BookResult(outcome="signed_out", detail=detail)
        taken = cfg.get("taken_when") or {}
        if status in cfg.get("taken_status", [self._m.get("conflict_status_code", 409)]) or (
            status < 500
            and taken.get("key")
            and str(_dig(data, taken["key"])) in [str(v) for v in taken.get("values", [])]
        ):
            return BookResult(outcome="taken", detail=detail)
        wanted = _dig(data, cfg["missing_fields_key"]) if cfg.get("missing_fields_key") else None
        missing = safe_field_names(wanted if isinstance(wanted, list) else [])
        if status in (404, 405, 429):
            return BookResult(outcome="not_started", detail=detail)
        booking_id = _dig(data, cfg.get("booking_id_field", "id"))
        if status in (200, 201) and booking_id not in (None, "") and not missing:
            return BookResult(outcome="booked", hms_booking_id=str(booking_id), detail=detail)
        if status in (400, 422) or (status in (200, 201) and missing and not booking_id):
            return BookResult(outcome="needs_more", missing_fields=missing, detail=detail)
        return BookResult(outcome="unclear", detail=detail)

    async def find_appointment(self, request: AppointmentRequest) -> LookupResult:
        cfg = self._m.get("booking", {}).get("lookup") or {}
        if not cfg.get("path"):
            return LookupResult(state="cant_tell", detail="not_supported")
        list_key = cfg.get("list_key", "appointments")
        next_key = cfg.get("next_key")
        id_field = cfg.get("booking_id_field", "id")
        cancelled = {str(v).casefold() for v in cfg.get("cancelled_values", [])}

        def live(row: dict) -> bool:  # type: ignore[type-arg]
            field = cfg.get("status_field")
            return not field or str(_dig(row, field)).casefold() not in cancelled

        def answer(rows: list[dict]) -> LookupResult:  # type: ignore[type-arg]
            if len(rows) != 1 or _dig(rows[0], id_field) in (None, ""):
                return LookupResult(state="cant_tell", detail="several_or_no_reference")
            start = None
            if cfg.get("start_field") and self._zone is not None:
                text = str(_dig(rows[0], cfg["start_field"]) or "")
                start = parse_hms_time(text, request.day, self._zone)
            return LookupResult(
                state="found", hms_booking_id=str(_dig(rows[0], id_field)), hms_start=start
            )

        try:
            ref_field = cfg.get("reference_field")
            if ref_field and cfg.get("reference_param"):
                rows, _ = await self._read_list(
                    cfg["path"],
                    {cfg["reference_param"]: str(request.reference)},
                    list_key,
                    next_key,
                )
                # Checked here too: an HMS that ignores the parameter lists everything.
                ours = [
                    r for r in rows if str(_dig(r, ref_field)) == str(request.reference) and live(r)
                ]
                if ours:
                    return answer(ours)
            needed = ("doctor_param", "date_param", "doctor_field", "start_field")
            if not all(cfg.get(k) for k in needed) or request.start is None or self._zone is None:
                return LookupResult(state="cant_tell", detail="nothing_to_match")
            date_format = self._m["booking"].get("date_format", "%Y-%m-%d")
            rows, _ = await self._read_list(
                cfg["path"],
                {
                    cfg["doctor_param"]: request.doctor_ref,
                    cfg["date_param"]: request.day.strftime(date_format),
                },
                list_key,
                next_key,
            )
            at_time = []
            for row in rows:
                if str(_dig(row, cfg["doctor_field"])) != request.doctor_ref or not live(row):
                    continue
                text = str(_dig(row, cfg["start_field"]) or "")
                start = parse_hms_time(text, request.day, self._zone)
                if start is None:
                    # It could be ours; we cannot say it is not.
                    return LookupResult(state="cant_tell", detail="unreadable_time")
                if start == request.start:
                    at_time.append(row)
            matches = []
            for row in at_time:
                same = self._same_subject(row, request, cfg)
                if same is None:
                    return LookupResult(state="cant_tell", detail="cannot_compare_patient")
                if same:
                    matches.append(row)
        except _ReadFailed as exc:
            return LookupResult(state="cant_tell", detail=exc.detail)
        except (ValueError, TypeError, AttributeError, KeyError):
            return LookupResult(state="cant_tell", detail="unreadable_body")
        return answer(matches) if matches else LookupResult(state="not_found")

    @staticmethod
    def _same_subject(row: dict, request: AppointmentRequest, cfg: dict) -> bool | None:  # type: ignore[type-arg]
        """Is this row's patient ours? None when the row cannot tell. Matched here:
        a name or phone never goes into a URL (URLs are logged)."""
        subject = request.subject
        if isinstance(subject, ExistingPatient):
            theirs = _dig(row, cfg["patient_ref_field"]) if cfg.get("patient_ref_field") else None
            return None if theirs in (None, "") else str(theirs) == subject.patient_ref
        name = _dig(row, cfg["name_field"]) if cfg.get("name_field") else None
        phone = _dig(row, cfg["phone_field"]) if cfg.get("phone_field") else None
        if not name or not phone:
            return None
        if not set(phone_search_variants(str(phone))) & set(phone_search_variants(subject.phone)):
            return False
        # Same phone and time under another spelling is not a safe "no".
        same_name = " ".join(str(name).split()).casefold() == " ".join(subject.name.split()).casefold()
        return True if same_name else None

    async def health_check(self) -> AdapterHealth:
        health_path = self._m.get("health_path", "/health")
        start = time.monotonic()
        try:
            resp = await self._client.get(
                f"{self._m['base_url']}{health_path}",
                headers=self._auth_headers(),
            )
            latency_ms = int((time.monotonic() - start) * 1000)
            if resp.status_code < 300:
                return AdapterHealth(
                    healthy=True,
                    last_success_at=datetime.now(timezone.utc),
                    latency_ms=latency_ms,
                    message="OK",
                )
            return AdapterHealth(
                healthy=False,
                last_success_at=None,
                latency_ms=latency_ms,
                message=f"HTTP {resp.status_code}",
            )
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            return AdapterHealth(
                healthy=False,
                last_success_at=None,
                latency_ms=None,
                message=f"connection error: {exc}",
            )
