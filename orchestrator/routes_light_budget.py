"""Light Phone "Budget" tool: Actual Budget at a glance, and add a purchase (``/light/v1/budget/*``).

No LLM in the path, so it works while Helios sleeps.

Auth is the bridge's own and runs first (``light_auth.check``: LIGHT_TOKEN, a
valid ``X-Light-Device``, 16 KB bodies, 404 for everything while the bridge is
off). Then every route here needs:

- the device approved (``routes_light._paired``);
- the device **registered as the Budget app** (``light_push.approved_tool`` ==
  "budget", recorded on its first registration and never changed): a leaked
  Shopping or Jess pairing gets 403 ``tool_not_allowed``. Older pairings
  (registered before the field) are refused too; re-pair the Budget app;
- ``LIGHT_BUDGET_ENABLED`` and a configured Actual sync, else 404 ``budget_off``.

- ``GET``: this month's categories (money left), the accounts and their
  balances, the newest transactions, and recent payees with their last
  category. Served from the last sync's snapshot (``finance_manager``'s
  category cache); a snapshot older than the cache TTL is still served,
  marked ``stale``, while a sync runs in the background. No notes. Amounts
  are integer cents (negative = money out, as in Actual).
- ``POST /transactions {account_id, category_id?, payee, amount_cents, date,
  notes?, client_msg_id}``: adds one transaction through ``actual_writer``
  (also needs ``ACTUAL_WRITE_ENABLED``, else 404 ``budget_write_off``).
  ``client_msg_id`` is required: a quick retry is answered from
  ``light_replay``, a late one (the phone's offline outbox) from
  ``actual_writer``'s record of what it wrote (``<device>:<client_msg_id>``). At most
  ``ADDS_PER_HOUR`` per device. 409 = the budget refused it (the phone drops
  it and says why); 503 ``actual_unavailable`` = try again later.

Logs carry the device-id prefix, transaction-id prefixes and result codes,
never payee, category or account names, notes or amounts.
"""

from __future__ import annotations

import asyncio
import collections
import datetime as _dt
import logging
import re
import time
import unicodedata
from decimal import Decimal
from typing import Any, Deque, Dict, List, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from orchestrator import actual_client, actual_writer, light_push, light_replay
from orchestrator.config import settings
from orchestrator.metrics import ACTUAL_WRITES_TOTAL, LIGHT_TOOL_ACTIONS_TOTAL
from orchestrator.routes_light import _device, _err, _json, _paired

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/light/v1/budget")

TOOL = "budget"
RECENT_SHOWN = 20
PAYEES_SHOWN = 20
MAX_CATEGORIES = 200
MAX_ACCOUNTS = 50
MAX_PAYEE_CHARS = 50
MAX_NOTES_CHARS = 200
DAYS_BACK = 31  # an outbox that waited this long still lands
ADDS_PER_HOUR = 30
FIRST_SYNC_WAIT_S = 20  # no snapshot at all yet: wait this long for one
STALE_WAIT_S = 6  # a stale snapshot: wait this long for the sync it started (else serve it stale)
NOT_ALLOWED_LOG_EVERY_S = 600  # one "not the Budget app's pairing" WARNING per device per 10 min
_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}\Z")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\Z")

_adds: Dict[str, Deque[float]] = {}
_refresh: Optional[asyncio.Task] = None
_not_allowed_logged: Dict[str, float] = {}


def _count(action: str, result: str) -> None:
    LIGHT_TOOL_ACTIONS_TOTAL.labels(tool=TOOL, action=action, result=result).inc()


def _clean(raw: Any) -> str:
    """One line: whitespace runs become one space; control, format (bidi overrides,
    zero-width and other invisible characters) and lone-surrogate code points are
    dropped, so a name can't hide or disguise itself and always encodes. The zero-width
    joiner stays (it holds emoji like 👨‍👩‍👧 together, as Actual stores them)."""
    if not isinstance(raw, str):
        return ""
    kept = "".join(
        c for c in " ".join(raw.split()) if c == "\u200d" or unicodedata.category(c) not in ("Cc", "Cf", "Cs")
    )
    return " ".join(kept.split())


