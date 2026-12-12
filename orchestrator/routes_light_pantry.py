"""Light Phone "Pantry" tool: the kitchen stock (``/light/v1/pantry/*``).

The same inventory as the dashboard's ``/pantry`` page and the ``pantry`` chat
tool (``pantry_manager``), with no LLM in the path, so "we're out of milk"
works while Helios sleeps. Photo stock-takes, receipts and the meal plan stay
on the dashboard (they need the brain, and the Light SDK gives a tool no
camera).

Auth is the bridge's own and runs first (``BearerAuthMiddleware`` →
``light_auth.check``: LIGHT_TOKEN only, a valid ``X-Light-Device``, the
per-phone rate limit, 16 KB bodies, 404 for everything while ``LIGHT_ENABLED``
is off). Every route here
also needs the device approved (``routes_light._paired``), then
``PANTRY_ENABLED`` (off: 404 ``feature_off``, which the phone shows as "Off on
Jupiter"). The Pantry tool pairs as its own device.

- ``GET``: every active and probably-gone item, all places in one answer (the
  phone filters by place and searches locally), ``counts`` per place, and
  ``truncated`` past ``MAX_ITEMS``. Gone items are never sent. ``places`` is
  ``pantry_manager.LOCATIONS`` in order (fridge, freezer, pantry, spice_rack):
  a phone should list these rather than a list of its own, so a new place
  needs no phone update. Pantry 1.0.0 still has its own three.
- ``POST /items/{id}/use {client_msg_id?}``: "used one": a count −1, a level one
  step down (low stays low), a staple unchanged but confirmed.
- ``POST /items/{id}/out``: marked out, and put on the grocery list unless an
  unticked entry already matches (``pantry_manager.add_to_grocery``, the chat
  tool's rule) or the list is at the Shopping tool's growth caps
  (``routes_light_shopping.MAX_OPEN_ITEMS`` / ``MAX_ROWS``). Answers
  ``grocery: added | already | full``.
- ``POST /items/{id}/more {client_msg_id?}``: "got more": a count +1, a level or
  staple back to full (``pantry_manager.restock_item``).
- ``POST /items/{id}/still-have``: a "maybe gone" item is confirmed (active).
- ``POST /items {name, location, qty?, client_msg_id?}``: add; the same name in
  the same place restocks it instead (``merged: true``), as everywhere else.

Retries: ``use``, ``more`` and ``add`` do something again when repeated, so
they take a ``client_msg_id`` and a retry gets the first answer
(``light_replay``, keyed per action and item). ``out`` and ``still-have`` are
idempotent. An action that would change nothing (out on an item already out,
used on one at 0 / low / a staple, got more on one already full, still have it
on an active one) answers the item as it is: it is stamped seen (the decay
clock) but gets no ledger row, so repeated taps don't grow the pantry ledger.
An item the phone still shows but that is gone (or deleted) answers 404
``not_found`` ("already gone"). Known gap: the gone check and the write are two
transactions, so a dashboard "gone" landing in between is undone by the write
(needs the owner acting at that instant).

Writes from the phone run one at a time (``_writes``, an asyncio lock held
from the replay check to the replay store), so a retry that lands while the
first request is still running gets the first answer instead of doing it
again, and two taps at once can't lose one of the two updates. Dashboard and
chat writes don't take this lock (``pantry_manager``'s read-then-write is not
atomic against them: a known limit, milliseconds wide).

Growth cap for adds from the phone (the dashboard and chat tool have none):
``MAX_PHONE_ITEMS`` non-gone items (= ``MAX_ITEMS``, so the phone sees every
item it can add), past which only an add that restocks passes
(``pantry_manager.would_merge``, the add's own merge rule).

Daily write limit: each paired device (each Light tool pairs as its own, and
any approved one may call these routes) gets ``DAILY_WRITE_LIMIT`` writes
(use, out, more, still-have, add; a replayed retry is free) per day, Jupiter's
local day (``shared.TIMEZONE``). Every attempt that reaches the database
counts, a no-op, a 404 or a 503 included. Past it every write answers 409
``daily_limit`` until midnight; reading the list still works. Real use is tens
a day, so this only bites a stuck client or a stolen token alternating "used
one" / "got more", which would otherwise add up to ~170k ledger rows a day per
device at the bridge's per-device rate limit. The count lives in RAM: a
restart starts it again (also the way to unlock a device today; a phone can't
cause one), and the dict holds a few dozen entries at most (approved devices
only; other days' entries go at ``_SPENT_PRUNE_AT``). The first refusal of the
day logs one WARNING. Alerts: ``LightPantryDailyLimit`` (any refusal) and
``PantryWriteRateHigh`` (the ledger rate from every source). Pantry writes
through Jess's chat on the phone (the ``pantry`` tool) don't pass this limit:
the brain's pace and the rate alert bound them.

Writes carry ``source="light"`` in the pantry ledger and
``bgw_pantry_events_total``. A database error answers 503 ``server_error``
(counted as ``result="error"``, logged by exception type and code location
only, ``log_config.exc_where``). Logs carry the device-id prefix, ids, lengths
and result codes, never item names.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime
from typing import Any, Callable, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from orchestrator import light_push, light_replay, routes_light_shopping, shared
from orchestrator import pantry_manager as pm
from orchestrator.log_config import exc_where
from orchestrator.metrics import LIGHT_TOOL_ACTIONS_TOTAL
from orchestrator.routes_light import _device, _err, _json, _paired

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/light/v1/pantry")

TOOL = "pantry"
SOURCE = "light"
MAX_ITEMS = 500  # items in one answer
MAX_PHONE_ITEMS = MAX_ITEMS  # non-gone items, for new items added from the phone
MAX_RAW_NAME = 200  # before cleaning; pantry_manager keeps 80
DAILY_WRITE_LIMIT = 1000  # writes per paired device per local day (real use: tens)
_SPENT_PRUNE_AT = 4 * light_push.MAX_DEVICES  # entries, before other days' are dropped
_ID_RE = re.compile(r"^[0-9]{1,12}\Z")

# device id -> (local day, writes that day); DAILY_WRITE_LIMIT + 1 = refused and logged.
_spent: Dict[str, Tuple[date, int]] = {}

_write_lock: Optional[asyncio.Lock] = None
_write_loop: Optional[asyncio.AbstractEventLoop] = None


def _writes() -> asyncio.Lock:
    """The one lock every phone write holds (made per event loop: tests run several)."""
    global _write_lock, _write_loop
    loop = asyncio.get_running_loop()
    if _write_lock is None or _write_loop is not loop:
        _write_lock, _write_loop = asyncio.Lock(), loop
    return _write_lock


def _today() -> date:
    return datetime.now(ZoneInfo(shared.TIMEZONE)).date()


def _spend(device_id: str, action: str) -> bool:
    """Count one write for this device today; False (nothing counted) once its
    ``DAILY_WRITE_LIMIT`` is spent. Runs under ``_writes``. Only approved devices
    get here (``_gate``)."""
    today = _today()
    if device_id not in _spent and len(_spent) >= _SPENT_PRUNE_AT:  # devices removed or re-paired since
        for stale in [d for d, (day, _n) in _spent.items() if day != today]:
            del _spent[stale]
    day, used = _spent.get(device_id, (today, 0))
    if day != today:
        used = 0
    if used >= DAILY_WRITE_LIMIT:
        if used == DAILY_WRITE_LIMIT:
            _spent[device_id] = (today, used + 1)
            # log-safe: device id prefix, a number and an action name
            logger.warning(
                "[LIGHT] Pantry writes from %s hit the daily limit (%d) on %s: refused until midnight",
                device_id[:8],
                DAILY_WRITE_LIMIT,
                action,
            )
        return False
    _spent[device_id] = (today, used + 1)
    return True


class _DbError(Exception):
    pass


def _count(action: str, result: str) -> None:
    LIGHT_TOOL_ACTIONS_TOTAL.labels(tool=TOOL, action=action, result=result).inc()


async def _db(action: str, device_id: str, fn: Callable[..., Any], *args: Any) -> Any:
    """Run a pantry call off the event loop; a failure is counted, logged and raised as _DbError."""
    try:
        return await asyncio.to_thread(fn, *args)
    except Exception as e:  # noqa: BLE001 — any DB failure is a 503 to the phone
        _count(action, "error")
        # log-safe: an action name, the device id prefix, an exception class and file:line (no message)
        logger.error(
            "[LIGHT] Pantry %s from %s failed: %s at %s", action, device_id[:8], type(e).__name__, exc_where(e)
        )
        raise _DbError from e


async def _gate(request: Request, action: str) -> Optional[JSONResponse]:
    """Paired and approved, then Pantry on."""
    if err := await _paired(request):
        return err
    if not shared.PANTRY_ENABLED:
        _count(action, "feature_off")
        return _err("feature_off", 404)
    return None


def _qty(value: Any) -> Optional[float | int]:
    if value is None:
        return None
    return int(value) if float(value).is_integer() else value


def _public(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "location": row["location"],
        "track": row["track_mode"],
        "qty": _qty(row.get("qty")) if row["track_mode"] == "count" else None,
        "level": row.get("level") if row["track_mode"] != "count" else None,
        "out": pm.is_out(row),
        "maybe_gone": row.get("status") == "probably_gone",
    }


def _item_id(raw: str) -> Optional[int]:
    return int(raw) if _ID_RE.fullmatch(raw) else None


def _read_all() -> Dict[str, Any]:
    # One read, so an item the decay job moves meanwhile can't show up twice.
    rows = [r for r in pm.list_items("all") if r["status"] != "gone"]
    rows.sort(
        key=lambda r: (
            pm.LOCATIONS.index(r["location"]) if r["location"] in pm.LOCATIONS else 9,
            str(r["name"]).casefold(),
            r["id"],
        )
    )
    counts = {loc: {"in": 0, "out": 0} for loc in pm.LOCATIONS}
    for r in rows:
        if r["location"] in counts:
            counts[r["location"]]["out" if pm.is_out(r) else "in"] += 1
    return {
        "ok": True,
        "places": list(pm.LOCATIONS),
        "counts": counts,
        "items": [_public(r) for r in rows[:MAX_ITEMS]],
        "truncated": len(rows) > MAX_ITEMS,
    }


@router.get("")
async def pantry_list(request: Request):
    if err := await _gate(request, "list"):
        return err
    try:
        answer = await _db("list", _device(request), _read_all)
    except _DbError:
        return _err("server_error", 503)
    _count("list", "ok")
    return JSONResponse(answer)


def _live(item_id: int) -> Optional[Dict[str, Any]]:
    """The item, unless it doesn't exist or is gone (the phone's list was stale)."""
    item = pm.get_item(item_id)
    return item if item and item.get("status") != "gone" else None


def _as_is(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The answer for an action that would change no amount: the item is stamped
    seen (the decay clock, ``pantry_manager.confirm_item``) but gets no ledger row.
    None (→ 404) when it went gone or was deleted since ``_live`` read it."""
    seen = pm.confirm_item(item["id"])
    return {"ok": True, "item": seen} if seen else None


