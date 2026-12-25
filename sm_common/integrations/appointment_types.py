"""Free times, appointment bookings and look-ups in a hospital's own HMS.

Rules these types carry:

- A time whose state is unknown (``free is None``) is never offered.
- A write has seven outcomes, and ``unclear`` means "the HMS may hold it": it is
  never sent again, by this library or by its caller. At most a read-only
  look-up, then staff.
- Nothing is invented: no clock time for a token-number system, no value an HMS
  demands that we do not have.
- ``detail`` fields hold fixed codes only, never a name, a phone or HMS text.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, tzinfo
from typing import Literal
from uuid import UUID

ReadSource = Literal["api", "karta"]
DayState = Literal["ok", "closed", "not_offered", "failed", "signed_out"]
BookOutcome = Literal[
    "booked", "taken", "needs_patient", "needs_more", "signed_out", "not_started", "unclear"
]
LookupState = Literal["found", "not_found", "cant_tell"]


@dataclass(frozen=True)
class FreeTime:
    """One time as the HMS shows it.

    ``start`` / ``end`` are None when the HMS gives no clock time (token numbers)
    or one we cannot read with certainty. ``ref`` is the HMS's own id for this
    time (a FHIR Slot id), passed back in ``AppointmentRequest.time_ref``.
    """

    label: str
    start: datetime | None
    end: datetime | None
    free: bool | None
    places_left: int | None = None
    ref: str | None = None

    def __post_init__(self) -> None:
        for value in (self.start, self.end):
            if value is not None and value.utcoffset() is None:
                raise ValueError("FreeTime start/end must be timezone-aware")

    @property
    def offerable(self) -> bool:
        return self.free is True and (self.places_left is None or self.places_left > 0)


@dataclass(frozen=True)
class FreeTimes:
    """One doctor, one day, as read at ``read_at``.

    ``ok`` with no times means the HMS answered and listed none. ``closed`` means
    it said the day is closed. ``not_offered`` means it keeps no times for this
    doctor. ``failed`` / ``signed_out`` carry no times: there is no partial read.
    """

    source: ReadSource
    read_at: datetime
    state: DayState
    day: date
    doctor_ref: str
    department_ref: str | None = None
    times: tuple[FreeTime, ...] = ()

    def __post_init__(self) -> None:
        if self.read_at.utcoffset() is None:
            raise ValueError("FreeTimes read_at must be timezone-aware")

    def offerable_times(self) -> list[FreeTime]:
        """The only times that may be offered to a caller."""
        return [t for t in self.times if t.offerable] if self.state == "ok" else []


@dataclass(frozen=True)
class ExistingPatient:
    patient_ref: str

    def __post_init__(self) -> None:
        if not self.patient_ref.strip():
            raise ValueError("patient_ref must not be empty")


@dataclass(frozen=True)
class NamePhone:
    """A new patient: the HMS holds the time; no patient record is created."""

    name: str = field(repr=False)
    phone: str = field(repr=False)

    def __post_init__(self) -> None:
        if not self.name.strip() or not self.phone.strip():
            raise ValueError("name and phone must not be empty")


BookingSubject = ExistingPatient | NamePhone


@dataclass(frozen=True)
class AppointmentRequest:
    """One booking to make, or to look up. ``reference`` is our own id for it.

    Token-number systems have no ``start``: give ``time_label`` (or ``time_ref``)
    exactly as the free-times read returned it.
    """

    reference: UUID
    subject: BookingSubject
    doctor_ref: str
    day: date
    start: datetime | None = None
    end: datetime | None = None
    time_label: str | None = None
    time_ref: str | None = None
    department_ref: str | None = None
    reason: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not self.doctor_ref.strip():
            raise ValueError("doctor_ref must not be empty")
        for value in (self.start, self.end):
            if value is not None and value.utcoffset() is None:
                raise ValueError("AppointmentRequest start/end must be timezone-aware")
        if self.start is not None and self.end is not None and self.end <= self.start:
            raise ValueError("AppointmentRequest end must be after start")
        if self.start is None and not (self.time_label or self.time_ref):
            raise ValueError("AppointmentRequest needs start, time_label or time_ref")


@dataclass(frozen=True)
class BookResult:
    outcome: BookOutcome
    hms_booking_id: str | None = None
    # Field names the HMS wants and did not get (``needs_more``). May be empty when
    # it refused without naming them.
    missing_fields: tuple[str, ...] = ()
    hms_start: datetime | None = None
    # False when the HMS already held this reference and nothing was written.
    created: bool = True
    detail: str = ""

    def __post_init__(self) -> None:
        if self.outcome == "booked" and not self.hms_booking_id:
            raise ValueError("a booked result needs the HMS reference")


@dataclass(frozen=True)
class LookupResult:
    """``not_found`` is "not there now". It is never a licence to send again."""

    state: LookupState
    hms_booking_id: str | None = None
    hms_start: datetime | None = None
    detail: str = ""


_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.\[\]]{0,79}")


def safe_field_names(values: Iterable[object]) -> tuple[str, ...]:
    """Keep only strings shaped like field names: HMS text may echo patient data."""
    out: list[str] = []
    for value in values:
        if isinstance(value, str) and _FIELD_NAME.fullmatch(value) and value not in out:
            out.append(value)
    return tuple(out)


_CLOCK = re.compile(
    r"(?P<h>\d{1,2})(?:(?:[:.](?P<m>\d{2}))(?::\d{2})?)?\s*(?P<ap>[ap]\.?m\.?)?", re.IGNORECASE
)


def parse_hms_time(text: str, day: date, zone: tzinfo) -> datetime | None:
    """An HMS time text as an aware instant, or None when it is not certainly one.

    Accepts ISO date-times (without an offset they are ``zone`` wall time) and
    bare 12 h / 24 h clock times on ``day``. A bare number ("12") is a token, not
    a time. Ranges are split by the caller.
    """
    value = text.strip()
    if re.match(r"\d{4}-\d{2}-\d{2}[T ]\d{2}", value):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.utcoffset() is not None else parsed.replace(tzinfo=zone)
    match = _CLOCK.fullmatch(value)
    if match is None or (match["m"] is None and match["ap"] is None):
        return None
    hour, minute = int(match["h"]), int(match["m"] or 0)
    if match["ap"]:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if match["ap"][0].lower() == "p" else 0)
    if hour > 23 or minute > 59:
        return None
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
