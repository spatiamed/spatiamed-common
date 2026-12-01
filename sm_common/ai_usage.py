"""Shared AI-usage event helper: one event per vendor call, no PHI, never raises.

Contract: ops-brain ``plans/control-panel/AI-USAGE-HELPER-API.md``. Callers use
``configure`` once, then ``record`` / ``track`` / ``atrack``. Events are allow-listed:
``validate_event`` rejects any key not in the schema and any string value that does not match
its narrow pattern (no spaces, so free text cannot pass), which is the PHI deny-list.

The library reads no environment variables: the caller passes ``enabled``, the platform-api
URL and the internal secret. Disabled (the default) means every function is a no-op.
"""

from __future__ import annotations

import asyncio
import atexit
import hashlib
import hmac
import logging
import os
import re
import threading
import time
import uuid
from collections import deque
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol

import httpx

from sm_common.internal_http import INTERNAL_SECRET_HEADER

log = logging.getLogger("sm_common.ai_usage")

INGEST_PATH = "/internal/ai-usage/events"
MAX_BATCH = 500

SERVICES = frozenset(
    {"careloop", "queuecare", "platform_api", "telemedicine", "hms_connector", "other"}
)
PROVIDERS = frozenset(
    {
        "vertex",
        "gemini_api",
        "bedrock",
        "sarvam",
        "openai",
        "anthropic",
        "aws_transcribe",
        "exotel",
        "krisp",
        "other",
    }
)
FEATURES = frozenset(
    {
        "scribe_stt",
        "scribe_draft",
        "scribe_suggestions",
        "scribe_coding",
        "scribe_live",
        "voice_stt",
        "voice_tts",
        "voice_llm",
        "voice_telephony_minutes",
        "voice_classifier",
        "blog_text",
        "blog_image",
        "call_summary",
        "call_translation",
        "wa_bot_nlu",
        "wa_classifier",
        "review_draft",
        "funnel_explain",
        "template_gen",
        "compliance_scan",
        "video_captions",
        "tts_preview",
        "hms_extract",
        "hms_ai_draft",
        "hms_assistant",
        "analytics_ask",
        "doctor_style",
        "mapping_suggest",
        "karta_ai",
        "teleconsult_draft",
        "other",
    }
)
OUTCOMES = frozenset(
    {
        "ok",
        "timeout",
        "rate_limited",
        "auth",
        "bad_request",
        "server_error",
        "blocked",
        "empty",
        "cancelled",
        "error",
    }
)
CORR_KINDS = frozenset({"note", "consult", "call", "job", "post", "run"})
CURRENCIES = frozenset({"INR", "USD"})

_SLUG = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
_MODEL = re.compile(r"^[A-Za-z0-9._:/-]{1,100}$")
_EVENT_ID = re.compile(r"^[A-Za-z0-9_.:|-]{1,200}$")
_CORR_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_SOURCE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_PROMPT = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
_REGION = re.compile(r"^[a-z0-9-]{2,30}$")
_ACTOR = re.compile(r"^[0-9a-f]{16}$")
_PHONE_LIKE = re.compile(r"^\+?[0-9]{10,}$")

INT_UNITS = (
    "input_tokens",
    "output_tokens",
    "cached_input_tokens",
    "thinking_tokens",
    "characters",
    "images",
)
NUM_UNITS = ("audio_seconds", "call_seconds")
_MAX_UNIT = 10**9

ALLOWED_KEYS = frozenset(
    {
        "event_id",
        "occurred_at",
        "service",
        "tenant_id",
        "feature",
        "step",
        "provider",
        "model",
        "region",
        "attempt",
        "fallback_index",
        "calls",
        "outcome",
        "latency_ms",
        "measured",
        "prompt_version",
        "corr_kind",
        "corr_id",
        "actor_ref",
        "billing_key",
        "vendor_cost",
        "vendor_cost_currency",
        *INT_UNITS,
        *NUM_UNITS,
    }
)
REQUIRED_KEYS = frozenset(
    {
        "event_id",
        "occurred_at",
        "service",
        "tenant_id",
        "feature",
        "provider",
        "model",
        "attempt",
        "fallback_index",
        "calls",
        "outcome",
        "measured",
    }
)


