"""Messages for the Light Phone: the poll and prune jobs, and each source's health.

``poll_messages`` runs every ``MESSAGES_POLL_SECONDS`` (``max_instances=1``,
coalesced) and asks each configured source what's new (only iMessage so far:
``imessage_source``). One run is bounded by ``_poll_budget()`` so a hung
source can't hold the job past its next turn. ``prune_messages`` runs nightly
(``messages_store.prune``).

Source health feeds ``bgw_messages_source_up{source}`` (alert
``MessagesSourceDown``), the owner's ``GET /api/messages/status`` and the
phone's Messages screen ("iMessage: not reached since …"). A source going
down is logged once (WARNING, with its error code), and once again when it
comes back: polls every 30 s would otherwise repeat the same line all day.

Logs: counts, codes, durations. Never names, addresses or text.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional

from orchestrator import imessage_source, messages_store
from orchestrator.config import settings
from orchestrator.log_config import exc_brief, exc_where
from orchestrator.metrics import (
    MESSAGES_INGESTED_TOTAL,
    MESSAGES_LAST_OK,
    MESSAGES_POLL_ERRORS_TOTAL,
    MESSAGES_POLL_SECONDS,
    MESSAGES_SOURCE_UP,
    MESSAGES_STORED,
)

logger = logging.getLogger(__name__)

# source → {"up": bool | None, "last_ok": epoch | 0, "error": code | None, "down_since": epoch | 0}
_health: Dict[str, Dict[str, Any]] = {}


def enabled_sources() -> List[str]:
    """Sources configured to run (the store must be ready too)."""
    if not settings.messages_enabled:
        return []
    return [s for s, on in (("imessage", imessage_source.configured()),) if on]


def available() -> bool:
    """The phone's ``features.messaging``: a ready store and at least one source."""
    return messages_store.is_ready() and bool(enabled_sources())


def _state(source: str) -> Dict[str, Any]:
    return _health.setdefault(source, {"up": None, "last_ok": 0.0, "error": None, "down_since": 0.0})


def _record_ok(source: str) -> None:
    state = _state(source)
    if state["up"] is False:
        logger.info("[MESSAGES] %s reachable again after %.0f min", source, (time.time() - state["down_since"]) / 60)
    state.update(up=True, last_ok=time.time(), error=None, down_since=0.0)
    MESSAGES_SOURCE_UP.labels(source=source).set(1)
    MESSAGES_LAST_OK.labels(source=source).set(state["last_ok"])


def _record_error(source: str, code: str) -> None:
    state = _state(source)
    MESSAGES_POLL_ERRORS_TOTAL.labels(source=source, code=code).inc()
    MESSAGES_SOURCE_UP.labels(source=source).set(0)
    if state["up"] is not False:
        logger.warning(
            "[MESSAGES] %s not reachable (%s); retrying every %ds", source, code, settings.messages_poll_seconds
        )
        state["down_since"] = time.time()
    elif state["error"] != code:
        logger.warning("[MESSAGES] %s still not reachable, now %s", source, code)
    state.update(up=False, error=code)


def sources_status() -> Dict[str, Dict[str, Any]]:
    """Per enabled source: ``up`` (None before the first poll), ``last_ok_at``, ``error``."""
    out: Dict[str, Dict[str, Any]] = {}
    for source in enabled_sources():
        state = _state(source)
        out[source] = {"up": state["up"], "last_ok_at": state["last_ok"] or None, "error": state["error"]}
    return out


def _poll_budget() -> float:
    return float(max(10, settings.messages_poll_seconds - 2))


async def _poll_imessage() -> Dict[str, int]:
    async with imessage_source.new_client() as client:
        return await imessage_source.poll(client)


_POLLERS = {"imessage": _poll_imessage}


async def poll_messages() -> None:
    """Ask every enabled source what's new. Never raises."""
    if not messages_store.is_ready():
        return
    for source in enabled_sources():
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(_POLLERS[source](), timeout=_poll_budget())
        except imessage_source.BlueBubblesError as e:
            _record_error(source, e.code)
            continue
        except TimeoutError:
            _record_error(source, "poll_timeout")
            continue
        except Exception as e:  # noqa: BLE001 — a poll must never take the scheduler down
            logger.error("[MESSAGES] %s poll failed: %s at %s", source, exc_brief(e), exc_where(e))
            _record_error(source, "error")
            continue
        finally:
            MESSAGES_POLL_SECONDS.labels(source=source).observe(time.monotonic() - started)
        _record_ok(source)
        incoming, outgoing = result.get("incoming", 0), result.get("new", 0) - result.get("incoming", 0)
        if incoming:
            MESSAGES_INGESTED_TOTAL.labels(source=source, direction="in").inc(incoming)
        if outgoing > 0:
            MESSAGES_INGESTED_TOTAL.labels(source=source, direction="out").inc(outgoing)
        if result.get("new") or result.get("matched") or result.get("named"):
            logger.info(
                "[MESSAGES] %s: %d new (%d incoming), %d replies confirmed, %d threads named",
                source,
                result.get("new", 0),
                incoming,
                result.get("matched", 0),
                result.get("named", 0),
            )


async def prune_messages() -> Optional[Dict[str, int]]:
    """Nightly retention + the stored-count gauge. Never raises."""
    if not messages_store.is_ready():
        return None
    try:
        removed = await asyncio.to_thread(messages_store.prune)
        await refresh_gauges()
        return removed
    except Exception as e:  # noqa: BLE001
        logger.error("[MESSAGES] Prune failed: %s at %s", exc_brief(e), exc_where(e))
        return None


async def refresh_gauges() -> None:
    counts = await asyncio.to_thread(messages_store.counts)
    for source, c in counts.items():
        MESSAGES_STORED.labels(source=source, kind="threads").set(c["threads"])
        MESSAGES_STORED.labels(source=source, kind="messages").set(c["messages"])


def reset_for_tests() -> None:
    _health.clear()
