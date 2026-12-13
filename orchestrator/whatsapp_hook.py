"""WhatsApp's webhook into the orchestrator: ``POST /whatsapp/events``.

``whatsapp-api`` (GOWA, compose profile ``whatsapp``) pushes every WhatsApp
event it has to this one route; it offers no other way to receive messages
(its websocket carries device events only). The route is reachable from the
LAN too (the orchestrator publishes :8888), so it is guarded three ways, all
in code, all failing closed:

1. **Network** (``on_hook_net``, in ``BearerAuthMiddleware`` before every
   exemption): a request that arrived on the orchestrator's own address on
   ``whatsapp-net`` (``WHATSAPP_HOOK_ADDRESS``: the local socket, a client
   can't set it), or whose TCP peer is inside ``WHATSAPP_NET_SUBNET``, reaches
   this route and nothing else (404 everywhere else). The route itself exists
   nowhere else: from the LAN it is a 404 too. So third-party code with
   internet access (GOWA parses whatever anyone sends the owner) reaches no
   other orchestrator API, not even ``/health``.
2. **Peer** (``arrived_from_api``): served only when it arrived on the hook
   address *and* the TCP peer is whatsapp-api's own fixed address (the host
   of ``WHATSAPP_API_URL``). uvicorn trusts X-Forwarded-For from 127.0.0.1
   only, so the peer can't be faked from a bridge network.
3. **Signature** (``verify``): ``X-Webhook-Signature-256`` is
   ``sha256=<hex HMAC-SHA256(WHATSAPP_WEBHOOK_SECRET, "<X-Webhook-Timestamp>.<body>")>``,
   compared in constant time, and the timestamp must be within ``MAX_SKEW``
   of now, so a captured request can't be replayed later. (GOWA also sends
   ``X-Hub-Signature-256`` over the body alone; that one is ignored.)

Bodies: ``MAX_BODY`` at most (``RequestSizeLimitMiddleware`` refuses a longer
Content-Length, and a chunked body, first), JSON nested no deeper than
``MAX_DEPTH``. The event goes to ``whatsapp_source.handle_event``; a store
failure answers 503 so GOWA retries (for ~17 min: see docker-compose.yml),
anything malformed 400 (not retried). Only a delivery signed with another
secret (``bad_signature``) marks the secrets as different
(``refusal_state``): a ``stale`` one was signed right. ``X-Webhook-Request-Id`` (the same on
every retry of one delivery) is remembered for a while, so a retry of a
delivery already stored is answered 200 without storing it twice (messages
would be deduped by the store anyway; receipts and device events wouldn't).

Logs: result codes and counts. Never the body, a JID, a name or the secret.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import re
import socket
import time
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from orchestrator.config import settings
from orchestrator.json_depth import loads_bounded
from orchestrator.log_config import exc_brief, exc_where
from orchestrator.metrics import MESSAGES_WEBHOOK_TOTAL

logger = logging.getLogger(__name__)

PATH = "/whatsapp/events"
MAX_BODY = 256 * 1024  # an event is a few KB; a long message JSON-escapes to a few times its size
MAX_DEPTH = 32
MAX_SKEW = 300  # seconds either way between X-Webhook-Timestamp and now
SEEN_IDS = 2048  # X-Webhook-Request-Id values remembered (retries of one delivery share it)
SEEN_SECONDS = 1800  # ... for this long (GOWA retries for ~17 min)
POISON_TRIES = 3  # one delivery the store refused this often while it takes other writes: lost
DEFAULT_SUBNET = "10.213.253.0/29"
SOURCE = "whatsapp"
_STAMP_RE = re.compile(r"[0-9]{1,12}")  # ASCII digits only ("²".isdigit() is True)

router = APIRouter()

_seen: OrderedDict[str, float] = OrderedDict()  # request id → monotonic when stored
_failed: OrderedDict[str, int] = OrderedDict()  # request id → times the store refused it
# Refused deliveries that came from whatsapp-api itself (a secret mismatch): poll reads this.
_refused: Dict[str, Optional[float]] = {"at": None, "ok_at": None}  # monotonic


def _ipv4(value: Any) -> Optional[ipaddress.IPv4Address]:
    try:
        ip = ipaddress.ip_address(str(value))
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        return ip.ipv4_mapped
    return ip


def _network() -> ipaddress.IPv4Network:
    """WHATSAPP_NET_SUBNET; the default if the setting doesn't parse (fail closed:
    the guard still confines that subnet)."""
    try:
        net = ipaddress.ip_network(settings.whatsapp_net_subnet)
        if isinstance(net, ipaddress.IPv4Network):
            return net
    except ValueError:
        pass
    return ipaddress.IPv4Network(DEFAULT_SUBNET)


def _api_address() -> Optional[ipaddress.IPv4Address]:
    try:
        return _ipv4(urlsplit(settings.whatsapp_api_url).hostname or "")
    except ValueError:
        return None


def _arrived_on_hook(scope: Dict[str, Any]) -> bool:
    """The local socket uvicorn accepted on is the hook address (the client can't set it)."""
    address = _ipv4(settings.whatsapp_hook_address)
    server = scope.get("server")
    return address is not None and bool(server) and _ipv4(server[0]) == address


def _peer(scope: Dict[str, Any]) -> Optional[ipaddress.IPv4Address]:
    client = scope.get("client")
    return _ipv4(client[0]) if client else None


def on_hook_net(scope: Dict[str, Any]) -> bool:
    """Guard condition: the request came over whatsapp-net (fails closed).
    Checked whether or not WhatsApp is enabled."""
    if _arrived_on_hook(scope):
        return True
    peer = _peer(scope)
    return peer is not None and peer in _network()


def arrived_from_api(scope: Dict[str, Any]) -> bool:
    """Serve condition: arrived on the hook address *and* from whatsapp-api's own address."""
    api = _api_address()
    return api is not None and _arrived_on_hook(scope) and _peer(scope) == api


def verify(headers: Any, body: bytes, now: Optional[float] = None) -> Optional[str]:
    """None when the delivery is signed with the webhook secret and fresh; else
    the refusal's code (``bad_signature`` / ``stale``). An empty secret refuses
    everything (config refuses WhatsApp then anyway)."""
    secret = settings.whatsapp_webhook_secret
    stamp = headers.get("x-webhook-timestamp") or ""
    given = headers.get("x-webhook-signature-256") or ""
    if not secret or not _STAMP_RE.fullmatch(stamp) or not given.startswith("sha256="):
        return "bad_signature"
    expected = hmac.new(secret.encode("utf-8"), stamp.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(given[len("sha256=") :].encode("ascii", "replace"), expected.encode("ascii")):
        return "bad_signature"
    now = time.time() if now is None else now
    if abs(now - int(stamp)) > MAX_SKEW:
        return "stale"
    return None


def _seen_before(request_id: str) -> bool:
    now = time.monotonic()
    while _seen and (len(_seen) > SEEN_IDS or now - next(iter(_seen.values())) > SEEN_SECONDS):
        _seen.popitem(last=False)
    return request_id in _seen


def _remember(request_id: str) -> None:
    if request_id:
        _seen[request_id] = time.monotonic()
        _seen.move_to_end(request_id)


async def _poisoned(request_id: str) -> bool:
    """This delivery has now failed POISON_TRIES times and a probe write works."""
    _failed[request_id] = _failed.get(request_id, 0) + 1
    _failed.move_to_end(request_id)
    while len(_failed) > SEEN_IDS:
        _failed.popitem(last=False)
    if _failed[request_id] < POISON_TRIES:
        return False
    from orchestrator import whatsapp_source

    if not await whatsapp_source._probe_ok():
        return False  # the store refuses everything: keep it, GOWA retries
    _failed.pop(request_id, None)
    return True


def refusal_state() -> Tuple[Optional[float], Optional[float]]:
    """(monotonic of the last delivery from whatsapp-api refused for its
    signature, of the last one accepted). whatsapp_source.poll turns a recent
    refusal with no acceptance since into ``webhook_refused``."""
    return _refused["at"], _refused["ok_at"]


def _answer(result: str, status: int) -> JSONResponse:
    MESSAGES_WEBHOOK_TOTAL.labels(source=SOURCE, result=result).inc()
    if status == 200:
        return JSONResponse({"ok": True, "result": result})
    return JSONResponse({"ok": False, "error": result}, status_code=status)


@router.post(PATH, include_in_schema=False)
async def whatsapp_events(request: Request) -> JSONResponse:
    # Imported here: whatsapp_source imports this module (refusal_state).
    from orchestrator import whatsapp_source

    if not arrived_from_api(request.scope):
        return _answer("wrong_peer", 404)
    body = await request.body()
    if len(body) > MAX_BODY:
        return _answer("too_big", 413)
    refused = verify(request.headers, body)
    if refused:
        if refused == "bad_signature":
            # Signed with another secret (a stale one only proves the secret is right).
            _refused["at"] = time.monotonic()
        return _answer(refused, 401)
    _refused["ok_at"] = time.monotonic()
    if not whatsapp_source.configured():
        return _answer("off", 503)  # GOWA retries; WhatsApp switched off drops them after that
    request_id = (request.headers.get("x-webhook-request-id") or "")[:64]
    if request_id and _seen_before(request_id):
        return _answer("duplicate", 200)
    try:
        event = loads_bounded(body.decode("utf-8"), MAX_DEPTH)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return _answer("bad_request", 400)
    if not isinstance(event, dict) or not isinstance(event.get("event"), str):
        return _answer("bad_request", 400)
    try:
        await whatsapp_source.handle_event(event)
    except whatsapp_source.StoreFailed:
        if request_id and await _poisoned(request_id):
            # This one event keeps failing while the store takes other writes (a message the
            # store can't take): it is lost, counted (MessagesLost), and GOWA stops retrying it.
            whatsapp_source.count_lost(event)
            _remember(request_id)
            return _answer("lost", 200)
        return _answer("store_failed", 503)  # the store refused it: GOWA tries again
    except Exception as e:  # noqa: BLE001 — a bug must not lose the event: GOWA retries on 5xx
        logger.error("[MESSAGES] WhatsApp event failed: %s at %s", exc_brief(e), exc_where(e))
        return _answer("error", 500)
    _remember(request_id)
    return _answer("ok", 200)


def startup_check() -> None:
    """With WhatsApp on: the orchestrator must hold WHATSAPP_HOOK_ADDRESS (the
    webhook's target, and what the guard checks a request arrived on). If it
    doesn't (the whatsapp-net block in docker-compose.yml and .env disagree),
    every event would fail to arrive and nothing else would say so: an ERROR
    and ``MessagesConfigInvalid``. Binding to it proves the container has it."""
    if not settings.whatsapp_enabled or not settings.messages_enabled:
        return
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((settings.whatsapp_hook_address, 0))
    except OSError:
        logger.error(
            "[CONFIG] WHATSAPP_HOOK_ADDRESS %s is not an address of this container: WhatsApp's events can't"
            " arrive. Check the whatsapp-net block in docker-compose.yml and WHATSAPP_* in .env.",
            settings.whatsapp_hook_address,
        )
        object.__setattr__(settings, "messages_config_problems", settings.messages_config_problems + 1)
        return
    logger.info("[MESSAGES] WhatsApp webhook address %s", settings.whatsapp_hook_address)


def reset_for_tests() -> None:
    _seen.clear()
    _failed.clear()
    _refused.update(at=None, ok_at=None)