def _cents(value: Decimal) -> int:
    return int((Decimal(value) * 100).to_integral_value())


def _enabled() -> bool:
    from orchestrator.finance_manager import _is_sync_configured

    return bool(settings.light_budget_enabled) and _is_sync_configured()


async def _gate(request: Request, action: str) -> Optional[JSONResponse]:
    if err := await _paired(request):
        return err
    if not _enabled():
        return _err("budget_off", 404)
    device_id = _device(request)
    if await asyncio.to_thread(light_push.approved_tool, device_id) != TOOL:
        _count(action, "not_allowed")
        now = time.monotonic()
        if now - _not_allowed_logged.get(device_id, -NOT_ALLOWED_LOG_EVERY_S) >= NOT_ALLOWED_LOG_EVERY_S:
            _not_allowed_logged[device_id] = now
            # log-safe: random device id prefix
            logger.warning("[LIGHT] Budget %s refused for %s: not the Budget app's pairing", action, device_id[:8])
        return _err("tool_not_allowed", 403)
    return None


def _kick_sync() -> bool:
    """Start a background sync unless one is running or one failed less than
    ``_CATEGORY_FAIL_TTL`` ago (the settings page's back-off: a down Actual
    isn't retried on every phone view). True when a sync is (now) running."""
    global _refresh
    from orchestrator import finance_manager

    if _refresh is not None and not _refresh.done():
        return True
    failed = finance_manager._category_fail
    if failed is not None and time.monotonic() - failed[0] < finance_manager._CATEGORY_FAIL_TTL:
        return False
    _refresh = asyncio.get_running_loop().create_task(finance_manager.sync_budget_transactions())
    return True


async def _wait_for_sync(seconds: float) -> None:
    """Until a sync (the one kicked here, or the scheduler's) has finished, at most ``seconds``."""
    from orchestrator import finance_manager

    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while loop.time() < deadline:
        running = (_refresh is not None and not _refresh.done()) or finance_manager._sync_lock.locked()
        if not running:
            return
        await asyncio.sleep(0.25)


async def _snapshot() -> tuple[Optional[actual_client.ActualSnapshot], float]:
    """(snapshot, age in seconds) from the category cache; (None, 0) when none can be had.

    No snapshot yet: a sync is started and waited for (FIRST_SYNC_WAIT_S). A stale
    one (older than the cache TTL, or marked stale by an add): a sync is started
    and given STALE_WAIT_S, so the view right after an add shows it; else the
    stale copy is served, marked."""
    from orchestrator import finance_manager

    cached = finance_manager._category_cache
    if cached is None:
        if _kick_sync():
            await _wait_for_sync(FIRST_SYNC_WAIT_S)
        cached = finance_manager._category_cache
        if cached is None:
            return None, 0.0
    elif time.monotonic() - cached[0] > finance_manager._CATEGORY_CACHE_TTL and _kick_sync():
        await _wait_for_sync(STALE_WAIT_S)
        cached = finance_manager._category_cache or cached
    return cached[1], time.monotonic() - cached[0]


def _mark_stale() -> None:
    """After an add: the next view syncs first (once), instead of a sync per add here."""
    from orchestrator import finance_manager

    cached = finance_manager._category_cache
    if cached is not None:
        finance_manager._category_cache = (
            min(cached[0], time.monotonic() - finance_manager._CATEGORY_CACHE_TTL - 1),
            cached[1],
        )