def _use(item_id: int) -> Optional[Dict[str, Any]]:
    item = _live(item_id)
    if not item:
        return None
    if item["status"] == "active" and (
        item["track_mode"] == "staple"
        or (item["track_mode"] == "count" and (item.get("qty") or 0) <= 0)
        or (item["track_mode"] == "level" and item.get("level") in ("low", "out"))
    ):
        return _as_is(item)
    res = pm.consume_item(item_id, 1, source=SOURCE)
    return res if res.get("ok") else None


def _out(item_id: int) -> Optional[Dict[str, Any]]:
    item = _live(item_id)
    if not item:
        return None
    if item["status"] == "active" and pm.is_out(item):
        res = _as_is(item)
        if res is None:
            return None
    else:
        res = pm.mark_out(item_id, source=SOURCE)
        if not res.get("ok"):
            return None
    res["grocery"] = pm.add_to_grocery(
        res["item"]["name"], routes_light_shopping.MAX_OPEN_ITEMS, routes_light_shopping.MAX_ROWS
    )
    return res


def _more(item_id: int) -> Optional[Dict[str, Any]]:
    item = _live(item_id)
    if not item:
        return None
    if item["status"] == "active" and (
        (item["track_mode"] == "count" and (item.get("qty") or 0) >= pm.MAX_QTY)
        or (item["track_mode"] != "count" and item.get("level") == "full")
    ):
        return _as_is(item)
    res = pm.restock_item(item_id, source=SOURCE)
    return res if res.get("ok") else None


