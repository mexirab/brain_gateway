"""Auth for the Light Phone bridge (/light/v1/*): the one API meant to be
published off the tailnet.

The rules, enforced in ``BearerAuthMiddleware`` (orchestrator.py) before any
other exemption except the coder-net guard:

1. **Edge confinement.** A request that arrived on the orchestrator's own
   light-edge-net address (``LIGHT_EDGE_ADDRESS``, the local socket — a client
   can't set it) or whose TCP peer is inside ``LIGHT_EDGE_SUBNET`` came through
   the light-edge proxy (Tailscale Funnel → Caddy). It may reach
   ``/light/v1/*`` and nothing else — 404 for every other path, whatever token
   it carries (``/health`` and the tokenless speaker-audio / reminder-tap
   routes included). The proxy only forwards ``/light/v1/*`` too; this is the
   backstop if its config drifts. A subnet setting that doesn't parse falls
   back to the default (fails closed). uvicorn trusts X-Forwarded-For only from
   127.0.0.1, so a caller can't fake its peer address.
2. **Scoped token.** ``/light/*`` accepts ``LIGHT_TOKEN`` (or, during a
   rotation, ``LIGHT_PREVIOUS_TOKEN``) and nothing else: API_TOKEN opens
   nothing here, and LIGHT_TOKEN opens nothing outside ``/light/v1``. The
   config validator refuses a LIGHT_TOKEN equal to another secret.
3. **Device header.** Every call names its phone (``X-Light-Device``, a UUID)
   so pushes, chat history and limits are per phone. It identifies, it doesn't
   authenticate: a new device id also needs the owner's approval
   (``light_push`` pairing window), enforced by the routes.
4. **Limits.** The token is checked first, so a valid token is never locked
   out. After more than ``FAIL_LIMIT`` bad tokens in ``FAIL_WINDOW_S``, further
   bad tokens get 429 for ``LOCKOUT_S`` without being counted or logged again
   (behind the proxy every caller shares one address, so this is noise
   control, not protection — a 32+ character token can't be guessed). A valid
   token is limited per device (``DEVICE_RATE_LIMIT`` a minute) instead of by
   the per-IP limiter, which edge traffic skips.

Bridge startup lives here too: ``start_bridge`` runs ``startup_check`` and push
init, fails closed, and sets ``bgw_light_enabled`` (configured vs effective,
alert LightBridgeOff).

Logs carry reasons and counts only, never a token or a header value.
"""

from __future__ import annotations

import functools
import ipaddress
import logging
import re
import socket
import time
from collections import deque
from typing import Any, Deque, Dict, Optional, Tuple

from orchestrator.bearer_auth import bearer_token_matches
from orchestrator.config import settings

logger = logging.getLogger(__name__)

PREFIX = "/light/v1/"
DEFAULT_EDGE_SUBNET = "10.213.251.0/29"

FAIL_LIMIT = 20
FAIL_WINDOW_S = 60.0
LOCKOUT_S = 900.0
DEVICE_RATE_LIMIT = 120  # requests per device per minute, after the token check

_DEVICE_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")

_failures: Deque[float] = deque()
_locked_until: float = 0.0
_device_hits: Dict[str, Deque[float]] = {}


@functools.lru_cache(maxsize=4)
def _network(cidr: str) -> Optional[ipaddress.IPv4Network]:
    try:
        return ipaddress.IPv4Network(cidr) if cidr else None
    except ValueError:
        return None


def _edge_network() -> ipaddress.IPv4Network:
    # Fail closed: a bad setting still confines the default subnet.
    return _network(settings.light_edge_subnet) or _network(DEFAULT_EDGE_SUBNET)


def _ipv4(value: Any) -> Optional[ipaddress.IPv4Address]:
    """An IPv4 address, unwrapping IPv4-mapped IPv6 (uvicorn on `::`)."""
    try:
        ip = ipaddress.ip_address(str(value))
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        return ip.ipv4_mapped
    return ip


def on_edge_net(scope: Dict[str, Any]) -> bool:
    """The request came through the light-edge proxy.

    Checked whether or not the bridge is enabled: with it off, the proxy's
    requests still get nothing but 404s.
    """
    address = _ipv4(settings.light_edge_address)
    server = scope.get("server")
    if address is not None and server and _ipv4(server[0]) == address:
        return True
    client = scope.get("client")
    if not client:
        return False
    ip = _ipv4(client[0])
    return ip is not None and ip in _edge_network()


def is_light_path(path: str) -> bool:
    return path == "/light" or path.startswith("/light/")


def valid_device_id(value: Optional[str]) -> bool:
    return bool(value) and _DEVICE_RE.fullmatch(value) is not None


def _record_failure(now: float) -> None:
    global _locked_until
    from orchestrator.metrics import LIGHT_LOCKOUTS_TOTAL

    _failures.append(now)
    while _failures and _failures[0] < now - FAIL_WINDOW_S:
        _failures.popleft()
    if len(_failures) > FAIL_LIMIT:
        _locked_until = now + LOCKOUT_S
        _failures.clear()
        LIGHT_LOCKOUTS_TOTAL.inc()
        logger.warning(
            "[LIGHT] %d bad tokens in %ds: bad tokens get 429 for %ds (valid tokens unaffected)",
            FAIL_LIMIT,
            FAIL_WINDOW_S,
            LOCKOUT_S,
        )


