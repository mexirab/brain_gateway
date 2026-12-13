"""Messages for the Light Phone: the poll and prune jobs, and each source's health.

``poll_messages`` runs every ``MESSAGES_POLL_SECONDS`` (``max_instances=1``,
coalesced) and asks each enabled source what's new: iMessage
(``imessage_source``, polled window by window), Signal (``signal_source``,
whose websocket listener stores messages as they arrive: its poll reports the
listener's health and hands over its counts) and WhatsApp
(``whatsapp_source``, whose events arrive on a webhook: its poll checks the
device and hands over what the webhook stored). ``expire_messages`` (its own
30 s job whenever a store is open) deletes disappearing messages whose timer
ran out (``messages_store.prune_expired``, ``bgw_messages_expired_total``). All sources share one deadline per run
(``_run_budget()``, 80 % of the interval): a source gets a soft deadline (it
starts no new window after it, and keeps what it stored) and a hard one
(``asyncio.wait_for``), so a hung source can't hold the job past its next turn.
``prune_messages`` runs at startup and nightly (``messages_store.prune``) and
stamps ``bgw_messages_last_prune_timestamp_seconds`` (alert
``MessagesPruneStale``: other people's messages must not outlive
``MESSAGES_KEEP_DAYS``).

**Waking the phone.** A run that stored a message raising the phone's unread
count (``unread``: from someone else, in an unmuted thread, unread; never the
owner's own messages, echoes of the phone's replies, late history stored
read or a backfill) wakes the paired Jess apps once (``light_push.fire_wake("messages",
jess_only=True)``): an empty UnifiedPush POST, after which the app fetches
``/light/v1/sync`` and its ``messages_unread``. No text, sender, thread or
count goes through Light's push servers: only the time of a wake does, so
Light could see when messages arrive. At most one messages wake per
``MESSAGE_WAKE_MIN_SECONDS``; what arrives in between gets one trailing wake
on the first run after it (a busy group chat would otherwise wake, and buzz,
the phone every run and show Light the conversation's rhythm). None while
Jess is muted (Do Not Disturb: sleep mode or a timed mute): the app doesn't
buzz then, its 15-minute check-in brings the count, and Light sees no wakes
at night. Only the Jess app asks LightOS for push (Comms doesn't),
and LightOS gives sideloaded apps no endpoint yet, so until it does this
counts ``bgw_light_push_total{reason="messages",result="no_devices"}`` and the
count waits for the check-in. A reply from the iPhone in the same run can read
a counted message: the wake then finds nothing new (the app buzzes only when
the count rises). A run that stores messages and then fails (a timeout or a
BlueBubbles error in a later window) wakes nobody for them: the next run
doesn't see them as new, so they wait for the check-in.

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

from orchestrator import imessage_source, light_push, messages_store, signal_source, whatsapp_source
from orchestrator.config import settings
from orchestrator.log_config import exc_brief, exc_where
from orchestrator.metrics import (
    MESSAGES_CONFIG_PROBLEMS,
    MESSAGES_EXPIRED_TOTAL,
    MESSAGES_INGESTED_TOTAL,
    MESSAGES_LAST_OK,
    MESSAGES_LAST_PRUNE,
    MESSAGES_POLL_DURATION,
    MESSAGES_POLL_ERRORS_TOTAL,
    MESSAGES_RECONNECTS_TOTAL,
    MESSAGES_SENT_TOTAL,
    MESSAGES_SKIPPED_TOTAL,
    MESSAGES_SOURCE_UP,
    MESSAGES_STORED,
    MESSAGES_WEBHOOK_TOTAL,
)

logger = logging.getLogger(__name__)

POLL_JOB_NAME = "Poll message sources"
REASON_LOG_INTERVAL = 600  # while down, a new reason is logged at most this often
MESSAGE_WAKE_MIN_SECONDS = 120  # at most one messages wake per this many seconds (then one trailing)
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
    "untrusted_identity",
    "not_linked",
    "disconnected",
    "banned",
    "timelock",
    "busy",
    "rate_limited",
    "error",
)

# bgw_messages_skipped_total reasons, pre-created per polling source so increase() sees the first
# one after a restart (for "removed", the only trace of a message a removal kept out).
SKIP_REASONS = (
    "tapback",
    "event",
    "empty",
    "malformed",
    "old",
    "cursor_reset",
    "removed",
    "undecryptable",
    "stream_error",
    "store_failed",
    "webhook_dropped",
    "status",
    "poll",
    "call",
    "expired",
    "catch_up_cut",
    "catch_up_failed",
    "catch_up_refused",
    "waiting_full",
)
WEBHOOK_RESULTS = (
    "ok",
    "duplicate",
    "wrong_peer",
    "bad_signature",
    "stale",
    "too_big",
    "bad_request",
    "off",
    "store_failed",
    "lost",
    "error",
)

# source → {"up": bool | None, "last_ok": epoch | 0, "error": reason | None, "down_since": epoch | 0,
#           "logged_at": monotonic of the last state log}
_health: Dict[str, Dict[str, Any]] = {}
_last_message_wake = float("-inf")  # monotonic
_message_wake_due = False  # messages came in since the last wake, inside MESSAGE_WAKE_MIN_SECONDS


def enabled_sources() -> List[str]:
    """Sources configured to run."""
    if not settings.messages_enabled:
        return []
    # Signal and WhatsApp first: their polls do no I/O but a periodic check (WhatsApp's names
    # and catch-up stop at the soft deadline), so a slow Mac (iMessage's windows) can't use up
    # the shared budget and mark a healthy one poll_timeout.
    return [
        s
        for s, on in (
            ("signal", signal_source.configured()),
            ("whatsapp", whatsapp_source.configured()),
            ("imessage", imessage_source.configured()),
        )
        if on
    ]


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
                "[MESSAGES] %s not answering (%s); checked again every %ds",
                source,
                reason,
                settings.messages_poll_seconds,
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


async def _poll_signal(soft_deadline: float) -> Dict[str, int]:
    return await signal_source.poll(soft_deadline)


async def _poll_whatsapp(soft_deadline: float) -> Dict[str, int]:
    return await whatsapp_source.poll(soft_deadline)


_POLLERS = {"imessage": _poll_imessage, "signal": _poll_signal, "whatsapp": _poll_whatsapp}
_SOURCE_ERRORS = (imessage_source.BlueBubblesError, signal_source.SignalError, whatsapp_source.WhatsAppError)


async def poll_messages() -> None:
    """Ask every enabled source what's new. Never raises."""
    if not messages_store.is_ready():
        return
    run_deadline = time.monotonic() + _run_budget()
    unread = 0
    for source in enabled_sources():
        started = time.monotonic()
        remaining = run_deadline - started
        if remaining <= 1:
            _record_error(source, "poll_timeout")
            continue
        try:
            result = await asyncio.wait_for(_POLLERS[source](started + remaining * 0.6), timeout=remaining)
        except _SOURCE_ERRORS as e:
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
        unread += result.get("unread", 0)
    _wake_for_messages(unread)


