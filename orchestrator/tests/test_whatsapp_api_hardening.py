"""Static guards for the WhatsApp container (whatsapp-api, docs/MESSAGES.md → WhatsApp).

These read the repo's YAML so a later edit can't quietly undo the setup. Why
each invariant exists:

- No published port, and whatsapp-net holds only whatsapp-api and the
  orchestrator: GOWA can read the owner's WhatsApp and send as them; its basic
  auth is one password. whatsapp-net also reaches the orchestrator's webhook
  address.
- Tag + digest pinned image: the event mapping and the send answer that
  whatsapp_source.py parses must not change under it.
- Profile `whatsapp`: off on every install until the owner turns it on.
- Container name outside promtail's keep list: its log carries JIDs (phone
  numbers) and push names, and Loki keeps 30 days and feeds the self-audit.
- Basic auth on (APP_STATICS_REQUIRE_AUTH needs it complete, so an empty
  password stops GOWA instead of opening it), no web UI (it fetches itself
  from GitHub), no MCP, no presence, no auto-read, no auto-reply, no number
  lookups, no media downloads: an ordinary-looking linked device, and nothing
  of other people's lands on Jupiter's disk.
- The webhook goes to the orchestrator's fixed hook address, with a secret,
  long retries (a deploy loses nothing) and only the events Jess reads.
- Non-root, no capabilities, no-new-privileges, read-only root, the chat store
  (always on, plaintext) on a size-capped RAM tmpfs: it parses what anyone who
  can message the owner sends.
- A named volume for the session, which the orchestrator never mounts and
  backup_state.py never copies, made gowauser's by a one-shot with CHOWN alone.
- whatsapp-net not internal (GOWA's way to WhatsApp), not allow-listed in
  jess-docker-input, and the orchestrator's default route stays host-access.

Needs a full checkout (CI runs it from one); see test_searxng_hardening.py for
running it locally.
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

from orchestrator.config import Settings
from orchestrator.tests._helpers import REPO_ROOT
from orchestrator.tests.fixtures_ops import COMPOSE as _COMPOSE
from orchestrator.tests.fixtures_ops import load_mapping, needs, network_members, rel, service_networks

_SERVICE = "whatsapp-api"
_INIT = "whatsapp-api-init"
_NET = "whatsapp-net"
_NET_NAME = "gateway_nerves_whatsapp-net"
_PROMTAIL = REPO_ROOT / "monitoring" / "promtail" / "promtail-config.yml"
_FIREWALL_CONF = REPO_ROOT / "scripts" / "container-firewall" / "jess-docker-input.conf"
_NO_NEW_PRIVS = {"no-new-privileges", "no-new-privileges:true", "no-new-privileges=true"}
_IMAGE_RE = r"ghcr\.io/aldinokemal/go-whatsapp-web-multidevice:v[\w.-]+@sha256:[0-9a-f]{64}"


def _compose() -> dict:
    return load_mapping(_COMPOSE)


def _svc(name: str = _SERVICE) -> dict:
    svc = (_compose().get("services") or {}).get(name)
    assert isinstance(svc, dict), f"{rel(_COMPOSE)} has no services.{name}; if it was renamed, update this guard"
    return svc


def _env(svc: dict) -> dict[str, str | None]:
    env = svc.get("environment") or {}
    if isinstance(env, dict):
        return {str(k): (None if v is None else str(v)) for k, v in env.items()}
    out: dict[str, str | None] = {}
    for item in env:
        key, sep, value = str(item).partition("=")
        out[key.strip()] = value if sep else None
    return out


def _tmpfs(svc: dict) -> dict[str, set[str]]:
    entries = svc.get("tmpfs") or []
    entries = [entries] if isinstance(entries, str) else entries
    out = {}
    for entry in entries:
        path, _, options = str(entry).partition(":")
        out[path] = set(options.split(",")) if options else set()
    return out


def _default(expr: str) -> str:
    """The default of a compose ``${VAR:-default}``."""
    match = re.fullmatch(r"\$\{[A-Z_]+:-([^}]+)\}", str(expr))
    assert match, f"{expr!r} is not ${{VAR:-default}}"
    return match.group(1)


@needs(_COMPOSE)
def test_image_is_pinned_and_the_same_for_the_init():
    image = str(_svc().get("image") or "")
    assert re.fullmatch(_IMAGE_RE, image), (
        f"services.{_SERVICE}.image is {image!r}: pin it as ghcr.io/aldinokemal/go-whatsapp-web-multidevice:"
        "v<tag>@sha256:<index digest>, then check whatsapp_source.py's event mapping and send answer."
    )
    assert _svc(_INIT).get("image") == image, f"services.{_INIT} must use the same pinned image"


@needs(_COMPOSE)
def test_no_published_port_and_off_by_default():
    for name in (_SERVICE, _INIT):
        svc = _svc(name)
        assert not svc.get("ports") and not svc.get("expose"), f"services.{name} publishes {svc.get('ports')!r}"
        assert svc.get("profiles") == ["whatsapp"], f"services.{name}.profiles must be ['whatsapp']"


@needs(_COMPOSE, _PROMTAIL)
def test_logs_stay_out_of_loki():
    name = str(_svc().get("container_name") or _SERVICE)
    keeps = [
        r["regex"]
        for job in load_mapping(_PROMTAIL).get("scrape_configs") or []
        for r in job.get("relabel_configs") or []
        if r.get("action") == "keep" and "__meta_docker_container_name" in (r.get("source_labels") or [])
    ]
    assert keeps, f"found no container keep rule in {rel(_PROMTAIL)}; update this guard"
    assert not any(re.fullmatch(k, f"/{name}") for k in keeps), (
        f"promtail ships container {name!r} to Loki: its log carries phone numbers. Never brain-*."
    )


@needs(_COMPOSE)
def test_runs_unprivileged_and_read_only():
    svc = _svc()
    assert str(svc.get("user") or "") == "20001:20000", f"services.{_SERVICE}.user must be gowauser (20001:20000)"
    assert svc.get("entrypoint") == ["/app/whatsapp"], (
        "the image's entrypoint chowns as root and su-execs: start the binary directly as gowauser"
    )
    assert not svc.get("privileged")
    assert "ALL" in [str(c).upper() for c in svc.get("cap_drop") or []], "cap_drop must contain ALL"
    assert not svc.get("cap_add"), f"services.{_SERVICE}.cap_add gives back {svc.get('cap_add')!r}"
    assert _NO_NEW_PRIVS & {str(o).replace(" ", "") for o in svc.get("security_opt") or []}
    assert svc.get("read_only") is True
    tmpfs = _tmpfs(svc)
    # The chat store (plaintext, always on, path fixed) must be in RAM, never on a volume.
    assert set(tmpfs) >= {"/app/storages", "/app/statics", "/tmp"}, f"tmpfs mounts are {sorted(tmpfs)!r}"
    for mount, options in tmpfs.items():
        assert {"noexec", "nosuid"} <= options, f"{mount} tmpfs: {options!r}"
        assert any(o.startswith("size=") for o in options), f"{mount} tmpfs has no size limit"
        assert "uid=20001" in options, f"{mount} tmpfs must belong to gowauser"
    assert svc.get("mem_limit") and svc.get("pids_limit")


@needs(_COMPOSE)
def test_init_only_chowns_the_volume():
    svc = _svc(_INIT)
    assert svc.get("network_mode") == "none"
    assert [str(c).upper() for c in svc.get("cap_add") or []] == ["CHOWN"]
    assert "ALL" in [str(c).upper() for c in svc.get("cap_drop") or []]
    assert svc.get("read_only") is True and str(svc.get("restart")) == "no"
    assert [str(v) for v in svc.get("volumes") or []] == ["whatsapp-data:/data"]
    deps = _svc().get("depends_on") or {}
    assert (deps.get(_INIT) or {}).get("condition") == "service_completed_successfully"


@needs(_COMPOSE)
def test_looks_like_an_ordinary_linked_device():
    env = _env(_svc())
    want = {
        "APP_STATICS_REQUIRE_AUTH": "true",
        "APP_UI_ENABLED": "false",
        "APP_UI_AUTO_UPDATE": "false",
        "MCP_ENABLED": "false",
        "WHATSAPP_PRESENCE_ON_CONNECT": "none",
        "WHATSAPP_PRESENCE_PULSE_ENABLED": "false",
        "WHATSAPP_AUTO_MARK_READ": "false",
        "WHATSAPP_AUTO_REPLY": "",
        "WHATSAPP_ACCOUNT_VALIDATION": "false",
        "WHATSAPP_AUTO_DOWNLOAD_MEDIA": "false",
        "WHATSAPP_FULL_HISTORY_SYNC": "false",
        "WHATSAPP_VOIP_ENABLED": "false",
        "CHATWOOT_ENABLED": "false",
        "WHATSAPP_WEBHOOK_INCLUDE_OUTGOING": "false",
    }
    wrong = {k: env.get(k) for k, v in want.items() if env.get(k) != v}
    assert not wrong, f"services.{_SERVICE}.environment: {wrong!r} (expected {want!r})"
    assert env.get("APP_BASIC_AUTH") == "jess:${WHATSAPP_API_PASSWORD:-}"


@needs(_COMPOSE)
def test_webhook_goes_to_the_hook_address_signed_with_long_retries():
    env = _env(_svc())
    orch = _env(_svc("orchestrator"))
    hook = _default(orch["WHATSAPP_HOOK_ADDRESS"])
    assert env["WHATSAPP_WEBHOOK"] == f"http://${{WHATSAPP_HOOK_ADDRESS:-{hook}}}:8888/whatsapp/events"
    assert env["WHATSAPP_WEBHOOK_SECRET"] == "${WHATSAPP_WEBHOOK_SECRET:-}"
    assert int(env["WHATSAPP_WEBHOOK_MAX_ATTEMPTS"]) >= 15, "retries must outlast a deploy (~17 min)"
    events = set((env.get("WHATSAPP_WEBHOOK_EVENTS") or "").split(","))
    assert {"message", "message.edited", "message.revoked", "message.ack", "device.logged_out"} <= events
    assert "message.reaction" not in events and "" not in events
    assert env.get("WHATSAPP_WEBHOOK_IGNORE_JIDS") == "status@broadcast"


@needs(_COMPOSE)
def test_session_volume_is_named_and_only_whatsapp_mounts_it():
    compose = _compose()
    assert [str(v) for v in _svc().get("volumes") or []] == ["whatsapp-data:/data"]
    assert _env(_svc()).get("DB_URI") == "file:/data/whatsapp.db"
    assert "whatsapp-data" in (compose.get("volumes") or {})
    for name, svc in (compose.get("services") or {}).items():
        if name not in (_SERVICE, _INIT) and isinstance(svc, dict):
            assert not any("whatsapp-data" in str(v) for v in svc.get("volumes") or []), (
                f"services.{name} mounts whatsapp-data: the session can send as the owner from anywhere"
            )


@needs(_COMPOSE)
def test_only_on_whatsapp_net_with_egress():
    svc = _svc()
    assert "network_mode" not in svc
    assert list(service_networks(svc)) == [_NET], f"services.{_SERVICE} must be on {_NET} only"
    top = (_compose().get("networks") or {}).get(_NET) or {}
    pools = (top.get("ipam") or {}).get("config") or []
    assert len(pools) == 1 and pools[0].get("subnet") and pools[0].get("ip_range")
    assert top.get("name") == _NET_NAME, f"networks.{_NET}.name must be {_NET_NAME} (CI's runtime check uses it)"
    assert not top.get("internal"), f"networks.{_NET} is internal: GOWA could no longer reach WhatsApp"
    assert not top.get("external")


@needs(_COMPOSE)
def test_only_orchestrator_and_whatsapp_api_share_whatsapp_net():
    members, unparsed = network_members(_COMPOSE, _NET, _NET_NAME)
    expected = {"docker-compose.yml:orchestrator", f"docker-compose.yml:{_SERVICE}"}
    assert members == expected and not unparsed, f"on {_NET_NAME}: {sorted(members)!r}; expected {sorted(expected)!r}"


@needs(_COMPOSE)
def test_orchestrator_default_route_stays_host_access():
    nets = service_networks(_svc("orchestrator"))
    assert _NET in nets
    with_priority = [k for k, v in nets.items() if (v or {}).get("gw_priority")]
    assert with_priority == ["host-access"], f"gw_priority is set on {with_priority!r}"


@needs(_FIREWALL_CONF)
def test_whatsapp_net_not_allow_listed_on_the_host():
    lines = [ln for ln in _FIREWALL_CONF.read_text(encoding="utf-8").splitlines() if ln.strip().startswith("allow")]
    assert not any(_NET_NAME in ln for ln in lines), "whatsapp-api needs nothing on Jupiter's host: no allow line"


@needs(_COMPOSE)
def test_both_ends_have_fixed_addresses_matching_the_settings():
    """The API is called by IP (never a name), and the hook guard checks the orchestrator's own."""
    pool = ((_compose().get("networks") or {})[_NET]["ipam"]["config"])[0]
    subnet, dynamic = ipaddress.ip_network(_default(pool["subnet"])), ipaddress.ip_network(_default(pool["ip_range"]))
    api = _default(service_networks(_svc())[_NET]["ipv4_address"])
    hook = _default(service_networks(_svc("orchestrator"))[_NET]["ipv4_address"])
    for address in (api, hook):
        assert ipaddress.ip_address(address) in subnet and ipaddress.ip_address(address) not in dynamic
    assert api != hook
    env = _env(_svc("orchestrator"))
    assert env["WHATSAPP_API_URL"] == f"http://${{WHATSAPP_API_ADDRESS:-{api}}}:3000"
    assert _default(env["WHATSAPP_HOOK_ADDRESS"]) == hook
    assert _default(env["WHATSAPP_NET_SUBNET"]) == str(subnet)
    assert urlsplit(Settings.model_fields["whatsapp_api_url"].default).hostname == api
    assert Settings.model_fields["whatsapp_hook_address"].default == hook
    assert Settings.model_fields["whatsapp_net_subnet"].default == str(subnet)


