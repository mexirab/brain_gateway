"""Replay cache for the Light Phone tools' writes that aren't idempotent.

A phone on a flaky connection retries a POST whose answer it never got. A
write that would do something twice (an add) takes an optional
``client_msg_id`` (``[A-Za-z0-9-]{8,64}``) and answers a retry from here
instead: (scope, device, client_msg_id) → the first answer, for ``TTL_S``.
The scope keeps two routes' ids apart; the device keeps phones apart. RAM only (a restart forgets,
like the reminder cache in ``routes_light``); at most ``MAX_ENTRIES``, oldest
dropped first, so a token holder inventing ids can't grow it without bound.
"""

from __future__ import annotations

import re
import time
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple

CLIENT_MSG_RE = re.compile(r"^[A-Za-z0-9-]{8,64}\Z")
TTL_S = 3600.0
MAX_ENTRIES = 500

_answers: OrderedDict[Tuple[str, str, str], Tuple[float, Dict[str, Any]]] = OrderedDict()


def valid_id(value: Any) -> bool:
    """None (no id) is fine; anything else must match ``CLIENT_MSG_RE``."""
    return value is None or (isinstance(value, str) and CLIENT_MSG_RE.fullmatch(value) is not None)


def _prune(now: float) -> None:
    while _answers:
        key, (at, _) = next(iter(_answers.items()))
        if now - at <= TTL_S and len(_answers) <= MAX_ENTRIES:
            break
        del _answers[key]


def get(scope: str, device_id: str, client_msg_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """The answer already given to this (scope, device, id), or None."""
    if not client_msg_id:
        return None
    _prune(time.monotonic())
    hit = _answers.get((scope, device_id, client_msg_id))
    return hit[1] if hit else None


def put(scope: str, device_id: str, client_msg_id: Optional[str], answer: Dict[str, Any]) -> None:
    if not client_msg_id:
        return
    _answers[(scope, device_id, client_msg_id)] = (time.monotonic(), answer)
    _prune(time.monotonic())


def reset_for_tests() -> None:
    _answers.clear()
