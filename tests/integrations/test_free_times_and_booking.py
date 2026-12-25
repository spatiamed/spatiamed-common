"""Free times, book and look-up, against a real local HTTP server (counted requests)."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
import pytest

from sm_common.integrations.adapters.bahmni import BahmniAdapter
from sm_common.integrations.adapters.fhir_r4 import BOOKING_IDENTIFIER_SYSTEM, FhirR4Adapter
from sm_common.integrations.adapters.generic_rest import GenericRestAdapter
from sm_common.integrations.adapters.mocdoc import MocDocAdapter
from sm_common.integrations.adapters.openemr import OpenEmrAdapter
from sm_common.integrations.appointment_types import (
    AppointmentRequest,
    BookResult,
    ExistingPatient,
    FreeTime,
    NamePhone,
    parse_hms_time,
)
from sm_common.integrations.build_adapter import AdapterBuildConfig, build_adapter

IST = ZoneInfo("Asia/Kolkata")
DAY = date(2026, 12, 28)
REF = UUID("11111111-2222-3333-4444-555555555555")
NAME, PHONE = "Zebulon Quaintrell", "9812345670"


# ─── A scripted local server ─────────────────────────────────────────────


class Server:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.handler = lambda req: (404, {})
        self.release = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _serve(self) -> None:
                url = urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                is_json = "json" in (self.headers.get("Content-Type") or "")
                req = {
                    "method": self.command,
                    "path": url.path,
                    "query": parse_qs(url.query),
                    "url": self.path,
                    "headers": dict(self.headers),
                    "body": json.loads(raw) if raw and is_json else raw or None,
                }
                outer.requests.append(req)  # counted on receipt
                answer = outer.handler(req)
                if answer == "stall":
                    outer.release.wait(5)
                    self.close_connection = True
                    return
                if answer == "drop":
                    self.close_connection = True
                    return
                status, body = answer[0], answer[1]
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                for key, value in (answer[2] if len(answer) > 2 else {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve  # noqa: N815

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()

    def writes(self) -> list[dict]:
        return [r for r in self.requests if r["method"] != "GET"]


@pytest.fixture
def server():
    srv = Server()
    yield srv
    srv.release.set()
    srv.httpd.shutdown()
    srv.httpd.server_close()


def _closed_url() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"


def _rest(url: str, **over) -> GenericRestAdapter:
    mapping = {
        "base_url": url,
        "api_key": "k",
        "timezone": "Asia/Kolkata",
        "free_times": {
            "path": "/slots",
            "doctor_param": "doctorId",
            "date_param": "date",
            "department_param": "dept",
            "list_key": "data.slots",
            "next_key": "data.next",
            "closed_key": "data.closed",
            "fields": {"start": "from", "free": "state", "places_left": "left", "ref": "id"},
            "free_values": ["Available"],
            "busy_values": ["Booked"],
        },
        "booking": {
            "path": "/appointments",
            "fields": {
                "reference": "externalRef",
                "doctor": "doctorId",
                "date": "date",
                "start": "time",
                "time_label": "token",
                "reason": "note",
            },
            "fixed": {"source": "phone"},
            "start_format": "%I:%M %p",
            "patient_ref_field": "patientId",
            "name_phone": {"name_field": "patientName", "phone_field": "mobile"},
            "booking_id_field": "data.id",
            "taken_when": {"key": "error.code", "values": ["SLOT_TAKEN"]},
            "missing_fields_key": "error.missing",
            "lookup": {
                "path": "/appointments",
                "reference_param": "externalRef",
                "reference_field": "externalRef",
                "doctor_param": "doctorId",
                "date_param": "date",
                "list_key": "items",
                "next_key": "next",
                "booking_id_field": "id",
                "doctor_field": "doctorId",
                "start_field": "time",
                "status_field": "status",
                "cancelled_values": ["cancelled"],
                "patient_ref_field": "patientId",
                "name_field": "patientName",
                "phone_field": "mobile",
            },
        },
    }
    mapping.update(over)
    return GenericRestAdapter(mapping)


def _fhir(url: str, **over) -> FhirR4Adapter:
    args = dict(
        base_url=url,
        auth_scheme="bearer",
        auth_cfg={"bearer_token": "t"},
        timezone="Asia/Kolkata",
    )
    args.update(over)
    return FhirR4Adapter(**args)


def _quick(adapter, answer: object = "stall"):
    """A short timeout, only where the server is meant not to answer."""
    if answer in ("stall", "drop"):
        adapter._client = httpx.AsyncClient(timeout=0.4)
    return adapter


def _request(**over) -> AppointmentRequest:
    start = datetime(2026, 12, 28, 14, 30, tzinfo=IST)
    base = dict(
        reference=REF,
        subject=ExistingPatient("P1"),
        doctor_ref="D1",
        day=DAY,
        start=start,
        end=start + timedelta(minutes=15),
        reason="follow up",
    )
    base.update(over)
    return AppointmentRequest(**base)


def _new(**over) -> AppointmentRequest:
    return _request(subject=NamePhone(NAME, PHONE), **over)


def _bundle(*resources: dict, next_url: str | None = None) -> dict:
    out: dict = {"resourceType": "Bundle", "entry": [{"resource": r} for r in resources]}
    if next_url:
        out["link"] = [{"relation": "next", "url": next_url}]
    return out


def _slot(sid: str, start: str, status: str | None = "free", schedule: str = "Schedule/S1"):
    slot = {
        "resourceType": "Slot",
        "id": sid,
        "schedule": {"reference": schedule},
        "start": start,
        "end": start,
    }
    if status:
        slot["status"] = status
    return slot


def _schedule(sid: str = "S1", doctor: str = "D1", **over) -> dict:
    return {
        "resourceType": "Schedule",
        "id": sid,
        "actor": [{"reference": f"Practitioner/{doctor}"}],
        **over,
    }


# ─── Types ───────────────────────────────────────────────────────────────


def test_unknown_and_full_are_never_offerable():
    def t(free, places=None):
        return FreeTime(label="x", start=None, end=None, free=free, places_left=places)

    assert [t(f).offerable for f in (True, False, None)] == [True, False, False]
    assert not t(True, 0).offerable
    assert t(True, 2).offerable
    assert not t(None, 5).offerable


@pytest.mark.parametrize(
    "text,hour,minute",
    [
        ("14:30", 14, 30),
        ("2:30 PM", 14, 30),
        ("02.30 p.m.", 14, 30),
        ("12 AM", 0, 0),
        ("12:05 pm", 12, 5),
        ("09:00:00", 9, 0),
        ("2026-12-28T09:00:00", 9, 0),
    ],
)
def test_clock_texts(text, hour, minute):
    got = parse_hms_time(text, DAY, IST)
    assert got == datetime(2026, 12, 28, hour, minute, tzinfo=IST)


@pytest.mark.parametrize("text", ["12", "Token 12", "13:00 PM", "24:00", "9:75", "morning", ""])
def test_uncertain_texts_are_not_times(text):
    assert parse_hms_time(text, DAY, IST) is None


def test_request_needs_a_time_and_hides_the_person():
    with pytest.raises(ValueError):
        _request(start=None, end=None)
    shown = repr(_new(reason="chest pain"))
    assert NAME not in shown and PHONE not in shown and "chest" not in shown
    with pytest.raises(ValueError):
        BookResult(outcome="booked")


# ─── Unsupported adapters send nothing ───────────────────────────────────


def _openemr(url: str) -> OpenEmrAdapter:
    return OpenEmrAdapter(
        base_url=url,
        auth_scheme="bearer",
        auth_cfg={"bearer_token": "t"},
        openemr={
            "timezone": "Asia/Kolkata",
            "pc_catid": "5",
            "pc_facility": "3",
            "pc_billing_location": "3",
            "write_user": {"username": "u"},
        },
    )


@pytest.mark.parametrize("kind", ["openemr", "mocdoc", "bahmni"])
async def test_unsupported_adapters_say_so_and_send_nothing(server, kind):
    if kind == "openemr":
        adapter = _openemr(server.url)
    elif kind == "mocdoc":
        adapter = MocDocAdapter(server.url, "k", "s", "salt", "tk")
    else:
        adapter = build_adapter(
            AdapterBuildConfig(
                vendor="bahmni",
                base_url=server.url,
                credentials={"username": "u", "password": "p"},
                field_mapping={
                    "location_uuid": "l",
                    "identifier_type_uuid": "t",
                    "identifier_source_uuid": "s",
                },
            )
        )
        assert isinstance(adapter, BahmniAdapter)
    assert not adapter.supports_free_times and not adapter.supports_booking
    assert (await adapter.read_free_times("D1", DAY)).state == "not_offered"
    assert (await adapter.book_appointment(_new())).outcome == "needs_patient"
    existing = await adapter.book_appointment(_request())
    assert (existing.outcome, existing.detail) == ("not_started", "not_supported")
    assert (await adapter.find_appointment(_request())).state == "cant_tell"
    assert server.requests == []


async def test_unconfigured_rest_and_zoneless_fhir_are_unsupported(server):
    rest = GenericRestAdapter({"base_url": server.url})
    fhir = _fhir(server.url, timezone=None)
    assert not rest.supports_free_times and not rest.supports_booking
    assert not fhir.supports_free_times and fhir.supports_booking
    for adapter in (rest, fhir):
        assert (await adapter.read_free_times("D1", DAY)).state == "not_offered"
    assert (await rest.book_appointment(_new())).outcome == "needs_patient"
    assert server.requests == []


def test_build_adapter_passes_the_zone_to_fhir():
    def build(mapping, creds):
        return build_adapter(
            AdapterBuildConfig(
                vendor="fhir_r4", base_url="http://h", credentials=creds, field_mapping=mapping
            )
        )

    assert build({"timezone": "Asia/Kolkata"}, {}).supports_free_times
    assert build(None, {"timezone": "Asia/Kolkata"}).supports_free_times
    assert not build(None, {}).supports_free_times


# ─── Generic REST: free times ────────────────────────────────────────────


async def test_rest_reads_two_pages_states_and_text_formats(server):
    def handler(req):
        if req["query"].get("page") == ["2"]:
            return 200, {
                "data": {
                    "slots": [
                        {"from": "2:15 PM - 2:30 PM", "state": "Available", "id": "c"},
                        {"from": "Token 7", "state": "Available"},
                        {"from": "15:00", "state": "on hold"},
                        {"from": "15:30", "state": "Available", "left": 0},
                        {"from": "2026-12-29T09:00:00", "state": "Available"},
                        {"from": "29/12/2026 09:00", "state": "Available"},
                    ]
                }
            }
        return 200, {
            "data": {
                "slots": [
                    {"from": "09:00", "state": "Available", "left": "3"},
                    {"from": "03:45:00Z", "state": "Booked"},
                    # A UTC server: 04:00Z is 09:30 in Kolkata.
                    {"from": "2026-12-28T04:00:00Z", "state": "Booked"},
                ],
                "next": "/slots?page=2",
            }
        }

    server.handler = handler
    got = await _rest(server.url).read_free_times("D1", DAY, department_ref="ENT")
    assert got.state == "ok" and got.source == "api" and got.read_at.utcoffset() is not None
    assert server.requests[0]["query"] == {
        "doctorId": ["D1"],
        "date": ["2026-12-28"],
        "dept": ["ENT"],
    }
    assert len(server.requests) == 2
    rows = [(t.label, t.start and t.start.strftime("%H:%M"), t.free) for t in got.times]
    assert rows == [
        ("09:00", "09:00", True),
        ("2026-12-28T04:00:00Z", "09:30", False),
        ("2:15 PM - 2:30 PM", "14:15", True),
        ("15:00", "15:00", None),
        ("15:30", "15:30", False),
        ("03:45:00Z", None, False),
        ("Token 7", None, True),
    ]
    assert [t.label for t in got.offerable_times()] == ["09:00", "2:15 PM - 2:30 PM", "Token 7"]
    assert got.times[2].end == datetime(2026, 12, 28, 14, 30, tzinfo=IST)


async def test_rest_count_only_and_free_only_lists(server):
    server.handler = lambda req: (200, {"data": {"slots": [{"from": "09:00", "left": 2}]}})
    adapter = _rest(server.url)
    adapter._m["free_times"]["fields"] = {"start": "from", "places_left": "left"}
    got = await adapter.read_free_times("D1", DAY)
    assert [(t.free, t.places_left) for t in got.times] == [(True, 2)]
    adapter._m["free_times"]["fields"] = {"start": "from"}
    assert (await adapter.read_free_times("D1", DAY)).times[0].free is None
    adapter._m["free_times"]["listed_are_free"] = True
    assert (await adapter.read_free_times("D1", DAY)).times[0].free is True


@pytest.mark.parametrize(
    "answer,state",
    [
        ((200, {"data": {"closed": True}}), "closed"),
        ((200, {"data": {"slots": []}}), "ok"),
        ((401, {}), "signed_out"),
        ((403, {}), "signed_out"),
        ((500, {}), "failed"),
        ((404, {}), "failed"),
        ((200, b"<html>sign in</html>"), "failed"),
        ((200, {"data": {}}), "failed"),
        ((200, {"data": {"slots": [], "next": "http://elsewhere.invalid/x"}}), "failed"),
        ("stall", "failed"),
    ],
)
async def test_rest_read_states(server, answer, state):
    server.handler = lambda req: answer
    got = await _quick(_rest(server.url), answer).read_free_times("D1", DAY)
    assert (got.state, got.times) == (state, ())


async def test_rest_failed_second_page_is_not_a_partial_ok(server):
    server.handler = lambda req: (
        (500, {})
        if "page" in req["query"]
        else (200, {"data": {"slots": [{"from": "09:00"}], "next": "/slots?page=2"}})
    )
    got = await _rest(server.url).read_free_times("D1", DAY)
    assert (got.state, got.times) == ("failed", ())


# ─── Generic REST: book ──────────────────────────────────────────────────


async def test_rest_books_name_and_phone_without_a_patient(server):
    server.handler = lambda req: (201, {"data": {"id": 981}})
    got = await _rest(server.url).book_appointment(_new())
    assert (got.outcome, got.hms_booking_id) == ("booked", "981")
    assert len(server.requests) == 1
    assert server.requests[0]["body"] == {
        "source": "phone",
        "externalRef": str(REF),
        "doctorId": "D1",
        "date": "2026-12-28",
        "time": "02:30 PM",
        "note": "follow up",
        "patientName": NAME,
        "mobile": PHONE,
    }


async def test_rest_without_name_phone_mapping_needs_a_patient(server):
    adapter = _rest(server.url)
    del adapter._m["booking"]["name_phone"]
    assert (await adapter.book_appointment(_new())).outcome == "needs_patient"
    assert server.requests == []


async def test_rest_token_booking_and_no_time_mapping(server):
    server.handler = lambda req: (200, {"data": {"id": "A1"}})
    adapter = _rest(server.url)
    token = _request(start=None, end=None, time_label="Token 7")
    assert (await adapter.book_appointment(token)).outcome == "booked"
    body = server.requests[0]["body"]
    assert body["token"] == "Token 7" and "time" not in body
    del adapter._m["booking"]["fields"]["time_label"]
    got = await adapter.book_appointment(token)
    assert (got.outcome, got.missing_fields) == ("needs_more", ("time",))
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    "answer,outcome",
    [
        ((409, {}), "taken"),
        ((200, {"error": {"code": "SLOT_TAKEN"}}), "taken"),
        ((400, {"error": {"code": "SLOT_TAKEN"}}), "taken"),
        ((422, {"error": {"missing": ["dob", "gender", f"name {NAME} bad"]}}), "needs_more"),
        ((200, {"error": {"missing": ["dob", "gender"]}}), "needs_more"),
        ((400, {}), "needs_more"),
        ((401, {}), "signed_out"),
        ((403, {}), "signed_out"),
        ((404, {}), "not_started"),
        ((429, {}), "not_started"),
        ((500, {}), "unclear"),
        ((502, {}), "unclear"),
        ((302, {}, {"Location": "/login"}), "unclear"),
        ((200, {}), "unclear"),
        ((200, b"saved!"), "unclear"),
        ("stall", "unclear"),
        ("drop", "unclear"),
    ],
)
async def test_rest_every_outcome_with_exactly_one_write(server, answer, outcome):
    server.handler = lambda req: answer
    got = await _quick(_rest(server.url), answer).book_appointment(_new())
    assert got.outcome == outcome
    assert len(server.requests) == 1
    if outcome == "needs_more" and answer[1]:
        assert got.missing_fields == ("dob", "gender")


async def test_rest_nothing_left_is_not_started():
    got = await _rest(_closed_url()).book_appointment(_new())
    assert got.outcome == "not_started"


async def test_rest_timeout_before_sending_is_not_started(server):
    """The only connection is busy, so the write times out without ever leaving."""
    server.handler = lambda req: "stall"
    adapter = _rest(server.url)
    adapter._client = httpx.AsyncClient(
        timeout=httpx.Timeout(5.0, pool=0.2), limits=httpx.Limits(max_connections=1)
    )
    busy = asyncio.create_task(adapter.read_free_times("D1", DAY))
    while not server.requests:
        await asyncio.sleep(0.01)
    got = await adapter.book_appointment(_new())
    server.release.set()
    await busy
    assert (got.outcome, got.detail) == ("not_started", "PoolTimeout")
    assert not server.writes()


async def test_rest_writes_the_hospitals_clock_and_day(server):
    server.handler = lambda req: (201, {"data": {"id": 1}})
    nine_utc = datetime(2026, 12, 28, 9, 0, tzinfo=ZoneInfo("UTC"))
    got = await _rest(server.url).book_appointment(_new(start=nine_utc, end=None))
    assert got.outcome == "booked"
    body = server.requests[0]["body"]
    assert (body["time"], body["date"]) == ("02:30 PM", "2026-12-28")


async def test_rest_and_fhir_refuse_a_wrong_day_or_unknown_zone_unsent(server):
    zoneless = await _rest(server.url, timezone=None).book_appointment(_new())
    assert (zoneless.outcome, zoneless.detail) == ("not_started", "mapping_has_no_timezone")
    for adapter in (_rest(server.url), _fhir(server.url)):
        got = await adapter.book_appointment(_request(day=DAY + timedelta(days=1)))
        assert (got.outcome, got.detail) == ("not_started", "day_mismatch")
    assert server.requests == []


# ─── Generic REST: look-up ───────────────────────────────────────────────


def _row(**over) -> dict:
    row = {"id": "A9", "doctorId": "D1", "time": "14:30", "patientName": NAME, "mobile": PHONE}
    row.update(over)
    return row


async def test_rest_lookup_by_reference(server):
    server.handler = lambda req: (200, {"items": [_row(externalRef=str(REF))]})
    got = await _rest(server.url).find_appointment(_new())
    assert (got.state, got.hms_booking_id) == ("found", "A9")
    assert got.hms_start == datetime(2026, 12, 28, 14, 30, tzinfo=IST)
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    "rows,state",
    [
        ([], "not_found"),
        ([_row()], "found"),
        ([_row(mobile="+91" + PHONE, time="2:30 PM", patientName=NAME.upper())], "found"),
        ([_row(time="15:00")], "not_found"),
        ([_row(mobile="9000000001")], "not_found"),
        ([_row(status="Cancelled")], "not_found"),
        ([_row(externalRef="someone-else", doctorId="D2")], "not_found"),
        ([_row(patientName="Z Q")], "cant_tell"),
        ([_row(mobile=None)], "cant_tell"),
        ([_row(time="soon")], "cant_tell"),
        ([_row(), _row(id="A10")], "cant_tell"),
    ],
)
async def test_rest_lookup_by_doctor_time_and_person(server, rows, state):
    server.handler = lambda req: (
        200,
        {"items": [] if "externalRef" in req["query"] else rows},
    )
    got = await _rest(server.url).find_appointment(_new())
    assert got.state == state
    assert not server.writes()
    assert all(PHONE not in r["url"] and "Zebulon" not in r["url"] for r in server.requests)


@pytest.mark.parametrize("answer", [(500, {}), (401, {}), (200, {"nope": 1}), "stall"])
async def test_rest_lookup_that_fails_cannot_tell(server, answer):
    server.handler = lambda req: answer
    got = await _quick(_rest(server.url), answer).find_appointment(_new())
    assert got.state == "cant_tell"


# ─── FHIR: free times ────────────────────────────────────────────────────


async def test_fhir_reads_two_pages_of_slots_from_a_utc_server(server):
    def handler(req):
        if req["path"] == "/Schedule":
            return 200, _bundle(_schedule(), _schedule("OTHER", doctor="D2"))
        if "page" in req["query"]:
            return 200, _bundle(
                _slot("e", "2026-12-28T08:00:00Z", "busy-tentative"),
                _slot("f", "2026-12-28T08:30:00Z", None),
                _slot("g", "2026-12-28T09:00:00Z", "entered-in-error"),
                _slot("h", "2026-12-28T09:30:00Z", "free", schedule="Schedule/OTHER"),
                _slot("i", "2026-12-28T10:00:00Z", "busy-unavailable"),
                _slot("tomorrow", "2026-12-28T19:00:00Z"),  # 00:30 on the 29th in India
            )
        return 200, _bundle(
            _slot("early", "2026-12-27T18:45:00Z"),  # 00:15 on the 28th in India
            _slot("b", "2026-12-28T04:00:00+00:00", schedule=f"{server.url}/Schedule/S1"),
            _slot("d", "2026-12-28T13:00:00+05:30", "busy"),
            next_url=f"{server.url}/Slot?page=2",
        )

    server.handler = handler
    got = await _fhir(server.url).read_free_times("D1", DAY)
    assert got.state == "ok"
    assert [(t.ref, t.label, t.free) for t in got.times] == [
        ("early", "00:15", True),
        ("b", "09:30", True),
        ("d", "13:00", False),
        ("e", "13:30", False),
        ("f", "14:00", None),
        ("i", "15:30", False),
    ]
    slot_query = server.requests[1]["query"]
    assert slot_query["schedule"] == ["Schedule/S1"]
    assert slot_query["start"] == [
        "ge2026-12-28T00:00:00+05:30",
        "lt2026-12-29T00:00:00+05:30",
    ]
    assert len(server.requests) == 3


@pytest.mark.parametrize(
    "schedules,department,state",
    [
        ([], None, "not_offered"),
        ([_schedule(active=False)], None, "not_offered"),
        ([_schedule(doctor="D10")], None, "not_offered"),
        (
            [_schedule(actor=[{"reference": "Practitioner/D1"}, {"reference": "Location/L1"}])],
            "L2",
            "not_offered",
        ),
        (
            [_schedule(actor=[{"reference": "Practitioner/D1"}, {"reference": "Location/L1"}])],
            "L1",
            "ok",
        ),
    ],
)
async def test_fhir_schedule_choice(server, schedules, department, state):
    server.handler = lambda req: (
        200,
        _bundle(*schedules) if req["path"] == "/Schedule" else _bundle(),
    )
    got = await _fhir(server.url).read_free_times("D1", DAY, department_ref=department)
    assert got.state == state


@pytest.mark.parametrize(
    "slot_answer,state",
    [
        ((401, {}), "signed_out"),
        ((500, {}), "failed"),
        ((200, {"resourceType": "OperationOutcome"}), "failed"),
        ((200, b"nonsense"), "failed"),
        ("stall", "failed"),
    ],
)
async def test_fhir_read_states(server, slot_answer, state):
    server.handler = lambda req: (
        (200, _bundle(_schedule())) if req["path"] == "/Schedule" else slot_answer
    )
    got = await _quick(_fhir(server.url), slot_answer).read_free_times("D1", DAY)
    assert (got.state, got.times) == (state, ())


# ─── FHIR: book ──────────────────────────────────────────────────────────

_BOOKED = {
    "resourceType": "Appointment",
    "id": "A1",
    "status": "booked",
    "start": "2026-12-28T09:00:00Z",
}


def _fhir_answers(post_answer):
    return lambda req: (200, _bundle()) if req["method"] == "GET" else post_answer


@pytest.mark.parametrize(
    "answer,outcome",
    [
        ((201, _BOOKED), "booked"),
        ((201, b"", {"Location": "http://h/Appointment/A1/_history/1"}), "booked"),
        ((201, {**_BOOKED, "status": "pending"}), "unclear"),
        ((200, b""), "unclear"),
        ((200, {"resourceType": "OperationOutcome", "issue": [{"code": "conflict"}]}), "taken"),
        ((409, {}), "taken"),
        (
            (
                422,
                {
                    "resourceType": "OperationOutcome",
                    "issue": [{"code": "required", "expression": ["Appointment.serviceType"]}],
                },
            ),
            "needs_more",
        ),
        ((401, {}), "signed_out"),
        ((405, {}), "not_started"),
        ((412, {}), "unclear"),
        ((500, {}), "unclear"),
        ("stall", "unclear"),
        ("drop", "unclear"),
    ],
)
async def test_fhir_every_outcome_with_exactly_one_write(server, answer, outcome):
    server.handler = _fhir_answers(answer)
    got = await _quick(_fhir(server.url), answer).book_appointment(_request())
    assert got.outcome == outcome
    assert len(server.writes()) == 1
    if outcome == "booked":
        assert got.hms_booking_id == "A1"
    if outcome == "needs_more":
        assert got.missing_fields == ("Appointment.serviceType",)


async def test_fhir_write_body_and_existing_reference(server):
    server.handler = _fhir_answers((201, _BOOKED))
    adapter = _fhir(server.url)
    got = await adapter.book_appointment(_request(time_ref="s9"))
    assert got.hms_start == datetime(2026, 12, 28, 14, 30, tzinfo=IST)
    body = server.writes()[0]["body"]
    assert body["slot"] == [{"reference": "Slot/s9"}]
    assert body["identifier"] == [{"system": BOOKING_IDENTIFIER_SYSTEM, "value": str(REF)}]

    ours = {**_BOOKED, "identifier": body["identifier"]}
    server.requests.clear()
    server.handler = lambda req: (200, _bundle(ours))
    again = await adapter.book_appointment(_request())
    assert (again.outcome, again.created) == ("booked", False)
    assert not server.writes()


async def test_fhir_name_phone_and_missing_end_send_nothing(server):
    adapter = _fhir(server.url)
    assert (await adapter.book_appointment(_new())).outcome == "needs_patient"
    got = await adapter.book_appointment(_request(end=None))
    assert (got.outcome, got.missing_fields) == ("needs_more", ("end",))
    assert server.requests == []


@pytest.mark.parametrize(
    "get_answer,outcome",
    [((500, {}), "not_started"), ((401, {}), "signed_out"), ("stall", "not_started")],
)
async def test_fhir_failure_before_the_write(server, get_answer, outcome):
    server.handler = lambda req: get_answer
    got = await _quick(_fhir(server.url), get_answer).book_appointment(_request())
    assert got.outcome == outcome
    assert not server.writes()


async def test_fhir_refused_identifier_search_still_writes_once(server):
    server.handler = lambda req: (400, {}) if req["method"] == "GET" else (201, _BOOKED)
    assert (await _fhir(server.url).book_appointment(_request())).outcome == "booked"
    assert len(server.writes()) == 1


async def test_fhir_hanging_token_endpoint_is_not_started(server):
    server.handler = lambda req: "stall"
    adapter = _quick(
        _fhir(
            server.url,
            auth_scheme="oauth2_client_credentials",
            auth_cfg={"token_url": f"{server.url}/token", "client_id": "c"},
        )
    )
    got = await adapter.book_appointment(_request())
    assert got.outcome == "not_started"
    assert [r["path"] for r in server.requests] == ["/token"]


async def test_fhir_closed_port_is_not_started():
    got = await _fhir(_closed_url()).book_appointment(_request())
    assert got.outcome == "not_started"


# ─── FHIR: look-up ───────────────────────────────────────────────────────


def _appt(**over) -> dict:
    appt = {
        **_BOOKED,
        "participant": [
            {"actor": {"reference": "Patient/P1"}},
            {"actor": {"reference": "Practitioner/D1"}},
        ],
    }
    appt.update(over)
    return appt


@pytest.mark.parametrize(
    "rows,state",
    [
        ([], "not_found"),
        ([_appt()], "found"),
        ([_appt(status="cancelled")], "not_found"),
        ([_appt(start="2026-12-28T10:00:00Z")], "not_found"),
        ([_appt(participant=[{"actor": {"reference": "Patient/P1"}}])], "cant_tell"),
        ([_appt(), _appt(id="A2")], "cant_tell"),
    ],
)
async def test_fhir_lookup_by_patient_day_doctor_time(server, rows, state):
    server.handler = lambda req: (
        200,
        _bundle(*([] if "identifier" in req["query"] else rows)),
    )
    got = await _fhir(server.url).find_appointment(_request())
    assert got.state == state
    assert not server.writes()


async def test_fhir_lookup_by_reference_and_failures(server):
    ours = _appt(identifier=[{"system": BOOKING_IDENTIFIER_SYSTEM, "value": str(REF)}])
    server.handler = lambda req: (200, _bundle(ours))
    got = await _fhir(server.url).find_appointment(_new())
    assert (got.state, got.hms_booking_id) == ("found", "A1")
    # A server that ignores the parameter returns other people's: not ours.
    server.handler = lambda req: (200, _bundle(_appt()))
    assert (await _fhir(server.url).find_appointment(_new())).state == "cant_tell"
    server.handler = lambda req: (500, {})
    assert (await _fhir(server.url).find_appointment(_request())).state == "cant_tell"


# ─── Nothing about the person in logs or results ─────────────────────────


async def test_no_name_phone_or_reason_in_logs_or_results(server, caplog):
    caplog.set_level(logging.DEBUG)
    echo = {"error": {"code": "X", "message": f"{NAME} {PHONE} chest pain"}}
    seen = []
    for answer in [(200, echo), (400, echo), (500, echo), "drop"]:
        server.handler = lambda req, a=answer: a
        seen.append(await _rest(server.url).book_appointment(_new(reason="chest pain")))
    server.handler = lambda req: (500, echo)
    seen.append(await _rest(server.url).find_appointment(_new()))
    seen.append(await _fhir(server.url).book_appointment(_request(reason="chest pain")))
    text = caplog.text + repr(seen)
    assert NAME not in text and PHONE not in text and "chest pain" not in text
