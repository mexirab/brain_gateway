# Monitoring Stack

Grafana + Prometheus + Alertmanager + Loki for Brain Gateway cluster.

## Quick Start

```bash
cd ~/gateway_nerves
bash scripts/generate-configs.sh   # render configs first — compose bind-mounts them
docker compose -f monitoring/docker-compose.yml --env-file .env -p monitoring up -d
```

- **Every** compose command for this project needs the env file (`--env-file .env` from the repo root, `--env-file ../.env` from `monitoring/`) — `GF_SECURITY_ADMIN_PASSWORD` is required (`:?`) and compose refuses to start without it.
- Bring the main stack up first: Loki joins the external `gateway_nerves_gateway-net` network and blackbox-exporter the external `gateway_nerves_frontend-probe-net` + `gateway_nerves_searxng-probe-net` (all created by the main compose). This project in turn creates `monitoring_grist-probe-net`, which `grist/` joins as external — start Grist after it. If the main stack was `down`'d (network deleted/recreated), re-run `up -d` here.

**Network exposure:** ufw is inactive on Jupiter, so the publish address is the only control against the LAN and tailnet (container → host traffic: see Container → host firewall below). Grafana, Prometheus, Loki, Alertmanager and Blackbox all bind `127.0.0.1` only, and so does SearXNG (main compose, since 2026-10-25); the dashboard too once `FRONTEND_BIND_ADDR=127.0.0.1` (served via Tailscale Serve HTTPS).

**`frontend-probe-net`:** holds only `brain-frontend` and `blackbox-exporter`. Deliberately not `gateway-net`: blackbox `/probe` is an unauthenticated request proxy, and on `gateway-net` every container there (redis, orchestrator, …) could drive it.

**`searxng-probe-net`** (`gateway_nerves_searxng-probe-net`, created by the main compose, `internal: true`): holds only `searxng` and `blackbox-exporter`, so the `/healthz` probe reaches searxng by name now that its host port is loopback-only. Internal = no gateway; searxng's upstream traffic goes out over `searxng-net`.