class AiUsageError(ValueError):
    """Internal only: carries a short error code (never a value)."""


# --------------------------------------------------------------------------- validation


def _is_num(v: Any) -> bool:
    return isinstance(v, int | float | Decimal) and not isinstance(v, bool)


def _str_ok(v: Any, pattern: re.Pattern[str]) -> bool:
    return isinstance(v, str) and pattern.fullmatch(v) is not None and not _PHONE_LIKE.match(v)


def validate_event(d: dict[str, Any], *, strict_enums: bool = True) -> list[str]:
    """Return error codes ([] = valid). Never echoes a value, only key names.

    ``strict_enums=False`` (platform-api ingest) accepts any slug for service, feature and
    provider so a new client enum value never needs a platform-api deploy; keys, patterns and
    numeric rules stay strict.
    """
    errs: list[str] = []
    if not isinstance(d, dict):
        return ["not_a_dict"]
    for k in d:
        if k not in ALLOWED_KEYS:
            errs.append(f"unknown_key:{str(k)[:40]}")
    for k in REQUIRED_KEYS:
        if d.get(k) is None:
            errs.append(f"missing:{k}")
    if errs:
        return errs

    def bad(k: str) -> None:
        errs.append(f"bad_value:{k}")

    if not _str_ok(d["event_id"], _EVENT_ID):
        bad("event_id")
    try:
        ts = datetime.fromisoformat(str(d["occurred_at"]).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            bad("occurred_at")
    except (ValueError, TypeError):
        bad("occurred_at")
    try:
        uuid.UUID(str(d["tenant_id"]))
    except (ValueError, TypeError, AttributeError):
        errs.append("bad_value:tenant_id")
    for key, allowed in (("service", SERVICES), ("provider", PROVIDERS), ("feature", FEATURES)):
        v = d[key]
        if strict_enums:
            if v not in allowed:
                bad(key)
        elif not _str_ok(v, _SLUG):
            bad(key)
    if d.get("step") is not None and not _str_ok(d["step"], _SLUG):
        bad("step")
    if not _str_ok(d["model"], _MODEL):
        bad("model")
    if d.get("region") is not None and not _str_ok(d["region"], _REGION):
        bad("region")
    for key, lo, hi in (("attempt", 1, 20), ("fallback_index", 0, 9), ("calls", 1, 100000)):
        v = d[key]
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            bad(key)
    if d["outcome"] not in OUTCOMES:
        bad("outcome")
    if not isinstance(d["measured"], bool):
        bad("measured")
    if d.get("latency_ms") is not None:
        v = d["latency_ms"]
        if isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > 86_400_000:
            bad("latency_ms")
    for key in INT_UNITS:
        v = d.get(key)
        if v is not None and (
            isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= _MAX_UNIT
        ):
            bad(key)
    for key in NUM_UNITS:
        v = d.get(key)
        if v is not None and (not _is_num(v) or not 0 <= v <= _MAX_UNIT):
            bad(key)
    if d.get("prompt_version") is not None and not _str_ok(d["prompt_version"], _PROMPT):
        bad("prompt_version")
    if (d.get("corr_kind") is None) != (d.get("corr_id") is None):
        errs.append("bad_value:corr_pair")
    elif d.get("corr_kind") is not None:
        if d["corr_kind"] not in CORR_KINDS:
            bad("corr_kind")
        if not _str_ok(d["corr_id"], _CORR_ID):
            bad("corr_id")
    if d.get("actor_ref") is not None and not _str_ok(d["actor_ref"], _ACTOR):
        bad("actor_ref")
    if d.get("billing_key") is not None and not _str_ok(d["billing_key"], _EVENT_ID):
        bad("billing_key")
    if (d.get("vendor_cost") is None) != (d.get("vendor_cost_currency") is None):
        errs.append("bad_value:vendor_cost_pair")
    elif d.get("vendor_cost") is not None:
        if not _is_num(d["vendor_cost"]) or not 0 <= d["vendor_cost"] <= _MAX_UNIT:
            bad("vendor_cost")
        if d["vendor_cost_currency"] not in CURRENCIES:
            bad("vendor_cost_currency")
    return errs


# --------------------------------------------------------------------------- building


def _iso(ts: datetime) -> str:
    if ts.tzinfo is None:
        raise AiUsageError("naive_occurred_at")
    return ts.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _actor_ref(key: bytes | None, actor_id: Any) -> str | None:
    if actor_id is None or not key:
        return None
    return hmac.new(key, str(actor_id).encode(), hashlib.sha256).hexdigest()[:16]


def _num(v: Any) -> Any:
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, float):
        return round(v, 3)
    return v


