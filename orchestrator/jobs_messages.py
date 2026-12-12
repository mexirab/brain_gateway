"""Messages for the Light Phone: the poll and prune jobs, and each source's health.

``poll_messages`` runs every ``MESSAGES_POLL_SECONDS`` (``max_instances=1``,
coalesced) and asks each enabled source what's new (only iMessage so far:
``imessage_source``). All sources share one deadline per run
(``_run_budget()``, 80 % of the interval): a source gets a soft deadline (it
starts no new window after it, and keeps what it stored) and a hard one
(``asyncio.wait_for``), so a hung source can't hold the job past its next turn.
``prune_messages`` runs at startup and nightly (``messages_store.prune``) and
stamps ``bgw_messages_last_prune_timestamp_seconds`` (alert
``MessagesPruneStale``: other people's messages must not outlive
``MESSAGES_KEEP_DAYS``).

Source health feeds ``bgw_messages_source_up{source}`` and
``bgw_messages_last_ok_timestamp_seconds`` (alert ``MessagesSourceDown``), the
owner's ``GET /api/messages/status`` and the phone's Comms app. A source
going down is logged once (WARNING, with its reason), and once again when it
comes back: polls every 30 s would otherwise repeat the same line all day.

APScheduler logs "Running job" / "executed successfully" at INFO for every
run; for this 30-second job that would be ~5,800 lines a day, so
``quiet_scheduler_lines`` drops those two lines for it only (errors and
"skipped" warnings still log).

Logs: counts, reasons, durations. Never names, addresses or text.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Dict, List, Optional

from orchestrator import imessage_source, messages_store
from orchestrator.config import settings
from orchestrator.log_config import exc_brief, exc_where
from orchestrator.metrics import (
    MESSAGES_CONFIG_PROBLEMS,
    MESSAGES_INGESTED_TOTAL,
    MESSAGES_LAST_OK,
    MESSAGES_LAST_PRUNE,
    MESSAGES_POLL_DURATION,
    MESSAGES_POLL_ERRORS_TOTAL,
    MESSAGES_SENT_TOTAL,
    MESSAGES_SKIPPED_TOTAL,
    MESSAGES_SOURCE_UP,
    MESSAGES_STORED,
)

logger = logging.getLogger(__name__)

POLL_JOB_NAME = "Poll message sources"
REASON_LOG_INTERVAL = 600  # while down, a new reason is logged at most this often
SEND_RESULTS = (
    "sent",
    "confirmed",
    "timeout",
    "transport_error",
    "http_5xx",
    "bad_response",
    "unreachable",
    "bad_password",
    "throttled",
    "http_3xx",
    "http_4xx",
    "send_failed",
    "busy",
    "rate_limited",
    "error",
)

# bgw_messages_skipped_total reasons, pre-created per polling source so increase() sees the first
# one after a restart (for "removed", the only trace of a message a removal kept out).
SKIP_REASONS = ("tapback", "event", "empty", "malformed", "old", "cursor_reset", "removed")

# source → {"up": bool | None, "last_ok": epoch | 0, "error": reason | None, "down_since": epoch | 0,
#           "logged_at": monotonic of the last state log}
_health: Dict[str, Dict[str, Any]] = {}


def enabled_sources() -> List[str]:
    """Sources configured to run."""
    if not settings.messages_enabled:
        return []
    return [s for s, on in (("imessage", imessage_source.configured()),) if on]


def available() -> bool:
    """The phone's ``features.messaging``: a ready store and at least one source."""
    return messages_store.is_ready() and bool(enabled_sources())


def _state(source: str) -> Dict[str, Any]:
    return _health.setdefault(source, {"up": None, "last_ok": 0.0, "error": None, "down_since": 0.0, "logged_at": -1e9})


def _record_ok(source: str) -> None:
    state = _state(source)
    if state["up"] is False:
        logger.info("[MESSAGES] %s answering again after %.0f min", source, (time.time() - state["down_since"]) / 60)
    state.update(up=True, last_ok=time.time(), error=None, down_since=0.0)
    MESSAGES_SOURCE_UP.labels(source=source).set(1)
    MESSAGES_LAST_OK.labels(source=source).set(state["last_ok"])


