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
  undone), and every list that has open items.
- ``POST /items {item, list?, client_msg_id?}``: add; an open item with the
  same name in that list is returned instead (``duplicate: true``), the rule
  the pantry's "out" uses for the grocery list.
- ``POST /items/{id}/check`` / ``uncheck``, ``DELETE /items/{id}``.
- ``POST /clear-checked {list?}``: drop that list's ticked items (never every
  list at once).

A write with a ``client_msg_id`` is answered once (``light_replay``): a retry
gets the first answer. Logs carry the device-id prefix, ids, lengths and
result codes, never item or list text.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from orchestrator import light_replay, state_store
from orchestrator.metrics import LIGHT_TOOL_ACTIONS_TOTAL
from orchestrator.routes_light import _device, _err, _json, _paired

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/light/v1/shopping")

TOOL = "shopping"
DEFAULT_LIST = "grocery"
TICKED_VISIBLE_HOURS = 12
MAX_ITEMS = 200  # rows in one answer
MAX_LISTS = 20
MAX_ITEM_CHARS = 200  # state_store keeps 200 too
MAX_OPEN_ITEMS = 300  # per list: past this the phone gets 409 list_full
# A list name as the dashboard and the chat tool write them: one line, ≤ 50, no control
# characters (it's a bound SQL parameter; the phone only offers names from `lists`).
_LIST_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,50}\Z")
_ID_RE = re.compile(r"^[0-9]{1,12}\Z")


def _count(action: str, result: str) -> None:
    LIGHT_TOOL_ACTIONS_TOTAL.labels(tool=TOOL, action=action, result=result).inc()


def _list_name(raw: Any) -> Optional[str]:
    """The list asked for (default grocery), or None when the name isn't one we'd store."""
    if raw is None:
        return DEFAULT_LIST
    if not isinstance(raw, str):
        return None
    name = " ".join(raw.split())
    if not name:
        return DEFAULT_LIST
    return name if _LIST_RE.fullmatch(name) else None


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
    except ValueError:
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
    every_open = state_store.get_shopping_list(list_name=None, include_checked=False)
    counts: Dict[str, int] = {}
    for r in every_open:
        counts[r["list_name"]] = counts.get(r["list_name"], 0) + 1
    names = sorted(set(counts) | {DEFAULT_LIST, list_name}, key=lambda n: (n != DEFAULT_LIST, n.casefold()))
    return {
        "ok": True,
        "list": list_name,
        "lists": [{"name": n, "open": counts.get(n, 0)} for n in names[:MAX_LISTS]],
        # Open first (newest first, as stored), then the recently ticked ones.
        "items": [_public(r) for r in (open_rows + ticked)[:MAX_ITEMS]],
    }


@router.get("")
async def shopping_list(request: Request, list_name: str = Query(DEFAULT_LIST, alias="list")):
    if err := await _paired(request):
        return err
    name = _list_name(list_name)
    if name is None:
        _count("list", "bad_request")
        return _err("bad_list", 400)
    answer = await asyncio.to_thread(_read_list, name)
    _count("list", "ok")
    return JSONResponse(answer)


def _add(item: str, list_name: str) -> Dict[str, Any]:
    open_rows = state_store.get_shopping_list(list_name=list_name, include_checked=False)
    for row in open_rows:
        if str(row.get("item", "")).strip().casefold() == item.casefold():
            return {"ok": True, "item": _public(row), "duplicate": True}
    if len(open_rows) >= MAX_OPEN_ITEMS:
        return {"ok": False, "error": "list_full"}
    return {"ok": True, "item": _public(state_store.add_shopping_item(item, list_name)), "duplicate": False}


@router.post("/items")
async def add_item(request: Request):
    if err := await _paired(request):
        return err
    body = await _json(request)
    if body is None:
        _count("add", "bad_request")
        return _err("bad_body", 400)
    raw, client_msg_id = body.get("item"), body.get("client_msg_id")
    item = " ".join(raw.split()) if isinstance(raw, str) else ""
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
    answer = await asyncio.to_thread(_add, item, list_name)
    if not answer["ok"]:
        _count("add", "list_full")
        return _err(answer["error"], 409, max_items=MAX_OPEN_ITEMS)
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
    if not await asyncio.to_thread(state_store.check_shopping_item, iid, checked):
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
    if not await asyncio.to_thread(state_store.remove_shopping_item, iid):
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
    body = await _json(request)
    list_name = _list_name((body or {}).get("list"))
    if list_name is None:
        _count("clear", "bad_request")
        return _err("bad_list", 400)
    cleared = await asyncio.to_thread(state_store.clear_checked_items, list_name)
    _count("clear", "ok")
    # log-safe: device id prefix and a count
    logger.info("[LIGHT] Shopping: %d ticked items cleared from %s", cleared, _device(request)[:8])
    return JSONResponse({"ok": True, "cleared": cleared})


def reset_for_tests() -> None:
    light_replay.reset_for_tests()
