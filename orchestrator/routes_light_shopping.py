"""Light Phone "Shopping" tool: the shopping lists (``/light/v1/shopping/*``).

The same lists as the dashboard's ``/shopping`` page and the ``shopping_list``
tool (``state_store`` shopping functions), with no LLM in the path, so ticking
items off in the shop works while Helios sleeps.

Auth is the bridge's own and runs first (``BearerAuthMiddleware`` →
``light_auth.check``: LIGHT_TOKEN only, a valid ``X-Light-Device``, the
per-phone limit, 16 KB bodies, 404 for everything while ``LIGHT_ENABLED`` is
off). Every route here also needs the device approved
(``routes_light._paired``). The Shopping tool pairs as its own device.

- ``GET ?list=grocery``: the list's open items (newest first), then the ones
  ticked in the last ``TICKED_VISIBLE_HOURS`` (so a mis-tap in the shop can be
  undone), and every list that has open items. ``truncated`` when rows were
  left out past ``MAX_ITEMS``.
- ``POST /items {item, list?, client_msg_id?}``: add; an open item with the
  same name in that list is returned instead (``duplicate: true``), the rule
  the pantry's "out" uses for the grocery list. The only write that takes a
  ``client_msg_id``: a retry gets the first answer (``light_replay``). Ticking,
  unticking and clearing are idempotent anyway, and a retried DELETE gets 404,
  which the phone reads as "already gone".
- ``POST /items/{id}/check`` / ``uncheck``, ``DELETE /items/{id}``.
- ``POST /clear-checked {list?}``: drop that list's ticked items (never every
  list at once; no body = grocery, a body that isn't a JSON object = 400).

Growth caps for what a phone can add (the dashboard and chat tool have none):
``MAX_OPEN_ITEMS`` open items per list, ``MAX_LISTS`` lists, ``MAX_ROWS`` rows in
the whole table (ticked ones count, until cleared). Adds are serialized, so
two retries arriving together can't both pass the checks.

A database error answers 503 ``server_error`` (counted as ``result="error"``,
logged by exception type and code location only). Logs carry the device-id prefix, ids, lengths
and result codes, never item or list text.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import unicodedata
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Optional, Tuple

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from orchestrator import light_replay, state_store
from orchestrator.log_config import exc_where
from orchestrator.metrics import LIGHT_TOOL_ACTIONS_TOTAL
from orchestrator.routes_light import _device, _err, _json, _paired

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/light/v1/shopping")

TOOL = "shopping"
DEFAULT_LIST = "grocery"
TICKED_VISIBLE_HOURS = 12
MAX_ITEMS = 200  # rows in one answer
MAX_OPEN_ITEMS = 150  # per list, for adds from the phone; ≤ MAX_ITEMS so the phone sees them all
MAX_LISTS = 20
MAX_ROWS = 2000  # the whole table, open + ticked
MAX_ITEM_CHARS = 200  # state_store keeps 200 too
_ID_RE = re.compile(r"^[0-9]{1,12}\Z")
# Bidi overrides / isolates: they'd reorder how a list name reads on a screen.
_BIDI = frozenset("‪‫‬‭‮⁦⁧⁨⁩")

_add_lock = threading.Lock()


class _DbError(Exception):
    pass


def _count(action: str, result: str) -> None:
    LIGHT_TOOL_ACTIONS_TOTAL.labels(tool=TOOL, action=action, result=result).inc()


async def _db(action: str, fn: Callable[..., Any], *args: Any) -> Any:
    """Run a state_store call off the event loop; a failure is counted, logged and raised as _DbError."""
    try:
        return await asyncio.to_thread(fn, *args)
    except Exception as e:  # noqa: BLE001 — any DB failure is a 503 to the phone
        _count(action, "error")
        logger.error("[LIGHT] Shopping %s failed: %s at %s", action, type(e).__name__, exc_where(e))
        raise _DbError from e


def _list_name(raw: Any) -> Optional[str]:
    """The list asked for (default grocery), or None when the name isn't one we'd store:
    over 50 characters, or with a control character or a bidi override. It's only ever a
    bound SQL parameter."""
    if raw is None:
        return DEFAULT_LIST
    if not isinstance(raw, str):
        return None
    name = " ".join(raw.split())
    if not name:
        return DEFAULT_LIST
    if len(name) > 50 or any(unicodedata.category(c) == "Cc" or c in _BIDI for c in name):
        return None
    return name


def _item_text(raw: Any) -> str:
    """One line, control characters dropped (emoji joiners and the like are kept)."""
    if not isinstance(raw, str):
        return ""
    return " ".join("".join(c for c in raw if unicodedata.category(c) != "Cc").split())


def _item_id(raw: str) -> Optional[int]:
    return int(raw) if _ID_RE.fullmatch(raw) else None


def _public(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "item": row["item"],
        "amount": row.get("amount") or None,
        "checked": bool(row.get("checked")),
        "checked_at": row.get("checked_at"),
    }


def _ticked_recently(row: Dict[str, Any], since: datetime) -> bool:
    try:
        return datetime.fromisoformat(row.get("checked_at") or "") >= since
    except (ValueError, TypeError):  # unparseable, or a timezone-aware value vs naive local time
        return False


def _read_list(list_name: str) -> Dict[str, Any]:
    rows = state_store.get_shopping_list(list_name=list_name, include_checked=True)
    since = datetime.now() - timedelta(hours=TICKED_VISIBLE_HOURS)
    open_rows = [r for r in rows if not r.get("checked")]
    ticked = sorted(
        (r for r in rows if r.get("checked") and _ticked_recently(r, since)),
        key=lambda r: r.get("checked_at") or "",
        reverse=True,
    )
    counts = {n: c for n, c in state_store.shopping_counts()["open_by_list"].items() if c}
    # Only names the phone could ask for again; grocery first, then by name (case-stable).
    names = sorted(
        {n for n in counts if _list_name(n) == n} | {DEFAULT_LIST},
        key=lambda n: (n != DEFAULT_LIST, n.casefold(), n),
    )[:MAX_LISTS]
    if list_name not in names:
        names.append(list_name)  # the list on screen is always offered
    shown = open_rows + ticked
    return {
        "ok": True,
        "list": list_name,
        "lists": [{"name": n, "open": counts.get(n, 0)} for n in names],
        # Open first (newest first, as stored), then the recently ticked ones.
        "items": [_public(r) for r in shown[:MAX_ITEMS]],
        "truncated": len(shown) > MAX_ITEMS,
    }


@router.get("")
async def shopping_list(request: Request, list_name: str = Query(DEFAULT_LIST, alias="list")):
    if err := await _paired(request):
        return err
    name = _list_name(list_name)
    if name is None:
        _count("list", "bad_request")
        return _err("bad_list", 400)
    try:
        answer = await _db("list", _read_list, name)
    except _DbError:
        return _err("server_error", 503)
    _count("list", "ok")
    return JSONResponse(answer)


def _add(item: str, list_name: str) -> Tuple[Optional[str], Dict[str, Any]]:
    """(refusal code or None, answer). Serialized: check-then-insert can't interleave."""
    with _add_lock:
        open_rows = state_store.get_shopping_list(list_name=list_name, include_checked=False)
        for row in open_rows:
            if str(row.get("item", "")).strip().casefold() == item.casefold():
                return None, {"ok": True, "item": _public(row), "duplicate": True}
        counts = state_store.shopping_counts()
        if len(open_rows) >= MAX_OPEN_ITEMS or counts["total"] >= MAX_ROWS:
            return "list_full", {"max_items": MAX_OPEN_ITEMS}
        known = counts["open_by_list"]
        if list_name not in known and len(known) >= MAX_LISTS:
            return "too_many_lists", {"max_lists": MAX_LISTS}
        row = state_store.add_shopping_item(item, list_name)
        return None, {"ok": True, "item": _public(row), "duplicate": False}