@needs(_COMPOSE)
def test_healthcheck_is_pinned():
    test = (_svc().get("healthcheck") or {}).get("test") or []
    assert any("/health" in str(t) for t in test), f"services.{_SERVICE}.healthcheck must check /health"


_ORCH = REPO_ROOT / "orchestrator"


def test_only_whatsapp_source_talks_to_gowa_and_only_the_reply_route_borrows_its_client():
    """An authenticated GOWA client can send, revoke and log out: nothing but
    whatsapp_source builds requests to it, and only routes_light_messages (an
    approved phone's explicit reply) borrows its client."""
    clients, senders = [], []
    for path in sorted(_ORCH.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        if re.search(r"\bwhatsapp_source\.(new_client|_call)\b|from orchestrator\.whatsapp_source import", text):
            clients.append(path.name)
        if re.search(r"[\"']send/", text):
            senders.append(path.name)
    assert clients == ["routes_light_messages.py"], clients
    assert senders == ["whatsapp_source.py"], senders
    source = (_ORCH / "whatsapp_source.py").read_text(encoding="utf-8")
    assert source.count('"send/message"') == 1, "one send path, in whatsapp_source.send"
    for path in ("app/logout", "/revoke", "/delete", "/logout"):
        assert path not in source, f"whatsapp_source must not call GOWA's {path}"