def _view(snap: actual_client.ActualSnapshot, age: float) -> Dict[str, Any]:
    from orchestrator import finance_manager

    groups: Dict[str, List[Dict[str, Any]]] = {}
    shown = 0
    for c in snap.categories:
        if c.is_income or c.hidden or not c.id or shown >= MAX_CATEGORIES:
            continue
        groups.setdefault(_clean(c.group) or "Other", []).append(
            {
                "id": c.id,
                "name": _clean(c.name),
                "budgeted": _cents(c.budgeted),
                "spent": _cents(c.spent),
                "balance": _cents(c.balance),
            }
        )
        shown += 1
    accounts = [
        {"id": a.id, "name": _clean(a.name), "offbudget": a.offbudget, "balance": _cents(a.balance)}
        for a in snap.accounts
        if not a.closed
    ][:MAX_ACCOUNTS]
    recent = [
        {
            "date": t.date,
            "payee": _clean(t.payee),
            "category": _clean(t.category),
            "account": _clean(t.account),
            "amount": _cents(t.amount),
        }
        for t in snap.transactions[:RECENT_SHOWN]
    ]
    payees: List[Dict[str, Any]] = []
    seen: set[str] = set()
    offered = {c["id"] for cats in groups.values() for c in cats}
    for t in snap.transactions:
        name = _clean(t.payee)[:MAX_PAYEE_CHARS]
        if not name or name.casefold() in seen:
            continue
        seen.add(name.casefold())
        # Only a category the phone is offered (not income, not hidden) is suggested.
        payees.append({"name": name, "category_id": t.category_id if t.category_id in offered else None})
        if len(payees) >= PAYEES_SHOWN:
            break
    as_of = _dt.datetime.now(ZoneInfo(settings.tz)) - _dt.timedelta(seconds=age)
    return {
        "ok": True,
        "as_of": as_of.isoformat(timespec="seconds"),
        "month": as_of.strftime("%Y-%m"),
        "stale": age > finance_manager._CATEGORY_CACHE_TTL,
        "write": actual_writer.writes_enabled(),
        "groups": [{"name": g, "categories": cats} for g, cats in groups.items()],
        "accounts": accounts,
        "recent": recent,
        "payees": payees,
    }


@router.get("")
async def budget(request: Request):
    if err := await _gate(request, "view"):
        return err
    snap, age = await _snapshot()
    if snap is None:
        _count("view", "unavailable")
        return _err("actual_unavailable", 503)
    answer = _view(snap, age)
    _count("view", "stale" if answer["stale"] else "ok")
    return JSONResponse(answer)


def _rate_ok(device_id: str) -> bool:
    now = time.monotonic()
    window = _adds.setdefault(device_id, collections.deque())
    while window and now - window[0] > 3600:
        window.popleft()
    if len(window) >= ADDS_PER_HOUR:
        return False
    window.append(now)
    return True


def _parse_add(body: Dict[str, Any]) -> tuple[Optional[str], Dict[str, Any]]:
    """(error code or None, the cleaned fields)."""
    client_msg_id = body.get("client_msg_id")
    if client_msg_id is None or not light_replay.valid_id(client_msg_id):
        return "bad_client_msg_id", {}
    account_id = body.get("account_id")
    if not isinstance(account_id, str) or not _ID_RE.fullmatch(account_id):
        return "bad_account", {}
    category_id = body.get("category_id")
    if category_id in (None, ""):
        category_id = None
    elif not isinstance(category_id, str) or not _ID_RE.fullmatch(category_id):
        return "bad_category", {}
    payee = _clean(body.get("payee"))
    if not 0 < len(payee) <= MAX_PAYEE_CHARS:
        return "bad_payee", {}
    notes = _clean(body.get("notes"))
    if len(notes) > MAX_NOTES_CHARS:
        return "bad_notes", {}
    amount = body.get("amount_cents")
    if (
        isinstance(amount, bool)
        or not isinstance(amount, int)
        or not 0 < abs(amount) <= settings.light_budget_max_cents
    ):
        return "bad_amount", {}
    raw_date = body.get("date")
    if not isinstance(raw_date, str) or not _DATE_RE.fullmatch(raw_date):
        return "bad_date", {}
    try:
        date = _dt.date.fromisoformat(raw_date)
    except ValueError:
        return "bad_date", {}
    today = _dt.datetime.now(ZoneInfo(settings.tz)).date()
    # +1 day: a phone a timezone ahead of Jupiter may already be on tomorrow.
    if not today - _dt.timedelta(days=DAYS_BACK) <= date <= today + _dt.timedelta(days=1):
        return "bad_date", {}
    return None, {
        "client_msg_id": client_msg_id,
        "account_id": account_id,
        "category_id": category_id,
        "payee": payee,
        "notes": notes,
        "amount_cents": amount,
        "date": date,
    }