def _device_limited(device_id: str, now: float) -> bool:
    if len(_device_hits) > 1000:
        # A token holder inventing device ids can't grow this without bound.
        for stale in [d for d, w in _device_hits.items() if not w or w[-1] < now - 60]:
            del _device_hits[stale]
    window = _device_hits.setdefault(device_id, deque())
    while window and window[0] < now - 60:
        window.popleft()
    if len(window) >= DEVICE_RATE_LIMIT:
        return True
    window.append(now)
    return False


def reset_for_tests() -> None:
    """Tests + a manual unlock (a restart does it too)."""
    global _locked_until
    _failures.clear()
    _device_hits.clear()
    _locked_until = 0.0


def check(path: str, headers: Any) -> Optional[Tuple[int, str, Optional[int]]]:
    """None when a /light request may proceed, else ``(status, error_code, retry_after_s)``.

    404 (``not_found``) when the bridge is off or the path isn't under
    /light/v1/ — the surface doesn't admit to existing. 401 on a missing or
    wrong token (429 instead while bad tokens are locked out), 400 on a
    missing/malformed device header, 429 when a device is over its budget.
    """
    from orchestrator.metrics import LIGHT_AUTH_FAILURES_TOTAL

    if not settings.light_enabled or not path.startswith(PREFIX):
        return 404, "not_found", None
    now = time.monotonic()
    auth = headers.get("authorization", "")
    tokens = [t for t in (settings.light_token, settings.light_previous_token) if t]
    if not any(bearer_token_matches(auth, t) for t in tokens):
        if now < _locked_until:
            # Already locked: refuse without counting toward another lockout.
            LIGHT_AUTH_FAILURES_TOTAL.labels(reason="locked_out").inc()
            return 429, "locked_out", int(_locked_until - now) + 1
        LIGHT_AUTH_FAILURES_TOTAL.labels(reason="missing" if not auth else "bad_token").inc()
        _record_failure(now)
        return 401, "bad_token", None
    device_id = headers.get("x-light-device")
    if not valid_device_id(device_id):
        LIGHT_AUTH_FAILURES_TOTAL.labels(reason="bad_device").inc()
        return 400, "bad_device", None
    if _device_limited(device_id, now):
        LIGHT_AUTH_FAILURES_TOTAL.labels(reason="rate_limited").inc()
        return 429, "rate_limited", 60
    return None


def _address_is_local(address: str) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((address, 0))
        return True
    except OSError:
        return False


def startup_check() -> None:
    """Turn the bridge off if the orchestrator isn't on light-edge-net.

    Binding to LIGHT_EDGE_ADDRESS proves the container has it, so compose and
    .env agree on the network the edge guard relies on (same idea as
    ``coder_gate.startup_check``). Warns while a previous token still works.
    """
    if not settings.light_enabled:
        return
    address = settings.light_edge_address
    if not _address_is_local(address):
        logger.error(
            "[LIGHT] LIGHT_EDGE_ADDRESS %s is not an address of this container; Light Phone bridge OFF."
            " Check the light-edge-net block in docker-compose.yml and LIGHT_EDGE_* in .env.",
            address,
        )
        object.__setattr__(settings, "light_enabled", False)
        return
    if settings.light_previous_token:
        logger.warning("[LIGHT] LIGHT_PREVIOUS_TOKEN is set: the old token still works until you clear it")
    logger.info("[LIGHT] Edge address %s (subnet %s)", address, settings.light_edge_subnet)


def start_bridge() -> None:
    """Orchestrator startup for the whole bridge (``_startup_logic`` calls it
    unconditionally). Doesn't raise from the checks.

    Runs ``startup_check`` and, if the bridge is still on, ``light_push.init``
    (seeds the device gauges; it catches its own DB errors, so a failed seed
    leaves the bridge on with a WARNING "Device gauge refresh failed"). Any
    other exception turns the bridge off: an unchecked edge setup must not
    serve it (fail closed). Then records ``bgw_light_enabled``: ``configured``
    = LIGHT_ENABLED as .env had it (``settings.light_requested``, read before
    the config validator could turn it off), ``effective`` = whether the bridge
    serves. Both are set together, after the checks, so a scrape never sees a
    half-finished startup.
    configured 1 + effective 0 is LightBridgeOff: while the bridge is off every
    /light/ call 404s uncounted (``check``) and no approved phone is counted,
    so LightPhoneSilent can't fire. The cause is an ERROR line with "bridge
    OFF": the config validator's (repeated here, since its own line predates
    JSON logging), ``startup_check``'s, or the init failure below.
    """
    from orchestrator.metrics import LIGHT_BRIDGE_STATE

    if settings.light_requested and not settings.light_enabled:
        # log-safe: a fixed reason string from validate_light_config (names a setting, never a value)
        logger.error(
            "[LIGHT] LIGHT_ENABLED=true but %s; Light Phone bridge OFF.",
            settings.light_off_reason or "the config validator refused a Light setting",
        )
    try:
        startup_check()
        if settings.light_enabled:
            from orchestrator import light_push

            light_push.init()
            logger.info(
                "[LIGHT] Light Phone bridge on (push %s)",
                "configured" if light_push.allowed_hosts() else "off: LIGHT_PUSH_ALLOWED_HOSTS is empty",
            )
    except Exception as e:  # noqa: BLE001 — fail closed, never break startup
        object.__setattr__(settings, "light_enabled", False)
        logger.error("[LIGHT] Startup init failed, bridge OFF: %s", type(e).__name__, exc_info=True)
    LIGHT_BRIDGE_STATE.labels(state="configured").set(1 if settings.light_requested else 0)
    LIGHT_BRIDGE_STATE.labels(state="effective").set(1 if settings.light_enabled else 0)