def build_event(
    *,
    feature: str,
    tenant_id: Any,
    source_id: str,
    provider: str,
    model: str,
    step: str | None = None,
    attempt: int = 1,
    fallback_index: int = 0,
    outcome: str = "ok",
    latency_ms: int | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cached_input_tokens: int | None = None,
    thinking_tokens: int | None = None,
    audio_seconds: float | None = None,
    characters: int | None = None,
    images: int | None = None,
    call_seconds: float | None = None,
    calls: int = 1,
    measured: bool = True,
    region: str | None = None,
    prompt_version: str | None = None,
    corr_kind: str | None = None,
    corr_id: str | None = None,
    actor_id: Any = None,
    billing_key: str | None = None,
    vendor_cost: float | None = None,
    vendor_cost_currency: str | None = None,
    occurred_at: datetime | None = None,
    service: str | None = None,
    actor_hmac_key: bytes | None = None,
) -> dict[str, Any]:
    """Build and validate one wire event. Raises AiUsageError(code) when invalid.

    ``service`` and ``actor_hmac_key`` default to the configured values.
    """
    svc = service or _STATE.service
    key = actor_hmac_key if actor_hmac_key is not None else _STATE.actor_hmac_key
    if not isinstance(source_id, str) or not _SOURCE_ID.fullmatch(source_id):
        raise AiUsageError("bad_value:source_id")
    if _PHONE_LIKE.match(source_id):
        raise AiUsageError("bad_value:source_id")
    event_id = f"{svc}:{feature}:{source_id}:{step or '-'}:{attempt}:{fallback_index}"
    ev: dict[str, Any] = {
        "event_id": event_id,
        "occurred_at": _iso(occurred_at or datetime.now(UTC)),
        "service": svc,
        "tenant_id": str(tenant_id) if tenant_id is not None else None,
        "feature": feature,
        "step": step,
        "provider": provider,
        "model": model,
        "region": region,
        "attempt": attempt,
        "fallback_index": fallback_index,
        "calls": calls,
        "outcome": outcome,
        "latency_ms": latency_ms,
        "measured": measured,
        "prompt_version": prompt_version,
        "corr_kind": corr_kind,
        "corr_id": corr_id,
        "actor_ref": _actor_ref(key, actor_id),
        "billing_key": billing_key,
        "vendor_cost": _num(vendor_cost),
        "vendor_cost_currency": vendor_cost_currency,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_input_tokens": cached_input_tokens,
        "thinking_tokens": thinking_tokens,
        "audio_seconds": _num(audio_seconds),
        "characters": characters,
        "images": images,
        "call_seconds": _num(call_seconds),
    }
    ev = {k: v for k, v in ev.items() if v is not None}
    errs = validate_event(ev)
    if errs:
        raise AiUsageError(errs[0])
    return ev


# --------------------------------------------------------------------------- transport