def _record_error(source: str, reason: str, exc: Optional[BaseException] = None) -> None:
    """Count every failure; log when the source goes down, and a changed reason
    at most every REASON_LOG_INTERVAL (a sleeping Mac flips between timeout and
    unreachable)."""
    state = _state(source)
    MESSAGES_POLL_ERRORS_TOTAL.labels(source=source, reason=reason).inc()
    MESSAGES_SOURCE_UP.labels(source=source).set(0)
    now = time.monotonic()
    going_down = state["up"] is not False
    if going_down or (state["error"] != reason and now - state["logged_at"] >= REASON_LOG_INTERVAL):
        state["logged_at"] = now
        if exc is not None:  # a Jupiter-side bug: where it happened
            logger.error("[MESSAGES] %s poll failed: %s at %s", source, exc_brief(exc), exc_where(exc))
        elif going_down:
            logger.warning(
                "[MESSAGES] %s not answering (%s); retrying every %ds", source, reason, settings.messages_poll_seconds
            )
        else:
            logger.warning("[MESSAGES] %s still not answering, now %s", source, reason)
    if going_down:
        state["down_since"] = time.time()
    state.update(up=False, error=reason)


def sources_status() -> Dict[str, Dict[str, Any]]:
    """Per enabled source: ``up`` (None before the first poll), ``last_ok_at``, ``error``."""
    out: Dict[str, Dict[str, Any]] = {}
    for source in enabled_sources():
        state = _state(source)
        out[source] = {"up": state["up"], "last_ok_at": state["last_ok"] or None, "error": state["error"]}
    return out


def _run_budget() -> float:
    return max(10.0, settings.messages_poll_seconds * 0.8)


async def _poll_imessage(soft_deadline: float) -> Dict[str, int]:
    async with imessage_source.new_client() as client:
        return await imessage_source.poll(client, soft_deadline)


_POLLERS = {"imessage": _poll_imessage}


async def poll_messages() -> None:
    """Ask every enabled source what's new. Never raises."""
    if not messages_store.is_ready():
        return
    run_deadline = time.monotonic() + _run_budget()
    for source in enabled_sources():
        started = time.monotonic()
        remaining = run_deadline - started
        if remaining <= 1:
            _record_error(source, "poll_timeout")
            continue
        try:
            result = await asyncio.wait_for(_POLLERS[source](started + remaining * 0.6), timeout=remaining)
        except imessage_source.BlueBubblesError as e:
            _record_error(source, e.code)
            continue
        except TimeoutError:
            _record_error(source, "poll_timeout")
            continue
        except Exception as e:  # noqa: BLE001 — a poll must never take the scheduler down
            _record_error(source, "error", e)
            continue
        finally:
            MESSAGES_POLL_DURATION.labels(source=source).observe(time.monotonic() - started)
        _record_ok(source)
        _count(source, result)


def _count(source: str, result: Dict[str, int]) -> None:
    if result.get("confirmed"):
        # Light replies not yet known as sent (a timeout, a lost answer) whose
        # copy came back from the source: they went out after all.
        MESSAGES_SENT_TOTAL.labels(source=source, result="confirmed").inc(result["confirmed"])
    if result.get("old"):
        MESSAGES_SKIPPED_TOTAL.labels(source=source, reason="old").inc(result["old"])
    if result.get("removed"):
        # Copies of what the owner removed from the phone (messages_store._removal_covers).
        MESSAGES_SKIPPED_TOTAL.labels(source=source, reason="removed").inc(result["removed"])
    incoming = result.get("incoming", 0)
    outgoing = result.get("new", 0) - incoming
    if incoming:
        MESSAGES_INGESTED_TOTAL.labels(source=source, direction="in").inc(incoming)
    if outgoing > 0:
        MESSAGES_INGESTED_TOTAL.labels(source=source, direction="out").inc(outgoing)
    if result.get("revived"):
        # log-safe: a source name and a count. No thread id, like the removal's own line.
        logger.info("[MESSAGES] %s: %d removed conversations came back (a newer message)", source, result["revived"])
    if result.get("backfill"):
        logger.info("[MESSAGES] %s: first start, %d recent messages stored as read", source, result["backfill"])
    elif result.get("new") or result.get("matched") or result.get("named") or result.get("removed"):
        logger.info(
            "[MESSAGES] %s: %d new (%d incoming), %d replies confirmed, %d threads named, %d kept out (removed)",
            source,
            result.get("new", 0),
            incoming,
            result.get("matched", 0),
            result.get("named", 0),
            result.get("removed", 0),
        )


