# Developer guide

This is the contributor / hacker doc. End users installing Brain Gateway should read [`README.md`](../README.md). AI coding assistants should read [`CLAUDE.md`](../CLAUDE.md) for the codebase tour + post-change pipeline.

---

## Architecture in 30 seconds

```
User → Dashboard /chat (or any OpenAI client) → Orchestrator → Unified agentic loop
                                                                │
                                                                ├─► Primary LLM (vLLM, Qwen3.6-27B INT4)
                                                                ├─► ChromaDB (mempalace memory)
                                                                ├─► Home Assistant API
                                                                ├─► TTS (Qwen3-TTS) / STT (Parakeet TDT)
                                                                ├─► SearXNG web search
                                                                └─► Tool registry (decorator-based)
```

**Single model, single loop.** No router, no delegation, no v6 hybrid. The primary handles conversation *and* tool execution in one OpenAI-style function-calling loop. See `ARCHITECTURE.md` for the full data flow.

---

## Repo layout

| Path | What's there |
|------|--------------|
| `orchestrator/` | FastAPI app, unified loop, tool handlers, all the brain logic |
| `frontend/` | Next.js 14 dashboard (App Router); served on port 3001 |
| `tts/` | Qwen3-TTS server + Parakeet STT server + Wyoming bridges |
| `scripts/` | One-shot helpers: `detect_hardware.sh`, `model_layer_smoketest.sh`, `setup.sh`, `reindex_rag.py` |
| `monitoring/` | Prometheus + Grafana + Loki stack (docker compose, advanced profile) |
| `docs/` | User-facing docs (install, hardware, env vars, feature guides) |
| `docs/internal/` | Maintainer's Helios runbook + historical migration plans |
| `jess-features/` | ADHD feature specs (F-001 → F-014), one per file |
| `rag/` | RAG ingest script |
| `monitoring/grafana/dashgen/` | Python generator for the Grafana dashboards (don't hand-edit the JSON) |

The load-bearing files, with the rule to know before editing each, are in [`CLAUDE.md`](../CLAUDE.md) → **Key Files**. The rest: Module map below.

---

## Module map

Everything in `orchestrator/` follows `<feature>_manager.py` / `routes_<feature>.py` / `jobs_<feature>.py`, and a module's docstring is usually its spec. Never put `secret` or `token` in a file name: `.gitignore` ignores `*secret*` and `*token*`, so the file is silently never committed (and the read-only self-investigator refuses to open it). Modules that aren't in CLAUDE.md → Key Files but are easy to miss:

| Area | Modules | Documented in |
|------|---------|---------------|
| Context meter | `context_usage.py` (how full the brain's context is: measured, estimated for Jess, overflow reply) | `TECHNICAL_REFERENCE.md` → Context Meter |
| ADHD features | `focus_manager.py` (Pomodoro, ambient audio, body doubling; Pi-hole blocking deprecated here), `brain_dump_manager.py` (capture, categorize, dedup, route to RAG or reminders), `routine_manager.py` (step-by-step morning/evening TTS guidance), `progress_tracker.py` (daily stats, streaks, daily/weekly TTS summaries), `backlog_manager.py` (durable task backlog; `ordered_open()` is the one surfacing order) + `work_hours.py` (work / personal: which area goes first now, from the profile's `work:` window) | `jess-features/F-00x-*.md`; `TECHNICAL_REFERENCE.md` → Tasks (backlog) |
| Settings page backends | `routines_config.py` (`/api/config/routines`: writable shadow `/app/data/routines.yaml` over the read-only `/app/config/routines.yaml`; `merge_with_existing()` keeps power-user step fields; `reload_routines_and_reschedule()` re-registers `routine_<id>` crons), `announcement_routes.py` (announcement category → speaker, `route_for()`, empty = legacy env-var speaker), `media_presets.py` (`/api/config/media_presets`: the sounds / music chat may play by name; `ha_guard` resolves `play_media` `preset` here), `selfcare_schedule.py` (`/app/data/selfcare_schedule.yaml` accessors incl. `is_quiet_day`), `recurring_reminders.py` (`expand_due_reminders()` every 5 min: cron rules → one-shot `reminders` rows), `config_writer.py` (`atomic_write_yaml()`, `log_config_change()`, credential-redacting `_redact()`) | each docstring; `TECHNICAL_REFERENCE.md` |
| Home Assistant | `ha_integration.py` (entity discovery + service-call wrapper), `ha_registry.py` (read-only entity/device/area registries over the WebSocket API, cached 600 s, never raises; feeds `/home` and the `ha_guard` category check) | `TECHNICAL_REFERENCE.md` → Home Assistant |
| Calendar | `caldav_calendar.py` (Radicale client: REPORT + `<C:expand>` reads, UTC `.ics` PUT with `If-None-Match: *`) | `docs/CALENDAR.md` |
| Delivery | `inbox.py` + `webpush_manager.py` (dashboard inbox cards; self-hosted VAPID Web Push with an endpoint allow-list) | `docs/FRONTEND.md` → Dashboard Inbox + Web Push |
| Helios power | `helios_power.py` (wake / sleep / status through the HA smart plug; never raises; default-off `HELIOS_WAKE_ENABLED`) | `TECHNICAL_REFERENCE.md` |
| Spreadsheets | `grist_client.py` (`GRIST_DOCS` allow-list, label ↔ column-id mapping, `write_unknown` on unconfirmed writes, never raises) | `docs/SPREADSHEETS.md` |
| Spreadsheet files (LibreOffice) | `sheet_files.py` (finding and opening files), `sheet_parser.py` (the child process that reads them, memory- and CPU-limited but not a full sandbox; imports nothing from the orchestrator) | `docs/LIBREOFFICE.md` |
| Deploy drift | `jobs_deploy_drift.py` (`.last-deployed-sha` vs main's newer CI-green pushes; behind `DEPLOY_DRIFT_REPO`) | its docstring; `monitoring/README.md` → Deploy Drift |
| Voice satellite | `voice_match.py` (per-room voiceprint filter, a TV filter and not security; CLI `python -m orchestrator.voice_match …`), `audio_stream.py` (progressive WAV streams for long satellite replies) | `docs/VOICE_AND_TTS.md` |
| Workouts + meals | `workout_manager.py` (plan generator, progression, deload weeks), `workout_setup.py` (program + location CRUD, audited), `exercises_seed.py` (catalog upserted at startup; the seed is the only writer, so manual `exercises` edits are reverted), `exercise_library.py` (operator-fetched how-to photos), `meal_manager.py` (calorie logging, photo estimate) | `docs/WORKOUTS_AND_MEALS.md` |
| Pantry (F-015) | `pantry_manager.py`, `receipt_scanner.py`, `routes_pantry.py` (mounted only with `PANTRY_ENABLED`), `pantry_consumption.py`, `meal_planner.py`, `diet_profiles.py` | `docs/PANTRY.md` |
| Light Phone bridge | `routes_light.py` (`/light/v1` + owner `/api/light`), `light_auth.py` (token, limits, edge confinement, bridge startup: `start_bridge`), `light_push.py` (devices, pairing, wake-ups), `light_chat.py` (chat jobs, the voice-relay marker), `light_voice.py` (tap to talk + spoken replies), `light_photo.py` (photos from the phone, RAM only), `light_media.py` + `routes_light_media.py` (what Jess made, for the phone), `light_shortcuts.py` (HA shortcuts + room lights), `stt_client.py` (STT on Helios, shared with Telegram), `request_body.py` (`read_capped`: bodies read with a hard cap) | `docs/LIGHT_PHONE.md`, `TECHNICAL_REFERENCE.md` → Light Phone API |
| Error text | `redaction.py` (`redact_secrets()`: configured secret settings, the profile-YAML backend api_keys and URL `user:pass@` out of the error text `tool_registry.execute_tool` returns to the model; `RedactSecretsFilter` does the same to every log line on the root handler, uvicorn's handler and `log_ring`; both backstops, call sites stay class-only) | its docstring; `TECHNICAL_REFERENCE.md` → Tool Result Cap |
| JSON from outside | `json_depth.py` (`loads_bounded(text, limit)`: nesting check, then `json.loads`; on Python 3.11 a RecursionError caught after a deep parse can still fail finalizers). New code that parses bodies, upstream replies, tool arguments or files uses it; most older routes don't yet. Decode bytes as UTF-8 first; parse big untrusted bodies in `asyncio.to_thread` | its docstring (rules, converted sites, cost) |
| Helios log shipping | `monitoring/promtail/promtail-helios.yml` (Helios journal only, no Docker socket → `loki-push-gw` on Jupiter) | `monitoring/README.md` |

---

## Local development

```bash
# Rebuild + restart the orchestrator after a Python change
docker compose up -d --build orchestrator

# Tail orchestrator logs
docker logs brain-orchestrator --tail 50 -f

# Run the test suite (tests live in orchestrator/tests/; throwaway container from the orchestrator image;
# /tmp on tmpfs because the suite fsyncs heavily (SQLite, atomic writes) — ~4x slower on Jupiter's busy NVMe without it,
# ~2 min with it; the data/ mount is needed by test_palace_system_wing.py, which reads data/palace.yaml)
docker run --rm --tmpfs /tmp:rw,exec,size=8g -v "$PWD/orchestrator:/app/orchestrator:ro" -v "$PWD/scripts:/app/scripts:ro" -v "$PWD/data:/app/data_repo:ro" -v "$PWD/data:/app/data:ro" -w /app gateway_nerves-orchestrator \
  sh -c "pip install -q pytest pytest-asyncio respx && python -m pytest -o asyncio_mode=auto -p no:cacheprovider orchestrator/tests -q"
# The image carries the deployed requirements.txt: a branch that adds a package (e.g. anthropic + httpx2/httpcore2,
# 2026-11-24) must add its pinned lines to that pip install until it deploys, or collection fails on the import.

# Rebuild the frontend
docker compose up -d --build --force-recreate frontend

# Validate compose stanzas without starting anything
docker compose --profile models config
```

**Post-change pipeline (mandatory).** Every code change runs through the `review-change` skill: reviewer agents in parallel (code-reviewer + security + prod-support, plus frontend / hacker when the diff warrants), then the `unit-test` and `docs-updater` skills. Spec: [`.claude/skills/review-change/SKILL.md`](../.claude/skills/review-change/SKILL.md).

**Writing tests** (`orchestrator/tests/`):

- **Async:** plain `async def test_*`, never `@pytest.mark.asyncio`. Auto mode is required: `conftest.py` refuses to run unless `asyncio_mode=auto` (`pyproject.toml` sets it; the container command passes `-o asyncio_mode=auto`).
- **Shared fixtures:** `conftest.py` (`tmp_db`, `mode_router`, autouse resets) and `fixtures_<area>.py` (`loop`, `ha_voice`, `delivery`, `selfcare`, `pantry`, `memory`, `ops`, `coder`). Each area module lists its fixtures in `__all__` with area-prefixed names; conftest imports them suite-wide and refuses a name exported twice or clashing with its own. Plain helpers in those modules are imported by name.
- **Helpers:** `_helpers.py` — `load_script(path, name)` imports a host script by path (`scripts/…`, `monitoring/…`, files without `.py` too); `metric_value(metric, sample="", **labels)` reads a Prometheus metric through `collect()` (sums matching series; a series never created reads 0.0).
- **No cross-imports:** a test file never imports another test file; shared code goes in `fixtures_<area>.py` or `_helpers.py`.
- **No import guards:** no `_can_import` / skip-if-import-fails; the image has every dependency, so a failed import is a failure.
- **Test the real code:** import what you test; no copies of production code, no tautologies (why five files were deleted 2026-11-25).
- **`tmp_db`** is a file copy of a state_store DB built once per session by the real `init_db()` (~100 fsyncs per `init_db`, 400+ users of the fixture).
- Tests that read files outside `orchestrator/`, `scripts/` and `data/` (compose files, `coder/`, `monitoring/`, `tts/`, `frontend/src`, `.github`) skip in the plain container; mount the ones you need read-only under `/app/` to run them (a few are host-only, e.g. `test_jupiter_deadman.py`).

**Test ids must stay ≤ 300 chars.** CI runs `pytest -v`, which prints every node id, and a parametrize value with no id becomes the id (pytest 9.2+ shortens a single str value over 100 chars by default, but explicit ids, `ids=` callables and multi-argument ids have no limit). `orchestrator/tests/conftest.py` (`MAX_NODEID_CHARS`) fails collection with exit code 4 when any id is longer, printing only the test function, count and length. Give big cases a short id: `pytest.param("9" * 400, id="400-digits")`, or `ids=[...]` on `@pytest.mark.parametrize`. Why: two tests parametrized with ~1 MB strings stalled the CI test job for 25+ min (2026-10-26). Guard tests: `orchestrator/tests/test_nodeid_length_guard.py`.

---

## CI and auto-deploy

`.github/workflows/ci.yml` runs on PRs to `main` and pushes to `main`. The repo is public, so CI logs are too: steps must never print secrets, `.env` values or personal content (the deploy's checkout guard prints only a count of local changes; the SearXNG step prints container state, never its logs).

| Job (`name:`) | Timeout (min) | What |
|---------------|---------------|------|
| Python Lint & Format | 10 | ruff check + format check on `orchestrator/`, `coder/`, `scripts/jess-coder` and `scripts/jupiter-kiosk/` (ruff version pinned) |
| Grafana Dashboards In Sync | 10 | regenerates `monitoring/grafana/dashgen/`, fails on drift |
| Suite Theme In Sync | 10 | theme generator tests + `theme/build.py` drift check |
| Python Tests | 15 | installs CPU-only torch from the PyTorch CPU index first (skips ~3 GB of CUDA wheels; pip cache keyed on `orchestrator/requirements.txt`), then `pytest orchestrator/tests/ -v` with `HF_HUB_OFFLINE=1` like the image (no embedding-model download; tests stub it). ~3 min (first run 2026-11-25, cold pip cache: 54 s install, 36 s collection, 1 min 50 s run); was ~7 min with the CUDA wheels (2.5 min install, ~50 s collection, ~3.5 min run) |
| Frontend Lint & Type Check | 15 | ESLint, `tsc --noEmit`, `npm test` |
| Docker Build (orchestrator) | 25 | builds the orchestrator image; also the coder box image (`coder/`, `docs/CODER.md`) + offline smoke checks when its inputs changed (`coder/`, `orchestrator/{Dockerfile,requirements.txt,embedding_pin.py}`) |
| Deploy to Jupiter | 45 | push to `main` only; self-hosted runner on Jupiter (`actions.runner.mexirab-brain_gateway.jupiter.service`), operates on the live checkout `/home/labadmin/gateway_nerves`; concurrency group `deploy-jupiter`, a running deploy is never cancelled |

**Deploy job steps:**

1. **Fast-forward the deploy checkout.** Refuses unless the checkout is on `main` with no modified tracked files, no untracked files under `orchestrator/` or `frontend/`, and no untracked compose(.override) file at the root (local changes are reported as a count only). `git fetch --no-write-fetch-head origin main` (3 tries), then `git merge --ff-only <github.sha>`: it ships the commit whose CI passed, not main's tip, and only while that commit is still on `origin/main` (force-push guard). Refuses if HEAD has commits not on `origin/main`. If the checkout was already past that commit and the last deploy (a manual pull, or a deploy that stopped partway), it refuses when that commit's CI is not known to have passed or its `ci.yml` differs. **Catch-up:** GitHub keeps one pending run per concurrency group and cancels it when another arrives (in any commit order), so the step also fast-forwards to the newest first-parent commit on `origin/main` (≤20 back) whose push run passed every job except "Deploy to Jupiter" and whose `.github/workflows/ci.yml` is identical to the running one. Reads runs via `gh api` with the job's read-only token (`contents: read`, `actions: read`); an API failure → warning, only `github.sha` ships.
2. **Rebuild changed services.** Diffs `.last-deployed-sha` (what's running) → HEAD with `git diff --no-renames` and rebuilds/recreates only what changed (orchestrator, frontend, SearXNG, Grist, monitoring, LibreOffice once set up — per-service rules in the step). A change confined to `orchestrator/tests/` does not rebuild the orchestrator (not in the image; a recreate drops RAM-only state). Before recreating the orchestrator it runs a pre-flight `python -m orchestrator.embedding_pin check` from the new image against the live `data/hf_cache` (`--network none`, read-only, ~10 s): if the new code can't load the embedding model offline from the pinned commit, the step fails with the old orchestrator still running and the error names the `fetch` command. Writes the marker on success.
3. **Health check.** Orchestrator `:8888/health` and frontend `:3001`, up to ~90 s each (18 tries; orchestrator startup is normally 13-21 s, ~36 s when Docker's DNS stalls an internet call it makes). On failure it prints only the container's state (status, restarts, start time). Then `bgw_embedding_healthy` must be 1 (read via `docker exec` + `/metrics`, 30 s timeout: `/metrics` takes ~6 s while Helios sleeps; 0 = memory off, the deploy fails with the `embedding_pin fetch` fix; unreadable = warning).
4. **Coder box image + isolation self-test (when enabled).** Only while `.env` has `CODER_ENABLED=true` (`jess-coder enabled`): `jess-coder build --if-stale` (rebuilds when the image's input-hash label is stale), then the isolation self-test from a real box on coder-net. A failure fails the run; the log shows only the names of failed checks (Jupiter's addresses stay out of the public log). Runs after the marker is written, so it never holds Jess's deploy back. `docs/CODER.md` → Self-test.

**Operator rules:**

- Never `git pull` or edit files in the live checkout. `git status` there can say "behind origin/main" while newer commits are still in CI — normal; their deploys (or a later catch-up) ship them.
- To hold deploys, stop the runner service (`sudo systemctl stop actions.runner.mexirab-brain_gateway.jupiter.service`). Cancelling a deploy run does not hold its commit back if an older deploy is still to run (the catch-up ships it).
- A commit that changes `ci.yml` is never caught up by an older run; if its own deploy run shows as cancelled, re-run it.
- Adding a CI job: list it in the deploy job's `needs:` (the catch-up counts passed jobs against that list). Renaming the deploy job: update the `"Deploy to Jupiter"` string in the catch-up's jq filter.
- Every job has `timeout-minutes`: a hung step on the self-hosted runner otherwise blocks every later deploy.
- A timed-out deploy writes no marker: the next deploy (or a re-run) rebuilds the same changes; until then the box may be half-deployed.

Why (2026-10-26): a deploy failed with "Cannot fast-forward to multiple branches" because a `git fetch` run in the live checkout rewrote `.git/FETCH_HEAD` under the job's `git pull`, and deploys could ship commits whose CI hadn't finished.

---

## Reference cluster

The maintainer's deployment is a 3-node cluster: Jupiter is the always-on hub, Helios the power-tiered GPU box, Saturn the backup box. Brain Gateway itself runs as a single-box appliance — the cluster shape is **not** required for end users.

| Node | IP | GPU | Role |
|------|-----|-----|------|
| Helios | 10.0.0.195 | RTX 5090 + RTX PRO 5000 | GPU model layer only: primary LLM, STT (the code agent model was retired 2026-10-16 and the `code_agent` tool removed 2026-10-21). Power-tiered — asleep most of the time, woken on demand via an HA smart plug. |
| Jupiter | 10.0.0.248 | 2× RTX 5080 | Always-on hub: orchestrator (:8888), frontend (:3001, served as https://<host>.<tailnet>.ts.net via Tailscale Serve), Home Assistant (:8123), monitoring stack (Prometheus, Grafana, Loki), Pi-hole (idle; not the LAN resolver), live TTS (VoxCPM2 on one 5080, host systemd unit; the other 5080 is for experiments) |
| Saturn | 10.0.0.58 | RTX 3090 + RTX 3080 | Backup box: off-box backup target, home of the dead-man's switch (not installed yet), spare GPUs; no runtime services (the former vision and expert models are out of the runtime path) |

For Helios-specific details (Tailscale cert, GPU layout, kiosk display, etc.), see [`docs/internal/HELIOS_INFRASTRUCTURE.md`](internal/HELIOS_INFRASTRUCTURE.md).

---

## Contributing

1. Read [`CLAUDE.md`](../CLAUDE.md) end-to-end — it's the briefing.
2. Pick something from [`ROADMAP.md`](../ROADMAP.md) or [`jess-features/`](../jess-features/).
3. Open a branch, make the change, run the post-change pipeline.
4. Open a PR. Small, single-purpose PRs land fastest.

Bug reports and feature requests: file an issue with reproduction steps and the relevant `brain-orchestrator` logs.

---

## Where the user-facing docs live

| File | Audience |
|------|----------|
| [`README.md`](../README.md) | End user installing Brain Gateway |
| [`docs/INSTALL.md`](INSTALL.md) | Detailed install procedure |
| [`docs/HARDWARE.md`](HARDWARE.md) | GPU/VRAM tier matrix |
| [`docs/UPGRADE.md`](UPGRADE.md) | Release-to-release upgrade path |
| [`docs/JESS_QUICK_START.md`](JESS_QUICK_START.md) | Voice command reference |
| [`docs/ENV_VARS.md`](ENV_VARS.md) | Every environment variable |
| [`CHANGELOG.md`](../CHANGELOG.md) | Release notes |