def post_events(
    events: list[dict[str, Any]],
    platform_api_url: str,
    internal_secret: str,
    *,
    service: str,
    timeout: float = 15.0,
    client: httpx.Client | None = None,
) -> dict[str, Any] | None:
    """POST one batch (sync). Returns the parsed response on 2xx, else None (retry later)."""
    url = platform_api_url.rstrip("/") + INGEST_PATH
    body = {"service": service, "events": events}
    headers = {INTERNAL_SECRET_HEADER: internal_secret}
    try:
        if client is not None:
            resp = client.post(url, json=body, headers=headers, timeout=timeout)
        else:
            with httpx.Client(timeout=timeout) as c:
                resp = c.post(url, json=body, headers=headers)
        if resp.status_code // 100 != 2:
            log.warning("ai_usage_post_non_2xx status=%s", resp.status_code)
            return None
        try:
            data = resp.json()
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}
    except httpx.HTTPError:
        log.warning("ai_usage_post_http_error")
        return None


async def apost_events(
    events: list[dict[str, Any]],
    platform_api_url: str,
    internal_secret: str,
    *,
    service: str,
    timeout: float = 15.0,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any] | None:
    """Async twin of ``post_events``."""
    url = platform_api_url.rstrip("/") + INGEST_PATH
    body = {"service": service, "events": events}
    headers = {INTERNAL_SECRET_HEADER: internal_secret}
    try:
        if client is not None:
            resp = await client.post(url, json=body, headers=headers, timeout=timeout)
        else:
            async with httpx.AsyncClient(timeout=timeout) as c:
                resp = await c.post(url, json=body, headers=headers)
        if resp.status_code // 100 != 2:
            log.warning("ai_usage_post_non_2xx status=%s", resp.status_code)
            return None
        try:
            data = resp.json()
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}
    except httpx.HTTPError:
        log.warning("ai_usage_post_http_error")
        return None


class AiUsageSink(Protocol):
    """Where validated events go. ``write`` returns True when durably accepted."""

    def write(self, events: list[dict[str, Any]]) -> bool: ...


_BACKOFF = (1.0, 4.0, 15.0, 60.0, 300.0)


