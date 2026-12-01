"""sm_common.ai_usage: allow-list validator (PHI deny-list), never-raises, transport."""

from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest

from sm_common import ai_usage as au

T = str(uuid.uuid4())
BASE = dict(
    feature="voice_llm", tenant_id=T, source_id="CA123", provider="vertex", model="gemini-3.5-flash"
)


class ListSink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def write(self, events):
        self.events.extend(events)
        return True


@pytest.fixture
def sink():
    au.reset_for_tests()
    s = ListSink()
    au.configure(service="careloop", enabled=True, sink=s, actor_hmac_key=b"k" * 16)
    yield s
    au.reset_for_tests()


def test_disabled_is_a_noop():
    au.reset_for_tests()
    assert au.record(**BASE) is None
    assert au.stats()["queued"] == 0


def test_event_id_is_deterministic_and_attempt_aware(sink):
    a = au.record(**BASE, step="brain")
    b = au.record(**BASE, step="brain")
    c = au.record(**BASE, step="brain", attempt=2)
    assert a == b == "careloop:voice_llm:CA123:brain:1:0"
    assert c.endswith(":brain:2:0")


@pytest.mark.parametrize(
    "key",
    [
        "text",
        "prompt",
        "response",
        "transcript",
        "name",
        "phone",
        "email",
        "audio",
        "patient_id",
        "uhid",
        "token_number",
        "visit_id",
        "error_message",
        "file_name",
        "content",
        "doctor_id",
    ],
)
def test_phi_deny_list_rejects_unknown_keys(sink, key):
    ev = au.build_event(**BASE)
    ev[key] = "x"
    assert any(e.startswith("unknown_key") for e in au.validate_event(ev))


@pytest.mark.parametrize(
    "field,value",
    [
        ("model", "Dr Sharma note"),
        ("model", "a@b.com"),
        ("step", "has space"),
        ("region", "Mumbai Central"),
        ("prompt_version", "hello world"),
        ("corr_id", "Ravi Kumar"),
        ("billing_key", "9876543210 call"),
    ],
)
def test_free_text_values_rejected(sink, field, value):
    ev = au.build_event(**BASE, corr_kind="call", corr_id="c1", billing_key="k:1")
    ev[field] = value
    assert au.validate_event(ev)


def test_phone_like_source_and_corr_rejected(sink):
    assert au.record(**{**BASE, "source_id": "+919876543210"}) is None
    assert au.record(**BASE, corr_kind="call", corr_id="9876543210") is None
    assert au.stats()["dropped"] == 2


def test_numeric_rules(sink):
    for bad in (
        {"input_tokens": -1},
        {"input_tokens": True},
        {"input_tokens": 1.5},
        {"audio_seconds": -0.1},
        {"calls": 0},
        {"attempt": 0},
    ):
        assert au.record(**BASE, **bad) is None, bad
    assert au.record(**BASE, input_tokens=10, audio_seconds=1.2345) is not None
    assert sink.events[-1]["audio_seconds"] == 1.234 or sink.events[-1]["audio_seconds"] == 1.235


def test_actor_ref_never_raw(sink):
    au.record(**BASE, actor_id="doctor-123")
    ev = sink.events[-1]
    assert len(ev["actor_ref"]) == 16 and "doctor-123" not in str(ev)
    au.configure(service="careloop", enabled=True, sink=sink)  # no key: actor dropped
    au.record(**BASE, actor_id="doctor-123", step="step_b")
    assert "actor_ref" not in sink.events[-1]


def test_missing_tenant_and_bad_enum_dropped(sink):
    assert au.record(**{**BASE, "tenant_id": None}) is None
    assert au.record(**{**BASE, "feature": "made_up"}) is None
    assert au.record(**BASE, outcome="weird") is None


def test_relaxed_enums_for_ingest(sink):
    ev = au.build_event(**BASE)
    ev["feature"] = "brand_new_feature"
    assert au.validate_event(ev)
    assert not au.validate_event(ev, strict_enums=False)


def test_record_never_raises_when_sink_explodes():
    class Boom:
        def write(self, events):
            raise RuntimeError("boom")

    au.reset_for_tests()
    au.configure(service="careloop", enabled=True, sink=Boom())
    assert au.record(**BASE) is None
    assert au.stats()["dropped"] == 1
    au.reset_for_tests()


def test_track_records_and_reraises(sink):
    with au.track(**BASE) as u:
        u.set(input_tokens=5, output_tokens=2)
    ev = sink.events[-1]
    assert ev["outcome"] == "ok" and ev["input_tokens"] == 5 and ev["latency_ms"] >= 0

    class RateLimitedError(Exception):
        status_code = 429

    with pytest.raises(RateLimitedError), au.track(**BASE, step="step_x"):
        raise RateLimitedError()
    assert sink.events[-1]["outcome"] == "rate_limited"
    with pytest.raises(TimeoutError), au.track(**BASE, step="step_y"):
        raise TimeoutError()
    assert sink.events[-1]["outcome"] == "timeout"


async def test_atrack_async(sink):
    async with au.atrack(**BASE, step="step_a") as u:
        u.set(outcome="empty")
    assert sink.events[-1]["outcome"] == "empty"
    with pytest.raises(asyncio.CancelledError):
        async with au.atrack(**BASE, step="step_b"):
            raise asyncio.CancelledError()
    assert sink.events[-1]["outcome"] == "cancelled"


def test_fallback_chain_one_event_per_call(sink):
    for i, prov in enumerate(("vertex", "openai")):
        au.record(
            **{**BASE, "provider": prov}, fallback_index=i, outcome="timeout" if i == 0 else "ok"
        )
    assert [e["event_id"][-1] for e in sink.events] == ["0", "1"]
    assert len({e["event_id"] for e in sink.events}) == 2


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_buffered_sink_posts_with_secret_and_counts():
    au.reset_for_tests()
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"accepted": 1, "duplicates": 0, "rejected": []})

    s = au.BufferedHttpSink("http://pa.test", "sekret", "careloop", client=_client(handler))
    au.configure(service="careloop", enabled=True, sink=s)
    au.record(**BASE)
    au.flush()
    s.close()
    assert len(seen) == 1
    assert seen[0].headers["x-internal-secret"] == "sekret"
    assert seen[0].url.path == au.INGEST_PATH
    assert au.stats()["sent"] == 1
    au.reset_for_tests()


def test_buffered_sink_retries_then_drops():
    au.reset_for_tests()
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return httpx.Response(503)

    s = au.BufferedHttpSink(
        "http://pa.test", "s", "careloop", backoff=(0, 0), client=_client(handler)
    )
    au.configure(service="careloop", enabled=True, sink=s)
    au.record(**BASE)
    for _ in range(4):
        au.flush()
    s.close()
    assert calls["n"] == 3  # first try + 2 retries, then dropped
    assert au.stats()["dropped"] == 1
    au.reset_for_tests()


def test_buffer_is_bounded():
    au.reset_for_tests()
    s = au.BufferedHttpSink("http://pa.test", "s", "careloop", max_buffer=2, interval=3600)
    au.configure(service="careloop", enabled=True, sink=s)
    for i in range(5):
        au.record(**{**BASE, "source_id": f"c{i}"})
    assert len(s._buf) == 2 and au.stats()["dropped"] == 3
    s._buf.clear()
    s.close()
    au.reset_for_tests()


def test_enabled_without_destination_stays_disabled():
    au.reset_for_tests()
    au.configure(service="careloop", enabled=True)
    assert not au.is_enabled()
    assert au.record(**BASE) is None