@router.post("/items")
async def add_item(request: Request):
    if err := await _paired(request):
        return err
    body = await _json(request)
    if body is None:
        _count("add", "bad_request")
        return _err("bad_body", 400)
    client_msg_id = body.get("client_msg_id")
    item = _item_text(body.get("item"))
    if not 0 < len(item) <= MAX_ITEM_CHARS:
        _count("add", "bad_request")
        return _err("bad_item", 400)
    list_name = _list_name(body.get("list"))
    if list_name is None:
        _count("add", "bad_request")
        return _err("bad_list", 400)
    if not light_replay.valid_id(client_msg_id):
        _count("add", "bad_request")
        return _err("bad_client_msg_id", 400)
    device_id = _device(request)
    if previous := light_replay.get("shopping_add", device_id, client_msg_id):
        _count("add", "replay")
        return JSONResponse(previous)
    try:
        refusal, answer = await _db("add", _add, item, list_name)
    except _DbError:
        return _err("server_error", 503)
    if refusal:
        _count("add", refusal)
        # log-safe: device id prefix and a refusal code
        logger.info("[LIGHT] Shopping add from %s refused: %s", device_id[:8], refusal)
        return _err(refusal, 409, **answer)
    light_replay.put("shopping_add", device_id, client_msg_id, answer)
    result = "duplicate" if answer["duplicate"] else "ok"
    _count("add", result)
    # log-safe: device id prefix, row id, a length and a result code, never the item
    logger.info(
        "[LIGHT] Shopping add from %s: item %s (%d chars) %s",
        device_id[:8],
        answer["item"]["id"],
        len(item),
        result,
    )
    return JSONResponse(answer)