async def prune_messages() -> Optional[Dict[str, int]]:
    """Retention (at startup and nightly) + the stored-count gauges. Never raises."""
    if not messages_store.is_ready():
        return None
    try:
        removed = await asyncio.to_thread(messages_store.prune)
    except Exception as e:  # noqa: BLE001
        logger.error("[MESSAGES] Prune failed: %s at %s", exc_brief(e), exc_where(e))
        return None
    MESSAGES_LAST_PRUNE.set(time.time())
    try:
        await refresh_gauges()
    except Exception as e:  # noqa: BLE001
        logger.warning("[MESSAGES] Store counts unavailable: %s", exc_brief(e))
    return removed


async def refresh_gauges() -> None:
    counts = await asyncio.to_thread(messages_store.counts)
    for source in set(counts) | set(enabled_sources()):
        c = counts.get(source, {"threads": 0, "messages": 0})
        MESSAGES_STORED.labels(source=source, kind="threads").set(c["threads"])
        MESSAGES_STORED.labels(source=source, kind="messages").set(c["messages"])


def preseed_metrics(polling: bool) -> None:
    """At startup. ``polling``: the poll job will run (messages on, Light on,
    store open). Only then do source series exist (``source_up`` 0 until a poll
    works, ``last_ok`` from the store's cursor, every send result and skip reason at 0
    so ``increase()`` sees the first one); otherwise MessagesSourceDown would
    blame the Mac for a config problem, which MessagesConfigInvalid names.
    An open store stamps the prune gauge with the start time, so a prune that
    never succeeds still trips MessagesPruneStale (the gauge reads 0, which the
    alert ignores, while no store is open)."""
    MESSAGES_CONFIG_PROBLEMS.set(settings.messages_config_problems)
    if messages_store.is_ready() or os.path.exists(settings.messages_db_path):
        # A store on disk that won't open still holds messages that must be
        # pruned: stamp it so MessagesPruneStale fires after 26 h.
        MESSAGES_LAST_PRUNE.set(time.time())
    if not polling:
        return
    for source in enabled_sources():
        MESSAGES_SOURCE_UP.labels(source=source).set(0)
        for result in SEND_RESULTS:
            MESSAGES_SENT_TOTAL.labels(source=source, result=result)
        for reason in SKIP_REASONS:
            MESSAGES_SKIPPED_TOTAL.labels(source=source, reason=reason)
        seen = messages_store.cursor_updated_at(source)
        if seen:
            MESSAGES_LAST_OK.labels(source=source).set(seen)
            _state(source)["last_ok"] = seen


class _QuietPollRuns(logging.Filter):
    """Drop APScheduler's per-run INFO lines for the poll job (warnings stay)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno > logging.INFO:
            return True
        try:
            return POLL_JOB_NAME not in record.getMessage()
        except Exception:  # noqa: BLE001 — never lose a line over a filter
            return True


_quiet_filter = _QuietPollRuns()


def quiet_scheduler_lines() -> None:
    lib_logger = logging.getLogger("apscheduler.executors.default")
    if _quiet_filter not in lib_logger.filters:
        lib_logger.addFilter(_quiet_filter)


def reset_for_tests() -> None:
    _health.clear()