def _still_have(item_id: int) -> Optional[Dict[str, Any]]:
    item = _live(item_id)
    if not item:
        return None
    if item["status"] == "active":
        return _as_is(item)
    res = pm.update_item(item_id, {"status": "active"}, source=SOURCE)
    return res if res.get("ok") else None


async def _item_action(
    request: Request, raw_id: str, action: str, fn: Callable[[int], Optional[Dict[str, Any]]], replayable: bool
) -> JSONResponse:
    if err := await _gate(request, action):
        return err
    iid = _item_id(raw_id)
    if iid is None:
        _count(action, "bad_request")
        return _err("bad_id", 400)
    device_id = _device(request)
    client_msg_id = None
    if replayable and (await request.body()).strip():
        body = await _json(request)
        if body is None:
            _count(action, "bad_request")
            return _err("bad_body", 400)
        client_msg_id = body.get("client_msg_id")
        if not light_replay.valid_id(client_msg_id):
            _count(action, "bad_request")
            return _err("bad_client_msg_id", 400)
    scope = f"pantry_{action}_{iid}"
    async with _writes():
        if previous := light_replay.get(scope, device_id, client_msg_id):
            _count(action, "replay")
            return JSONResponse(previous)
        if not _spend(device_id, action):
            _count(action, "daily_limit")
            return _err("daily_limit", 409, max_writes=DAILY_WRITE_LIMIT)
        try:
            res = await _db(action, device_id, fn, iid)
        except _DbError:
            return _err("server_error", 503)
        if res is None:
            _count(action, "not_found")
            return _err("not_found", 404)
        answer: Dict[str, Any] = {"ok": True, "item": _public(res["item"])}
        if "grocery" in res:
            answer["grocery"] = res["grocery"]
        light_replay.put(scope, device_id, client_msg_id, answer)
    _count(action, "ok")
    # log-safe: device id prefix, an action name, a row id and the grocery outcome code
    logger.info(
        "[LIGHT] Pantry %s from %s: item %s%s",
        action,
        device_id[:8],
        iid,
        f" (grocery {res['grocery']})" if "grocery" in res else "",
    )
    return JSONResponse(answer)