@router.post("/transactions")
async def add_transaction(request: Request):
    if err := await _gate(request, "add"):
        return err
    if not actual_writer.writes_enabled():
        return _err("budget_write_off", 404)
    body = await _json(request)
    if body is None:
        _count("add", "bad_request")
        return _err("bad_body", 400)
    code, fields = _parse_add(body)
    if code:
        _count("add", "bad_request")
        return _err(code, 400)
    device_id = _device(request)
    client_msg_id = fields.pop("client_msg_id")
    if previous := light_replay.get("budget_add", device_id, client_msg_id):
        _count("add", "replay")
        return JSONResponse(previous)
    if not _rate_ok(device_id):
        _count("add", "rate_limited")
        return _err("rate_limited", 429)
    try:
        result = await actual_writer.add_transaction_async(dedupe_key=f"{device_id}:{client_msg_id}", **fields)
    except actual_writer.ActualWriteRefused as e:
        ACTUAL_WRITES_TOTAL.labels(result="refused").inc()
        _count("add", "refused")
        # log-safe: device id prefix and a fixed refusal code
        logger.info("[LIGHT] Budget add from %s refused: %s", device_id[:8], e.code)
        return _err(e.code, 404 if e.code == "writes_disabled" else 409)
    except TimeoutError:
        ACTUAL_WRITES_TOTAL.labels(result="timeout").inc()
        _count("add", "unavailable")
        # log-safe: random device id prefix
        logger.warning(
            "[LIGHT] Budget add from %s timed out (it may still finish: a resend then comes back as a duplicate)",
            device_id[:8],
        )
        return _err("actual_unavailable", 503)
    except actual_client.ActualSyncBusy:
        ACTUAL_WRITES_TOTAL.labels(result="busy").inc()
        _count("add", "unavailable")
        # log-safe: random device id prefix
        logger.warning("[LIGHT] Budget add from %s: Actual busy", device_id[:8])
        return _err("actual_unavailable", 503)
    except Exception as e:  # noqa: BLE001 — network, actualpy, sandbox check, timeout: try again later
        ACTUAL_WRITES_TOTAL.labels(result="error").inc()
        _count("add", "unavailable")
        # log-safe: random device id prefix and an exception type name
        logger.error("[LIGHT] Budget add from %s failed: %s", device_id[:8], type(e).__name__)
        return _err("actual_unavailable", 503)
    ACTUAL_WRITES_TOTAL.labels(result="duplicate" if result.duplicate else "ok").inc()
    _count("add", "duplicate" if result.duplicate else "ok")
    answer = {"ok": True, "id": result.id, "duplicate": result.duplicate}
    light_replay.put("budget_add", device_id, client_msg_id, answer)
    # log-safe: device id prefix, Actual's random transaction id (for reconciling) and a result code
    logger.info(
        "[LIGHT] Budget add from %s: transaction %s %s",
        device_id[:8],
        result.id,
        "duplicate" if result.duplicate else "added",
    )
    if not result.duplicate:
        _mark_stale()  # the next view syncs first, so it shows the new money left
    return JSONResponse(answer)


def features() -> Dict[str, bool]:
    """For POST /device: what this Jupiter offers the Budget app."""
    on = _enabled()
    return {"budget": on, "budget_write": on and actual_writer.writes_enabled()}


def reset_for_tests() -> None:
    global _refresh
    _adds.clear()
    _not_allowed_logged.clear()
    _refresh = None