class BufferedHttpSink:
    """Bounded in-memory buffer + one daemon sender thread (lazy, per pid, fork-safe).

    The caller's thread only appends to a deque. Failed batches retry with backoff and are
    dropped (and counted) after the schedule is exhausted. Telemetry loss is acceptable.
    """

    def __init__(
        self,
        platform_api_url: str,
        internal_secret: str,
        service: str,
        *,
        max_buffer: int = 10_000,
        batch_size: int = 200,
        interval: float = 5.0,
        backoff: tuple[float, ...] = _BACKOFF,
        client: httpx.Client | None = None,
    ) -> None:
        self._url = platform_api_url
        self._secret = internal_secret
        self._service = service
        self._max = max_buffer
        self._batch = min(batch_size, MAX_BATCH)
        self._interval = interval
        self._backoff = backoff
        self._client = client
        self._buf: deque[dict[str, Any]] = deque()
        # retry batches: [events, attempts_done, not_before_monotonic]
        self._retry: list[list[Any]] = []
        self._cv = threading.Condition()
        self._send_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._pid = os.getpid()
        self._stop = False

    # sink protocol
    def write(self, events: list[dict[str, Any]]) -> bool:
        with self._cv:
            if self._pid != os.getpid():  # forked child: fresh state, thread not inherited
                self._buf, self._retry, self._thread, self._pid = deque(), [], None, os.getpid()
                self._cv = threading.Condition()
                self._send_lock = threading.Lock()
            for ev in events:
                if len(self._buf) >= self._max:
                    self._buf.popleft()
                    _count("dropped")
                self._buf.append(ev)
            self._ensure_thread()
            if len(self._buf) >= self._batch:
                self._cv.notify()
        return True

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop = False
            self._thread = threading.Thread(target=self._run, name="ai-usage-sender", daemon=True)
            self._thread.start()

    def _take(self, force: bool) -> list[tuple[list[dict[str, Any]], int]]:
        """Pop sendable batches: due retries first, then fresh events."""
        out: list[tuple[list[dict[str, Any]], int]] = []
        now = time.monotonic()
        with self._cv:
            keep: list[list[Any]] = []
            for item in self._retry:
                if force or item[2] <= now:
                    out.append((item[0], item[1]))
                else:
                    keep.append(item)
            self._retry = keep
            while self._buf:
                chunk = [self._buf.popleft() for _ in range(min(self._batch, len(self._buf)))]
                out.append((chunk, 0))
        return out

    def _send_all(self, force: bool) -> None:
        with self._send_lock:
            for events, done in self._take(force):
                resp = post_events(
                    events, self._url, self._secret, service=self._service, client=self._client
                )
                if resp is not None:
                    _count("sent", len(events))
                    rej = resp.get("rejected")
                    if isinstance(rej, list) and rej:
                        _count("rejected", len(rej))
                        log.warning("ai_usage_rejected count=%d", len(rej))
                    continue
                if done >= len(self._backoff):
                    _count("dropped", len(events))
                    log.error("ai_usage_batch_dropped count=%d", len(events))
                    continue
                with self._cv:
                    self._retry.append([events, done + 1, time.monotonic() + self._backoff[done]])

    def _run(self) -> None:
        while True:
            with self._cv:
                if self._stop:
                    return
                self._cv.wait(timeout=self._interval)
                if self._stop:
                    return
            try:
                self._send_all(force=False)
            except Exception:  # noqa: BLE001 - the sender must never die
                log.exception("ai_usage_sender_error")

    def flush(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        try:
            self._send_all(force=True)
        except Exception:  # noqa: BLE001
            log.exception("ai_usage_flush_error")
        if time.monotonic() > deadline:
            log.warning("ai_usage_flush_slow")

    def close(self) -> None:
        with self._cv:
            self._stop = True
            self._cv.notify_all()


# --------------------------------------------------------------------------- state


class _State:
    def __init__(self) -> None:
        self.enabled = False
        self.service = "other"
        self.sink: AiUsageSink | None = None
        self.actor_hmac_key: bytes | None = None
        self.stats = {"queued": 0, "sent": 0, "dropped": 0, "rejected": 0}
        self.lock = threading.Lock()


_STATE = _State()
_atexit_registered = False


def _count(name: str, n: int = 1) -> None:
    with _STATE.lock:
        _STATE.stats[name] += n


def configure(
    *,
    service: str,
    enabled: bool = False,
    platform_api_url: str | None = None,
    internal_secret: str | None = None,
    actor_hmac_key: bytes | None = None,
    sink: AiUsageSink | None = None,
) -> None:
    """Set up the helper once per process. Safe to call again. Never raises."""
    global _atexit_registered
    try:
        old = _STATE.sink
        if isinstance(old, BufferedHttpSink):
            old.close()
        _STATE.service = service if service in SERVICES else "other"
        _STATE.actor_hmac_key = actor_hmac_key
        _STATE.sink = None
        _STATE.enabled = False
        if not enabled:
            return
        if sink is not None:
            _STATE.sink = sink
        elif platform_api_url and internal_secret:
            _STATE.sink = BufferedHttpSink(platform_api_url, internal_secret, _STATE.service)
        else:
            log.error("ai_usage_configure_incomplete: enabled without sink or url+secret")
            return
        _STATE.enabled = True
        if not _atexit_registered:
            atexit.register(flush)
            _atexit_registered = True
    except Exception:  # noqa: BLE001
        log.exception("ai_usage_configure_failed")
        _STATE.enabled = False


def is_enabled() -> bool:
    return _STATE.enabled


def stats() -> dict[str, int]:
    with _STATE.lock:
        return dict(_STATE.stats)


def reset_for_tests() -> None:
    """Disable and zero the counters (tests only)."""
    configure(service="other", enabled=False)
    with _STATE.lock:
        for k in _STATE.stats:
            _STATE.stats[k] = 0


# --------------------------------------------------------------------------- public API


def record(**kwargs: Any) -> str | None:
    """Record one event. Same keyword arguments as ``build_event``. Never raises.

    Returns the event_id, or None when disabled or when the event was dropped.
    """
    if not _STATE.enabled:
        return None
    try:
        sink = _STATE.sink
        if sink is None:
            return None
        ev = build_event(**kwargs)
        if not sink.write([ev]):
            _count("dropped")
            return None
        _count("queued")
        return str(ev["event_id"])
    except AiUsageError as exc:
        _count("dropped")
        log.error("ai_usage_event_invalid code=%s", exc)
        return None
    except Exception:  # noqa: BLE001 - telemetry must never break the caller
        _count("dropped")
        log.exception("ai_usage_record_failed")
        return None


async def arecord(**kwargs: Any) -> str | None:
    """Async-friendly alias of ``record`` (it only enqueues; it never awaits IO)."""
    return record(**kwargs)


def flush(timeout: float = 5.0) -> None:
    """Send everything buffered now. Never raises."""
    try:
        sink = _STATE.sink
        fn = getattr(sink, "flush", None)
        if callable(fn):
            fn(timeout)
    except Exception:  # noqa: BLE001
        log.exception("ai_usage_flush_failed")


async def aflush(timeout: float = 5.0) -> None:
    try:
        await asyncio.to_thread(flush, timeout)
    except Exception:  # noqa: BLE001
        log.exception("ai_usage_aflush_failed")


def _outcome_for(exc: BaseException) -> str:
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, TimeoutError | httpx.TimeoutException):
        return "timeout"
    status = getattr(exc, "status_code", None)
    if status is None:
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None)
    if isinstance(status, int):
        if status == 429:
            return "rate_limited"
        if status in (401, 403):
            return "auth"
        if 400 <= status < 500:
            return "bad_request"
        if status >= 500:
            return "server_error"
    return "error"


