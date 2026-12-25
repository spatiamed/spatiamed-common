from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import UTC, date, datetime
from uuid import UUID

from sm_common.integrations.appointment_types import (
    AppointmentRequest,
    BookResult,
    FreeTimes,
    LookupResult,
    NamePhone,
)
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
from sm_common.integrations.exceptions import SearchNotSupported, WriteNotSupported


class HmsAdapter(ABC):
    """Abstract base class every vendor-specific HMS connector must implement."""

    vendor_name: str

    # ─── Inbound (HMS → QueueCare) ───────────────────────────────────────────

    @abstractmethod
    async def find_patient(
        self,
        phone_hash: str | None = None,
        mrn: str | None = None,
        abha_id: str | None = None,
        phone: str | None = None,
    ) -> CanonicalPatient | None:
        """Return the patient record if HMS knows them, else None.

        ``phone`` is the plaintext number. ``phone_hash`` is our own local
        join-space index and matches nothing on any vendor system — callers
        holding only the hash get None back.
        """

    async def get_patient(self, external_id: str) -> CanonicalPatient | None:
        """Read a patient by the vendor's own resource id.

        Deliberately not abstract: bahmni, mocdoc, generic_rest and csv_import
        have no direct-read route and would all break. They inherit this default
        and callers fall back to ``find_patient``.
        """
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
        """Every candidate the HMS returns. Matching needs ALL of them: one
        phone commonly serves a household, and ambiguity can only be seen by a
        caller that sees every hit.

        Default for adapters with no list-returning search: wraps
        ``find_patient``. Such an adapter cannot express ambiguity — kiosk
        matching is only as safe as the adapter's own search.

        ``family`` + ``birth_date`` (always together) is a name + exact-DOB
        search. Adapters with no list-returning search cannot run it and raise
        SearchNotSupported rather than answer "nobody" — an empty result is
        what unlocks Create in HMS downstream.
        """
        if family is not None or birth_date is not None:
            raise SearchNotSupported(f"{self.vendor_name}: name + DOB search is not supported")
        found = await self.find_patient(
            phone_hash=phone_hash, mrn=mrn, abha_id=abha_id, phone=phone
        )
        return [found] if found is not None else []

    @abstractmethod
    async def list_appointments_modified_since(
        self,
        cursor: str,
        until_date: date,
    ) -> tuple[list[CanonicalAppointment], str]:
        """Return (appointments, new_cursor). Used by Celery polling loop."""

    @abstractmethod
    async def fetch_doctor_roster(self, as_of_date: date) -> list[CanonicalDoctor]:
        """Full doctor list with denormalised speciality/department. Called nightly."""

    @abstractmethod
    async def fetch_recent_bookings(
        self,
        hospital_id: UUID,
        lookback_minutes: int,
    ) -> list[ExternalBooking]:
        """Recent bookings for reconciliation worker drift detection."""

    # ─── Outbound (QueueCare → HMS) ──────────────────────────────────────────

    async def create_patient(self, patient: PatientCreate) -> PatientCreateResult:
        """Register a NEW patient in the HMS. Idempotent on ``patient.patient_marker``.

        Deliberately not abstract: bahmni, mocdoc, generic_rest, generic_db and
        csv_import have no create route and inherit this refusal (spec §8.3).
        Raises ConflictError (several prior records carry our marker),
        TransientError, AuthError, VendorRejected or WriteNotSupported.
        """
        raise WriteNotSupported(f"{self.vendor_name}: patient create is not supported")

    @abstractmethod
    async def write_back_idempotent(self, write: AppointmentWrite) -> WriteBackResult:
        """Write a booking to the HMS. Idempotent on ``write.booking_id``.

        Raises ConflictError (slot taken / duplicate found), TransientError
        (retry), AuthError, WriteNotSupported or VendorRejected (terminal).
        """

    @abstractmethod
    async def cancel(self, hms_booking_id: str, reason: str) -> CancelResult:
        """Saga compensation: cancel a booking previously written via write_back_idempotent."""

    @abstractmethod
    async def push_visit_event(
        self,
        event: VisitCheckedIn | VisitConsultationStarted | VisitFinalized,
    ) -> None:
        """Write lifecycle events back to HMS. Idempotent on event.event_uuid."""

    # ─── Appointments by free time ───────────────────────────────────────────
    # Not abstract: most vendors have no route we have seen. Check the two
    # capability flags to choose between this API and another route. None of the
    # three methods raises for an HMS answer or a transport failure.

    @property
    def supports_free_times(self) -> bool:
        return False

    @property
    def supports_booking(self) -> bool:
        return False

    async def read_free_times(
        self, doctor_ref: str, day: date, *, department_ref: str | None = None
    ) -> FreeTimes:
        """Read one doctor's times for one day. Unsupported adapters: ``not_offered``."""
        return FreeTimes(
            source="api",
            read_at=datetime.now(UTC),
            state="not_offered",
            day=day,
            doctor_ref=doctor_ref,
            department_ref=department_ref,
        )

    async def book_appointment(self, request: AppointmentRequest) -> BookResult:
        """Send at most ONE write. Never retries; never creates a patient.

        A caller that cancels this call (its own timeout) must treat it as
        ``unclear``: the request may already have left.
        """
        if isinstance(request.subject, NamePhone):
            return BookResult(outcome="needs_patient")
        return BookResult(outcome="not_started", detail="not_supported")

    async def find_appointment(self, request: AppointmentRequest) -> LookupResult:
        """Read-only: does the HMS hold this booking?"""
        return LookupResult(state="cant_tell", detail="not_supported")

    # ─── Health ──────────────────────────────────────────────────────────────

    @abstractmethod
    async def health_check(self) -> AdapterHealth:
        """Report auth status, last successful call, and latency."""
