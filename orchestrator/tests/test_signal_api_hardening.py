"""Static guards for the Signal container (signal-api, docs/MESSAGES.md → Signal).

These read the repo's YAML so a later edit can't quietly undo the setup. Why
each invariant exists:

- No published port, and signal-net holds only signal-api and the
  orchestrator: signal-cli-rest-api has no authentication at all. Anything that
  reaches it can read the owner's Signal messages and send as them.
- Digest-pinned image: the envelope mapping and the /v2/send answer that
  signal_source.py parses must not change under it.
- Profile `signal`: off on every install until the owner turns it on.
- Container name outside promtail's keep list: its request log carries the
  account's phone number, and Loki keeps 30 days and feeds the self-audit.
- MODE=json-rpc + JSON_RPC_RECEIVE_MODE=manual: in the default on-start mode,
  messages arriving while the orchestrator's websocket is closed (every deploy)
  are dropped. Manual keeps them waiting on Signal's server.
- JSON_RPC_IGNORE_ATTACHMENTS: nothing of other people's is downloaded.
- No capabilities, no-new-privileges, read-only root: it parses what anyone
  who can message the owner sends.
- A named volume the orchestrator never mounts: the account's identity keys
  can send as the owner from anywhere; the orchestrator can only use the API
  while on Jupiter. Never under data/, which backup_state.py copies off-box.
- signal-net not internal (signal-cli's way to Signal), not allow-listed in
  jess-docker-input (signal-api needs nothing on the host), and the
  orchestrator's default route stays host-access.

Needs a full checkout (CI runs it from one); see test_searxng_hardening.py for
running it locally.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from orchestrator.config import Settings
from orchestrator.tests._helpers import REPO_ROOT
from orchestrator.tests.fixtures_ops import COMPOSE as _COMPOSE
from orchestrator.tests.fixtures_ops import load_mapping, needs, network_members, rel, service_networks

_SERVICE = "signal-api"
_NET = "signal-net"
_NET_NAME = "gateway_nerves_signal-net"
_PROMTAIL = REPO_ROOT / "monitoring" / "promtail" / "promtail-config.yml"
_FIREWALL_CONF = REPO_ROOT / "scripts" / "container-firewall" / "jess-docker-input.conf"
_NO_NEW_PRIVS = {"no-new-privileges", "no-new-privileges:true", "no-new-privileges=true"}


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


@needs(_COMPOSE)
def test_image_is_digest_pinned():
    image = str(_svc().get("image") or "")
    assert re.fullmatch(r"bbernhard/signal-cli-rest-api:[\w.-]+@sha256:[0-9a-f]{64}", image), (
        f"services.{_SERVICE}.image is {image!r}: pin it as bbernhard/signal-cli-rest-api:<tag>@sha256:<digest>, "
        "then check signal_source.py's envelope mapping and /v2/send answer in the new release."
    )


@needs(_COMPOSE)
def test_no_published_port_and_off_by_default():
    svc = _svc()
    assert not svc.get("ports") and not svc.get("expose"), (
        f"services.{_SERVICE} publishes {svc.get('ports')!r}: the Signal API has no authentication. The "
        "orchestrator reaches it over signal-net; linking goes through `docker compose exec` (docs/MESSAGES.md)."
    )
    assert svc.get("profiles") == ["signal"], f"services.{_SERVICE}.profiles must be ['signal'] (off until chosen)"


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
        f"promtail ships container {name!r} to Loki: its request log carries the account's phone number. "
        "Keep its name out of the keep list (never brain-*)."
    )


@needs(_COMPOSE)
def test_runs_unprivileged_and_read_only():
    svc = _svc()
    assert str(svc.get("user") or "") == "1000:1000", (
        f"services.{_SERVICE}.user must be 1000:1000 (the image's own user), so an image that runs as root fails safe"
    )
    assert not svc.get("privileged")
    assert "ALL" in [str(c).upper() for c in svc.get("cap_drop") or []], "cap_drop must contain ALL"
    assert not svc.get("cap_add"), f"services.{_SERVICE}.cap_add gives back {svc.get('cap_add')!r}"
    assert _NO_NEW_PRIVS & {str(o).replace(" ", "") for o in svc.get("security_opt") or []}
    assert svc.get("read_only") is True, "read_only must be true (s6 and the JVM write only to the tmpfs mounts)"
    entries = svc.get("tmpfs") or []
    entries = [entries] if isinstance(entries, str) else entries
    tmpfs = {}
    for entry in entries:
        path, _, options = str(entry).partition(":")
        tmpfs[path] = set(options.split(",")) if options else set()
    # s6-overlay as uid 1000 on a read-only root: /run must be its own and exec, /tmp exec (libsignal's
    # native library). Without them the container crash-loops at start (seen 2026-12-12).
    assert {"exec", "uid=1000", "gid=1000"} <= tmpfs.get("/run", set()), f"/run tmpfs is {tmpfs.get('/run')!r}"
    assert "exec" in tmpfs.get("/tmp", set()), f"/tmp tmpfs is {tmpfs.get('/tmp')!r}"
    for mount in ("/run", "/tmp"):  # only noexec is lifted: nosuid / nodev stay (Docker's defaults), bounded
        assert not {"suid", "dev", "noexec"} & tmpfs[mount], (
            f"{mount} tmpfs: suid/dev back, or noexec: {tmpfs[mount]!r}"
        )
        assert any(o.startswith("size=") for o in tmpfs[mount]), f"{mount} tmpfs has no size limit"


@needs(_COMPOSE)
def test_receive_mode_and_downloads():
    env = _env(_svc())
    assert env.get("MODE") == "json-rpc", "MODE must be json-rpc (signal_source.py speaks to its websocket)"
    assert env.get("JSON_RPC_RECEIVE_MODE") == "manual", (
        "JSON_RPC_RECEIVE_MODE must be manual: on-start drops every message that arrives while the orchestrator's "
        "websocket is closed, i.e. during every deploy."
    )
    assert env.get("JSON_RPC_IGNORE_ATTACHMENTS") == "true", "attachments must never be downloaded to Jupiter"
    assert env.get("JSON_RPC_TRUST_NEW_IDENTITIES") == "always", "owner's choice 2026-12-12 (docs/MESSAGES.md)"


@needs(_COMPOSE)
def test_account_volume_is_named_and_only_signal_api_mounts_it():
    compose = _compose()
    mounts = [str(v) for v in _svc().get("volumes") or []]
    assert mounts == ["signal-cli-data:/home/.local/share/signal-cli"], (
        f"services.{_SERVICE}.volumes is {mounts!r}: the account must live in the named volume signal-cli-data "
        "(never under data/, which backup_state.py copies off-box)."
    )
    assert "signal-cli-data" in (compose.get("volumes") or {})
    for name, svc in (compose.get("services") or {}).items():
        if name != _SERVICE and isinstance(svc, dict):
            assert not any("signal-cli-data" in str(v) for v in svc.get("volumes") or []), (
                f"services.{name} mounts signal-cli-data: the identity keys can send as the owner from anywhere"
            )


@needs(_COMPOSE)
def test_only_on_signal_net_with_egress():
    svc = _svc()
    assert "network_mode" not in svc
    assert list(service_networks(svc)) == [_NET], f"services.{_SERVICE} must be on {_NET} only"
    top = (_compose().get("networks") or {}).get(_NET) or {}
    pools = (top.get("ipam") or {}).get("config") or []
    assert len(pools) == 1 and pools[0].get("subnet") and pools[0].get("ip_range"), (
        f"networks.{_NET} needs a fixed subnet and an ip_range, so signal-api's fixed address can't be taken"
    )
    assert top.get("name") == _NET_NAME, f"networks.{_NET}.name must be {_NET_NAME} (CI's runtime check uses it)"
    assert not top.get("internal"), f"networks.{_NET} is internal: signal-cli could no longer reach Signal"
    assert not top.get("external")


@needs(_COMPOSE)
def test_only_orchestrator_and_signal_api_share_signal_net():
    members, unparsed = network_members(_COMPOSE, _NET, _NET_NAME)
    expected = {"docker-compose.yml:orchestrator", f"docker-compose.yml:{_SERVICE}"}
    assert members == expected and not unparsed, (
        f"on {_NET_NAME}: {sorted(members)!r} (unparseable files naming it: {unparsed!r}); expected exactly "
        f"{sorted(expected)!r}. The API has no auth: any other neighbour could read and send the owner's messages."
    )


@needs(_COMPOSE)
def test_orchestrator_default_route_stays_host_access():
    nets = service_networks(_svc("orchestrator"))
    assert _NET in nets, "the orchestrator must be on signal-net (SIGNAL_API_URL=http://signal-api:8080)"
    with_priority = [k for k, v in nets.items() if (v or {}).get("gw_priority")]
    assert with_priority == ["host-access"], (
        f"gw_priority is set on {with_priority!r}: only host-access may carry the orchestrator's default route "
        "(jess-docker-input allow-lists that bridge)."
    )


@needs(_FIREWALL_CONF)
def test_signal_net_not_allow_listed_on_the_host():
    lines = [ln for ln in _FIREWALL_CONF.read_text(encoding="utf-8").splitlines() if ln.strip().startswith("allow")]
    assert not any(_NET_NAME in ln for ln in lines), "signal-api needs nothing on Jupiter's host: no allow line"


def _default(expr: str) -> str:
    """The default of a compose ``${VAR:-default}``."""
    match = re.fullmatch(r"\$\{[A-Z_]+:-([^}]+)\}", str(expr))
    assert match, f"{expr!r} is not ${{VAR:-default}}"
    return match.group(1)


@needs(_COMPOSE)
def test_called_by_its_fixed_address_never_a_name():
    """No DNS answer (a LAN device called signal-api, through a search domain) can stand in for it."""
    import ipaddress

    address = _default(service_networks(_svc())[_NET]["ipv4_address"])
    pool = ((_compose().get("networks") or {})[_NET]["ipam"]["config"])[0]
    subnet, dynamic = ipaddress.ip_network(_default(pool["subnet"])), ipaddress.ip_network(_default(pool["ip_range"]))
    assert ipaddress.ip_address(address) in subnet and ipaddress.ip_address(address) not in dynamic
    env = _env(_svc("orchestrator"))
    assert env["SIGNAL_API_URL"] == f"http://${{SIGNAL_API_ADDRESS:-{address}}}:8080"
    assert _default(env["SIGNAL_NET_SUBNET"]) == str(subnet)
    assert urlsplit(Settings.model_fields["signal_api_url"].default).hostname == address
    assert Settings.model_fields["signal_net_subnet"].default == str(subnet)


@needs(_COMPOSE)
def test_healthcheck_is_pinned():
    """CI waits for healthy: the check is ours, not whatever the next image ships."""
    test = (_svc().get("healthcheck") or {}).get("test") or []
    assert any("/v1/health" in str(t) for t in test), f"services.{_SERVICE}.healthcheck must curl /v1/health"


_ORCH = REPO_ROOT / "orchestrator"


def test_only_the_reply_route_sends():
    """No model can send a message: nothing but routes_light_messages calls a source's send()."""
    callers = []
    for path in sorted(_ORCH.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        if re.search(
            r"\b(signal_source|imessage_source|whatsapp_source)\.send\("
            r"|from orchestrator\.(signal|imessage|whatsapp)_source import[^\n]*\bsend\b",
            text,
        ):
            callers.append(path.name)
    assert callers == ["routes_light_messages.py"], callers
    for name in ("tool_handlers.py", "tool_definitions.py", "tool_registry.py"):
        text = (_ORCH / name).read_text(encoding="utf-8")
        assert not any(src in text for src in ("signal_source", "imessage_source", "whatsapp_source")), (
            f"{name} must not reach a message source"
        )