EXPIRE_JOB_NAME = "Expire disappearing messages"
EXPIRE_SECONDS = 30


async def expire_messages() -> None:
    """Disappearing messages whose timer ran out go now, not at the nightly
    prune: every EXPIRE_SECONDS whenever a store is open (messages or the
    Light bridge off included), and at each prune. Never raises."""
    if not messages_store.is_ready():
        return
    try:
        expired = await asyncio.to_thread(messages_store.prune_expired)
    except Exception as e:  # noqa: BLE001 — never break the poll
        logger.error("[MESSAGES] Expiring disappearing messages failed: %s at %s", exc_brief(e), exc_where(e))
        return
    for source, n in expired.items():
        MESSAGES_EXPIRED_TOTAL.labels(source=source).inc(n)
    if expired:
        try:
            await refresh_gauges()  # bgw_messages_stored, else stale until the nightly prune
        except Exception as e:  # noqa: BLE001
            logger.warning("[MESSAGES] Store counts unavailable: %s", exc_brief(e))


def _wake_for_messages(unread: int) -> None:
    """One wake per run that raised the unread count (the app reads the count
    itself), at most one per MESSAGE_WAKE_MIN_SECONDS, then one trailing wake
    for what came in meanwhile; none while Jess is muted. Never raises."""
    global _last_message_wake, _message_wake_due
    if not (unread or _message_wake_due):
        return
    if _do_not_disturb():
        _message_wake_due = False  # the app's check-in brings it; no buzz now, none later
        return
    now = time.monotonic()
    if now - _last_message_wake < MESSAGE_WAKE_MIN_SECONDS:
        _message_wake_due = True
        return
    _last_message_wake, _message_wake_due = now, False
    try:
        light_push.fire_wake("messages", jess_only=True)
    except Exception as e:  # noqa: BLE001 — a wake must never break the poll
        logger.warning("[MESSAGES] Light wake failed: %s", type(e).__name__)