class _Track:
    """Context manager (sync and async) that records one event on exit."""

    def __init__(self, **kwargs: Any) -> None:
        self._kw = kwargs
        self._t0 = 0.0
        self._started: datetime | None = None
        self._set: dict[str, Any] = {}

    def set(self, **kwargs: Any) -> None:
        """Add or override fields (tokens, audio_seconds, outcome, measured, ...)."""
        self._set.update(kwargs)

    def _begin(self) -> _Track:
        self._t0 = time.monotonic()
        self._started = datetime.now(UTC)
        return self

    def _finish(self, exc: BaseException | None) -> None:
        try:
            if not _STATE.enabled:
                return
            kw = dict(self._kw)
            kw["latency_ms"] = int((time.monotonic() - self._t0) * 1000)
            kw["occurred_at"] = self._started
            if exc is not None:
                kw["outcome"] = _outcome_for(exc)
            kw.update(self._set)
            record(**kw)
        except Exception:  # noqa: BLE001
            log.exception("ai_usage_track_failed")

    def __enter__(self) -> _Track:
        return self._begin()

    def __exit__(self, et: Any, ev: BaseException | None, tb: Any) -> None:
        self._finish(ev)

    async def __aenter__(self) -> _Track:
        return self._begin()

    async def __aexit__(self, et: Any, ev: BaseException | None, tb: Any) -> None:
        self._finish(ev)


def track(**kwargs: Any) -> _Track:
    """``with ai_usage.track(feature=..., ...) as u: ...; u.set(input_tokens=...)``."""
    return _Track(**kwargs)


def atrack(**kwargs: Any) -> _Track:
    """``async with ai_usage.atrack(...) as u``. Same object as ``track``."""
    return _Track(**kwargs)