**`searxng-net`** (`gateway_nerves_searxng-net`, created by the main compose, plain bridge — not internal, it is searxng's route to the upstream engines): holds only `searxng` and `brain-orchestrator`, its one client (`SEARXNG_URL=http://searxng:8080` resolves here). searxng left `gateway-net` 2026-10-25: it parses untrusted internet HTML, and from there it could reach `loki:3100` with no auth (read every log, push lines the self-audit LLM reads), redis, brain-frontend, actual-budget and radicale. Guarded statically by `tests/test_searxng_hardening.py` (every repo compose file) and at runtime by the CI SearXNG deploy step. **Deploy order:** the orchestrator must join `searxng-net` before searxng leaves `gateway-net`. CI rebuilds the orchestrator first; by hand `docker compose up -d --build orchestrator && docker compose up -d searxng` (or `docker compose up -d --build`). Never `docker compose up -d searxng` alone on a freshly pulled checkout: the old orchestrator can't resolve `searxng`, web search fails with `ConnectError`, and `SearXNGDown` stays green. Recovery: `docker network connect gateway_nerves_searxng-net brain-orchestrator` (no restart) or `docker compose up -d orchestrator`. Rollback is the reverse order: searxng back on `gateway-net` first, then drop `searxng-net` from the orchestrator (a CI revert recreates the orchestrator first, so web search is down until the SearXNG step; a leftover empty `gateway_nerves_searxng-net` is harmless). **Accepted residual:** it is a NAT'd bridge like every non-internal network, so searxng can still open connections to the LAN, tailnet peers and Jupiter's non-loopback host ports (e.g. HA :8123, orchestrator :8888, Helios llama-server :8080); loopback-only publishes and Tailscale Serve endpoints are out of reach.

**`grist-probe-net`** (`monitoring_grist-probe-net`, created here): holds only `grist` and `blackbox-exporter`. Grist trusts a forwarded login header that needs no secret, so it is kept off `monitoring-net`/`gateway-net` — only blackbox (and the orchestrator, on `gateway_nerves_grist-net`) can reach it by name. See `docs/SPREADSHEETS.md` → Security model.

**Anything sharing a network with blackbox can drive `/probe`** with any configured module: brain-frontend, grist and searxng over their probe networks, and every `monitoring-net` member (incl. `actual-budget`, `radicale`). That is acceptable only because blackbox has just two modules, both GET `http` and both used (`http_2xx`, `http_2xx_http10`). `http_post_2xx` and `tcp_connect` were removed 2026-10-25 (a POST module could hit `prometheus:9090/-/quit`; a tcp module is a port scanner). Don't add a POST or tcp module; `tests/test_searxng_hardening.py` fails on one, or on a module Prometheus doesn't use. **Accepted residual:** through `searxng-probe-net`, searxng can still drive `/probe`, and blackbox reaches `monitoring-net` (Loki, Prometheus, Grafana, …) — GET only, no push or POST, but the probe metrics (status code, body length) are a blind read path. searxng's direct reach to Loki is gone (`searxng-net` above).

**Grafana:** https://jupiter-amds.tail74fc4a.ts.net:3000 (Tailscale Serve, tailnet only) or `http://localhost:3000` from Jupiter. Login required (anonymous access off): `GF_SECURITY_ADMIN_USER` / `GF_SECURITY_ADMIN_PASSWORD` from `.env`. The password only seeds a fresh `grafana.db` — to change it run `docker exec grafana grafana cli admin reset-admin-password '<new>'` and update `.env`. `GRAFANA_ROOT_URL` sets `GF_SERVER_ROOT_URL`; `GF_SECURITY_COOKIE_SECURE=true`.

**Closet kiosk (2026-11-24):** a closet monitor shows **Jess Glance** (`dashgen/dashboards/jess_glance.py`) through the Grafana user `closet-kiosk` (org Viewer, never admin; created and re-passworded by `scripts/jupiter-kiosk/make_logins.py`) — don't delete it in Administration → Users. Jess Glance's request rate / p95 / error % / tool-call stats and its latency, tool-calls-by-tool and LLM-errors graphs read 0 instead of "No data" when nobody has chatted or the orchestrator just restarted (`or on() vector(0)`; idle latency NaN dropped with `>= 0`; per-label graphs fall back to one `none` series). Its temperature panels still show "No data" on purpose: there it means the sensor is missing. Runbook: `scripts/jupiter-kiosk/README.md`.

**No phone-home (2026-10-27 egress audit):** Grafana sent usage stats to stats.grafana.org and checked grafana.com for version/plugin updates every ~10 min; Loki reported usage stats every few hours. Off now: Grafana `GF_ANALYTICS_REPORTING_ENABLED`, `GF_ANALYTICS_CHECK_FOR_UPDATES`, `GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES`, `GF_NEWS_NEWS_FEED_ENABLED` = `false`, `GF_PLUGINS_PUBLIC_KEY_RETRIEVAL_DISABLED` + `GF_PLUGINS_PREINSTALL_DISABLED` = `true` (plugin signatures use the key baked into the image; upgrades are digest bumps in `docker-compose.yml`, not in-app prompts); Loki `analytics.reporting_enabled: false` in `loki/loki-config.yml`.

**Prometheus:** no browser URL — `http://localhost:9090` from Jupiter only (`--web.enable-lifecycle` makes `/-/quit` reachable by anyone who can reach the port). Grafana uses `prometheus:9090` over `monitoring-net`.

## Services

| Service | Port | Purpose |
|---------|------|---------|
| Grafana | 3000 (127.0.0.1 only; tailnet via Tailscale Serve HTTPS) | Dashboards |
| Prometheus | 9090 (127.0.0.1 only) | Metrics |
| Alertmanager | 9093 (127.0.0.1 only) | Alert routing → Pushover |
| Loki | 3100 (127.0.0.1 only; containers use `loki:3100`) | Logs |
| Promtail (Jupiter) | - | Log shipper — Jupiter-local containers (Grafana, Prometheus, Loki, Conjure, etc.) |
| Promtail (Helios) | 9080 (internal only) | Log shipper — Helios systemd journal → `loki-push-gw` on Jupiter (own compose project on Helios, `/opt/promtail-helios`) |
| loki-push-gw | 3101 (`${NODE_JUPITER_IP}`, LAN; loopback if unset) | Push-only nginx in front of Loki for Helios promtail (Helios IP + bearer token) |
| Node Exporter | 9100 | System metrics |
| Blackbox | 9115 (127.0.0.1 only) | HTTP probes |
| nut-exporter (Helios) | 9199 (host network) | UPS metrics from host NUT (own compose project on Helios, `/opt/nut-exporter-helios`) |
| jupiter-deadman (Saturn) | 9466 (Saturn LAN; heartbeats from Jupiter only) | Off-box dead-man's switch: pages via Pushover when Jupiter's Watchdog heartbeat stops (systemd unit, not Docker; see [Dead-man's switch](#dead-mans-switch-off-box-saturn)) |

## Remote Node Setup

Install on Helios and Saturn:

```bash
# Node exporter
wget -qO- https://github.com/prometheus/node_exporter/releases/download/v1.7.0/node_exporter-1.7.0.linux-amd64.tar.gz | sudo tar xz -C /usr/local/bin --strip-components=1

# GPU exporter
wget -qO- https://github.com/utkuozdemir/nvidia_gpu_exporter/releases/download/v1.2.0/nvidia_gpu_exporter_1.2.0_linux_amd64.tar.gz | sudo tar xz -C /usr/local/bin

# Create systemd services (see scripts in this dir)
sudo systemctl enable --now node_exporter nvidia_gpu_exporter
```

Jupiter (2× RTX 5080 since 2026-11-21) runs the GPU exporter too: v1.4.1, the binary Helios runs (copied from Helios, sha256 checked), as `nvidia-gpu-exporter.service` on the LAN address only, sandboxed (`DynamicUser`, `DevicePolicy=closed`). Unit + install steps: `monitoring/gpu-exporter/nvidia-gpu-exporter-jupiter.service`. Its `uuid` labels have no `GPU-` prefix. It also runs the hourly NVIDIA module check (`scripts/check_nvidia_modules.py`, stdlib + read-only, units in `scripts/nvidia-module-check/`; writes `jess_nvidia_modules.prom` for the running and the next-boot kernel), see TTS on Jupiter. Both are host units installed by hand by the owner; CI never deploys them.

## Log Pipeline (two-promtail topology)

Helios and Jupiter each run their own promtail instance. Logs from both hosts land in Loki on Jupiter.

| Promtail | Scrapes | Pushes to | `host` label |
|----------|---------|-----------|--------------|
| Jupiter (monitoring stack) | Jupiter Docker socket + journal | local Loki | (Jupiter default, no static override) |
| Helios (`promtail-helios`, own compose project `monitoring/promtail/docker-compose.helios.yml`, deployed to `/opt/promtail-helios`) | Helios systemd journal only (no Docker job, no Docker socket) | `loki-push-gw` on Jupiter (`LOKI_PUSH_URL`, default `http://10.0.0.248:3101/loki/api/v1/push`, LAN, bearer `LOKI_PUSH_TOKEN`) | `host=helios` (static) |

**Loki reachability:** loopback-only publish. Grafana + Jupiter promtail reach it as `loki:3100` over `monitoring-net`; the orchestrator reaches it as `loki:3100` over `gateway-net` (`SELF_AUDIT_LOKI_URL=http://loki:3100` — containers can't reach Tailscale Serve on the host's own tailnet IP). The only off-box path in is `loki-push-gw` (below); there is no tailnet forward of 3100. Loki has no auth, so the delete API (`deletion_mode: disabled`) and ruler API (`enable_api: false`) are off — an open delete API could wipe error streams and make the self-audit report a false "all clean".

### Helios journal job (`promtail/promtail-helios.yml`)

- **Allow-list:** units `llama-server-primary`, `voxcpm-tts`, `qwen-tts`, `stt-onnx`, `nut-*`; systemd's own lines about those units (`UNIT=`); kernel messages. `voxcpm-tts` / `qwen-tts` only log here in the Helios rollback layouts: the live TTS runs on Jupiter as a systemd unit, and Jupiter's promtail ships Docker container logs only, so its journal (`journalctl -u voxcpm-tts` on Jupiter) is not in Loki or the self-audit.
- **Labels:** `host=helios`, `job=systemd-journal`, `service` (unit name without `.service`; kernel lines → `service=kernel`), `level` (from journal priority; `err` → `error`, `crit|alert|emerg` → `critical`), `transport`.
- **Level re-derivation:** journald stores the model units' stdout as info, so `level` is re-set from the line format (llama.cpp `E `/`W `, Python `[ERROR]`/`[WARNING]`, uvicorn `ERROR:`, `Traceback`). llama.cpp's fixed startup notices (no API key, Qwen-VL image-token hint, etc.) stay info.
- **Drops:** `GET /health` lines, the old qwen-tts `Stream TTS failed for sentence` line (logged sentence text; fixed in `tts/server.py`, backstop for older deployed copies), lines over 2 KB.
- **No rate limit on `nut-*`:** a promtail `limit` stage dropped every UPS line during the startup backfill (2026-10-17), so it was removed. A UPS USB-link flap (~1800 warnings/h) is evidence worth keeping; the self-audit should query Helios separately rather than rely on one 5000-line window (**not done yet** — open follow-up; until then a long flap can push older errors out of the audit).
- **No backslashes in match selectors:** `-config.expand-env=true` collapses `\\` to `\` before LogQL parses them, so `\S` fails as an invalid escape and promtail refuses to start. Use bracket classes (`[^ ]`, `[[]`, `[]]`).
- **Backoff:** 30 retries, ≤5 min apart (rides out a ~2 h Jupiter outage). 4xx (gateway 403, Loki 400) are never retried — those lines are lost.
- **Requires a persistent journal** on Helios (`/var/log/journal` must exist; a volatile `/run/log/journal`-only host ships nothing).
- No personal content: these units log request shapes/timings only. Keep it that way (Loki keeps 30 d; the self-audit sends WARNING+ to the LLM + Pushover, and with the Claude investigator on, any Loki line it queries goes to Anthropic's API).

### loki-push-gw (Jupiter)

`nginxinc/nginx-unprivileged:1.28` (digest-pinned) in `monitoring/docker-compose.yml`, template `loki-push-gw/templates/default.conf.template`.

- Published on `${NODE_JUPITER_IP:-127.0.0.1}:3101` — LAN only when `NODE_JUPITER_IP` is set.
- Allows only `POST /loki/api/v1/push`, only from `${NODE_HELIOS_IP:-127.0.0.1}`, only with `Authorization: Bearer ${LOKI_PUSH_TOKEN}`. Empty token → every push is 403. Everything else 404/403.
- Rate-limited (5 r/s, burst 50), 8 MiB body cap, access log off.
- Own network `loki-push-net` (Loki only) — cannot reach Alertmanager, Prometheus or blackbox.
- Not in the Jupiter promtail keep-regex on purpose (its error log echoes attacker-chosen URIs).
- Residual risk: plain http on the LAN; planted lines would reach the self-audit's model (local brain or Claude).

### Deploy promtail on Helios

```bash
# From the repo on Jupiter
rsync -a monitoring/promtail/{docker-compose.helios.yml,promtail-helios.yml} \
    labadmin@helios:/opt/promtail-helios/
# On Helios: /opt/promtail-helios/.env (chmod 600) with
#   LOKI_PUSH_TOKEN=<same value as Jupiter .env>
#   LOKI_PUSH_URL=...   (only if Jupiter's address differs from the default)
ssh labadmin@helios 'cd /opt/promtail-helios && \
    docker compose -f docker-compose.helios.yml -p promtail-helios up -d'
```

Jupiter `.env` needs `LOKI_PUSH_TOKEN` and `NODE_HELIOS_IP` (gateway allow-list) — then `docker compose --env-file ../.env up -d loki-push-gw` from `monitoring/`. Check: `{host="helios"}` in Grafana Explore.

### Deploy nut-exporter on Helios

The UPS exporter (`:9199`, Prometheus job `nut`) is its own compose project `nut-exporter-helios` (`nut-exporter/docker-compose.helios.yml`), not part of the main `docker-compose.yml`. Live since 2026-10-21.

```bash
# From the repo on Jupiter
rsync -a monitoring/nut-exporter/docker-compose.helios.yml \
    labadmin@helios:/opt/nut-exporter-helios/
# On Helios: /opt/nut-exporter-helios/.env (chmod 600) with
#   NUT_EXPORTER_PASSWORD=<the [exporter] password in /etc/nut/upsd.users>
#   (required — compose refuses to start without it)
ssh labadmin@helios 'cd /opt/nut-exporter-helios && \
    docker compose -f docker-compose.helios.yml -p nut-exporter-helios up -d'
```

Same command to update. CI deploys nothing to Helios — this and `promtail-helios` are hand-deployed. **Never `docker compose up` the stale `/opt/gateway_mvp` checkout on Helios** (now chmod 700, credentials 600): its old compose also defines `container_name: nut-exporter` and would collide.

**Both promtails share the same security posture:** image pinned by digest (`grafana/promtail:3.4.2@sha256:c6e9a987…`), `cap_drop: [ALL]`, `security_opt: no-new-privileges:true`, `-config.expand-env=true`. When updating the image, pin both to the new digest; don't use a floating tag. The Helios promtail also runs read-only on an isolated `promtail-net` network and has no Docker socket (`:ro` doesn't restrict the Docker API — it would mean root on Helios).

**Radicale is excluded from Loki on purpose** — the Jupiter promtail keep-regex doesn't match the `radicale` container (request lines carry paths, client IPs and login usernames). Don't widen the regex; use `docker logs radicale`. See `docs/CALENDAR.md`.

**Level detection on non-JSON containers:** the Jupiter promtail uses a `level_fallback` regex group (not `level`) for lines that aren't JSON, so the JSON-extracted `level` label is never overwritten by the regex stage. `entity_id` is intentionally not a label (cardinality) — query it via `| json entity_id`.

## Loki Queries

Retention is 30 days (`retention_period: 720h`), but `limits_config.max_query_lookback: 168h` clamps every query (any client) to the last 7 days — a backstop for the self-investigator. **Grafana Explore can only see 7 days back.**

```
{container="brain-orchestrator"}                          # All orchestrator logs (Jupiter)
{host="helios", service="llama-server-primary"}           # Brain (llama.cpp) journal
{host="helios", service="kernel"}                         # Helios kernel log
{host="helios", level=~"error|critical"}                  # Helios errors
{container="brain-orchestrator"} |~ "tool_call"          # Tool calls
{container="brain-orchestrator"} | level=~"error|critical" or level_fallback="ERROR"  # Errors: JSON lines (lowercase level label) + uvicorn's plain-text tracebacks (level_fallback only)
{container="brain-orchestrator"} |= "log line withheld"   # Should stay at 0 (see below)
```

Orchestrator failure lines name the exception class (plus `(HTTP <status>)` when it carries a response) and where it was raised, never its message or a traceback: `[UNIFIED] Tool loop failed: HTTPStatusError (HTTP 503) at llm_backend.py:172 in chat_completion via _models.py:829 in raise_for_status` (our innermost frame, then the library's). `<redacted>` in a line is `redaction.RedactSecretsFilter` replacing a configured secret or a URL's `user:pass@` (the call site should not have logged it; find and fix it). A `[log line withheld: rendering or redaction failed]: <Class> (<module>:<line>)` line means the message could not be rendered or scrubbed, usually a format-args bug at that line. Each one bumps `bgw_log_lines_withheld_total` (Grafana "Log Lines Withheld (7d)", Background Jobs row of `brain_gateway_sre.py`; no alert: the line itself lands in Loki at its own level).

## Rendered Configs (templates → live bind mounts)

`prometheus/prometheus.yml` and `alertmanager/alertmanager.yml` are GENERATED by `scripts/generate-configs.sh` from their `.template` siblings — edit the templates, never the renders. The alertmanager render is gitignored (it carries `PUSHOVER_USER_KEY`/`PUSHOVER_APP_TOKEN` injected from `.env`; mode 644 because the container runs as nobody — same posture as `prometheus/api_token`).

The generator renders to a temp file, **validates it first** (`promtool check config` / `amtool check-config` via the digest-pinned images from the compose file; promtool also syntax-checks `alert-rules.yml`), then cat-truncates the live file in place. Missing Pushover keys → the alertmanager render is skipped loudly (an empty-key render can't load and would crash-loop the container at the next restart). Missing template, or a root-owned/directory output → hard fail with fix instructions. Every render step fails explicitly (since 2026-10-27): a failing `envsubst` or write exits non-zero with `FAIL … live config left untouched` instead of blanking the bind-mounted file and printing OK. Key/token files are written with xtrace suspended, so `bash -x scripts/generate-configs.sh` never prints them.

**`prometheus/llama_api_key`** (gitignored, 644, truncated in place — same posture as `prometheus/api_token`): `MODEL_API_KEY` for the `llama-primary` scrape. Written, and the `# BEGIN/END llama-auth` block in `prometheus.yml.template` kept, only when `.env` has `MODEL_API_KEY`, `MODEL_BACKEND` is `openai_compatible` (default) and `MODEL_URL` is `http://${NODE_HELIOS_IP}:8080` or under it; otherwise the block is stripped, a stale key file deleted, and the run prints `SKIP: llama-primary scrape auth` (on other installs `MODEL_API_KEY` can be a cloud key, which must never be sent to that address). CI only re-renders when monitoring files change: after adding or rotating the key, run `generate-configs.sh` + `reload-monitoring.sh` by hand.

After editing a template, `prometheus/alert-rules.yml`, or `blackbox/blackbox.yml`:

```bash
bash scripts/generate-configs.sh     # render + validate
bash scripts/reload-monitoring.sh    # reload + verify (PROM_URL / AM_URL / BLACKBOX_URL env overrides)
```

`reload-monitoring.sh` verifies CONTENT, not just HTTP 200: every `- alert:` name in `alert-rules.yml` must appear in Prometheus `/api/v1/rules`, and the Alertmanager loaded config (`/api/v2/status`, secrets masked) must structurally match the render (receiver names + normalized route matchers), and every module in `blackbox/blackbox.yml` must be loaded in the Blackbox exporter's `/config` with each setting we wrote at the same value (subset match — `/config` adds defaults and omits zero values; `blackbox.yml` is not templated, so the checkout file is the live config). An invalid `blackbox.yml` makes `/-/reload` return 500; the script fails and the exporter keeps its previous config. A 200 reload against a stale mount is exactly how the pre-compose alertmanager rotted — it silently dropped `EveningBriefingStale` paging during PR #54.

Before reloading, `reload-monitoring.sh` also **fails if `alertmanager.yml` or `prometheus.yml` is older than its `.template`** (stale render — the content checks compare live config against the render, so a render that never happened passes them; bit us 2026-10-02 when `generate-configs.sh` aborted and the new `SelfAudit*` routes never went live).

**`.env` is sourced with bash:** `generate-configs.sh` `source`s `.env`, so any value containing a space must be quoted (e.g. `ACTUAL_BUDGET_FILE='My Budget'`) — an unquoted one aborts the render (the 2026-10-02 failure above).

**CI deploys this automatically:** on merge to main, changed files under `monitoring/prometheus/`, `monitoring/alertmanager/`, `monitoring/blackbox/`, `monitoring/loki/`, `monitoring/loki-push-gw/`, `monitoring/docker-compose.yml`, or `scripts/{generate-configs,reload-monitoring}.sh` trigger render → compose `up -d --remove-orphans` (only if the compose file changed) → reload + verify. A `loki/loki-config.yml` change force-recreates `loki`; a `loki-push-gw/` change force-recreates `loki-push-gw`; rule files need no restart. The job fails if Loki `/ready` doesn't answer within 60 s or the gateway's push location didn't render.

**Directory mounts, not single-file mounts:** prometheus, alertmanager and blackbox-exporter mount `./prometheus`, `./alertmanager` and `./blackbox` as directories. A single-file bind mount is pinned to the inode at container start, and `git pull` / most editors replace files with new inodes — the container keeps reading the pre-edit file while `/-/reload` reports success (bit us 2026-07-06 with an invisible `alert-rules.yml` edit, and again 2026-10-15 when PR #83's new `http_2xx_http10` blackbox module stayed unloaded — and `blackbox-http10` DOWN — until a manual restart). Directory mounts resolve inner files by path on every access. Same reason `generate-configs.sh` truncates renders in place — never `rm`/`mv` a rendered config.

## Alertmanager

Compose-managed since 2026-07-06 (digest-pinned image, `cap_drop: ALL`, `no-new-privileges`; replaced a hand-run container that bind-mounted a stale root-owned render from the abandoned `/opt/gateway_mvp` checkout — repo template changes were inert). Routes `Watchdog` to the off-box `deadman` webhook first (see Dead-man's switch below), and everything else to Pushover in two tiers by alertname **allow-list** (the `severity` label routes nothing; a rule not named in a matcher falls through to the `null` receiver and notifies nobody): paging alerts (e.g. `OrchestratorDown`, `NodeDown` (excludes `helios` — power-tiered, asleep by design), the briefing/backup staleness alerts, mount-missing alerts, `PrometheusNotIngesting` (inhibits `ClosetTemperatureSensorMissing`, which an empty TSDB fires falsely via `absent()` — see USB Storage below), `EmbeddingModelBroken`, `ClosetTemperatureCritical`, `HeliosPoweredButUnreachable`, `UPSOnBattery`, `UPSLowBattery`) hit the `pushover` receiver (priority 1), while non-paging alerts (`WindDownNudgeStale`, `JessBackupOffboxFailing` (one alert per `backup` label — state, HA, calendar, Actual Budget, Grist; see Off-box backup alert below), `RuleEvaluationFailing` (see Rule-evaluation failures below), `RadicaleDown`, `ActualDown`, `PaperlessDown`, `GristDown`, `FrontendDown`, `CalendarSourceFailing`, `ChatStreamTruncating`, `EmptyRepliesReachingUsers`, `ToolCallsSilentlyDropped`, `BudgetSyncFailing`, `BudgetHistoryRefreshFailing`, `SelfAuditStale`, `SelfAuditFailing`, `SelfInvestigatorFailing`, `SelfInvestigatorClaudeUnavailable`, `HeliosHardwareFault`, `BrainCudaInitFailed`, `BrainFailedToStart`, `BrainOnCPU`, `HeliosGpuDriverBroken`, `HeliosLogsSilent`, `HeliosLogCheckFailing`, `EmbeddingErrors`, `AutoLearnFailing`, `ClosetTemperatureSensorMissing`, `WebPushFailing`, `ResearchHelperFailing`, `ResearchSourceFailing`, `SearXNGDown`, `UPSExporterDown`, `UPSReplaceBattery`, `UPSOverload`, `HAUnrequestedCallsBlocked`, `VoiceReplyCutShort` (inhibited by `TTSDown`), `StaleMountContainers`, `StaleMountRestartFailed`, `StaleMountCheckNotRunning`, `StaleMountContainersRestarted`, `DeployDrift`, `DeployDriftCheckFailing`, `VisionRequestsFailing`, `DeadmanSwitchBroken`, `BrainAuthRejected`, `BrainMetricsScrapeRejected` (own matcher) — see the matcher in `alertmanager/alertmanager.yml.template`) route to `pushover-quiet` (priority 0 — respects Pushover quiet hours, no emergency retry, so a midnight fire surfaces in the morning instead of waking anyone). `AnnouncementSpeakerUnavailable` (per-`speaker` `increase(bgw_announcement_speaker_unavailable_total[24h]) > 0`, `for: 15m` — HA reports a routed speaker `unavailable`, so announcements skip it) has its own route: `pushover-quiet` with `repeat_interval: 24h` (a dead speaker stays dead for days and is hit all day; the default 4h repeat would nag several times daily). See `docs/VOICE_AND_TTS.md` → Speaker liveness. `ExchangeCalendarSyncStale` has the same `pushover-quiet` + `repeat_interval: 24h` route (the fix is the owner's iPhone Shortcut). So does `HeliosUnreachablePlugBlind` (the outage detector is blind — a config/HA fix). So does `WebSearchFailing` (it stays active until the failures age out of its 6h window, so the default 4h repeat would re-notify after the fix). So does `ToolIntentBlocked` (same 6h window; nothing was written when it fires). So does `BudgetSyncDegraded` (each reason needs an owner fix that can take days). So do `VoiceSatelliteDisconnected` (an unplugged device stays offline for days), `VoiceSatelliteConfigInvalid` (stays until `.env` is fixed) and `VoiceMatchFailing` (stays until the model is fetched / voices enrolled); see Voice Satellite below. So does `MovementSensorFailing` (the fix is `.env` or the HA iPhone app; see Prometheus Targets → Movement from the phone). So do the four `ContainerFirewall*` alerts (see Container → host firewall below). Storage at `/mnt/logging/alertmanager` (owned `65534:65534`).

**Routing coverage: every rule notifies someone or is listed as Grafana-only.** `orchestrator/tests/test_alert_routing.py` (runs in CI; skips in the throwaway test container, which doesn't mount `monitoring/`; on the host: `python3 -m pytest --noconftest orchestrator/tests/test_alert_routing.py`) reads every rule file (`rule_files` in `prometheus/prometheus.yml.template`, plus `loki/rules/`) and walks this route tree the way Alertmanager does. It walks it twice: with every optional `BEGIN/END` block, and with them all stripped. It gave the same receivers as `amtool config routes test` for all 77 alerts on 2026-11-03. It fails CI when:
- an alert reaches only `null` / `self-investigator` and isn't in the test's `GRAFANA_ONLY` dict. That dict holds `AlertmanagerUnreachable`, `HighRequestLatency`, `AppDown` (every `tier="app"` target has its own routed `*Down` alert) and `RoutineAutoEnded` (the force-end is the designed recovery for an ignored routine step, not a fault);
- a heartbeat receiver (`HEARTBEAT_ONLY`: the dead-man's switch gets `Watchdog` and nothing else) gets anything else;
- a route matches on a label that not every rule sets statically (the test can't judge runtime labels);
- a route names an undefined receiver;
- a route or inhibit matcher names an alert that no rule defines (a typo there silently routes nothing).

Inhibit rules and time intervals aren't modelled. `python3 orchestrator/tests/test_alert_routing.py` prints every alert with its receivers.

The 2026-10-27 audit found seven rules on `null`. They now route to `pushover-quiet` in two lists of their own (the TTS alerts added with the move off Helios joined them):
- `RuleEvaluationFailing`, `TTSDown`, `STTDown`, `TTSSynthesisFailing`, `JupiterGpuDriverBroken`, `HighErrorRate`, `HighToolErrorRate`, `HighGPUTemp`: default 4h repeat.
- `DiskSpaceLow`, `HighVRAMUsage`, `HeliosBrainGPUUnmatched`, `TTSGPUMemoryLow`, `TTSGPUUnmonitored` and `NvidiaModuleMissing`: standing conditions, so once a day.
- `NvidiaModuleCheckStale` sits in the quiet list with the other host-check heartbeats (`StaleMountCheckNotRunning`).

Changes to those rules:
- `DiskSpaceLow` covers `/` on every node plus Jupiter's three USB disks (`/mnt/logging`, `/mnt/documents`, `/mnt/media`). A full `/mnt/logging` stops Prometheus and Loki writing.
- `STTDown` carries `and on() up{job="node-exporter", node="helios"} == 1`, so a sleeping Helios is silent. Unguarded the Helios voice probes read "down" for ~8,300 min in 30 days; guarded, ~2 min. `TTSDown` is gated per probe on its own box: `probe_success{service=~"tts|tts-voxcpm"} == 0 and on(node) up{job="node-exporter"} == 1`, matched on the probe's `node` label. The live `tts-voxcpm` probe is `node="jupiter"`, so it counts whenever Jupiter is up; moving a TTS server between boxes only moves its probe.
- `HighErrorRate` was rewritten. The old ratio divided `{mode,error_type}` by `{mode}` without `sum()`, so it could never match. It now fires on ≥2 chat turns that failed in the primary brain within 1h, when those are also >10 % of turns. Left out: `model_unavailable` (brain asleep) and `fallback_failed` (the same turn's retry). The fixed `error_type` series are created at 0 in `metrics.py`, so the first failure after a restart counts.
- `HighToolErrorRate` is per tool: >20 % of a tool's calls in 1h and ≥2 failures. Each tool's series are created at 0 by `tool_registry.register_tool`. An inhibit mutes it for `search_memory` / `update_memory` while `EmbeddingModelBroken` or `EmbeddingErrors` fires. An exception a handler doesn't catch logs `[TOOL] Error executing <tool>: <ExceptionClass>` (Loki label `error_type` = the class; a `TransientError` logs `[TOOL] Transient error in <tool> (<service>): <ExceptionClass>` with `error_type="transient"`), never the exception's text, which can quote the user's words: read the handler to find the raise.
- `HighVRAMUsage` fires below 1 GiB free on the brain's card only: the Helios GPU whose `nvidia_smi_gpu_info` name matches `RTX 5090` (joined `on(uuid)`; no UUID in the repo). It was a `> 0.95` ratio, which GPU1 sat 11 MiB under. Since 2026-12-08 the brain sits on the RTX 5090 alone (~7 GiB free) and GPU1 runs ComfyUI for `make_media`, which fills it during a render on purpose. `HeliosBrainGPUUnmatched` (quiet, 24h repeat) fires when Helios reports GPUs but none named like an RTX 5090 (a card swap or a renamed driver string), because then `HighVRAMUsage` and the `BrainOnCPU` suppression match nothing. On a two-GPU rollback brain the alert watches only the 5090's share. Jupiter's voice 5080 has `TTSGPUMemoryLow` instead (TTS on Jupiter below); its experiment 5080 is filled on purpose and has no memory alert.
- The new `RuleEvaluationFailing` (group `prometheus_self`) fires on >3 failed evaluations in one rule group in 15m, for 15m. A rule that errors at runtime otherwise never fires, and nothing says so. Prometheus only: Loki isn't scraped, so a failing Loki ruler rule is still invisible.

**`self-investigator` receiver (optional):** the first route copies `HeliosHardwareFault`, `ChatStreamTruncating`, `EmptyRepliesReachingUsers`, `ToolCallsSilentlyDropped`, `EmbeddingErrors`, `AutoLearnFailing`, `SchedulerJobsMissed`, `HeliosLogsSilent` (`continue: true`, so their Pushover route still fires) to a webhook at `http://${NODE_JUPITER_IP}:${SERVICE_ORCHESTRATOR_PORT}/api/self_audit/alert` — the orchestrator's read-only investigator (`jess-features/F-014-self-audit.md`). Bearer from `credentials_file: /etc/alertmanager/self_audit_webhook_token`; the orchestrator accepts that token on that path only. `generate-configs.sh` keeps the `BEGIN/END self-investigator` blocks and writes `alertmanager/self_audit_webhook_token` (644, gitignored, truncated in place) **only when `.env` has `SELF_AUDIT_WEBHOOK_TOKEN` ≥ 24 chars AND `SELF_AUDIT_INVESTIGATE=true`**; otherwise it strips both blocks (every delivery would be a 401/409 that Alertmanager re-sends each group interval). Keep the matcher in sync with `ALERT_TRIGGERS` in `orchestrator/routes_self_audit.py`. Outcomes: `bgw_self_audit_alert_trigger_total{result}`. With the Claude investigator on, an alert run uses Claude only while the month's estimated spend is under 75 % of `SELF_AUDIT_CLAUDE_MONTHLY_USD`, and it counts toward the 8 paid runs a day (see Self-audit investigator on Claude below).

`EmbeddingModelBroken` (`bgw_embedding_healthy == 0` for 5m, set by the orchestrator's startup embedding self-test) pages because a broken embedding model silently takes out all memory (search, RAG context, palace writes, auto_learn) — it went unnoticed for ~12 days in Oct 2026. Startup-only signal; its runtime twin `EmbeddingErrors` (quiet, `sum(increase(bgw_embedding_errors_total[1h])) >= 3`, `keep_firing_for: 2h`) catches failures that start after boot. `AutoLearnFailing` (quiet) fires on ≥3 non-empty `bgw_auto_learn_errors_total` in 24h with no successful `bgw_auto_learn_runs_total` run. **Inhibit rules** (`inhibit_rules` in `alertmanager.yml.template`) so one embedding outage sends one notice: `EmbeddingModelBroken` mutes `EmbeddingErrors` + `AutoLearnFailing`; `EmbeddingErrors` mutes `AutoLearnFailing`; either one mutes `HighToolErrorRate{tool=~"search_memory|update_memory"}`. See `docs/MEMPALACE.md` → Embedding model + Auto-learn.

Port 9093 binds to **127.0.0.1 only** — the API is unauthenticated (anyone reaching it can create silences or inject fake pushes), so the loopback bind is the exposure control. The web UI is NOT reachable from LAN/tailnet; Prometheus/Grafana reach it in-network as `alertmanager:9093` (a Grafana Alertmanager datasource is the planned single-pane view — see ROADMAP). Inspect from Jupiter:

```bash
curl -s localhost:9093/api/v2/status | jq .
docker exec alertmanager amtool alert query      # active alerts
docker exec alertmanager amtool silence query    # active silences
```

`AlertmanagerUnreachable` in `alert-rules.yml` fires when Prometheus loses its Alertmanager. It is dashboard-only by design, because routing it through Alertmanager would be circular. The page for that case comes from off-box, via the dead-man's switch below.

## Dead-man's switch (off-box, Saturn)

Every alert above is evaluated and delivered **on Jupiter**, so a whole-box or whole-Docker outage pages nobody. On 2026-10-26 dockerd crashed and Prometheus + Alertmanager stayed down for 2.5 h without a page (Docker `live-restore` is on since then, but a freeze, a power loss or another daemon failure would still be silent). The switch is an outside observer on Saturn. Code, unit and step-by-step install: [`deadman/README.md`](deadman/README.md).

**Status:** not installed on Saturn yet. Installing it is a manual owner step; CI never deploys anything to Saturn.

**How it works.**

- **The heartbeat.** `Watchdog` (group `jupiter_deadman` in `alert-rules.yml`) fires as long as Jupiter can actually page you. It needs a Prometheus self-scrape sample younger than 3 min, so it stops when ingestion dies (a full `/mnt/logging`, a wedged scrape loop, which would otherwise silence every `up == 0` rule). It also stops while Jupiter's own Pushover deliveries keep failing: more than 2 failed in 30 min of `alertmanager_notifications_failed_total{integration="pushover"}`, from the `alertmanager` scrape job.
- **The route.** The first Alertmanager route sends it to receiver `deadman` (`group_interval` and `repeat_interval` 1m, which works out to about one POST every 2 min; no `continue`). That is a webhook to `http://${DEADMAN_HOST}:${DEADMAN_PORT}/heartbeat` (default `NODE_SATURN_IP:9466`) with a bearer from `credentials_file: /etc/alertmanager/deadman_webhook_token`.
- **The receiver.** On Saturn, `jupiter-deadman.service` (stdlib Python under systemd, deliberately not Docker) drops every connection that isn't from Jupiter's address or loopback at accept time (`DEADMAN_ALLOW_FROM`, default Jupiter). It then checks the bearer before reading the body, and that the body is a firing `Watchdog`. Connections are capped at 4, with a 15 s total deadline each.
- **The page.** No heartbeat for 10 min (`DEADMAN_HEARTBEAT_MAX_AGE_SECONDS`) → **one priority-1 Pushover page** from Saturn's own Pushover app, re-sent every 4 h while it lasts, plus a priority-0 "heartbeat is back" when it resumes. The last heartbeat and the alert state are saved in `/var/lib/jupiter-deadman`, so a restart mid-outage neither resets the clock nor pages twice; a start-up grace of 3 min stops a restart after planned downtime from paging.
- **The diagnosis.** Each minute Saturn also probes Jupiter (orchestrator `/health`, HA `:8123/manifest.json`, `tcp :22`, one total deadline per probe), and the page says what answered: box unreachable / host up but containers down / services up so only monitoring or its Pushover path is broken. Probes never page on their own (while heartbeats flow, the in-stack alerts own per-service paging), and a broken probe can't block a page.

**Detection time.** About 8-12 min for a dead box, Docker or Alertmanager: the page goes out 10-11 min after the last heartbeat, which lands up to 2 min before the failure. Up to about 16 min when only Prometheus dies, because each alert Prometheus sends stays firing in Alertmanager for 4 min (its `endsAt`), so heartbeats continue that long.

**Why this design.** Three options were weighed:

- A Watchdog sent to a hosted heartbeat service (healthchecks.io and similar) is the simplest, but it is a cloud dependency, and the owner is moving off those.
- A Saturn-only prober can't see Alertmanager or Prometheus: both are loopback-only on Jupiter.
- The Watchdog heartbeat tests the whole alert path end to end. The Saturn probes add the "what is down" detail.

**What it catches.**

- Jupiter frozen, powered off or off the network.
- dockerd or all containers down.
- The monitoring stack down: Prometheus crash-looping after `/mnt/logging` drops (the gap `LoggingMountMissing` documents), Prometheus up but not ingesting, Alertmanager stopped, `AlertmanagerUnreachable`.
- Jupiter's own Pushover delivery failing (revoked app token, bad user key, quota), once a page has actually failed.
- A broken heartbeat route or token (Saturn's journal says which).

**What it misses.**

- A whole-house power or internet outage. Saturn and the path to Pushover are down too, so only an off-site (hosted) heartbeat would catch it. That is optional and not built.
- A broken Jupiter Pushover setup is only noticed when a page fails. The heartbeat resumes 30 min after the last failure, even if the key is still bad.
- Jupiter and Saturn down at the same time.

**Watching the watcher.**

- Saturn down: `NodeDown{node="saturn"}` pages. An inhibit rule mutes the matching `DeadmanSwitchBroken`.
- The switch itself: job `jupiter-deadman` (Saturn `:9466/metrics`, `node: saturn`) feeds `DeadmanSwitchBroken` (quiet, `for: 30m`). It fires when the scrape is down, the checker hasn't run for 5 min, or `DEADMAN_DRY_RUN` was left on.
- Metrics: `jupiter_deadman_last_heartbeat_timestamp_seconds`, `jupiter_deadman_last_check_timestamp_seconds` (the checker-stale test), `jupiter_deadman_alerting`, `jupiter_deadman_probe_up{probe}`, `jupiter_deadman_heartbeats_total{result}` (`forbidden` = dropped at accept), `jupiter_deadman_notifications_total{kind,result}`, `jupiter_deadman_dry_run`.

**Gate.** The `deadman` route + receiver and the `jupiter-deadman` scrape job sit in `# BEGIN deadman` / `# END deadman` blocks. `scripts/generate-configs.sh` keeps them, and writes the token file (`alertmanager/deadman_webhook_token`, 644, gitignored, truncated in place), only when `.env` has `DEADMAN_WEBHOOK_TOKEN` ≥ 24 chars. Otherwise it strips them and empties the token file, and `Watchdog` falls through to `null`. Unpaired BEGIN/END markers fail the render instead of silently deleting the rest of a file. Merging this changes nothing live except the new `alertmanager` scrape job, until the owner installs Saturn (in dry-run) and sets the token. CI never deploys anything to Saturn.

**Runbook: paged "Jupiter dead-man: no heartbeat for N min".** Read the diagnosis line, then:

1. **"reaches nothing on Jupiter"**: the box is frozen, off, or off the network. Check the power, the console, and the switch port, then reboot. Everything Jupiter-side was down, so expect every alert to re-fire and resolve as it comes back.
2. **"host answers but its services don't"**: Docker is down (the 2026-10-26 case). `ssh labadmin@10.0.0.248`, `systemctl status docker`, then `docker ps -a --filter status=exited --format '{{.Names}}\t{{.Status}}'`. Start only what exited during the outage: some containers are stopped on purpose, e.g. `nebula-sync`, so never blanket-start everything. The order that worked on 2026-10-26: redis, the Paperless DB + redis, then loki, prometheus, alertmanager, blackbox-exporter, then the rest. Then `journalctl -u docker --since -3h` for the cause.
3. **"services answer"**: only monitoring or its delivery is broken. Check, in order:
   1. `docker compose -f monitoring/docker-compose.yml --env-file .env -p monitoring ps`
   2. `mount | grep /mnt/logging` (see `LoggingMountMissing`)
   3. `docker logs alertmanager --tail 100 2>&1 | grep -iE 'deadman|pushover'` (Alertmanager logs to stderr)
   4. `curl -s localhost:9093/metrics | grep 'notifications_failed_total{integration="pushover"'`

   On Saturn, `journalctl -u jupiter-deadman -n 50` shows `rejected heartbeat (unauthorized|forbidden|not_watchdog)` when the token, the source address or the route is wrong; `bad_request` (not UTF-8 JSON, no Content-Length, or nested more than 32 deep) and `too_large` (over 64 KiB) mean something other than Alertmanager is posting.

**Planned downtime.** Stop the switch on Saturn first (`sudo systemctl stop jupiter-deadman`) and start it afterwards. Never silence `Watchdog` in Alertmanager: that stops the heartbeat and pages you, by design.

**Tests.** `orchestrator/tests/test_generate_configs.py` covers the gate, the host/port override and marker pairing. `orchestrator/tests/test_jupiter_deadman.py` is host-only: `python3 -m pytest --noconftest orchestrator/tests/test_jupiter_deadman.py` (the throwaway test container skips it).

### Off-box backup alert (`JessBackupOffboxFailing`)

The five nightly backups (state, HA, Radicale calendar, Actual Budget, Grist) each write a textfile gauge `jess_<name>_backup_offbox_success` (`jess_backup_offbox_success` for the state backup): 1 if that night's rsync to Saturn worked, 0 if not. The rule fires per backup when a gauge has not read 1 at any point in the last 3 days:

```promql
max_over_time(label_replace(label_replace({__name__=~"jess_(.+_)?backup_offbox_success"}, "backup", "$1", "__name__", "jess_(.+)_backup_offbox_success"), "backup", "state", "backup", "")[3d:5m]) == 0
```

`label_replace` copies the metric name into a `backup` label (`state|ha|calendar|actual|grist`). Without it the gauges differ only by `__name__`, which alert labels drop, so the rule failed to evaluate whenever two or more backups failed together. Saturn went offline on 2026-10-29; from the 2026-10-30 nightly run every off-box copy failed, all five gauges read 0, and the rule sat in `health=err` until the 2026-11-06 fix (only Saturn's `NodeDown` page fired, and it said nothing about backups). The 3-day window is in the query (a subquery), not in `for:` (`for: 1h`), so a Prometheus restart (or an edit that changes the rule's labels) does not restart a 3-day clock, and an alert fires as soon as the failure is 3 days old. Edges, all early or extra quiet notices, never silence: a gauge that has never read 1 in the stored data (a new backup whose first copy fails, Prometheus data loss, an ingestion gap that swallowed the only good night) fires after the 1h `for`, and a gauge that disappears while reading 0 keeps firing for up to 3 days. Never name a gauge `jess_state_backup_offbox_success`: it would collide with the state backup's `backup="state"` and make the rule error again. A new `jess_<name>_backup_offbox_success` gauge is covered automatically. Quiet tier (`pushover-quiet`, default 4h repeat). If all five fire together, Saturn is down or off the tailnet (`tailscale status | grep saturn`). Per-backup scripts and logs: `docs/BACKUP.md`.

### Rule-evaluation failures (`RuleEvaluationFailing`)

`sum by (rule_group) (increase(prometheus_rule_evaluation_failures_total{job="prometheus"}[15m])) > 3` for 15m, own group `prometheus_self`, quiet tier. A rule whose evaluation errors never fires, and nothing else reports it: the rest of its group keeps evaluating, and promtool / `reload-monitoring.sh` only catch rules that fail to load. A broken rule fails on every evaluation (15+ times in 15 min at 15–60 s intervals), so it fires within ~20 min, and resolves within ~15 min of the fix. `> 3` ignores a one-off query timeout (or an evaluation cut short by a reload). A rule that fails less often than about once every 4 minutes is missed. On the deploy that adds this rule the off-box fix lands in the same reload: the `brain_gateway_deadmans` failures drop to ≤ 3 about 11 min later, before the 15m `for`, so it does not notify. Covers Prometheus rules only, not the Loki ruler alerts (Loki is not scraped). Same rule as in PR #160 (byte-identical, so the two merge into one). To find the broken rule:

```bash
curl -s localhost:9090/api/v1/rules | jq '.data.groups[].rules[] | select(.health=="err") | {name, lastError}'
```

`vector contains metrics with the same labelset after applying alert labels` means the expression returns series that differ only by metric name. Copy the name into a label with `label_replace`, as `JessBackupOffboxFailing` does.

## Prometheus Targets

Configured in `prometheus/prometheus.yml.template`. After editing, render + reload (see Rendered Configs above) — or just merge to main and let CI do it.

- **`alertmanager`** (`alertmanager:9093`, same network) and **`jupiter-deadman`** (Saturn `:9466`, only rendered with `DEADMAN_WEBHOOK_TOKEN`): feed the `Watchdog` heartbeat and `DeadmanSwitchBroken`. See Dead-man's switch above.
- **`llama-primary`** (added 2026-10-02): scrapes the primary brain's `llama-server --metrics` endpoint at `10.0.0.195:8080/metrics` every 30 s. With the brain on `--api-key-file` (2026-10-27) `/metrics` needs the key: Bearer from `credentials_file: /etc/prometheus/llama_api_key` (see Rendered Configs), `follow_redirects: false` so nothing at that address can bounce the key elsewhere. The blackbox probe (`service=llama-primary`) hits `http://<helios>:8080/health` (was `/v1/models`, which 401s with a key): 503 while loading, 200 when ready, the one unauthenticated path. Scrape down while that probe is up → `BrainMetricsScrapeRejected` (Helios Health Alerts). Useful series: `llamacpp:requests_deferred` / `llamacpp:requests_processing` (the `--parallel 1` queue — the one failure mode the llama.cpp cutover introduced), the spec-decode draft/accepted counters (MTP acceptance), `llamacpp:prompt_tokens_cached_total` vs `llamacpp:prompt_tokens_total` (this build does not export `kv_cache_usage_ratio`). Helios is power-tiered and asleep most of the day, so this target is down by design most of the time — dashboard signal only, no target-down alert (same posture as the Helios node-exporter / gpu-exporter targets). Grafana row **"Brain Server (llama-server)"** (`brain_gateway_sre.py`, after "LLM Performance"): prompt-cache hit ratio = cached / (cached + `prompt_tokens_total`) over 1h — this build's `prompt_tokens_total` excludes cache hits; typical ~0.8 with chat, ~0.5 when background-heavy (27B-era figures; not yet re-baselined on Flash-Next); decode + prefill tok/s over busy time (15m); MTP draft acceptance overall + per position; "Brain Queue (llama-server)" (moved from the Pantry row). Panels on this row use `span_nulls=False` (`panels.timeseries()` param, default True) so lines don't bridge Helios sleep.
- **`blackbox-http10`** (added 2026-10-14): probes `http://radicale:5232/.web/` with the `http_2xx_http10` blackbox module (Radicale answers HTTP/1.0, which the default `http_2xx` module rejects); labels `service=radicale`, `tier=app`. Drives `RadicaleDown` (quiet). The calendar backup has its own paging `JessCalendarBackupStale` alert (textfile metrics `jess_calendar_backup_{success_timestamp_seconds,offbox_success,items}`). See `docs/CALENDAR.md`.
- **Frontend** blackbox probe (`service=frontend`, no `tier` label so `AppDown` doesn't double up; `http://brain-frontend:3001/login` over `frontend-probe-net` — `/login` is public and app-rendered): drives `FrontendDown` (quiet `pushover-quiet`, warning, 5m). Does NOT cover the Tailscale Serve hop or the publish address. "no such host" in a debug probe = blackbox-exporter is off `frontend-probe-net` → `docker compose --env-file ../.env up -d blackbox-exporter` from `monitoring/`.
- **Actual Budget** blackbox probe (`service=actual`, `http://actual-budget:5006/health` over `monitoring-net`): drives `ActualDown` (quiet, 5m). The Actual backup has its own paging `JessActualBackupStale` (textfile metrics `jess_actual_backup_{success_timestamp_seconds,offbox_success,files}`). See `docs/BACKUP.md` → Actual Budget.
- **Grist** blackbox probe (`service=grist`, `tier=app`, `http://grist:8484/status` over `grist-probe-net` — `/status` is unauthenticated and content-free): drives `GristDown` (quiet `pushover-quiet`, warning, 5m). The Grist backup has its own paging `JessGristBackupStale` (>36h, textfile metrics `jess_grist_backup_{success_timestamp_seconds,offbox_success,docs}`). "no such host" in a debug probe = blackbox-exporter is off `grist-probe-net` → `docker compose --env-file ../.env up -d blackbox-exporter` from `monitoring/`. Grist logs are not shipped to Loki. See `docs/SPREADSHEETS.md`.
- **Budget sync (Actual, orchestrator metrics):** `bgw_budget_sync_total{result=ok|error|busy|refused}`, `bgw_budget_sync_last_success_timestamp_seconds`, `bgw_budget_sync_degraded_total{reason}` + 0/1 gauge `bgw_budget_sync_degraded_state{reason}` (set by every applied or refused sync; fetch errors / busy leave it as it was). `BudgetSyncFailing` (quiet, every attempt in 6h failed) — a `last_error` saying "cannot confine actualpy's SQLite connections" means the installed actualpy changed how it opens SQLite: re-check `_confine_actualpy` in `orchestrator/actual_client.py` and run `tests/test_actual_sqlite_confinement.py`, never bypass it. `BudgetSyncDegraded` (quiet, warning, `max by (reason) (bgw_budget_sync_degraded_state) > 0` for 2h, 24h repeat — `refused` is not `error`, so `BudgetSyncFailing` stays silent for it; resolves on the first clean sync), per reason: **`mass_delete`** — every sync is refused (would remove ≥ 20 and > 50 % of the window's synced rows), Quest Board frozen at the last good sync; check `GET /api/finance/sync/status` (`last_error`) and the budget in Actual (right `ACTUAL_BUDGET_FILE`? account moved off-budget?); if the deletion is real, `POST /api/finance/sync/accept-deletions` once (keeps older months + surviving overrides; `/sync/reset` does not). **`month_stats_failed`** — actualpy could not evaluate this month's budget (often an actual-server version the pinned actualpy can't read): category figures 0, health bar not refreshed; Loki `{container="brain-orchestrator"} |= "Could not evaluate"`. **`fun_money_missing`** — `ACTUAL_FUN_MONEY_CATEGORY` matches no visible spending category with figures this month (renamed/hidden in Actual?) — fix the category or the env var (see `docs/ENV_VARS.md` for the empty-value compose caveat). Grafana row **"Budget Sync (Actual)"** (`brain_gateway_sre.py`): sync age, outcomes (/h, incl. `refused`), "Budget Sync Degraded (/h)" by reason; the `[ACTUAL]` logs panel is its own full-width row below.
- **Paperless-ngx** blackbox probe (`service=paperless`, `tier=app`, `http://${NODE_JUPITER_IP}:8777/accounts/login/` — Paperless runs in its own compose project at `/opt/paperless`, not on `gateway-net`/`monitoring-net`, so it is probed over the LAN publish; `/` and `/api/` 302, the login page answers 200): drives `PaperlessDown` (quiet, 5m). Runbook: check `/mnt/documents` is mounted first (it holds Paperless media + Postgres; see `DocumentsMountMissing`), then `cd /opt/paperless && docker compose up -d`. Added after Paperless sat stopped 2026-07-24 → 2026-10-21 unnoticed. Limits: the login page renders without touching Postgres, so a broken `paperless-db` (the 2026-07 failure mode) still probes green — only `bgw_paperless_read_total`/`bgw_paperless_upload_total` errors show that; and if Paperless is ever rebound to loopback, join it to `monitoring-net` and probe by container name (like Actual) or this fires falsely.
- **Calendar sources (orchestrator metrics, PR #83 — not deployed):** `CalendarSourceFailing` (quiet; replaces the dead Google-only `CalendarPollingFailed`) fires when `bgw_calendar_source_fetch_total{source=~"caldav|google",result=~"error|timeout"}` increases >6 in 1h for 15m — catches what the probe can't (401 after a password change, REPORT errors). `ExchangeCalendarSyncStale` (deadmans group, quiet, daily repeat) fires when `bgw_phone_calendar_last_sync_timestamp_seconds` is >26h old (+30m `for`); silent while 0 (work Shortcut never synced, or only the retired legacy push). Grafana row **"Calendar Sources"** (`brain_gateway_sre.py`): reads by source/result, success ratio, read latency p95, work-sync age, iPhone push rejections by reason, writes by target/result, Radicale probe. The older Google-era panels are renamed "Calendar tools: check/create …".
- **`tts-voxcpm`** blackbox probe: `http://host.docker.internal:8004/health`, labels `service=tts-voxcpm`, `node=jupiter` (VoxCPM2 on a Jupiter RTX 5080, `tts/voxcpm-tts-jupiter.service`; `/health` 503s when no voice is usable). The server binds Docker's bridge gateway (172.17.0.1) and admits Docker networks only; blackbox reaches it through its `extra_hosts: host.docker.internal:host-gateway` entry (`monitoring/docker-compose.yml`). Alerts: TTS on Jupiter below. `TTSDown` matches `probe_success{service=~"tts|tts-voxcpm"}`, but since 2026-10-24 only `tts-voxcpm` (the live voice) is probed: the Qwen3-TTS :8002 rollback (`service=tts`) is disabled and its probe target is commented out in `prometheus/prometheus.yml.template` — restore it if `qwen-tts` is re-enabled. Port hardcoded (no `SERVICE_*` template var). See `docs/VOICE_AND_TTS.md` → VoxCPM2 TTS server.
- **Scheduler missed jobs (orchestrator metrics):** the scheduler-wide `job_defaults` in `orchestrator/shared.py` are `misfire_grace_time=300`, `coalesce=True`. A job whose fire time passes during an event-loop stall longer than 300 s is dropped, not delayed. One-shot date jobs (reminders, focus-break delivery, `dnd_auto_unmute`) have no next occurrence and no runtime recovery, so a miss is a permanently lost action. `_on_job_missed` (`orchestrator.py`, added with `scheduler.add_listener(..., EVENT_JOB_MISSED)` right before `scheduler.start()`, so no early miss goes uncounted) logs `[SCHEDULER] Job MISSED ...` at ERROR and bumps `bgw_scheduler_jobs_missed_total{job_family}`. `metrics.scheduler_job_family()` keeps the label bounded: `reminder|focus|routine|auto_learn|interrupt|ambient` for dynamic ids, `cron:<id>` for fixed ids. `SchedulerJobsMissed` (group `brain_gateway_deadmans`, warning, any increase in 15m, `for: 2m`) **pages** (`pushover`) and is a `self-investigator` trigger. Grafana row "Background Jobs" (`brain_gateway_sre.py`). Tests: `orchestrator/tests/test_scheduler_missed_jobs.py`.
- **Vacation mode + held-back announcements (`vacation_mode.py`, `reminder_manager._announce_voice`):** gauge `bgw_vacation_mode` is 1 while vacation mode keeps Jess off the house speakers (set at startup and on every switch). `bgw_announcement_suppressed_total{type,reason}` counts announcements held back on purpose (`type` here, in `bgw_tts_announcements_total` and in `bgw_announcement_fallback_total` is the base type: `routine_event` counts as `routine`, while `announcement_history` and the `[DND]` / `[VACATION]` log lines keep the exact type, so search Loki with `|= "routine"`) (`reason`: `vacation_mode` | `dnd_active` | `voice_session_active`; never failures, so no alert). A satellite turn ended by vacation mode is `bgw_satellite_turn_total{result="vacation"}`. No alert: the state is the owner's choice, and the switch is on the dashboard (Settings → Vacation Mode).
- **Dashboard inbox + Web Push:** `WebPushFailing` (quiet `pushover-quiet`, warning, `for: 30m`) fires when `bgw_webpush_send_total` shows failures (`auth|http_4xx|http_5xx|timeout|redirect|error`) and no `ok` in 6h — Web Push counts as phone delivery while a device is recently healthy, so a rejecting push service would mark reminders delivered into the void. `result=auth` = VAPID key (`WEBPUSH_KEY_PATH`) changed → re-enable on each device. Silent when nothing was sent. Grafana row **"Dashboard Inbox & Web Push"** (`brain_gateway_sre.py`): devices (`bgw_webpush_subscriptions`), cards added by kind, cards resolved by via/resolution (cards climbing with no `dashboard` resolutions = nobody sees the tray), sends by result; web push ok/fail lines also in the Push Channels panels.
- **Movement from the phone (`selfcare_manager.py`, F-008, default off — `MOVEMENT_STEPS_ENTITY` / `MOVEMENT_STAND_ENTITY`):** every 15-min selfcare check reads the HA iPhone app's Apple Health sensors; walking resets the movement nudge's sitting clock. Metrics: `bgw_movement_health_read_total{kind=steps|stand,result=ok|unavailable|bad_value|not_found|http_error|unreachable}`, `bgw_movement_auto_detected_total{source}` (counted only when the clock actually moved), `bgw_movement_health_last_update_timestamp_seconds{kind}` (the phone's last report: HA `last_reported`, else `last_updated`, else `last_changed`; a future value is ignored); series pre-created at 0 for the configured kinds. `MovementSensorFailing` (`brain_gateway_informational`, info, `for: 30m`, own `pushover-quiet` route, 24h repeat) fires when a configured sensor has had non-ok reads and no ok read in 6h; resolves on the next ok read. HA serves the last known state while the phone sleeps, so an ok read at 3 am is normal — this is not a staleness alert; HA down for 6h fires it too. Runbook: split by `result` in Grafana. `not_found` = the entity id no longer exists in HA (a new phone or an app re-install renames it); `unavailable` = the sensor is off in the HA iPhone app or Health access was revoked; `http_error`/`unreachable` = HA down or `HA_TOKEN` rejected; `bad_value` = not a plausible number. Fix Jupiter `.env` (or the app), then `docker compose up -d --force-recreate orchestrator`; `docker logs brain-orchestrator 2>&1 | grep Movement` (logs carry the kind and result only, never values or entity ids). A stale age panel by day with ok reads = the app stopped reporting (open it, check Background App Refresh); Jess is back on the plain sitting timer until it reports again. Grafana row **"Movement From the Phone"** (`brain_gateway_sre.py`, after Sleep Wind-Down): Phone Steps Sensor Age (orange at 3 h; can grow overnight), Sensor Reads (/hour) by kind/result, Movement Detected (/day) by source. Setup + known limits: `jess-features/F-008-selfcare-nudges.md` → Movement seen by the phone.
- **Web search (SearXNG):** blackbox-http target `http://searxng:8080/healthz` over `searxng-probe-net` (`service=searxng`, no `tier` label so `AppDown` doesn't double up; not templated). `/healthz` is a fixed "OK" route that sends nothing upstream — **never probe `/search`** (bursts of real searches get the upstream engines suspended). The host port (`SEARXNG_PORT`, default 8090) publishes on `127.0.0.1` only since 2026-10-25 (no auth, limiter off, ufw inactive), so the browser UI answers on Jupiter only; `sudo tailscale serve --bg --https=8091 http://127.0.0.1:8090` would put it on the tailnet (still no auth) — **not set up on Jupiter**, and a green probe doesn't cover a Serve hop. `server.secret_key` comes from `SEARXNG_SECRET` in `.env` (`docs/ENV_VARS.md` → Web search); without it searxng restart-loops with `server.secret_key is not changed` in `docker logs searxng`. Image digest-pinned, container non-root / read-only / no caps. SearXNG logs are not shipped to Loki (its warnings log upstream request URLs carrying the search text — don't add it to the promtail keep-regex). CI deploy: a `searxng/` or `docker-compose.yml` change fails the job before anything is rebuilt if `.env` lacks `SEARXNG_SECRET`, then runs `docker compose up -d searxng` (`--force-recreate` only when `searxng/` changed — `settings.yml` is a single-file mount; a recreate also resets engine suspensions) after the orchestrator step and before the monitoring step, and waits ≤60 s for `/healthz` on the host port; on failure it prints container state only, never the logs (CI logs are public). The same step then GETs `$SEARXNG_URL/healthz` from inside brain-orchestrator and checks runtime network membership (searxng on exactly `searxng-net` + `searxng-probe-net`, only brain-orchestrator + searxng on `searxng-net`, at most blackbox-exporter beside searxng on the probe net); either failure fails the deploy. "no such host" in a debug probe = blackbox-exporter is off `searxng-probe-net` → `docker compose --env-file ../.env up -d --force-recreate blackbox-exporter` from `monitoring/`. Drives `SearXNGDown` (`app_server` group, `probe_success{service="searxng"} == 0` for 10m, warning, quiet `pushover-quiet`). `SearXNGDown` green but searches failing with `[WEB_SEARCH] SearXNG error: ConnectError` in `docker logs brain-orchestrator` = the orchestrator is off `searxng-net` (recovery: `searxng-net` above) — the probe goes over `searxng-probe-net` and can't see that. `/healthz` stays 200 while every engine is suspended — that case is `WebSearchFailing` (`brain_gateway_informational`, warning, `for: 15m`): `empty|error|timeout` > 50% of `bgw_web_search_total` over 6h AND > 2.5 failures (i.e. 3+; `increase()` extrapolates, so exactly 2 reads ~2.003); silent when nobody searches, clears up to 6h after recovery; own `pushover-quiet` route with `repeat_interval: 24h`. Failures reach the model as text, so `bgw_tool_call_errors_total{tool="web_search"}` never rises — `bgw_web_search_total{result,voice}` (`ok|no_results|empty|error|timeout`, pre-seeded; `no_results` = every engine answered, not a failure) is the only failure signal. `bgw_web_search_engine_unresponsive_total{engine,reason}` (from SearXNG's `unresponsive_engines`; reason `suspended|timeout|captcha|access_denied|too_many_requests|other`; ≤40 engine names, else `other`) is not pre-seeded, so `increase()` misses the first report per engine after an orchestrator restart. `bgw_web_search_results_count` records 0 on no results. Grafana row "Vision + Web Search + TTS" (`brain_gateway_sre.py`): "Web Search Rate + Latency" split by result; "SearXNG Engines Unresponsive (6h)". Outcome semantics + deadlines: `TECHNICAL_REFERENCE.md` → web_search.
- **Voice latency + TTFT:** `bgw_voice_pipeline_seconds{path}` — `streamed` (dashboard mic / call mode, real streaming) is observed when the SSE stream ends, timed from the request start, so it includes every tool round (before 2026-10-25 it was recorded when the StreamingResponse was returned, before the loop ran — 40 of 41 observations ≤0.5 s, slow search turns invisible); a call hung up mid-reply records the shorter time. `buffered` (HA Assist and other `stream=false` clients, fast path, `REAL_STREAMING_ENABLED=false`) is the whole wait in silence. The "Voice Pipeline" row's p95 line is split by `path`. `bgw_chat_ttft_seconds{voice}` (`true` = streamed voice turns; HA Assist never streams) adds a "p95 voice" line to the Chat TTFT panel ("Request Flow" row) — the first spoken word also waits for a whole sentence + TTS. Whole-turn latency (voice or not): next bullet.
- **Chat turn latency + active requests:** `bgw_request_duration_seconds{mode}` is the whole turn, tool rounds included. A real-streamed turn (dashboard chat, `REAL_STREAMING_ENABLED`) is observed when its SSE stream ends, timed from the request start, and counts in `bgw_active_requests` until then (before 2026-10-25 both were recorded when the StreamingResponse was returned, before the loop ran — most streamed turns read ≤0.25 s, so `HighRequestLatency` and the latency/active-request panels effectively saw only HA Assist / Telegram). A client that hangs up mid-reply records the shorter time; one gone before the stream starts records nothing, so `_count` can sit slightly under `bgw_requests_total`. Buffered paths (HA Assist, Telegram, `stream=false`, fast path, fallback, brain-asleep) are unchanged. Buckets `0.1, 0.25, 0.5, 1, 2, 3, 5, 7.5, 10, 13, 17, 22, 30, 45, 60, 120, 300` (finer between 2 and 30 s since 2026-10-25; 10 and 30 stay edges). `HighRequestLatency` (`brain_gateway_critical` group, warning): p95 > 30 s for 10m, unchanged — normal turns sit well under it (whole-turn p95 ~10 s rebuilt from logs, slowest 13 s); no `streaming` label (`bgw_chat_ttft_seconds` separates the wait for the first word). It is in **no Alertmanager route**, so it notifies nobody (Prometheus / Grafana only). Panels: "Request Latency (p50 / p95 / p99) by Mode" + "Active Requests + Tool Loop Rounds" ("Request Flow" row, `brain_gateway_sre.py`); Jess-at-a-glance "p95 Latency" stat uses `CHAT_TURN_LATENCY_THRESHOLDS_S` (`panels.py`: green / 10 s yellow / 30 s red; was 1 / 5 / 15 s). The gauge counts chat turns only — not auto_learn, photo scans or the meal planner — so the self-investigator's slot-idle check also reads `llamacpp:requests_processing`.
- **Chat stream truncation:** `ChatStreamTruncating` (warning, `for: 2m`, quiet `pushover-quiet`) fires on any `bgw_chat_stream_outcome_total{outcome="died_mid_emission"}` in 1 h: a real-streamed answer died after it started, so the user got a silently truncated reply. Check `systemctl status llama-server-primary` / `journalctl -u llama-server-primary` on Helios and `[UNIFIED] Stream died mid-answer` in Loki. Other `outcome` values are degradations that still answered (`not_stream_capable`, `pre_emission_retry`, `loop_failed_fallback`) or failed (`loop_failed_error`). See `TECHNICAL_REFERENCE.md` → Real Streaming.
- **Photo analysis (vision):** `VisionRequestsFailing` (warning, `for: 5m`, quiet `pushover-quiet`) fires on ≥ 2 `bgw_vision_requests_total{status=~"http_error|empty|error"}` in 1 h (`> 1.5`: `increase()` extrapolates). `analyze_image` and the photo routes return failures as text, so the tool and chat error alerts never see them. `http_error` = the brain answered 4xx/5xx: right after a brain change, a chat template rejecting Jess's thinking kwargs (Qwen4's 500s on a bare `enable_thinking=false`; `llm_backend.thinking_off_kwargs()` is the fix). `empty` = no text back. `connect_error` / `timeout` / `skipped_unreachable` are left out (Helios asleep or busy). The statuses are pre-created in `metrics.py`, so the first failure after a restart counts. Grafana: Vision Requests by Status.
- **Research helper (`look_it_up`, `research_helper.py`, default off):** `ResearchHelperFailing` (quiet, warning, `for: 30m`) fires on ≥3 failed lookups (`bgw_research_lookups_total{result=~"brain_error|error|timeout|no_answer"}`) in 24h with no answered one (`ok|retry_ok|budget`); `timeout`/`brain_error` = Helios slow or busy. `ResearchSourceFailing` (quiet, warning, `for: 30m`, per `tool`) fires on ≥5 `error|timeout` source calls in 24h with no `ok` — `library_docs` = Context7 (an "unavailable" answer = its API changed), `web_search` = local SearXNG, `read_page` = outbound HTTPS from Jupiter. Both silent when unused. Grafana row **"Research Helper (look_it_up)"** (`brain_gateway_sre.py`, before Telegram Bot): lookups by result (`screened_*` = questions refused for personal/system details), duration p50/p95 (what the user waits; budget 75 s), source calls by tool/result (`not_from_results` = `read_page` refused a URL the lookup's own results didn't produce). Logs: `docker logs brain-orchestrator 2>&1 | grep '\[RESEARCH\]'`. See `TECHNICAL_REFERENCE.md` → Research Helper.
- **Pictures + videos (`make_media`, `media_maker.py`, default off):** `bgw_media_jobs_total{kind,outcome}` — `started` / `done`; a started job that failed: `timeout` (past the 20 / 60 min deadline; the box's queue is shared), `lost` (ComfyUI forgot it: restarted), `error`, `bad_file` (not a PNG / MP4, too big, malformed, slow download); `box_off` (ComfyUI on Helios, and the plug read off mid-job: someone cut Helios's power); ComfyUI didn't take it: `unreachable`, `rejected`, `rejected_models` (a model file named in `.env` is missing on the box); `waking` (ComfyUI on Helios and Helios was asleep: woken, nothing queued); refused before the box: `busy`, `no_photo` (none shared, or older than 30 min), `unsafe` (content screen, incl. a bath / bare-skin scene from a photo and a rewrite that spelled out a refused picture), `person` / `unchecked` (picture from a photo: the brain saw a person or the description names one / couldn't answer), `invalid`, `off`. `bgw_media_prompt_rewrite_total{mode=text|photo,outcome}`: the picture prompt rewrite (`ok`; `timeout`, `error`, `unusable`, `skipped` (vision can't see the photo), `discarded` (someone young in either text, or from a photo a person or a bare-skin scene in the rewrite): the original prompt ran; `refused` (screened with the original it refused: the job was refused)); no panel yet. `bgw_media_job_duration_seconds{kind}` = queue → stored (baseline on Helios's PRO 5000: picture 15–25 s, ~27 s from a photo, 5 s video ~2 min 50 s; on the Saturn 3090 rollback: picture ~1 min, video 2–11 min). `bgw_service_healthy{exported_service="comfyui"}` (in PromQL the label is `exported_service`: the scrape job's own `service` label wins) is a startup snapshot only (on Helios "down" at startup is normal: Helios sleeps). No alert (by choice: nothing pages for a picture). Grafana row **"Pictures + Videos (make_media)"** (`brain_gateway_sre.py`, after Research Helper): jobs by kind/outcome (24h), queue → stored p50/p95. Logs: `docker logs brain-orchestrator 2>&1 | grep '\[MEDIA\]'` (ids, kinds, sizes, error codes; never the prompt). Runbook: `docs/PICTURES_AND_VIDEOS.md`.
- **Songs (`make_music`, `music_maker.py`, default off):** `bgw_music_jobs_total{outcome}` — `started` / `done`; a started job that failed: `timeout` (`/release_task` past 16 min, or a later step past its own deadline), `lost` (the orchestrator restarted mid-song, or an orphan row swept by the next start), `error` (ACE-Step failed the job, or an answer Jess couldn't read), `bad_file` (not an MP3, too big, path refused, too many tags), `unreachable` / `rejected_key` (the box went away or refused the key mid-job); refused before the box: `busy`, `unsafe` (content screen), `invalid` (empty or too-long style / lyrics), `off`, and `unreachable` / `rejected_key` from the start probe (the same two labels count both cases). `bgw_music_job_duration_seconds` = tool call → stored, including waiting for the box (baseline on Saturn's 3090: 30 s of audio ~15 s, 60 s ~17 s). `bgw_service_healthy{exported_service="acestep"}` is a startup snapshot only. No alert (by choice: nothing pages for a song). Grafana row **"Songs (make_music)"** (`brain_gateway_sre.py`, after Pictures + Videos): jobs by outcome (24h), request → stored p50/p95. Logs: `docker logs brain-orchestrator 2>&1 | grep '\[MUSIC\]'` (ids, lengths, sizes, error codes and the failed step; never the style or lyrics). Runbook: `docs/MUSIC.md`.
- **`nut`** (UPS, Helios :9199): one UPS since 2026-10-21 — Goldenmate 2000VA LiFePO4 (CyberPower CP1500PFCLCD retired). Firmware exposes only status flags + battery charge/runtime (no load, no voltages), so `UPSInputVoltageOutOfRange` is gone and `UPSOverload` uses the `OVER` flag only; the UPS dashboard shows only those metrics. `UPSExporterDown` is gated on `bgw_helios_running == 1` (silent while Helios sleeps). Routing: `UPSOnBattery` + `UPSLowBattery` page; `UPSExporterDown`, `UPSReplaceBattery`, `UPSOverload` → `pushover-quiet`. Before 2026-10-21 no UPS alert was routed (all to `null`) and the exporter sat dead from 2026-07-24 unnoticed. Since 2026-10-21 the exporter runs from its own compose project on Helios (`/opt/nut-exporter-helios`, see Deploy nut-exporter on Helios).
- **HA unknown-entity refusals:** Tools-row panel "HA: Unknown entity_id refusals (/1h)" graphs `bgw_ha_unknown_entity_total`; the metric ships with branch `fix/ha-entity-listing` — no data until that deploys.
- **HA device-setting guard:** Tools-row panels "HA: Guard refusals (/1h)" (all refusals `bgw_ha_call_refused_total` by path + device-setting refusals `bgw_ha_device_setting_refused_total{path,source}`; a `path=tool` burst can mean prompt injection) and stat "HA: Registry entities" (`bgw_ha_registry_entities`; 0 = registry never read, guard falls back to name-only checks). No alerts.
- **Control markup neutralized (2026-10-25):** LLM Performance-row panel "Control Markup Neutralized (tool results + client chat)" stacks `bgw_tool_result_markup_neutralized_total` by tool and `bgw_client_markup_neutralized_total` by role/position (1h increase). Live baseline 0; any non-zero is worth a look. `client:*/history` is re-counted every chat turn while the turn stays in the dashboard's history; `client:assistant` = text Jess didn't write (usually an announcement quoting an outside calendar title). Pasted code can trip it. No alert (the content was defused). See `TECHNICAL_REFERENCE.md` → Tool-Call Loop Guards.
- **HA did-the-user-ask gate (`ha_intent.py`):** Tools-row panel "HA: Unrequested calls blocked (/1h)" — `bgw_ha_unrequested_blocked_total` by domain, "allowed after a yes" (`bgw_ha_intent_decision_total{result="allowed",via="confirmed"}`), "executed" (`bgw_tool_calls_total{tool="home_assistant"}` — blocked calls never reach `execute_tool`) and "would block (shadow mode)". Alert `HAUnrequestedCallsBlocked` (`sum(increase(bgw_ha_unrequested_blocked_total[6h])) >= 3`, `for: 10m`, info, `pushover-quiet`; not a self-investigator trigger — the log lines carry no user text). Nothing was changed when it fires; `blocked{via=none}` rising after a brain change = the model acts unasked (check voice thinking), `allowed{via=confirmed}` rising alongside = detector misses real requests. Loki: `Blocked unrequested home_assistant call`. Detail: `TECHNICAL_REFERENCE.md` → home_assistant → "Did the user ask?" gate.
- **Write-tool gate (`tool_intent.py`):** Tools row 2 panel "Writes refused after untrusted content (/1h)" — `bgw_tool_intent_decision_total{result="blocked",via!="safety_net"}` by tool (look_it_up = a URL not in the user's message), "allowed after a yes" (`via=~"confirmed|confirmed_next_turn"`), "allowed (user asked)", "allowed (ack)" (`via="acknowledged"`), "would block (shadow mode)" (model calls only) and "safety net's own selfcare log refused" (`via="safety_net"`, blocked or shadow; the "allowed" series include the net's allowed logs, about 1–2 a week). Alert `ToolIntentBlocked` (`sum(increase(bgw_tool_intent_blocked_turns_total[6h])) >= 2` — turns, not calls; `for: 10m`, info, `pushover-quiet` with `repeat_interval: 24h`; not a self-investigator trigger — the log lines carry no user text). Nothing was written or fetched when it fires. Loki: `{container="brain-orchestrator"} | json | logger="orchestrator.tool_intent"`; each line has the tool, the action and `trigger=` — the tool (or `photo`) whose result made the turn strict, which can be any tool outside the trusted list (a task list or pantry read too, not only mail and web), or `announcement`: since the user's previous message there is an announcement that reads out outside text (calendar, briefing, ambient, manual, `routine_event`: a routine step that named a calendar event, and the rest of that routine session); `earlier_announcement`: such an announcement is further back in the conversation (last 100 assistant turns), answered or not; `prior_reply`: the user answered Jess's reply from a turn that read outside content or refused a call (fingerprints kept in memory, so a deploy resets them). A bare "okay" and implicit requests ("the vet at 5", "milk", "5pm" to Jess's "what time?") are refused by design on those turns (Jess asks, a "yes" runs it), so blocks with these triggers and "allowed after a yes" rising alongside are the expected cost, not a detector miss; without them, an invite title may be trying to steer Jess. A `trigger=announcement` block is a misclassification (investigate) only when no outside announcement came since the user's previous message — the turn before is a plain routine step, a reminder or a selfcare nudge alone; with an outside one in between (a med reminder right after the briefing) it is by design. First check the fail-closed lines (all log the exception type only): WARNING `Announcement history unreadable (<type>)` or ERROR `Announcement check failed (<type>)` make the turn strict (`trigger=announcement`); WARNING `Acknowledgment check failed (<type>)` grants no ack; WARNING `Medication names unreadable (<type>)` stops the user's med names counting as a meds word (a "took my <name>" costs a "yes"; an unparseable `medications.yaml` empties them silently, with ERROR `Error loading medications` from `orchestrator.data_manager` — med nudges stop too); WARNING `Step prompt check failed (<type>)` makes a "done" on the meds step cost a "yes"; ERROR `Gate check failed for <tool>` refuses the call (for the safety net too, silently). A short ack right after a recorded reminder, selfcare nudge or plain routine step still makes one write a turn: it logs the selfcare action the text names, or marks the routine's current step done ("allowed (ack)"; any other write, a snooze or a cancel needs the user's words). A `trigger=earlier_announcement` block on `selfcare_log` / `routine_action` right after one means the ack pattern missed the user's words (`_ACK_RE` / `_is_ack` in `tool_intent.py`), or by design: the text names no selfcare action or a different one than the model logged (the first keyword wins: meds, then meal, water, movement); `routine_action` done after a reminder or selfcare nudge (only a plain routine step grants it); a routine nudge ("Still on …?"), move-past, resume, stop or wrap-up line, or a step the session has moved past (only the current step's prompt counts, word for word); a second ack write in the same turn; a second routine move in the same strict turn (a `routine_action` done after a skip, a stop + `start_routine`, a logging `selfcare_log` or another done — also when the user said "done": one step a judged turn); selfcare words that don't name the logged action ("done" / "next" mark any step but the meds step); a medication write without a whole statement of the dose (only a clause like "I took my meds" / "meds taken", a whole "done" right after the meds step's own prompt or nudge, or a bare yes to Jess's "want me to log your meds?" / "did you take your meds?" log meds or mark the meds step: a question, any "n't", "I think", "if", "I'll", "yesterday", "forgot", "remind", "refilled" or "pharmacy" anywhere refuses it); a medication `detail` naming a window or med the user didn't; a `detail` naming a med or window the announcement doesn't (or over 200 chars); an announcement over 1000 chars, not among the last 50 recorded, or whose newest identical recorded row is another type (a step an earlier session typed `routine_event`); a loop reply once said that text word for word; or the model read an outside tool earlier in the same turn (the log still names the first cause). A `trigger=prior_reply` block there is by design. INFO `Refused the safety net's own selfcare_log (reason=…, trigger=…)` (same logger) and `bgw_tool_intent_decision_total{via="safety_net"}` (its own series on the panel) = the loop's automatic selfcare log (the model called no tool and the user's words matched its patterns) was refused on a judged turn: not a model call, never a blocked turn, and the reply isn't made strict. The user may then hear the selfcare nudge for something they mentioned; that's the cost, not injection. A refused turn's reply is fingerprinted strict, so the yes after a refusal is judged (`prior_reply`) and counted `confirmed`, not `confirmed_next_turn`; a vague offer ("want me to do that?") answered with a yes is refused again, so two blocked turns in one conversation can be a single exchange, not injection. By trigger: `sum by (trigger) (count_over_time({container="brain-orchestrator"} | json | logger="orchestrator.tool_intent" != "safety net" | regexp "trigger=(?P<trigger>[a-z_]+)" [24h]))` (drop the `!= "safety net"` to include the loop's own refused selfcare logs). A failed reply fingerprint logs ERROR `Reply fingerprint failed` under `logger="orchestrator.unified_loop"` (or `orchestrator.cloud_brain`, `[UNIFIED-STREAM]`, for a loop that raised after streaming; `orchestrator.voice_satellite`, `[SATELLITE] <room>: reply fingerprint failed`, for the spoken copy); the next answer to that reply isn't judged. Blocks with no "allowed after a yes" = content trying to steer Jess; both rising = detector misses real requests. Mode: `docker exec brain-orchestrator python -c 'from orchestrator import shared; print(shared.TOOL_INTENT_GATE)'` (`off` makes zero blocks look healthy). Detail: `TECHNICAL_REFERENCE.md` → Tool-Call Loop Guards → Write-tool gate.
- **`calculate` tool:** Tools-row panel "calculate: outcomes (/1h)" graphs `bgw_calculate_total` by `result` (`ok|empty|invalid|not_allowed|too_large|math_error|refused_dose_word|refused_med_name`, all pre-initialised). Failures are returned to the model as text, so they never show in Tool Errors. Sustained `invalid`/`not_allowed` after a model swap = the brain can't write the calculator's language. No alert (low volume, a user is present when it fails). See `TECHNICAL_REFERENCE.md` → calculate.

## Loki Ruler (log-based alerts)

Enabled in `loki/loki-config.yml`: local rule storage from `loki/rules/fake/` (`fake` = tenant id when `auth_enabled: false`), mounted read-only as a directory (re-read every minute — no restart for rule edits), `evaluation_interval: 1m`, alerts to `http://alertmanager:9093`, `enable_api: false`, Loki `log_level: warn` (the ruler is chatty at info). Ruler alerts route through the same Alertmanager allow-list but do **not** appear in Prometheus `ALERTS` and are not checked by `reload-monitoring.sh`.

## Helios Health Alerts

`NodeDown` excludes Helios (asleep most of the day by design), so `HeliosPoweredButUnreachable` is the **paging** signal for a hung Helios (`pushover`); `HeliosUnreachablePlugBlind` is `pushover-quiet` with a 24h repeat; the rest route to `pushover-quiet`. Written to stay silent while Helios is deliberately asleep. Paging for Helios outages needs `HELIOS_PLUG_MONITOR_ENABLED` (or `HELIOS_WAKE_ENABLED`) on the orchestrator — with both off, neither plug alert can tell sleep from an outage (PlugBlind fires instead).

| Alert | Source | Fires when | First check |
|-------|--------|-----------|-------------|
| `HeliosHardwareFault` | Loki ruler (`loki/rules/fake/helios.yml`) | Kernel line matching IO_PAGE_FAULT / HC died / host controller not responding / NVRM Xid / PCIe AER / Hardware Error (MCE) in 10 min | `journalctl -k -b \| grep -E "IO_PAGE_FAULT\|xhci\|atlantic\|Xid\|AER"`; plan a reboot before the NIC dies. Backfilled lines after a NIC outage keep old timestamps and won't fire it — `HeliosPoweredButUnreachable` covers that. An Xid naming `PCI:0000:03:00` (GPU1) during a picture/video render is more likely a ComfyUI/torch crash (Xid 13/31/43) than hardware: `journalctl --namespace=comfyui -b`; a second one, or Xid 79 (fell off the bus), is the card (see `docs/internal/HELIOS_INFRASTRUCTURE.md` → GPU1 dropped off the bus) |
| `BrainCudaInitFailed` | Loki ruler | `llama-server-primary` logged a CUDA init failure in 15 min. Auto-resolves after 15 min regardless of state | `nvidia-smi` on Helios; reboot loads the matching module. `HeliosGpuDriverBroken` tracks whether it's fixed |
| `BrainFailedToStart` | Loki ruler | `llama-server-primary` exited during startup (`Failed to start llama-server-primary` / `exiting due to model loading error`) in 15 min. The unit pins its placement (`--fit off`, RTX 5090 alone), so a missing/full GPU0 or a bad weight file crash-loops instead of falling back to CPU — `BrainOnCPU` / `BrainCudaInitFailed` would never fire. Resolves 15 min after the last failed start | `journalctl -u llama-server-primary -b` on Helios (the ` E ` lines): GPU0 out of memory (is anything else running on the 5090?), a missing GPU, a bad/moved weight file. Rollback: header of `tts/llama-server-primary-qwen4-q8.service` |
| `BrainOnCPU` | Prometheus `helios_health` | Mean decode < 30 tok/s over 15 m (normal ~200–330 on short prompts since 2026-12-08). Suppressed (`unless`) while the brain's RTX 5090 (matched by name via `nvidia_smi_gpu_info`, as `HighVRAMUsage`) is > 50 % full — a brain really on GPU holds ~77 % of it (55–90 % on the two-GPU rollbacks), so a slow window then is contention or a deep context, not CPU. GPU1 (ComfyUI, full during a render) doesn't count. With a broken driver the `nvidia_smi` series are absent and it still fires | `nvidia-smi`; `journalctl -u llama-server-primary -b \| grep -i cuda`; reboot |
| `BrainAuthRejected` | Prometheus `helios_health` | `increase(bgw_model_auth_rejected_total{job="orchestrator"}[15m]) >= 3`, for 5 m: llama-server answered 401/403 to orchestrator requests carrying `MODEL_API_KEY` (`orchestrator/model_auth.py`; probes run every few seconds, so a mismatch crosses 3 in minutes). To chat this looks exactly like "Helios asleep" | Compare hashes, never the values: Jupiter `grep '^MODEL_API_KEY=' .env \| cut -d= -f2- \| sha256sum` vs Helios `sudo grep -vE '^[[:space:]]*(#\|$)' /etc/llama-server/api-key \| sha256sum`; fix the wrong one, then `docker compose up -d --force-recreate orchestrator` and/or `sudo systemctl restart llama-server-primary`. A half-done rotation is the usual cause. Steps: header of `tts/llama-server-primary.service` |
| `BrainMetricsScrapeRejected` | Prometheus `helios_health` | `up{job="llama-primary"} == 0` while `probe_success{service="llama-primary"} == 1` (brain answers `/health`, `/metrics` scrape fails), for 10 m. Quiet while Helios sleeps or loads. While it fires `BrainOnCPU` and `HeliosLogsSilent` are blind | `curl -s 'localhost:9090/api/v1/targets?scrapePool=llama-primary'` → `lastError` (401 = key). Re-run `scripts/generate-configs.sh` (needs `MODEL_API_KEY` in `.env` and `MODEL_URL` on Helios :8080 — a `SKIP: llama-primary scrape auth` line means it stripped the auth) then `scripts/reload-monitoring.sh` |
| `HeliosGpuDriverBroken` | Prometheus `helios_health` | `nvidia_smi_command_exit_code{node="helios"} != 0` for 5 m (18 = driver/library mismatch, seen 2026-10-15) | Reboot Helios; check `apt-mark showhold` still holds the 580-server packages |
| `HeliosLogsSilent` | Prometheus `helios_health` | `bgw_helios_logs_silent == 1` (orchestrator 5-min check: no `llama-server-primary` lines from Helios in Loki for 30 min) AND `increase(llamacpp:tokens_predicted_total[30m]) >= 1`, for 15 m. Idle Helios is silent by design, so it only counts while the brain is generating. Needs `SELF_AUDIT_ENABLED` + `JESS_ADVANCED` (the check runs with the self-audit) | On Helios `docker logs promtail-helios` (in `/opt/promtail-helios`); on Jupiter `docker logs loki-push-gw`. While it fires, Helios errors are invisible to the self-audit and the Loki ruler |
| `HeliosLogCheckFailing` | Prometheus `helios_health` | ≥ 5 `bgw_helios_log_check_total{result="error"}` in 30 min, for 5 m. Also the only "Loki unreachable from the orchestrator" signal (Loki has no alert of its own); `HeliosLogsSilent` is blind meanwhile | `docker ps --filter name=loki`; `docker logs loki --tail 50`; `SELF_AUDIT_LOKI_URL` (`http://loki:3100`) resolves from `brain-orchestrator` |
| `HeliosPoweredButUnreachable` (**pages**, critical) | Prometheus `helios_health` | Plug > 60 W, `bgw_helios_running == 1`, an ok plug read in 10 m, Helios node-exporter down, for 5 m (`bgw_helios_*` pinned to `job="orchestrator"`) | Hang or dead NIC — attach a monitor; power-cycle via the plug. Needs `HELIOS_PLUG_MONITOR_ENABLED` (or `HELIOS_WAKE_ENABLED`) on the orchestrator, else never fires |
| `HeliosUnreachablePlugBlind` | Prometheus `helios_health` | Helios node-exporter down AND plug reads stale (no ok read in 10 m — poll disabled, HA down, orchestrator down) or incoherent (`running == 0` with watts ≥ 30 = switch unavailable while the sensor reports a draw; or 30–60 W), or unreadable (plug/sensor unavailable/unknown → watts NaN, `running == 0`; also NaN after an orchestrator restart until the first poll), for 30 m. 24h repeat | `HELIOS_PLUG_MONITOR_ENABLED` / `HELIOS_WAKE_ENABLED` on the orchestrator; the plug + power sensor in HA; `docker logs brain-orchestrator \| grep HELIOS`. Switch `off` exports 0 W even with the sensor unreadable. **Remaining gap:** a power sensor stuck at a stale standby number while Helios is up and hung (the 2026-10-17 post-restart blind spot is closed by the NaN export) |

**Grafana row "Helios Health (self-monitoring)"** (`brain_gateway_sre.py`): stats for GPU driver (`nvidia_smi_command_exit_code`, non-zero = broken), brain decode tok/s (15m, only while generating), Helios logs reaching Loki (`bgw_helios_logs_silent`, shown only when a check completed in the last 15m) and self-audit truncated groups (1d); Loki log panels "Helios Kernel Faults" and "Helios Errors & Warnings" (excludes `nut-driver@*` flap spam). The self-audit row also has "Investigator & Alert Webhook (/day)" (`bgw_self_investigator_runs_total` by trigger and `backend` + `bgw_self_audit_alert_trigger_total` + tool calls with `result=denied|capped|error|duplicate`) — on live since 2026-10-21 — and a Claude row under it (see Self-audit investigator on Claude below); `SelfInvestigatorFailing` (quiet) fires on daily errors with no `ok` in 3d. The runs panel notes that `partial` can also mean the investigator failed.

## Self-audit investigator on Claude

Opt-in (`SELF_AUDIT_CLAUDE_API_KEY`, setup + what gets sent: `docs/ENV_VARS.md` → Self-audit). The investigator runs on Claude through `https://api.anthropic.com` and falls back to the local brain on a cap or a failed first call. Every fallback is counted; the run itself is then counted under `backend="local"`.

| Metric | Meaning |
|--------|---------|
| `bgw_self_investigator_runs_total{trigger,result,backend}` | `backend` = `local` \| `claude`. `brain_asleep` only exists for `local` |
| `bgw_self_investigator_claude_spend_usd` | Estimated spend this UTC month (read from `app_state` on every scrape, so it drops to 0 on the 1st). NaN = counter unreadable (runs treat that as cap reached) |
| `bgw_self_investigator_claude_cap_usd` | `SELF_AUDIT_CLAUDE_MONTHLY_USD`; 0 = Claude off |
| `bgw_self_investigator_claude_tokens_total{kind}` | `input` (uncached), `cache_write`, `cache_read`, `output` (thinking included) |
| `bgw_self_investigator_claude_fallback_total{reason}` | Runs that wanted Claude but ran locally: `cap`, `daily_cap` (8 paid runs today), or the first call failed with `auth`, `billing`, `model`, `rate_limit`, `server`, `connection`, `bad_request`, `refusal`, `other` |
| `bgw_background_llm_errors_total{caller="self_investigator_claude"}` | Every failed Claude call, by SDK error class |

**Grafana** (self-audit row, `brain_gateway_sre.py`): "Claude Investigator Spend (this month)", "Claude Cap Used" (% of the cap; no data = Claude off), "Claude Tokens (/day)" (`cache_read` should dominate input), "Claude Skipped → Local Brain (/day)" by reason.

**`SelfInvestigatorClaudeUnavailable`** (quiet, `pushover-quiet`): ≥ 1.5 fallbacks with reason `auth|billing|bad_request|model|other` in 3 d and no Claude run that ended `ok`/`budget`, for 30 m. Not for `cap`/`daily_cap` (by design) or `rate_limit`/`server`/`connection`/`refusal` (transient). Not an investigator trigger. Find the reason with `docker logs brain-orchestrator | grep 'Claude call failed'`:

| Reason | Fix |
|--------|-----|
| `auth` | Key revoked or wrong: new key in the Anthropic Console → `SELF_AUDIT_CLAUDE_API_KEY` in `.env` → `docker compose up -d --force-recreate orchestrator` |
| `billing` | Credit or the Console spend limit used up: Anthropic Console → Billing |
| `model` | `SELF_AUDIT_CLAUDE_MODEL` no longer exists (404): set a current id (add it to `_CLAUDE_PRICES` in `self_investigator.py`, else it is priced high) |
| `bad_request` | The API rejected the request shape (SDK or beta header change): see the request in `self_investigator._ClaudeConversation.call`; bump `anthropic` deliberately and re-run `tests/test_self_investigator_claude.py` |
| `other` | Unexpected stop reason or crash on the first call: orchestrator logs around `[INVESTIGATOR]` |

**Cap reached** (digest: "monthly Claude cap reached — investigated by the local brain"; `fallback_total{reason="cap"}`): wait for the 1st (UTC), or raise `SELF_AUDIT_CLAUDE_MONTHLY_USD` + `--force-recreate`. Compare the spend gauge with the Console usage page now and then: the gauge is an estimate from a price table (a timed-out call is charged a full round), the Console is the bill. A gauge stuck at NaN means `app_state` can't be read, and every run stays local until it can.

## TTS on Jupiter

The live voice (VoxCPM2, `voxcpm-tts.service` from `tts/voxcpm-tts-jupiter.service`) runs on one of Jupiter's two identical RTX 5080s; the other 5080 is for experiments. Jess's voice depends on Helios (brain, STT) **and** Jupiter (TTS), which is always on. All alerts below are quiet (`pushover-quiet`; `TTSGPUMemoryLow`, `TTSGPUUnmonitored`, `NvidiaModuleMissing` with a 24h repeat). The `voxcpm-tts` journal is **not in Loki** (Jupiter's promtail ships container logs only), so the self-audit can't see it: `journalctl -u voxcpm-tts` on Jupiter. The server admits Docker networks only: check it from a container (`docker exec brain-orchestrator python -c "import urllib.request as u; print(u.urlopen('http://host.docker.internal:8004/health', timeout=5).read())"`), a host-side curl times out. Install, cutover, rollback: `docs/VOICE_AND_TTS.md` → VoxCPM2 on Jupiter.

**Which card is the voice's:** the cards can't be told apart by name, so `metric_relabel_configs` on job `gpu-exporter` labels the one whose UUID is `JUPITER_TTS_GPU_UUID` (`.env`, the same `GPU-…` value as `/etc/voxcpm-tts.env`) with `gpu_role="tts"`. `generate-configs.sh` validates the value (a malformed one fails the render: it goes into a regex), strips the `GPU-` prefix the exporter doesn't use, and renders a never-matching `unset` when it is empty. Moving the voice to the other card = change both files, restart `voxcpm-tts`, render + reload.

| Alert | Fires when | First check |
|-------|-----------|-------------|
| `TTSDown` | `probe_success{service="tts-voxcpm"} == 0` while Jupiter's node-exporter is up, for 5 m: the server isn't answering `/health` | `systemctl status voxcpm-tts`, `journalctl -u voxcpm-tts`, `nvidia-smi` on Jupiter (a kernel bump can drop the NVIDIA module; the server refuses to run on CPU; an experiment holding the voice card makes it fail to load with CUDA out of memory, retried every 10 s) |
| `TTSSynthesisFailing` | ≥ 5 synthesis failures in 30 min (`bgw_dashboard_tts_total{result=~"upstream_error\|timeout"}` + `bgw_tts_errors_total{error_type="tts_error"}`) while the probe is up, for 5 m. `/health` stays 200 through a CUDA OOM or broken context, so `TTSDown` can't see it. Announcement `ConnectError` / `ConnectTimeout` count as `error_type="connection"`, not `tts_error`, so "the orchestrator can't reach the TTS while the probe can" (e.g. a firewall rule) fires neither alert | `journalctl -u voxcpm-tts` + `nvidia-smi` on Jupiter; usually an experiment on the voice card (see `TTSGPUMemoryLow`). `sudo systemctl restart voxcpm-tts` clears a broken CUDA context. First check `journalctl -u voxcpm-tts \| grep Busy` and Loki `[TTS] synthesize -> HTTP 503`: a full queue (one worker, `MAX_PENDING`) also lands in `upstream_error` and clears by itself; a restart only drops the queue |
| `TTSGPUMemoryLow` | The `gpu_role="tts"` card has > 14.5 GiB used (of 15.9), for 10 m. VoxCPM2 alone is ~7.4 GiB fresh and 13.1–13.8 GiB after the install's longest texts, so this is almost always another process. A co-tenant up to ~7 GiB beside a fresh voice stays below the line (known gap) | `nvidia-smi --query-compute-apps=gpu_bus_id,pid,process_name,used_memory --format=csv`: stop the experiment, or rerun it with `CUDA_VISIBLE_DEVICES=GPU-<experiment card uuid>` (UUIDs only: the cards are identical). llama.cpp auto-fit uses every visible GPU and leaves ~1 GiB. Only voxcpm-tts on the card: `sudo systemctl restart voxcpm-tts` returns its cache (~15–30 s with no voice) |
| `TTSGPUUnmonitored` | No `nvidia_smi_gpu_info{node="jupiter", gpu_role="tts"}` series for 30 m, so `TTSGPUMemoryLow` can't fire | `systemctl status nvidia-gpu-exporter`; `curl -s http://10.0.0.248:9400/metrics \| grep -c nvidia_smi_gpu_info` (one per card); `nvidia-smi`; `JUPITER_TTS_GPU_UUID` in `.env` = the UUID in `/etc/voxcpm-tts.env`, then `scripts/generate-configs.sh && scripts/reload-monitoring.sh` |
| `JupiterGpuDriverBroken` | `nvidia_smi_command_exit_code{job="gpu-exporter", node="jupiter"} != 0` for 10 m | 18 = driver/library mismatch (a package upgraded under the loaded module) → reboot Jupiter. 9 = no driver loaded: the module for `$(uname -r)` is missing → `sudo apt full-upgrade`, `sudo modprobe nvidia && nvidia-smi`, `sudo systemctl restart voxcpm-tts` |
| `NvidiaModuleMissing` | `jess_nvidia_module_present == 0` for 70 m (two hourly checks in a row, so a sample taken mid-`apt` can't fire it): the running kernel (`boot="running"`) or the newest installed one, which the next reboot boots (`boot="next"`), has no NVIDIA module. unattended-upgrades installs security kernels but holds the NVIDIA packages back when upgrading them means removing an old module package (Helios 2026-10-15, Saturn 11-07, Jupiter 11-21) | **Before any reboot:** `sudo apt full-upgrade` (moves kernel + modules together), then `sudo systemctl start nvidia-module-check` and `cat /home/labadmin/node_exporter/textfile_collector/jess_nvidia_modules.prom` |
| `NvidiaModuleCheckStale` | `jess_nvidia_module_check_timestamp_seconds` older than 3 h, or absent on Jupiter, for 15 m | `systemctl status nvidia-module-check.timer nvidia-module-check.service`, `journalctl -u nvidia-module-check -n 20` (exit 2 = the check itself failed). Install: docstring of `scripts/check_nvidia_modules.py` |

Grafana: the TTS Synthesis panels (`brain_gateway_sre.py`) read the orchestrator's metrics, so they cover the Jupiter server unchanged; "unreachable" in Dashboard TTS Outcomes now means the Jupiter server is stopped, not Helios asleep.

## Voice Satellite

ATOM Echo → Jess without HA's voice pipeline (`orchestrator/voice_satellite.py`, default off; one device or several, one per room; `docs/VOICE_AND_TTS.md` → Voice satellite). No `bgw_satellite_*` series other than `bgw_satellite_config_problems` = the feature is off (or was disabled by validation: then that gauge is ≥ 1). `bgw_satellite_voice_match_*` series exist only for the devices in `VOICE_MATCH_DEVICES` (voice match, D14: `docs/VOICE_AND_TTS.md` → Voice match).

`device` = the configured ESPHome node name (a `VOICE_SATELLITE_DEVICES` entry, else `VOICE_SATELLITE_NAME`; ≤ 8). Per device at startup: `connected` = 0, every connect result, every listen-end reason (incl. `duplicate`) and `turn_total{result="duplicate",wake_word="hey_jess",helios="unchecked"}` are seeded, so a first increase after a restart is visible; voice-match devices also get every voice-match result, `retry_total`, `ready` = 0 (until the model + voiceprints load) and `turn_total{result="not_recognized",…}`. Since the 2026-11-12 multi-device change the old series without `device` go stale after the deploy (cosmetic: an empty-`device` legend entry for up to 24 h).

| Metric | Meaning |
|--------|---------|
| `bgw_satellite_connected{device}` | 1 while the bridge holds that device's API connection. Pre-seeded 0 at startup when enabled, so "never connected" is visible |
| `bgw_satellite_config_problems` | Set once at startup, always exported: skipped `VOICE_SATELLITE_DEVICES` entries, +1 if `VOICE_SATELLITE_ENABLED=true` was turned off by validation. 0 = fine or off. The only signal for a skipped device (it has no `connected` series) → alert `VoiceSatelliteConfigInvalid` |
| `bgw_satellite_connect_total{result,device}` | Connection attempts (results below; all pre-seeded) |
| `bgw_satellite_turn_total{result,wake_word,helios,device}` | One per run. `result`: `ok`, `no_speech`, `no_audio`, `empty_transcript`, `busy`, `rate_limited`, `aborted` (device cancelled), `dropped` (connection lost mid-run), `helios_asleep`, `wake_failed`, `wake_timeout`, `service_down`, `stt_failed`, `chat_failed`, `speaker_unavailable`, `tts_failed`, `error`, `duplicate` (another device heard the same wake word first and answers; this one stayed quiet), `not_recognized` (voice match turned it away silently: the `not_recognized`, `contested` and `too_short` verdicts), `vacation` (vacation mode: ended silently before voice match, Helios, STT and the brain, or the reply was held back mid-turn). `wake_word`: `hey_jess`, `okay_jess`, `okay_nabu`, `button` (push-to-talk), `other`. `helios`: `unchecked` (run never got that far), `awake`, `woken` (waited for it) |
| `bgw_satellite_listen_end_total{reason,device}` | One per listening run (all pre-seeded). `reason`: `speech_end` (heard you stop — normal), `max_utterance` (15 s cap: the VAD never heard you stop, or a loud room / TV), `no_speech`, `device_stop` (device ended its stream first), `wall_timeout` (audio stalled; 30 s run clock), `no_audio`, `aborted` (device cancelled), `duplicate` (another device answers). Compare per `device`: each room has its own noise level |
| `bgw_satellite_turn_seconds{helios}` | `ok` turns only: from the VAD's end-of-listening decision until HA accepted `play_media`. Listening time and the Cast speaker's 1–3 s are not included. Split `awake`/`woken` so 60–180 s wake turns don't swamp normal latency. Since progressive replies (2026-11-11) a reply over 200 chars ends here once its first ~8 s are synthesized, not the whole reply: the step drop after that deploy is the streaming, not a faster TTS |
| `bgw_tts_progressive_total{result}` | One per streamed (progressive) reply, counted once the cast outcome is known. `result` meanings: `docs/VOICE_AND_TTS.md` → Voice satellite → Progressive replies. Healthy: `complete`, plus `abandoned`/`superseded` when someone stops the speaker or asks again. Cut short (alert): `chunk_failed`, `format_mismatch`, `too_long`, `deadline`, `stalled`, `never_read`. `not_wav` counts every reply on a TTS backend that can't stream. Pre-seeded only while the satellite runs with progressive TTS on. Short replies (one clip) aren't counted |
| `bgw_tts_progressive_underruns_total` | A chunk arrived when the speaker had < 0.7 s left, so it paused to re-buffer. Estimated from the speaker's first read (pessimistic by Cast's start-up delay). Rising = TTS slower than speech (contention with other TTS callers, a slower voice) |
| `bgw_satellite_voice_match_total{result,device}` | One per voice-checked turn (voice-match devices only, all pre-seeded). `result`: `recognized` (answered); turned away silently: `not_recognized` (TV, game, a guest), `contested` (another device also heard the wake word, maybe the owner from the next room), `too_short` (nothing to compare); fail open, the turn went ahead **unchecked**: `unavailable` (model/voiceprints missing or bad), `failed` (error, > 3 s, or busy pool) |
| `bgw_satellite_voice_match_score{device}` | Histogram of each scored question's best similarity to an enrolled voice (−1..1; buckets −0.2 … 1.0, dense around the threshold: 0.25/0.3/0.35/0.4/0.45). Measured owner ~0.4–0.8, TV ≤ 0.3. For tuning `VOICE_MATCH_THRESHOLD` |
| `bgw_satellite_voice_match_ready{device}` | 1 = model + voiceprints loaded; 0 = not ready, that room answers every voice. Set by the 5-min background re-check and by questions. No series = voice match off for that device (labelled on purpose: an unlabelled gauge would export 0 on every install) |
| `bgw_satellite_voice_match_retry_total{device}` | A turned-away question followed by a recognized one on the same device within 30 s: most likely the owner turned away (false reject). Tuning signal, no alert |

False wakes ≈ `no_speech` + `empty_transcript` (+ `not_recognized` in voice-match rooms, where a TV wake ends that way; a guest does too) per `wake_word`, against all wakes excluding `duplicate` (the same wake on a second device); `{helios="woken",result="empty_transcript"}` = Helios booted for nothing.

**Late answers = `max_utterance`.** A run that hits the 15 s cap still transcribes and counts as an `ok` turn, so `bgw_satellite_turn_total` and the latency panel stay green while every answer comes ~15 s late (the 2026-11-11 failure). `max_utterance` in the "How Listening Ended" panel is the only signal (no alert, by design). Healthy: mostly `speech_end`, plus `no_speech` from false wakes. A steady `max_utterance` share: the room is louder than the VAD's bars (TV on, new room — known limit, `docs/VOICE_AND_TTS.md` → Voice satellite → Known limits); compare `floor`/`tail`/`end` in the log line below.

**Cut-short replies = `bgw_tts_progressive_total`.** A long reply starts playing before it is fully synthesized, so `_announce_voice` (and the turn) reports `ok` before the later chunks exist. A chunk that fails afterwards stops the reply early with no error sound, and only this counter (alert `VoiceReplyCutShort`) shows it.

| Alert | Source | Fires when | First check |
|-------|--------|-----------|-------------|
| `VoiceReplyCutShort` | Prometheus `brain_gateway_informational` | `sum(increase(bgw_tts_progressive_total{result=~"chunk_failed\|format_mismatch\|too_long\|deadline\|stalled\|never_read"}[1h])) > 0` for 2 m. `pushover-quiet`; inhibited by `TTSDown`. Silent while the satellite or progressive TTS is off | `sum by (result)(increase(bgw_tts_progressive_total[1h]))`, then the table below. Fallback: `VOICE_SATELLITE_PROGRESSIVE_TTS=false` + `docker compose up -d --force-recreate orchestrator` (whole reply first, slower start) |
| `VoiceSatelliteDisconnected` | Prometheus `brain_gateway_informational` | `max_over_time(bgw_satellite_connected[30m]) == 0` for 5 m (a link that flaps up for a moment still fires), one alert per `device`. `pushover-quiet`, 24h repeat. Silent while the feature is off | `sum by (result)(increase(bgw_satellite_connect_total{device="<device>"}[1h]))` and `docker logs brain-orchestrator 2>&1 \| grep SATELLITE`, then the table below. No connect attempts at all for that device while others connect: its loop crashed (`device loop exited unexpectedly`, below). Unplugged on purpose: take it out of `VOICE_SATELLITE_DEVICES` (last device: `VOICE_SATELLITE_ENABLED=false`) + `docker compose up -d --force-recreate orchestrator` |
| `VoiceSatelliteConfigInvalid` | Prometheus `brain_gateway_informational` | `bgw_satellite_config_problems > 0` for 5 m: a `VOICE_SATELLITE_DEVICES` entry was skipped, `VOICE_SATELLITE_ENABLED=true` was turned off by validation, or a `VOICE_MATCH_*` setting is wrong (a `VOICE_MATCH_DEVICES` name that isn't a configured device, `VOICE_MATCH_THRESHOLD` not a number between 0 and 1, `VOICE_MATCH_VOICEPRINTS_PATH` outside a `voice_match` directory, which keeps voice match off everywhere). `pushover-quiet`, 24h repeat (same route as `VoiceSatelliteDisconnected`). Set at startup, so it clears only after a fixed `.env` + recreate | `docker logs brain-orchestrator 2>&1 \| grep -E 'CONFIG.*VOICE_(SATELLITE\|MATCH)'`: `VOICE_SATELLITE_DEVICES entry N <problem>; that device is skipped.` names the entry by position (format `name@host=speaker`, comma-separated, no spaces; host an IP; speaker one `media_player.*` id; names and IPs unique; ≤ 8), or `VOICE_SATELLITE_ENABLED=true but …; disabling the voice satellite.`, or a `VOICE_MATCH_DEVICES entry N …` / `VOICE_MATCH_THRESHOLD …` / `VOICE_MATCH_VOICEPRINTS_PATH …` line. Fix Jupiter `.env`, check it sources (`bash -c 'set -euo pipefail; set -a; source .env' && echo ok`), `docker compose up -d --force-recreate orchestrator` |
| `VoiceMatchFailing` | Prometheus `brain_gateway_informational` | Per `device`: `bgw_satellite_voice_match_ready == 0`, or ≥ 2 `unavailable`/`failed` checks in 1 h (a model that loads but can't score), for 10 m. `pushover-quiet`, 24h repeat (same route). Voice match fails open, so that room answers every voice, the TV too; nothing else shows it. Silent while voice match is off | `docker logs brain-orchestrator 2>&1 \| grep -i 'voice match'` (fixed reason in brackets), then the reason table below. Clears within 5 min of the fix (background re-check). To turn voice match off instead: clear `VOICE_MATCH_DEVICES` + recreate |

| Connect result | Means | Fix |
|----------------|-------|-----|
| `ok` | Connected | — |
| `unreachable` | Socket/resolve error, or the connection reset mid-handshake (device rebooting) | Device unplugged, off Wi-Fi, or lost its DHCP reservation (its IP in `VOICE_SATELLITE_DEVICES` / `VOICE_SATELLITE_HOST`) |
| `timeout` | Connect or device-info didn't finish in 15 s | Same as `unreachable`; weak Wi-Fi |
| `bad_key` | Key/encryption mismatch: `VOICE_SATELLITE_API_KEY` ≠ the firmware's `api: encryption: key`, or the firmware has no encryption | Make the two match (reflash or fix `.env`; one key for every device), recreate the orchestrator |
| `wrong_device` | That IP answers as another ESPHome node | The configured name (`VOICE_SATELLITE_DEVICES` entry / `VOICE_SATELLITE_NAME`) ≠ the device's node name, or the IP now belongs to another device (two entries' IPs swapped by DHCP) |
| `no_api_audio` | Firmware can't stream voice audio over the API | Flash `models/atom-echo-jess.yaml` (needs `voice_assistant`) |
| `error` | Anything else | `docker logs brain-orchestrator 2>&1 \| grep SATELLITE` |

| Cut-short result | First check |
|------------------|-------------|
| `chunk_failed` | A later chunk's TTS failed or hung: `docker logs brain-orchestrator 2>&1 \| grep TTS-STREAM` (the `chunk k/n failed: <Exception> <status>` WARNING), then `journalctl -u voxcpm-tts` on Helios. `TTSDown` firing explains it (and inhibits this alert) |
| `stalled` | No new audio for 30 s, or the speaker hung up after running dry: TTS slower than speech — check `bgw_tts_progressive_underruns_total` and other TTS callers at that time |
| `never_read` | HA accepted `play_media` but the speaker never fetched the stream within 15 s: speaker asleep/rebooting, or `ORCHESTRATOR_URL` unreachable from it |
| `format_mismatch` / `too_long` / `deadline` | TTS returned another audio format mid-reply / the 24 MB cap / not done in 240 s — not expected with VoxCPM2 and ≤ 1200-char replies; read the `[TTS-STREAM]` WARNING |

| Voice match reason (`VoiceMatchFailing`) | Fix |
|------------------------------------------|-----|
| `model_missing` | `docker exec brain-orchestrator python -m orchestrator.voice_match fetch` (after a restore too: the backup leaves `voice_match/` out) |
| `model_checksum` | The file at `VOICE_MATCH_MODEL_PATH` isn't the pinned model (truncated, replaced): `fetch` again (it replaces a bad copy) |
| `model_load` / `model_output` | Model unreadable, onnxruntime can't build it, or it returned a zero/non-finite vector: `fetch` again, then recreate the orchestrator |
| `features_missing` | `kaldi-native-fbank` missing from the image: rebuild (`docker compose up -d --build orchestrator`) |
| `no_voiceprints` / `voiceprints_invalid` / `voiceprints_stale` | No voiceprint file, an unreadable or hand-edited one, or one made with another model: enroll again (bridge off, `record` ×3, `enroll`, bridge on: `docs/VOICE_AND_TTS.md` → Voice match → Set up). `enroll` never overwrites an unreadable file (only a stale one): fix its permissions or move it away first |
| `busy` / `TimeoutError` (result `failed`) | CPU starved: `docker stats brain-orchestrator` and the `voice_match=` stage on the turn lines; `{container="brain-orchestrator"} \|= "voice match failed"` in Loki for the pattern |
| any other exception type (`failed`) | Recreate the orchestrator; keep the log line (type only) for the bug |

Logs (`[SATELLITE] <device>: …`, lengths/levels/outcomes/stage timings only, never transcript or reply): startup logs `Bridge started for <a>, <b>`; a connect failure logs once per new reason (ERROR for `bad_key`/`wrong_device`/`no_api_audio`, else WARNING); repeats are DEBUG plus one INFO summary an hour (`still not connected`). Reconnect backoff 5 s → 120 s. Each turn logs `turn <result> (wake=… helios=…) helios_wait=…ms stt=…ms brain=…ms speak=…ms total=…ms` (voice-match rooms: `voice_match=…ms` first). Voice match logs one line per check, numbers and fixed words only (never the voiceprint id or the transcript): `voice match recognized|not recognized|contested score=0.xx audio=…ms`, `voice match: too short to compare (audio=…ms); turned away`, `voice match unavailable|failed (<reason>); turn goes ahead unchecked` (WARNING on a new reason, INFO while it repeats), `voice match recognized right after turning a question away` (a retry). The background check logs `Voice match on for <devices>` or ERROR `Voice match not ready (<reason>): <devices> answer unchecked until it is`, on change only. Each listening run logs `listening ended (<reason>)` (reason hyphenated: `speech-end`, `max-utterance`, `no-speech`, `device-stop`, `wall-timeout`, `no-audio`; `duplicate`; `aborted` logs `run aborted by the device` instead) with numbers only: `audio` (ms of audio), `floor` (learned room level), `start` / `end` (speech-start bar / end-of-utterance bar), `peak` (loudest 50 ms frame), `max` (loudest 200 ms mean), `tail` (mean of the last 1.2 s), `quiet` (ms since the level last reached the speech bar), `speech_at` (ms of audio when speech started, −1 = none), `speech` (true/false). Reading a `max-utterance` line: `quiet` < 1200 = the smoothed level kept reaching `start` (still talking, or a room/TV above the speech bar); `tail` ≥ `end` = the room never got quiet enough to end; `floor` at 0.045 with `speech_at` inside the first 1.5 s and a loud `tail` = a loud room false-started. Reasons over 24 h in Grafana Explore (Loki): `sum by (reason) (count_over_time({container="brain-orchestrator"} |= "listening ended" | regexp "listening ended \\((?P<reason>[a-z-]+)\\)" [24h]))`. The device must not also be in HA's ESPHome integration (one voice-assistant client; HA and the bridge would fight over it).

The brain call also lands in `bgw_voice_pipeline_seconds{path="buffered"}` and `bgw_request_duration_seconds{mode="unified"}`. Replies are not in `announcement_history`, but they still count in `bgw_tts_announcements_total{type="voice_reply"}` (`_record_announcement(..., persist=False)` skips only the DB row). A dead room speaker counts in `bgw_announcement_speaker_unavailable_total{speaker}` under its own label (every configured room speaker — each `VOICE_SATELLITE_DEVICES` entry's, else `VOICE_SATELLITE_SPEAKER` — is on the label allow-list via `reminder_manager._known_speakers()`), so `AnnouncementSpeakerUnavailable` names each room's speaker.

**Progressive reply logs** (`[TTS-STREAM]`, lengths/counts/timings only): `started: <n> chunks, <chars> chars; speaker starts on <k> chunk(s) = <s>s of audio after <t>s` (`t` = synthesis time before `play_media`, i.e. the reply's time-to-start on the bridge side) and `finished <result>: <k>/<n> chunks, <s>s of audio, <t>s, reader=yes|no, min_headroom=<s>|-` (WARNING for cut-short results, else INFO; `reader=no` = the speaker never fetched). Time-to-start in Grafana Explore (Loki): `{container="brain-orchestrator"} |= "[TTS-STREAM] started"`; as a series: `quantile_over_time(0.5, {container="brain-orchestrator"} |= "[TTS-STREAM] started" | regexp "of audio after (?P<secs>[0-9.]+)s" | unwrap secs [24h])`. Expect ~2.5–3.5 s with VoxCPM2.

**One-time drill (after the deploy):** ask the satellite something with a long answer, stop the speaker (HA or Google Home) a few seconds into the reply → within ~3 s `docker logs brain-orchestrator 2>&1 | grep TTS-STREAM` shows `speaker stopped reading; rest of the reply not synthesized` and `finished abandoned`, and `bgw_tts_progressive_total{result="abandoned"}` goes up. Kill switch: `VOICE_SATELLITE_PROGRESSIVE_TTS=false` + `docker compose up -d --force-recreate orchestrator`.

**Duplicate wakes.** One "Hey Jess" heard by two devices: the device that reported it first answers; the other logs `[SATELLITE] <device>: wake (<label>) also heard by <holder>, which answers`, then `listening ended (duplicate)`, plays no sound and counts `turn_total{result="duplicate"}` + `listen_end_total{reason="duplicate"}`. Rule and limits: `docs/VOICE_AND_TTS.md` → Voice satellite → Several devices.

**Voice match** (setup, measurements, tuning: `docs/VOICE_AND_TTS.md` → Voice match). "Hey Jess" in a voice-match room, beep, then silence = turned away (`turn not_recognized`, `voice match not recognized|contested score=…`): an unknown voice, a guest, or the owner scoring low (short question, far away). `contested` = another device also heard that wake word and stayed quiet as a duplicate, so nobody answered. A rising `retry_total` (owner turned away, then recognized within 30 s) = threshold too strict for that room. After enabling it: `Voice match on for <device>` in the log, `bgw_satellite_voice_match_ready{device}` = 1, one question → `voice match recognized score=…`, the TV alone → `voice match not recognized` and silence. A turned-away turn never reaches Helios, STT or the brain, and doesn't count against the rate limit.

**`device loop exited unexpectedly`.** `[SATELLITE] <device>: device loop exited unexpectedly: <Type>` (ERROR) = that device's reconnect loop raised (a bug; it should only end on shutdown). The other devices keep running; this one stays offline (`connected` 0, no more connect attempts) until the orchestrator restarts, and `VoiceSatelliteDisconnected` fires for it ~35 min later. Recover: `docker compose up -d --force-recreate orchestrator`; keep the log line (exception type only) for the bug.

**Adding a device** (config steps: `docs/VOICE_AND_TTS.md` → Voice satellite → Add a device). After the recreate:

1. `docker logs brain-orchestrator 2>&1 | grep -E 'CONFIG.*VOICE_SATELLITE|SATELLITE'`: no `[CONFIG] VOICE_SATELLITE_DEVICES entry` line, `Bridge started for <a>, <b>`, and `<device>: connected, listening for runs` for each device.
2. `max by (device)(bgw_satellite_connected)` = 1 for every device; `bgw_satellite_config_problems` = 0.
3. Drill, one room at a time: "Hey Jess, what time is it?" answers on that room's speaker only.
4. Drill, both devices in earshot: one answer, the `also heard by` line, and the raw `bgw_satellite_turn_total{result="duplicate"}` series up on the quiet device.
5. Watch the new room for a day: its `floor`/`tail` in `listening ended` lines and its `max_utterance` share in "How Listening Ended" (`device` legend).

Rollback: comment out `VOICE_SATELLITE_DEVICES`, uncomment the single-device lines, `docker compose up -d --force-recreate orchestrator`.

**Grafana row "Voice Satellite"** (`brain_gateway_sre.py`): Connected; Connect Attempts by Result (1h), Turns by Result (6h) and How Listening Ended (24h), each split `by (device, …)`; Wakes vs. False Wakes by Wake Word (24h) (`duplicate` excluded); Listening End → Reply Playing p50 / p95 (6h) by `helios` (long replies: until the first ~8 s are ready); Reply Audio Outcomes (24h) by `result` (`not_wav` excluded); Reply Stream Underruns (24h); Voice Match Results (24h) by `device, result` plus `retried`; Voice Match Scores by Band (24h) (< 0.25 clearly not enrolled, 0.25–0.45 near the threshold, > 0.45 clearly enrolled). Connected also draws `<device> voice match ready`, and the false-wake series in Wakes vs. False Wakes includes `not_recognized`.

## Coder Gate

Brain access for the sandboxed Qwen Code boxes (`jess-coder`, `docs/CODER.md`) on `coder-net` (`orchestrator/coder_gate.py`, default off `CODER_ENABLED`; behaviour: `TECHNICAL_REFERENCE.md` → Coder Gate). The `bgw_coder_*` series exist (most pre-seeded at 0) even while it's off; the `jess_coder_selftest_*` ones only after a self-test ran on this box.

| Metric | Labels / meaning |
|--------|------------------|
| `bgw_coder_requests_total` | `origin` = `session` \| `job` \| `none` (no valid token yet); `result` = `ok`, `unauthorized`, `budget`, `rejected`, `busy` (admission full, byte budget, or chat kept the brain past the wait), `superseded`, `revoked`, `brain_unavailable`, `context_too_long`, `client_error` (brain 4xx), `upstream_error` (5xx / broken stream / 240 s attempt cap), `internal`, `too_large`, `disabled` (gate off, or a coder-net request not on the gate address) |
| `bgw_coder_rejected_total` | `reason` — request-filter refusals (`coder_gate.REJECT_REASONS`). Refusals from a real Qwen Code session (e.g. after an upgrade) = its requests changed shape; the token is revoked after 20 |
| `bgw_coder_dropped_keys_total` | `key` — request keys dropped instead of passed (names from `coder_gate.KNOWN_DROPPED_KEYS`, `non_text_part`, `bad_tool_arguments`, else `other`) |
| `bgw_coder_requests_admitted` | gauge — requests waiting for or using the brain now (≤ 4) |
| `bgw_coder_wait_seconds` | histogram — wait for idle chat + the one-at-a-time lock (429s included) |
| `bgw_coder_upstream_seconds` | histogram — brain time per answered request (preempted attempts excluded) |
| `bgw_coder_preempted_total` | attempts aborted because chat (or a photo) needed the brain; re-sent when idle |
| `bgw_coder_brain_tokens_total` | `type` = `prompt` \| `completion` |
| `bgw_coder_guard_blocked_total` | coder-net requests for any non-gate path (403). Each self-test adds 3 on purpose; anything beyond = something in a box is probing the API |
| `bgw_coder_sessions_total` | `action` = `minted` \| `revoked` |
| `jess_coder_selftest_ok` | textfile gauge (`jess_coder_selftest.prom` in `/home/labadmin/node_exporter/textfile_collector`, written by `scripts/jess-coder` at every session start, `jess-coder selftest` and the CI deploy step): 1 = the last box isolation self-test passed, 0 = it failed or the launcher refused coder-net before running it. Not written when the directory is missing, nor by lab runs (`JESS_CODER_IMAGE` / `JESS_CODER_NETWORK` overrides) unless `JESS_CODER_METRICS_DIR` is set |
| `jess_coder_selftest_last_run_timestamp_seconds` | textfile gauge, same file: when that self-test ran |

Related: `bgw_helios_sleep_total{result="refused"}` = Helios sleep refused during coder use. Logs: `docker logs brain-orchestrator 2>&1 | grep '\[CODER\]'` (token ids, counts, reasons only). `Gate enabled on <addr>` at startup = on; `… is not an address of this container; coder gate OFF` = the orchestrator isn't on `coder-net` at `CODER_GATE_ADDRESS` (compose vs `.env` drift) — the guard still refuses coder-net requests.

**Grafana row "Coder Box (jess-coder)"** (`brain_gateway_sre.py`, before Voice Satellite): Gate Requests by Result (6h, `by (origin, result)`); Wait for Chat / Brain Time p95 (6h); Preempted / Guard Blocked / Refused (1h, refusals `by (reason)`); Brain Tokens for Boxes (1h); Isolation Self-Test (PASS / FAILED). Second row, "does a session slow Jess down?": Box Requests In Flight vs Brain Queue (`bgw_coder_requests_admitted` vs `llamacpp:requests_deferred`); Chat TTFT p95 (15m), which should stay flat while boxes run; Self-Test Age (yellow after 7 days). No data = `CODER_ENABLED` off or no box has run.

| Alert | Source | Fires when | First check |
|-------|--------|-----------|-------------|
| `CoderSelfTestFailing` | Prometheus `app_server` | `jess_coder_selftest_ok == 0` and the run is < 7 days old, for 1 m. `pushover-quiet`. `jess-coder` opens no boxes meanwhile | `jess-coder selftest` on Jupiter, read the FAIL lines: `docs/CODER.md` → Self-test (gate off, coder-net recreated without isolation, a foreign container on coder-net, IPv6 on in endpoints) |
| `CoderGuardBlocked` | Prometheus `app_server` | `sum(increase(bgw_coder_guard_blocked_total[10m])) > 15` (above five self-tests' worth). `pushover-quiet` | `docker ps --filter label=jess-coder=1` (open boxes); close the session or `docker kill <name>`, then read its workspace with `jess-coder patch <name> --show`. `docs/CODER.md` → Threat model |
| `CoderUpstreamErrors` | Prometheus `app_server` | ≥ 3 gate requests with `result=~"upstream_error\|internal"` in 1 h. `pushover-quiet`; inhibited by `BrainFailedToStart`, `BrainCudaInitFailed`, `BrainOnCPU`, `HeliosPoweredButUnreachable` | `sum by (result) (increase(bgw_coder_requests_total[1h]))` and the `[CODER]` log lines. `upstream_error` = the brain answered with an error (check Jess's chat too); `internal` = a gate bug |

## Deploy Drift

Pushes to main deploy through the CI `deploy` job on Jupiter's self-hosted runner, which writes the commit it shipped to `.last-deployed-sha` in the live checkout. A commit can pass CI and still never deploy: GitHub keeps one pending run per concurrency group and cancels it when another arrives, a deploy can fail or time out, and a stopped runner deploys nothing. `orchestrator/jobs_deploy_drift.py` (every 10 min, first run 60 s after start; **off unless `DEPLOY_DRIFT_REPO` is set**, e.g. `mexirab/brain_gateway`) reads the marker through the read-only repo mount (`DEPLOY_MARKER_PATH`, default `/opt/gateway_mvp/.last-deployed-sha`) and lists main's latest 20 push runs of `ci.yml` from the GitHub REST API. A run passed CI when every job of its latest attempt except "Deploy to Jupiter" succeeded; a finished run with no job of that name counts as `deploy_job_missing` (rename `DEPLOY_JOB_NAME` in the module with the job). Unauthenticated (public repo, 60 req/h per public IP, shared with the LAN; the check uses ~6/h, up to ~42/h during bursts of pushes); optional `DEPLOY_DRIFT_GITHUB_TOKEN` = a fine-grained token with public-repo read-only access and no permissions — never the runner's or the owner's `gh` login. Metrics: `bgw_deployed_commit_info{commit}` (12-hex SHA, one series), `bgw_deployed_commit_timestamp_seconds` (marker mtime), `bgw_deploy_undeployed_green_commits`, `bgw_deploy_undeployed_green_since_timestamp_seconds` (CI-pass time of the OLDEST undeployed green commit; 0 = in sync, NaN = unknown), `bgw_deploy_drift_check_total{result}` (`in_sync`, `behind`, `not_on_main`; `partial` = job lookups ran out during a burst of pushes, retried next check; failures `marker_missing`, `marker_invalid`, `deploy_job_missing`, `github_error`, `rate_limited`). After a failure the drift gauges keep their values while the marker is unchanged and go NaN after a new deploy. Grafana row "Deploys (CI → Jupiter)" (`brain_gateway_sre.py`). Known limit: a deploy job that ships origin/main's tip at pull time (rather than the commit whose CI passed) can mark a commit whose own CI is still running or later fails; drift then reads `in_sync`.

| Alert | Source | Fires when | First check |
|-------|--------|-----------|-------------|
| `DeployDrift` | Prometheus `deploy_health` | A commit on main passed CI > 40 min ago and the deployed commit hasn't reached it, for 10 m (~50 min after CI passed; deploys normally land ~3 min after) | GitHub Actions → the newest main run. Deploy job **cancelled** (dropped pending run) → re-run it. **Failed / timed out** → read its log, fix, re-run. **Queued** → runner down: `systemctl status actions.runner.mexirab-brain_gateway.jupiter.service` on Jupiter. Holding deploys on purpose → silence it |
| `DeployDriftCheckFailing` | Prometheus `deploy_health` | ≥ 4 failed checks (`result=~"marker_missing\|marker_invalid\|deploy_job_missing\|github_error\|rate_limited"`) in 1 h, for 30 m. `DeployDrift` is blind meanwhile | Loki `{container="brain-orchestrator"} \|= "[DEPLOY_DRIFT]"` (HTTP status / cause; a repeat of the same cause logs at DEBUG only, a new cause at WARNING); the counter's `result` label names the current failure. `marker_*`: no `.last-deployed-sha` in the checkout, or the `/opt/gateway_mvp` mount is broken. `github_error`: api.github.com unreachable, or a wrong `DEPLOY_DRIFT_REPO` / token. `deploy_job_missing`: the CI deploy job was renamed — update `DEPLOY_JOB_NAME`. `rate_limited`: set `DEPLOY_DRIFT_GITHUB_TOKEN` |

## USB Storage (Jupiter `/mnt` disks)

**Status (checked 2026-11-26):** the host units below are installed on Jupiter (`usb-storage-stale-check.timer` enabled, installed copy `/usr/local/sbin/restart-stale-mount-containers`). The data disks now sit on internal SATA (`lsblk` shows `sata`, not `usb`). The udev rule matches by filesystem UUID, so the units still cover any disk dropout and re-enumeration.

One USB enclosure (SATA disks behind a JMicron JMS567 bridge) holds `/mnt/logging` (Prometheus TSDB, Loki, Grafana, Alertmanager), `/mnt/documents` (Paperless media + Postgres) and `/mnt/media` (Immich library + Postgres, Audiobookshelf). A dropout re-enumerates every disk under new `sdX` names. Two failure modes, both seen:

| Date | What happened | Covered by |
|------|---------------|-----------|
| 2026-07-15 | Dropped 65 s, nothing remounted; Prometheus crashlooped on the bare mountpoint | `usb-storage-remount.service` + paging `LoggingMountMissing` / `DocumentsMountMissing` / `MediaMountMissing` |
| 2026-10-31 | Dropped ~3 s, host remounted in 10 s (`*MountMissing` green) — but every running container kept the old, dead filesystem (a bind mount resolves at container start). Prometheus WAL writes failed with EIO, so no threshold alert fired for 3 days; Loki/Grafana/Paperless/Immich Postgres hit I/O errors | `usb-storage-restart-stale.service`, `usb-storage-stale-check.timer`, `PrometheusNotIngesting`, `StaleMount*` |

**Host units** (repo copies in `scripts/usb-storage/`; installed by hand, CI never touches them):

| Unit | Does |
|------|------|
| `usb-storage-remount.service` | Started by udev (`/etc/udev/rules.d/99-usb-storage-remount.rules`, matched by filesystem UUID — `ENV{ID_BUS}=="usb"` never fires behind the SATA bridge) when a disk appears: `sleep 5`, `mount -a`, then `--no-block` start of the restart unit. Kept fast on purpose (udev start requests merge into a running oneshot). |
| `usb-storage-restart-stale.service` | `restart-stale-mount-containers --fix`: stop+start each RUNNING container whose `/mnt` bind is on a different device (mountinfo major:minor) than the host mount now holding it — monitoring first, then compose `depends_on` order. Re-checks before stop, re-checks the disk between stop and start (vanished → left STOPPED, counted as a failure, run ends), verifies after start. Never restarts a container with any bind on a missing disk, never starts a stopped container, skips paused/`--rm`/one-off. Up to 3 passes if the watched mounts change; 15-min deadline. Failures persist in `/var/lib/restart-stale-mount/failed.json`. |
| `usb-storage-stale-check.service` + `.timer` | Check only, every 10 min: counts stale containers, re-evaluates `failed.json` (a hand fix clears `StaleMountRestartFailed`). Never restarts anything. |

Script: `scripts/restart_stale_mount_containers.py` (stdlib, root; runs from the installed copy `/usr/local/sbin/restart-stale-mount-containers`, never from the checkout; docstring = spec). Textfile metrics in `/home/labadmin/node_exporter/textfile_collector`: `jess_stale_mount.prom` (`jess_stale_mount_containers`, `jess_stale_mount_restart_failures`, `jess_stale_mount_check_last_run_timestamp_seconds`) and `jess_stale_mount_restart.prom` (`jess_stale_mount_restarted_containers`, `jess_stale_mount_last_restart_timestamp_seconds` — only `--fix` runs that restarted something). Nothing is written while `docker.service` is inactive.

**Alerts** (`brain_gateway_critical` group):

| Alert | Tier | Fires when |
|-------|------|-----------|
| `PrometheusNotIngesting` | **pages** | `absent(up{job="prometheus"})` for 5m: Prometheus evaluates rules but stores nothing. Deliberately unguarded (a guard reads the same broken TSDB). Inhibits `ClosetTemperatureSensorMissing`. Does NOT cover a dead/hung Prometheus — that needs the external dead-man's switch (PR #159, not installed) |
| `StaleMountContainers` | quiet | `jess_stale_mount_containers > 0` for 15m — automatic restart didn't run or didn't work |
| `StaleMountRestartFailed` | quiet | `jess_stale_mount_restart_failures > 0` — a `--fix` restart failed and the container is still not on the live disk (may be STOPPED); clears at the next check once fixed |
| `StaleMountCheckNotRunning` | quiet | Check timestamp > 1h old for 15m — timer dead, script missing, or dockerd down |
| `StaleMountContainersRestarted` | quiet (FYI) | For 1h after a `--fix` run moved ≥ 1 container — recovery worked; every dropout is still a hardware warning (cable, enclosure PSU, USB controller), and logs written to the dead disk are gone |

Until the units are installed the `jess_stale_mount*` metrics are absent and the four `StaleMount*` alerts cannot fire; `PrometheusNotIngesting` works as soon as the rules are reloaded.

**Runbook** (Jupiter):

```bash
journalctl -k | grep -i 'usb disconnect'          # was there a dropout?
lsblk -o NAME,TRAN,SIZE,MOUNTPOINT                # are the disks back?
sudo systemctl start usb-storage-remount.service  # mount -a, then stop+start containers still on the old disk
journalctl -u usb-storage-restart-stale -n 40     # what it restarted / what failed
journalctl -u usb-storage-stale-check -n 20       # latest 10-min check: which containers are stale
# Is a container on the live disk? These two must name the same device:
docker exec prometheus grep /prometheus /proc/mounts
findmnt -n -o SOURCE /mnt/logging
```

Manual fallback: `docker stop <name> && docker start <name>` per container, databases first (e.g. `paperless-db` before the Paperless app). Never `docker compose start` a whole project: it also starts services deliberately left stopped, and Immich's ML container cannot start on this host (no `/dev/kfd`), which aborts the command before `immich_server`. Never start a container whose disk is still missing — it would write onto the root filesystem under the mountpoint (an empty Postgres data dir = a fresh initdb). Known gap: with dockerd live-restore, containers outlive a dead dockerd, so a stale one is only seen by the first check after dockerd is back.

**Install / update** (on Jupiter, from the live checkout, after merge; same steps as the header of `scripts/usb-storage/usb-storage-remount.service`):

```bash
sudo install -m 0755 -o root -g root scripts/restart_stale_mount_containers.py \
    /usr/local/sbin/restart-stale-mount-containers
sudo install -m 0644 -o root -g root scripts/usb-storage/usb-storage-remount.service \
    scripts/usb-storage/usb-storage-restart-stale.service \
    scripts/usb-storage/usb-storage-stale-check.service \
    scripts/usb-storage/usb-storage-stale-check.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now usb-storage-stale-check.timer
sudo systemctl start usb-storage-stale-check.service     # first check, no restarts
journalctl -u usb-storage-stale-check -n 5               # expect "done: 0 stale, 0 unresolved failure(s)"
```

Re-run the `install` lines after any change to the script or units. The udev rule is unchanged; `scripts/usb-storage/99-usb-storage-remount.rules.example` shows its shape (UUIDs must match `/etc/fstab`; `sudo udevadm control --reload` after editing).

## Container → host firewall (Jupiter)

A host unit limits which Jupiter host ports Docker containers can reach. Installed 2026-11-22 in **observe** mode (logs, blocks nothing); switching to enforce is a manual owner step behind the gates in Observe below. Before it, every container on an ordinary network reached SSH, SMB, Pi-hole, HA, Netdata, node-exporter and the rest; over IPv6 link-local, so did a container with `NET_RAW`. ufw is inactive.
- Design and measurements: `docs/internal/CONTAINER_HOST_REACHABILITY.md`.
- Code: `scripts/container-firewall/` (stdlib Python, runs as root from the installed copy `/usr/local/sbin/jess-docker-input`; live config `/etc/jess-docker-input.conf`). The script's docstring is the spec.

**How it works.**
- **Chains:** `JESS-DOCKER-IN` (IPv4) and `JESS-DOCKER-IN6` (IPv6). Both are jumped from the top of INPUT for `-i br-+` and `-i docker0` **only**. LAN, tailnet and loopback traffic never enters them, so SSH can't be locked out.
- **What passes:**
  - replies to connections the host opened;
  - the `allow` lines in `/etc/jess-docker-input.conf`, checked on every packet, so a connection opened before enforce, or to a port later removed, is cut.
- **IPv6:** the IPv6 chain has no allow lines.
- **Everything else:** counted and logged (rate-limited, kernel header fields only), then:
  - **observe:** passed;
  - **enforce:** rejected (TCP) or dropped.
- **Source bridge:** a packet arrives on the bridge of its container's **default-route** network. So the allowed networks are dedicated ones that carry their members' default route through compose `gw_priority`:

  | Network | Members | Fixed bridge | Allowed host ports |
  |---|---|---|---|
  | `gateway_nerves_host-access` | orchestrator | `br-jess-hostacc` | HA 8123, Pi-hole 8053, VoxCPM 8004, 8888 hairpin |
  | `monitoring_host-scrape` | prometheus, blackbox-exporter | `br-jess-scrape` | Conjure 5050, VoxCPM 8004 (TTS probe), node-exporter 9100, GPU exporter 9400, Netdata 19999 |

  - Container-to-container traffic and published ports reached from another network (Docker DNAT → FORWARD) never enter the chains.
  - A one-network `scripts/container-firewall/probe_host_ports.py` container shows what each network reaches.
- **Watcher** (`jess-docker-input watch`, unit `jess-docker-input.service`):
  - refills each chain atomically (`*-restore --noflush`);
  - re-checks every 60 s and on Docker network create/destroy: a recreated network, an edited chain, or a jump displaced by a tailscaled restart is repaired;
  - on a bad config or an unreachable dockerd, leaves the chains as they are;
  - a clean stop removes the chains; a crash keeps them for the restart.

**Metrics** (textfile `jess_docker_input.prom` in `/home/labadmin/node_exporter/textfile_collector`, every 60 s):

| Metric | Meaning |
|---|---|
| `jess_docker_input_last_check_timestamp_seconds` | heartbeat |
| `jess_docker_input_last_apply_timestamp_seconds` | last chain reload |
| `jess_docker_input_started_timestamp_seconds` | watcher start |
| `jess_docker_input_check_ok` | last sync succeeded |
| `jess_docker_input_enforcing` | 1 = enforce |
| `jess_docker_input_networks_missing` | allow-listed networks that don't exist |
| `jess_docker_input_networks_uncovered` | bridges outside the jumps: bridge name not `br-*`/`docker0`, or IPv6 on |
| `jess_docker_input_unmatched_packets_total{family}` | packets no rule allowed (resets on a chain reload) |
| `jess_docker_input_logged_packets_total{family}` | of those, the ones that were logged |
| `jess_docker_input_info{sha256}` | which script revision is installed |

**Alerts** (group `container_firewall`, all `pushover-quiet` with a 24 h repeat):

| Alert | Fires when | First check |
|-------|-----------|-------------|
| `ContainerFirewallNotRunning` | heartbeat > 5 min old, for 5 m | `systemctl status jess-docker-input`, `journalctl -u jess-docker-input -n 30` |
| `ContainerFirewallCheckFailing` | `check_ok == 0`, or an uncovered bridge, or (enforce) a missing allow-listed network, for 15 m | the journal names the cause; `sudo jess-docker-input render` |
| `ContainerFirewallRejecting` | enforce mode blocked packets in the last 15 m | `sudo jess-docker-input summary --hours 1` |
| `ContainerFirewallStillObserving` | still in observe after 72 h | nudge to finish the rollout; drop the rule once enforce is on for good |

### Changing the layout

- The repo copy of `jess-docker-input.conf` stays at `mode observe` (the safe default). Only the `/etc` copy is switched to enforce, by hand.
- Adding a network to the orchestrator, prometheus or blackbox-exporter: keep `gw_priority: 1` on `host-access` / `host-scrape`. If the default route moves, their host traffic arrives on another bridge, which enforce mode blocks.
- A container that needs a host port gets its own default-route network and allow line. Allow-listing is per network, so never add members to `host-access` or `host-scrape`: a new member gets every port of that line.
- A bridge named outside `br-*`, or with IPv6 on, is not covered (`jess_docker_input_networks_uncovered`).
- Guards: `orchestrator/tests/test_container_firewall_layout.py` (compose layout + conf; the compose tests skip in the throwaway test container, which doesn't mount the compose files) and `orchestrator/tests/test_jess_docker_input.py` (fake host).

### Install or upgrade

A manual owner step (CI never deploys the unit). Run on Jupiter, from the live checkout, after the merge:

```bash
sudo install -m 0755 scripts/container-firewall/jess_docker_input.py /usr/local/sbin/jess-docker-input
sudo install -m 0644 scripts/container-firewall/jess-docker-input.service /etc/systemd/system/
# first install only (the /etc copy is the live config; don't overwrite it on an upgrade):
sudo install -m 0644 scripts/container-firewall/jess-docker-input.conf /etc/jess-docker-input.conf
sudo systemctl daemon-reload && sudo systemctl enable jess-docker-input && sudo systemctl restart jess-docker-input
```

Expected output:
- `sudo jess-docker-input status`: the first line `script sha256:` equals `sha256sum scripts/container-firewall/jess_docker_input.py`, followed by both chains.
- `journalctl -u jess-docker-input -n 3`: `applied ipv4+ipv6 mode=observe ...`.
- `sudo iptables -S INPUT | head -3` and `sudo ip6tables -S INPUT | head -3`: the two `jess-docker-input` jumps first.

### Observe (gates before enforce)

1. **Monitoring healthy for 24 h first.** Observe mode can't see flows that aren't happening. Wait for:
   - `up{job=~"node-exporter|netdata|conjure"}` = 1 (Jupiter targets);
   - `probe_success{service="conjure"}` = 1;
   - Alertmanager running.
2. **Compose change deployed** (PR #176; done 2026-11-24): `docker network ls | grep -E 'host-access|host-scrape'` lists both networks.
   - `docker inspect -f '{{json .NetworkSettings.Networks}}' brain-orchestrator` shows `host-access` with `GwPriority` 1.
   - The same holds for `prometheus` and `blackbox-exporter` with `host-scrape`.
   - The two temporary `TRANSITION` allow lines (gateway-net, monitoring-net) were removed from `/etc/jess-docker-input.conf` and the repo copy after that check. On a fresh install there are none.
3. **Observe for 24 h**, counted from the last config change (`journalctl -u jess-docker-input | grep applied`; for the 2026-11-24 layout that was 01:47 UTC). `summary` reads across reboots. Keep all of these inside the window: the 03:30–04:05 backups, the 07:00 self-audit, one CI deploy, and Paperless running. (The Alertmanager → orchestrator webhook goes through DNAT/FORWARD, so it never enters this chain.)
4. **Read the summary:**
   - `sudo jess-docker-input summary --hours 24`: every row is either a known probe or something to explain. A legitimate (network, port) pair goes into the allow-list.
   - `sudo jess-docker-input status`: both allow rules show packets.
5. **Alerts deployed:** `ContainerFirewall*` appear in Prometheus `/api/v1/rules`.

### Switch to enforce

```bash
diff /etc/jess-docker-input.conf scripts/container-firewall/jess-docker-input.conf   # expect no output: /etc = repo
sudo sed -i 's/^mode observe$/mode enforce/' /etc/jess-docker-input.conf
sudo systemctl reload jess-docker-input     # fails loudly on a bad config, old rules stay
sudo jess-docker-input status | grep -E 'REJECT|DROP'
```

Check with **new** connections (an established one is not a test):

```bash
# orchestrator -> HA: 401 without a token proves the port is reachable (no token used or printed)
docker exec brain-orchestrator python -c "import httpx;print(httpx.get('http://10.0.0.248:8123/api/').status_code)"
# a network with no allow line: expect 'refused' everywhere
docker run --rm --cap-drop ALL --network homepage_default \
  -v "$PWD/scripts/container-firewall/probe_host_ports.py:/probe.py:ro" \
  --entrypoint python gateway_nerves-orchestrator -I /probe.py --label homepage_default
```

Expected results:
- The HA check prints `401`.
- The probe shows `"open": []` for every address, and DNS answers `timeout`. Container DNS still works through Docker's resolver to the router.
- One `ContainerFirewallRejecting` notice follows; that one is expected.
- Prometheus targets `node-exporter` (Jupiter), `netdata` and `conjure` stay up, and `probe_success{service="conjure"}` stays 1.

### Rollback

- **Soft:** set `mode observe` and run `sudo systemctl reload jess-docker-input`.
- **Off:** run these, then check that `sudo iptables -S INPUT | grep -c jess-docker-input` prints `0`:

  ```bash
  sudo systemctl disable --now jess-docker-input
  sudo rm /home/labadmin/node_exporter/textfile_collector/jess_docker_input.prom
  ```

- **Emergency (unit broken):** `sudo /usr/local/sbin/jess-docker-input remove`. Or by hand (the comment match is part of the rule):

  ```bash
  sudo iptables -D INPUT -i br-+ -m comment --comment jess-docker-input -j JESS-DOCKER-IN
  sudo iptables -D INPUT -i docker0 -m comment --comment jess-docker-input -j JESS-DOCKER-IN
  sudo ip6tables -D INPUT -i br-+ -m comment --comment jess-docker-input -j JESS-DOCKER-IN6
  sudo ip6tables -D INPUT -i docker0 -m comment --comment jess-docker-input -j JESS-DOCKER-IN6
  ```

  Stop the unit first, or its drift check puts the jumps back within 60 s.

### Known limits

- **Allow-list granularity:** per network, not per container. That is why the allowed networks hold only the containers that need them.
- **FORWARD is untouched:** container → LAN and container → internet still work for every container. `DOCKER-USER` rules would be a separate change.
- **The LAN and the tailnet** still reach the host services (ufw inactive).
- **Containers holding the Docker socket** (promtail, Homepage) are root-equivalent. No firewall rule contains them.
- **Fail-open windows of seconds:** at boot (containers start before the first apply) and at shutdown.
- **Kernel log lines** are not shipped to Loki (Jupiter promtail collects Docker and Conjure logs only), so read them with `summary`.
- **`wyoming-whisper` / `wyoming-jessica-tts`** (main compose, no profile, not running on Jupiter) sit on gateway-net. If they are ever started on Jupiter they would reach VoxCPM through `host.docker.internal`, which enforce mode rejects: give them their own default-route network and allow line, never re-allow gateway-net.
- **Leftover backup:** `/etc/jess-docker-input.conf.with-transition` holds the pre-2026-11-24 allow-list (not loaded). Delete it once enforce has settled.

## Architecture

```
Jupiter: Grafana ← Prometheus ← Loki ←── Promtail (Jupiter-local containers)
                        ↑              ↑ │
         node_exporter + gpu_exporter  │ └── ruler ──> Alertmanager
              on all GPU nodes         └── loki-push-gw :3101 (LAN, Helios IP + token)
                                              ↑
                                         Promtail on Helios (journald)

         Prometheus ── alerts ──> Alertmanager (127.0.0.1:9093) ──> Pushover
```