def _do_not_disturb() -> bool:
    """Jess's Do Not Disturb (sleep_mode); False if it can't be read. Imported
    here: ``shared`` loads the embedding model, which this module doesn't
    otherwise need."""
    try:
        from orchestrator import shared

        return bool(shared.DND_ACTIVE)
    except Exception as e:  # noqa: BLE001 — never break the poll
        logger.warning("[MESSAGES] Do Not Disturb unreadable: %s", type(e).__name__)
        return False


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
    if result.get("edited") or result.get("deleted"):
        # log-safe: a source name and counts
        logger.info(
            "[MESSAGES] %s: %d edited, %d deleted (by their sender, or the owner on another device)",
            source,
            result.get("edited", 0),
            result.get("deleted", 0),
        )
    if result.get("backfill"):
        logger.info("[MESSAGES] %s: %d messages from before the first start stored as read", source, result["backfill"])
    elif result.get("new") or result.get("matched") or result.get("named") or result.get("removed"):
        logger.info(
            "[MESSAGES] %s: %d new (%d incoming, %d unread), %d replies confirmed, %d threads named,"
            " %d kept out (removed)",
            source,
            result.get("new", 0),
            incoming,
            result.get("unread", 0),
            result.get("matched", 0),
            result.get("named", 0),
            result.get("removed", 0),
        )


async def prune_messages() -> Optional[Dict[str, int]]:
    """Retention (at startup and nightly) + the stored-count gauges. Never raises."""
    if not messages_store.is_ready():
        return None
    await expire_messages()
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
        MESSAGES_EXPIRED_TOTAL.labels(source=source)
        if source == "signal":
            for reason in ("disconnected", "unreachable", "timeout", "bad_response", "store_failed", "error"):
                MESSAGES_RECONNECTS_TOTAL.labels(source=source, reason=reason)
        if source == "whatsapp":
            for result in WEBHOOK_RESULTS:
                MESSAGES_WEBHOOK_TOTAL.labels(source=source, result=result)
            MESSAGES_RECONNECTS_TOTAL.labels(source=source, reason="gowa_restarted")
        seen = messages_store.cursor_updated_at(source)
        if seen:
            MESSAGES_LAST_OK.labels(source=source).set(seen)
            _state(source)["last_ok"] = seen


class _QuietPollRuns(logging.Filter):
    """Drop APScheduler's per-run INFO lines for the poll and expiry jobs (warnings stay)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno > logging.INFO:
            return True
        try:
            message = record.getMessage()
            return POLL_JOB_NAME not in message and EXPIRE_JOB_NAME not in message
        except Exception:  # noqa: BLE001 — never lose a line over a filter
            return True


_quiet_filter = _QuietPollRuns()


def quiet_scheduler_lines() -> None:
    lib_logger = logging.getLogger("apscheduler.executors.default")
    if _quiet_filter not in lib_logger.filters:
        lib_logger.addFilter(_quiet_filter)


def reset_for_tests() -> None:
    global _last_message_wake, _message_wake_due
    _health.clear()
    _last_message_wake, _message_wake_due = float("-inf"), False