async def _tick(request: Request, item_id: str, checked: bool) -> JSONResponse:
    action = "check" if checked else "uncheck"
    if err := await _paired(request):
        return err
    iid = _item_id(item_id)
    if iid is None:
        _count(action, "bad_request")
        return _err("bad_id", 400)
    try:
        found = await _db(action, state_store.check_shopping_item, iid, checked)
    except _DbError:
        return _err("server_error", 503)
    if not found:
        _count(action, "not_found")
        return _err("not_found", 404)
    _count(action, "ok")
    return JSONResponse({"ok": True, "id": iid, "checked": checked})


@router.post("/items/{item_id}/check")
async def check_item(item_id: str, request: Request):
    return await _tick(request, item_id, True)


@router.post("/items/{item_id}/uncheck")
async def uncheck_item(item_id: str, request: Request):
    return await _tick(request, item_id, False)


@router.delete("/items/{item_id}")
async def remove_item(item_id: str, request: Request):
    if err := await _paired(request):
        return err
    iid = _item_id(item_id)
    if iid is None:
        _count("remove", "bad_request")
        return _err("bad_id", 400)
    try:
        found = await _db("remove", state_store.remove_shopping_item, iid)
    except _DbError:
        return _err("server_error", 503)
    if not found:
        _count("remove", "not_found")
        return _err("not_found", 404)
    _count("remove", "ok")
    # log-safe: device id prefix and a row id
    logger.info("[LIGHT] Shopping item %s removed from %s", iid, _device(request)[:8])
    return JSONResponse({"ok": True, "id": iid})


@router.post("/clear-checked")
async def clear_checked(request: Request):
    if err := await _paired(request):
        return err
    # No body: the grocery list. A body must be a JSON object, so a garbled request for
    # one list can never clear another.
    if (await request.body()).strip():
        body = await _json(request)
        if body is None:
            _count("clear", "bad_request")
            return _err("bad_body", 400)
    else:
        body = {}
    list_name = _list_name(body.get("list"))
    if list_name is None:
        _count("clear", "bad_request")
        return _err("bad_list", 400)
    try:
        cleared = await _db("clear", state_store.clear_checked_items, list_name)
    except _DbError:
        return _err("server_error", 503)
    _count("clear", "ok")
    # log-safe: device id prefix and a count
    logger.info("[LIGHT] Shopping: %d ticked items cleared from %s", cleared, _device(request)[:8])
    return JSONResponse({"ok": True, "cleared": cleared})


def reset_for_tests() -> None:
    light_replay.reset_for_tests()