@router.post("/items/{item_id}/use")
async def use_item(item_id: str, request: Request):
    return await _item_action(request, item_id, "use", _use, replayable=True)


@router.post("/items/{item_id}/out")
async def out_item(item_id: str, request: Request):
    return await _item_action(request, item_id, "out", _out, replayable=False)


@router.post("/items/{item_id}/more")
async def more_item(item_id: str, request: Request):
    return await _item_action(request, item_id, "more", _more, replayable=True)


@router.post("/items/{item_id}/still-have")
async def still_have_item(item_id: str, request: Request):
    return await _item_action(request, item_id, "still_have", _still_have, replayable=False)


def _add(name: str, location: str, qty: Optional[float]) -> Tuple[Optional[str], Dict[str, Any]]:
    """(refusal code or None, pantry_manager answer). Runs under ``_writes``, so
    the cap check and the insert can't interleave with another phone add."""
    if pm.count_live_items() >= MAX_PHONE_ITEMS and not pm.would_merge(name, location):
        return "pantry_full", {"max_items": MAX_PHONE_ITEMS}
    return None, pm.add_item(name, location=location, qty=qty, source=SOURCE)


@router.post("/items")
async def add_item(request: Request):
    if err := await _gate(request, "add"):
        return err
    body = await _json(request)
    if body is None:
        _count("add", "bad_request")
        return _err("bad_body", 400)
    raw_name = body.get("name")
    name = pm._clean_name(raw_name) if isinstance(raw_name, str) and len(raw_name) <= MAX_RAW_NAME else ""
    if not name:
        _count("add", "bad_request")
        return _err("bad_name", 400)
    location = body.get("location")
    if location not in pm.LOCATIONS:
        _count("add", "bad_request")
        return _err("bad_location", 400)
    qty = None
    if body.get("qty") is not None:
        qty = pm._parse_qty(body.get("qty"))
        if qty is None or qty <= 0:
            _count("add", "bad_request")
            return _err("bad_qty", 400)
    client_msg_id = body.get("client_msg_id")
    if not light_replay.valid_id(client_msg_id):
        _count("add", "bad_request")
        return _err("bad_client_msg_id", 400)
    device_id = _device(request)
    async with _writes():
        if previous := light_replay.get("pantry_add", device_id, client_msg_id):
            _count("add", "replay")
            return JSONResponse(previous)
        if not _spend(device_id, "add"):
            _count("add", "daily_limit")
            return _err("daily_limit", 409, max_writes=DAILY_WRITE_LIMIT)
        try:
            refusal, res = await _db("add", device_id, _add, name, location, qty)
        except _DbError:
            return _err("server_error", 503)
        if refusal:
            _count("add", refusal)
            # log-safe: device id prefix and a refusal code
            logger.info("[LIGHT] Pantry add from %s refused: %s", device_id[:8], refusal)
            return _err(refusal, 409, **res)
        if not res.get("ok"):
            _count("add", "bad_request")
            return _err("bad_name", 400)
        answer = {"ok": True, "item": _public(res["item"]), "merged": bool(res.get("merged"))}
        light_replay.put("pantry_add", device_id, client_msg_id, answer)
    result = "merged" if answer["merged"] else "ok"
    _count("add", result)
    # log-safe: device id prefix, row id, a length and a result code, never the name
    logger.info(
        "[LIGHT] Pantry add from %s: item %s (%d chars) %s", device_id[:8], res["item"]["id"], len(name), result
    )
    return JSONResponse(answer)


def reset_for_tests() -> None:
    global _write_lock, _write_loop
    light_replay.reset_for_tests()
    _spent.clear()
    _write_lock = _write_loop = None
