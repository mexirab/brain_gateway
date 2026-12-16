# Infrastructure Details

The maintainer cluster: what runs where, how to reach each box, and the Helios model layer in detail. The short tables live in `CLAUDE.md` → Cluster and Services. Past setups: `HISTORY.md` (same directory).

## Cluster nodes

### Helios — 10.0.0.195 (GPU model layer, power-tiered)

- RTX 5090 (GPU0, 32 GB) + RTX PRO 5000 Blackwell (GPU1, 48 GB). Runs only the model layer: the brain (`llama-server-primary.service`, :8080, on the RTX 5090 alone since 2026-12-08; it also serves vision through `VISION_*`) and STT on CPU (`stt-onnx.service`, :8003). The RTX PRO 5000 runs ComfyUI for `make_media` (`comfyui.service`, :8188, Jupiter-only; `tts/comfyui-helios.service`). Layout: Helios GPU Layout below.
- Also on Helios: the Wyoming bridges for HA Assist (:10300 STT, :10301 TTS; the TTS bridge gets no audio since the voice left Helios), and `promtail-helios` (:9080, internal) and `nut-exporter` (:9199), each from its own compose project (Monitoring below).
- No TTS: Helios's `voxcpm-tts` (:8004) and `qwen-tts` (:8002) are disabled rollbacks. The code agent (`llama-server-coder.service`, :8082) is retired.
- **Power-tiered:** asleep most of the time, woken on demand through its HA smart plug; not always-on (`POWER_TIERING_SPEC.md` → As built). Stateless: every DB lives on Jupiter.
- **Access:** SSH `labadmin@10.0.0.195`, LAN only. Helios is kept off Tailscale by owner decision (2026-11-07): `tailscaled` is installed but logged out; don't re-join it. From off the LAN, jump through Jupiter or Saturn: `ssh -J labadmin@jupiter-amds labadmin@10.0.0.195`. Neither advertises a subnet route, so Helios's ports (:8080, :8003, :8188) can't be reached from the tailnet.
- **HTTPS:** none on Helios any more. The dashboard's HTTPS (needed for the phone mic) is Tailscale Serve on Jupiter → `localhost:3001` (`docs/FRONTEND.md` → HTTPS). The old Helios setup (`tailscale serve` at `helios.tail74fc4a.ts.net`, cert under `/opt/gateway_mvp/certs/`) is gone.

### Jupiter — 10.0.0.248, `jupiter-amds.tail74fc4a.ts.net` (always-on hub)

- 2× RTX 5080 (16 GB each).
- **Docker:** orchestrator `brain-orchestrator` (:8888); frontend (:3001, via Tailscale Serve HTTPS); Home Assistant (own compose project `homeassistant/`, host network, :8123; `docs/HA.md`); monitoring (Prometheus, Grafana, Alertmanager, Loki, promtail, blackbox exporter, `loki-push-gw` :3101; `monitoring/README.md`; Grafana overview `https://jupiter-amds.tail74fc4a.ts.net:3000/d/brain-gateway-overview`); SearXNG; Actual Budget (`actual-budget`, own compose project `actual/`, loopback :5006 + tailnet HTTPS :5007, the finance source of truth); Radicale CalDAV (`radicale`, loopback :5232 + tailnet HTTPS :5233); Grist (`grist`, own compose project `grist/`, loopback :8484 + tailnet HTTPS :8485); Homepage launcher (`homepage`, own compose project in `/opt/homepage`, not in git, loopback :7575 + tailnet HTTPS :7575; `homepage/README.md`); Pi-hole (idle: no clients since LAN DNS moved to the router in late Sept 2026; `nebula-sync` stopped).
- **Not Docker:** Conjure API (a separate project: Node.js under PM2 at `/opt/conjure`, logs shipped by the Jupiter promtail).
- **Host systemd:** the live TTS `voxcpm-tts` (VoxCPM2, `tts/voxcpm-tts-jupiter.service` + `.socket`, one 5080 picked by UUID, socket-activated on `172.17.0.1:8004` for Docker networks only, bearer key; its journal isn't shipped to Loki; `docs/VOICE_AND_TTS.md` → VoxCPM2 on Jupiter); the GPU exporter (:9400, `monitoring/gpu-exporter/nvidia-gpu-exporter-jupiter.service`); the hourly NVIDIA module check (`scripts/nvidia-module-check/`); the closet kiosk (`scripts/jupiter-kiosk/`); the container firewall (`scripts/container-firewall/`).
- **GPUs:** the voice is on the PCI-bus-0b card since 2026-11-24, which makes it `cuda:0`: an unpinned single-GPU tool lands on the voice. The bus-0c card has the two HDMI ports and drives the closet monitors; it is the experiment card. Pin experiments by UUID, never by index (`docs/VOICE_AND_TTS.md` → VoxCPM2 on Jupiter). "Above 4G Decoding" is on in the BIOS since 2026-11-22; without it the second card gets no BAR space and `nvidia-smi` lists one card.

### Saturn — 10.0.0.58, `saturn-3090.tail74fc4a.ts.net` (backup box)

- RTX 3090 (24 GB) + RTX 3080 (10 GB). Both cards were out 2026-11-13 → 2026-11-24 and Saturn was down meanwhile; it is back up since 2026-11-24.
- ACE-Step 1.5 on the 3090 for `make_music` (`acestep.service`, :7860, Tailscale Serve only, enabled at boot; holds ~20.6 of 24 GB idle; `docs/MUSIC.md`). Its ComfyUI on the same card (:8188, disabled) is the `make_media` rollback since the move to Helios GPU1 (`docs/PICTURES_AND_VIDEOS.md` → Back to Saturn); the two units conflict, so starting ComfyUI stops ACE-Step. It is the off-box target of the five nightly backups (`docs/BACKUP.md`) and the planned home of the dead-man's switch `jupiter-deadman` (:9466; the owner installs it by hand, not installed yet; `monitoring/deadman/README.md`). Spare GPUs: the 3090 is too slow for the voice (1.75–2.1× Helios, 2026-11-12), the 3080 too small.
- Former roles, all out of the runtime path: vision (Qwen3-VL-8B-Instruct Q4_K_M, :8010, until 2026-09-28; vision now uses the Helios brain), the expert model (Qwen3-32B Q4_K_M, :8084, `expert-model` container, deprecated 2026-09-28, `EXPERT_ENABLED=false`), Pi-hole secondary (admin `http://saturn-3090.tail74fc4a.ts.net:8053/admin`; no longer the LAN resolver).

### Retired

- **Uranus (10.0.0.173, `uranus-5080s.tail74fc4a.ts.net`):** the non-Helios test box (Ubuntu 24.04); the boot test in `docs/HARDWARE.md` ran there. Unreachable from 2026-07-04, then decommissioned; its two RTX 5080s are the ones now in Jupiter (owner, 2026-11-26).
- **Pi (10.0.0.106):** ran Home Assistant until its SD card failed (2026-07-04). Dead but untouched; safe to reimage. A rescue copy of its config is at `~/ha-rescue` on Jupiter and Saturn (`docs/HA.md`).
- **Callisto (10.0.0.136):** Pi 4 monitoring kiosk, unused since 2026-10-14. Succeeded by the closet monitors kiosk on Jupiter (2026-11-24, `scripts/jupiter-kiosk/`).

## RAG Personal Knowledge

154 documents indexed in ChromaDB (`nadim_rag` collection). Source docs organized by category:

| Path | Content |
|------|---------|
| `rag/nadim_rag/10_profile/` | Identity & assistant preferences (personal profile notes) |
| `rag/nadim_rag/50_patterns/` | Personal behavioral-pattern & self-knowledge notes |
| `rag/nadim_rag/20_meds/` | Medication data (auto-generated from YAML) |
| `rag/nadim_rag/30_projects/` | Project data (auto-generated from YAML) |

```bash
# RAG reindex
cd /opt/gateway_mvp/rag && python ingest_rag.py \
  --source ~/rag/nadim_rag \
  --persist ~/.local/share/chroma/personal_rag \
  --collection nadim_rag
```

## Temperature Monitoring

Server closet temperature monitoring with dashboard widget, TTS alerts, and Grafana metrics.

**Dashboard widget:** Shows closet temp, room ambient (`sensors.ambient`), heat delta (+F), and estimated monthly AC cooling cost. Polls every 60s. Colours, bar ticks and badge follow the warning/critical thresholds returned by `GET /api/temperatures` (same as the TTS alerts below): green below warning, warning band, critical band.

**TTS alerts (every 10 min, `jobs_monitoring.check_closet_temperature`):**
- Warning (`sensors.temperature.warning`): "Server closet is at X degrees. Getting warm." Held during /settings quiet hours until they end.
- Critical (`sensors.temperature.critical`): "Server closet is dangerously hot. Check ventilation." Always speaks; also marks the warning as announced (no second "getting warm" while cooling).
- Spoken on the `/settings` Speakers `temperature` route (unset → panel `default` → `reminder` route).
- Re-arms when cooled below warning − 3°F (`TEMP_CLEAR_MARGIN_F`). Critical < warning is treated as warning.
- A crossing only counts as announced if the announcement wasn't suppressed (sleep mode / voice session); otherwise it retries next run. State keys `temp:closet_warning` / `temp:closet_critical`.

**Prometheus metrics:**
- `bgw_temperature_fahrenheit{location="closet|kitchen"}` — sensor readings (ambient labelled `kitchen`); series dropped when HA has no reading
- `bgw_temperature_delta_fahrenheit` — closet minus ambient delta

**Prometheus alerts:**
- `ClosetTemperatureCritical` — closet ≥ 95°F for 10m, paging `pushover`. Hard-coded 95 matches the live profile critical; keep them together.
- `ClosetTemperatureSensorMissing` — closet series absent for 2h, quiet `pushover-quiet`. Inhibited while `PrometheusNotIngesting` fires (an empty TSDB makes it fire falsely, as on 2026-10-31 — `monitoring/README.md` → USB Storage).

**Grafana:** jess_glance "Closet Temp" + homelab_infra "Closet vs Ambient" use `CLOSET_TEMP_THRESHOLDS` (`dashgen/panels.py`): green / 87 yellow / 90 orange / 95 red.

**Config:** thresholds live in `user_profile.yaml` → `sensors.temperature.warning` / `.critical` (defaults 80 / 85°F). Env overrides (applied by `user_profile._apply_env_overrides`):
- `CLOSET_TEMP_WARNING` — overrides `sensors.temperature.warning`
- `CLOSET_TEMP_CRITICAL` — overrides `sensors.temperature.critical`

Live deployment runs 90 / 95 (the closet normally sits in the 80s).

**HA sensors used:** `sensors.temperature.closet` (live: `sensor.closet_temperature`) and `sensors.temperature.ambient` (any room sensor) from `user_profile.yaml`.

## Helios GPU Drivers

NVIDIA driver baseline: **580+ required for vLLM 0.19+ on Blackwell** (RTX PRO 5000 / 5090, both SM120). Current: 580.173.02. vLLM 0.19's CUDA 12.9 forward-compatibility shim does not work on driver 570 — it surfaces as "Error 804: forward compatibility was attempted on non supported HW."

Migrated 2026-04-26 from `570.169` (NVIDIA UNIX Open Kernel Module from `.run` installer) to `580.126.09` (`nvidia-driver-580-server-open` from Ubuntu noble-security). Method: surgical `.run` uninstall → unhold + purge PPA-held `libnvidia-*-570` packages → `apt install nvidia-driver-580-server-open`. DKMS rebuilt modules for kernel 6.8.0-60-generic.

### Kernel + IOMMU (2026-10-16)

Chipset IOMMU faults killed Helios's USB controller and NIC on 2026-10-16. Fix: `iommu=pt` added to the kernel cmdline in `/etc/default/grub`, and the box now boots kernel 6.8.0-147-generic. Rollback: restore `/etc/default/grub.bak-pre-iommu-pt` + `update-grub`, and/or pick the 6.8.0-60 entry under GRUB "Advanced options".

### GPU1 dropped off the bus (2026-11-21, open)

At 19:51 UTC 2026-11-21 the RTX PRO 5000 (GPU1) fell off the PCIe bus (kernel `NVRM: Xid 79`, "GPU has fallen off the bus") under the first long request of the Helios-vs-Jupiter TTS comparison (Helios's VoxCPM2 synthesizing on GPU1, the brain idle; `docs/VOICE_AND_TTS.md` → VoxCPM2 on Jupiter, step 2). That is why the comparison has no Helios long-text column. Recovery = a power cycle (owner, in progress). Cause not known yet. Before the cutover: both GPUs listed in `nvidia-smi`, and `journalctl -k -b -1 | grep -E 'Xid|AER|fallen off'` read from the failed boot. The Loki alert `HeliosHardwareFault` matches `NVRM: Xid` lines (promtail-helios ships the kernel journal). If it recurs, note the time, the load and the GPU temperature here.

## Helios GPU Layout (brain on the RTX 5090 alone, 64K — since 2026-12-08)

| GPU | Card | VRAM | Tenants |
|-----|------|------|---------|
| GPU0 | RTX 5090 | 32 GB | Primary brain (`llama-server-primary.service`, port 8080, Qwen4-35B-A3B-Unbound Q4_K_M MTP, 64K): 24.4 GiB at load, 24.6 GiB after a photo + a 60K-token prompt (~7 GiB free; measured 2026-12-08) |
| GPU1 | RTX PRO 5000 Blackwell | 48 GB | ComfyUI for `make_media` (`comfyui.service`, port 8188, answers Jupiter + loopback only; `tts/comfyui-helios.service`, setup + measurements `docs/PICTURES_AND_VIDEOS.md`). Its unit opens `/dev/nvidia1` only and picks the card by UUID; the brain unit can't see GPU1 (`DeviceAllow` lists `/dev/nvidia0` only). Saturn's ComfyUI is the rollback. `voxcpm-tts.service` (:8004) and `qwen-tts.service` (:8002) stay **disabled**: the live TTS is on Jupiter. Coder retired 2026-10-16 (see below) |
| CPU | — | — | STT (`stt-onnx.service`, port 8003, Parakeet TDT 0.6b v2 int8 ONNX Runtime; source `tts/stt_server_onnx.py` + `tts/stt-onnx.service`; offline + LAN-only IP sandbox since 2026-10-27, see Egress audit) |

- **Keep `voxcpm-tts` and `qwen-tts` disabled on Helios.** The live TTS runs on one of Jupiter's RTX 5080s (`tts/voxcpm-tts-jupiter.service` + `.socket`; runbook `docs/VOICE_AND_TTS.md` → VoxCPM2 on Jupiter). Helios's `voxcpm-tts.service` has an `ExecStartPre` guard that refuses while `/etc/systemd/system/llama-server-primary.service` contains ` -c 262144 `: it fires again if a 262K rollback unit (Qwen4 Q8, Flash-Next) goes back in, and **not** with the live 64K unit. ComfyUI (and anything else on GPU1) must be stopped before a rollback to the Q8 or Flash-Next unit, which take GPU1 back: `--fit off` turns a short GPU1 into a failed brain start (`BrainFailedToStart`). So `sudo systemctl disable --now comfyui` first and point make_media back at Saturn (`docs/PICTURES_AND_VIDEOS.md` → Back to Saturn).
- **64K rollback (Flash-Next, TTS back on GPU1, ~3 min):** header of `tts/llama-server-primary-flash-next.service`; Helios keeps the 64K unit as `/etc/systemd/system/llama-server-primary.service.64k.bak`. `sudo systemctl disable --now comfyui` first, then copy it in, then enable `voxcpm-tts`, then start the brain. In that layout (`-ts 44,56 -c 65536`, until the Jupiter move) GPU1 held ~37 GiB of brain plus VoxCPM2 (1.0–2.4 GiB free), and brain decode dropped from ~135–180 to ~30–85 tok/s while the TTS synthesized.
- **Qwen3-TTS GPU1 drop-in (rollback TTS only):** `/etc/systemd/system/qwen-tts.service.d/gpu1.conf` → `Environment="CUDA_VISIBLE_DEVICES=1"` (added 2026-09-28; before that it silently ran on the 5090 because the unit sets `QWEN_TTS_DEVICE=cuda:0` with no `CUDA_VISIBLE_DEVICES`). Only matters if the 27B rollback re-enables `qwen-tts`, which then shares GPU1 with ComfyUI: `sudo systemctl disable --now comfyui` first.
- **Coder retired 2026-10-16:** `llama-server-coder.service` (port 8082, Qwen3-Coder-Next 80B/3B MoE Q4_K_XL, `CUDA_VISIBLE_DEVICES=1`, MoE expert tensors in CPU RAM via `-ot .ffn_.*_exps.=CPU`) is stopped + disabled. An agentic debugging eval on planted Jess bugs had the primary brain fix 6/6 with exact one-line fixes; the coder fixed 2/3, ran ~51 tok/s (experts on CPU, 32K ctx) and wandered on a symptom-only bug. Unit file and GGUF (`/home/labadmin/.cache/llama.cpp/Qwen3-Coder-Next-UD-Q4_K_XL.gguf`) are still on disk. `sudo systemctl enable --now llama-server-coder` would restart the server, but nothing in the app can use it: the `code_agent` tool and `CODE_AGENT_*` settings were removed 2026-10-21. The unit's Description says GPU0 — wrong; it ran on GPU1. Nothing needs it.
- `parakeet-stt.service` (NeMo, GPU, v3) is disabled; it is the GPU alternative to `stt-onnx`, same port + API.

### `llama-server-primary.service` (repo copy: `tts/llama-server-primary.service`) — LIVE since 2026-12-08

The unit's header comments are the authoritative record (weight sha256s, flags, VRAM, API key steps, sandbox caveats). Model, provenance, tests, why 64K, cutover and known gaps: `QWEN4_UNBOUND.md` (same directory). Summary:

- **Model:** Qwen4-35B-A3B-Unbound by nokeep (a full finetune of Qwen4-35B-A3B: refusal removal + SFT/DPO for roleplay and creative writing; 35B MoE, ~3.8B active per token, multimodal, llama.cpp arch `qwen4exp`), Q4_K_M GGUF in two shards (00001 = all weights + the MTP layer `blk.40`; 00002 = the Q8_0 n-gram table, a hard link of Unsloth's byte-identical file) + `mmproj-F16.gguf` (hard link, vision untouched), at `/home/labadmin/models/Qwen4-35B-A3B-Unbound-GGUF/` with `SHA256SUMS`; the unit binds only this folder. Alias `qwen4-35b-a3b-unbound-q4km` (= `MODEL_NAME`/`FALLBACK_MODEL_NAME`/`VISION_MODEL_NAME` in Jupiter `.env`). Licence Apache-2.0 + nokeep's `NOTICE` (credit only when offered to others).
- **Requires** on Jupiter: `llm_backend.thinking_off_kwargs()` (the template 500s on a bare `enable_thinking=false` merged with the `reasoning_effort=low` default; checked on Unbound too) and `VOICE_THINKING_ENABLED=true` (thinking-off voice never tested on Qwen4). Mitigation, not a control (the flag defaults `false`); never restore a pre-2026-10-24 `.env`.
- **Not A/B-tested on Jess's prompt before the cutover** (owner's call, 2026-12-08): smoke checks only. `ha_intent` is the control for unrequested HA calls; `sleep_mode` isn't behind it. Harness: Jupiter `/home/labadmin/qwen4-ab/`.
- **Engine:** llama.cpp v1.1.1 (`1579b02`, built 2026-12-04) from `/home/labadmin/llama.cpp-qwen4/build/bin`. `/home/labadmin/llama.cpp-mtp` (build 11358) stays for the Flash-Next and 27B rollbacks; the OLD `/home/labadmin/llama.cpp` checkout (April 2026, build 8932) is what the retired `llama-server-coder.service` uses and loads neither. Never point this unit at another checkout without re-testing.
- **n-gram table:** the model's 20.5B-parameter per-layer token embedding (shard 00002) is read lazily from mmap (`--lazy-mode auto`, the default), so it stays in host RAM / page cache, not VRAM.

| Flag | Value | Why |
|------|-------|-----|
| `CUDA_DEVICE_ORDER` / `CUDA_VISIBLE_DEVICES` | `PCI_BUS_ID` / `0` | The RTX 5090 (bus 01:00.0) only. With `DeviceAllow=/dev/nvidia0` (no `/dev/nvidia1`) the sandbox itself hides GPU1: checked with a transient unit, `--list-devices` showed only the 5090 |
| `-c` | `65536` | 64K: the journal (2026-10-02 → 12-08) shows chat turns at p99 ≤ 25K and one real request ever above 64K (`QWEN4_UNBOUND.md` → Why 64K). 262K on the 5090 alone was estimated at ~30–31 of 31.8 GiB, too close to `HighVRAMUsage`. Qwen Code's window and `CODER_CONTEXT_WINDOW` must stay at or below it |
| `--spec-type draft-mtp --spec-draft-n-max 2` | MTP | The GGUF's own MTP layer (Qwen's "1207" head): no `-md`/`-devd`. Acceptance 36 % on prose (50–66 % on the Q8 build); decode is still 200–330 tok/s |
| `-ub` | `512` | As tested |
| `--cache-type-k/v` | `q8_0` | |
| `-fa on`, `-ngl 999` | | Full GPU offload |
| `--parallel 1` | single slot | MTP gain evaporates with more slots. Background LLM callers (auto_learn, session_miner, task_decomposition, email→calendar, vision) QUEUE behind interactive chat — watch `llamacpp:requests_deferred` |
| `--jinja --chat-template-kwargs '{"reasoning_effort":"low"}'` | | Tool-call + reasoning parsing; also sets the thinking depth of text and voice turns (they send no kwarg) |
| `--reasoning-format auto` | | Thinking routed to `reasoning_content` |
| `--fit off` | | Every placement arg is explicit; a boot that finds the GPU short fails loudly (Loki alert `BrainFailedToStart`) instead of silently shrinking |
| `--no-webui --no-slots --metrics` | | `/metrics` scraped by Prometheus job `llama-primary`; `llamacpp:*` names unchanged |
| `--api-key-file` | `/etc/llama-server/api-key` | **Enforced on Helios since 2026-10-29**, re-checked at the 2026-12-08 cutover. Every path but `/health` 401s without `Authorization: Bearer <key>` (incl. `/v1/models`, `/metrics`, `/props`, `/slots`). File `root:llama` 640 in a 750 dir, same value as Jupiter `.env` `MODEL_API_KEY`. `ExecStartPre` refuses a file with no key line (llama-server would run with no auth). Enable/rotate steps + check: unit header |

Measured 2026-12-08 on the 5090 alone: decode 200–330 tok/s on short replies (212 on the installed unit's canary); prefill 7,600 tok/s at 60K (8 s); planted fact found at 60K; tool call, photo and thinking-off kwargs OK; restart 4 s from page cache. Through Jess: a `calculate` turn in 2.5 s with a cold 16.9K-token prompt.

- **Context:** 64K. A full-window cold prompt prefills in under 10 s; client chat history still has no size cap, and llama-server refuses a prompt past 64K with an error instead of truncating it.
- **Sampling:** temperature ≤ 1.0 and `repeat_penalty` 1.0 (llama.cpp's wire name — not `repetition_penalty`) or MTP acceptance collapses.
- **Garbled output / dropped tool calls:** first lever is `--spec-type none` (disables MTP; slower decode). `--enforce-eager` was a vLLM flag and means nothing here. Then `journalctl -u llama-server-primary`.
- **Never add `--verbose` or `--slot-save-path`:** both put prompt text (medical facts, conversations) in the journal / on disk.
- **Never add `--context-shift`** to "fix" over-64K refusals: on overflow llama.cpp then drops tokens from the start of the prompt (`n_keep` 0), which is the system prompt with the safety rules. A refusal fails closed; trim the history instead.
- **API key:** see `--api-key-file` above. The orchestrator sends it via `orchestrator/model_auth.py` (origin-scoped, all model calls); a mismatch looks like "Helios asleep" and fires `BrainAuthRejected` / `BrainMetricsScrapeRejected` (`monitoring/README.md` → Helios Health Alerts). Plain HTTP on the LAN: it stops callers without the key, not a LAN sniffer. Network exposure is still also bounded by `IPAddressAllow`.
- **Sandbox:** runs as nologin `llama` (`useradd -r -M -s /usr/sbin/nologin llama`), `ProtectSystem=strict`, `ProtectHome=tmpfs` with read-only binds of the binary dir + weights dir, `PrivateTmp`, `DevicePolicy=closed` + `DeviceAllow` for `/dev/nvidia0`, `/dev/nvidiactl`, `/dev/nvidia-uvm`, `/dev/nvidia-uvm-tools` (0666 nodes created by `nvidia-persistenced` at boot; no `/dev/nvidia1` since 2026-12-08), empty capability set, `IPAddressDeny=any` + `IPAddressAllow=127.0.0.0/8 10.0.0.0/24 100.64.0.0/10 172.16.0.0/12` (host-firewall substitute — ufw is inactive on Helios). Check with `systemd-analyze security llama-server-primary`. Do NOT add `MemoryDenyWriteExecute` (CUDA JITs PTX into W+X pages) or `PrivateDevices=yes` (hides `/dev/nvidia*`).
- **Rollback:** to the Qwen4 Q8 unit below (~1 min). Older: Flash-Next, 27B (sections below). The 27B rollback also re-enables `qwen-tts` and needs the Jupiter `.env` model names + `VOICE_THINKING_ENABLED=false`; keep the current `MODEL_API_KEY` line (the `.env.bak-*` snapshots before 2026-10-29 predate it). Rolling back to `vllm-primary` turns key enforcement off (no key in that unit). `llama-server-primary` and `vllm-primary` carry `Conflicts=` so they cannot both hold port 8080.
- **Logs:** journal, shipped to Loki by `promtail-helios`'s journald job (`{host="helios", service="llama-server-primary"}`; level re-derived from llama.cpp's `E`/`W` prefixes). Startup failures fire `BrainFailedToStart`. See `monitoring/README.md` → Log Pipeline.

### Qwen4 uncensored Q8_0 unit — ROLLBACK (repo copy: `tts/llama-server-primary-qwen4-q8.service`; live 2026-12-04 → 2026-12-08)

Same unit name when installed; Helios keeps it as `/etc/systemd/system/llama-server-primary.service.qwen4-q8.bak` (identical to the repo copy, with `--api-key-file`). Rollback steps: its header (restore, `daemon-reload`, restart; optionally the three Jupiter `.env` names back to `qwen4-35b-a3b-uncensored-q8`, from `.env.bak-qwen4-q8-20261208`). It takes GPU1 back: stop ComfyUI there first (`sudo systemctl disable --now comfyui`; make_media back to Saturn). Trial, A/B and known limits: `QWEN4_TRIAL.md`.

- **Model:** Qwen4-35B-A3B uncensored (electroglyph Heretic abliteration), one Q8_0 GGUF converted on Helios + `mmproj-F16.gguf`, at `/home/labadmin/models/Qwen4-35B-A3B-uncensored/`. Alias `qwen4-35b-a3b-uncensored-q8`. Same engine as the live unit.
- **Flags that differ from Unbound:** `CUDA_VISIBLE_DEVICES=0,1` + `DeviceAllow /dev/nvidia1`, `-sm layer -ts 40,60`, `-c 262144`. VRAM at 262K: GPU0 18.8 GiB, GPU1 26.1 GiB (13.0 / 21.6 free) at load and after a 255K-token prompt.
- Measured 2026-12-04: decode 190–220 tok/s short, 114 at 255K depth; prefill 6,150 tok/s at 255K (~41 s for the full window); A/B on Jess's real prompt + tool schemas 66/66, 0/80 unrequested actions, turns about twice as fast as Flash-Next. With it installed the `voxcpm-tts` guard fires again (` -c 262144 `).

### Flash-Next unit — ROLLBACK (repo copy: `tts/llama-server-primary-flash-next.service`; live 2026-10-24 → 2026-12-04)

Same unit name when installed; Helios keeps it as `/etc/systemd/system/llama-server-primary.service.flash-next.bak` (identical body to the repo copy, with `--api-key-file`). Rollback steps + checks: its header. Do NOT copy in `llama-server-primary.service.flashnext-trial.bak` or `.bak-pre-apikey-20261029` (also in `/etc/systemd/system`): both predate the API key and would run the brain with no auth. Trial + known limits: `FLASH_NEXT_TRIAL.md`.

- **Model:** Qwen3.8-Flash-Next (125B MoE, ~6B active per token, multimodal, llama.cpp arch `qwen4exp`): Unsloth UD-Q3_K_XL GGUF (3 shards) + standalone `MTP/mtp-Qwen3.8-Flash-Next-Q8_0.gguf` + `mmproj-F16.gguf`, at `/home/labadmin/models/Qwen3.8-Flash-Next-Unsloth/`. Alias `qwen3.8-flash-next-q3kxl` (the Jupiter `.env` model names while it was live). The "shared" MTP GGUF on disk fails on this build — keep the standalone one.
- **Engine:** llama.cpp `llama-server` build 11358 (2026-10-02) from `/home/labadmin/llama.cpp-mtp/build/bin` (has `qwen4exp` + its MTP). The OLD `/home/labadmin/llama.cpp` checkout (April 2026, build 8932) is what the retired `llama-server-coder.service` uses — it cannot load Qwen3.8 GGUFs and has no `--spec-type`. Two checkouts coexist on purpose; never point this unit at the old one.
- **Flags that differ from Qwen4:** `-md …/MTP/mtp-Qwen3.8-Flash-Next-Q8_0.gguf -devd CUDA1 -ngld all -ctkd q8_0 -ctvd q8_0` (standalone MTP draft head on GPU1), `-ub 384` (trims the compute buffers; at 262K `-ts 44,56` ran GPU0 out of memory at load). VRAM at 262K: GPU0 29.1 GiB at load, 29.5 after a 200K prompt (2.3 free); GPU1 42.9 / 43.7 (4.1 free).
- Measured (2026-11-11): short-prompt decode ~135–180 tok/s (137–140 prose / 174–179 code; unchanged at 262K, and no longer slowed by a TTS on GPU1); warm streaming TTFT through Jess 0.44–0.53 s (first turn after a restart ~8 s: cold prompt cache); loads in 6–9 s from page cache, 27 s cold (`TimeoutStartSec=360`; the readiness loop polls `/health` — the one unauthenticated path — for up to 240 s and gives up at once if the server process dies). A/B on Jess's real prompt + tool schemas: 66/66 vs 64/66 for the 27B.
- **Context:** 262K since the TTS moved to Jupiter (64K before; the self-audit investigator's ~70K run on 2026-10-21 came back `partial` then). Planted fact found at 100K and 200K tokens. Decode 88 tok/s at 100K, 57 at 200K. A cold 200K-token prompt takes ~140 s to prefill, past the unified loop's 120 s per-round timeout; client chat history has no size cap, so a very long dashboard chat can get there. Detail: `FLASH_NEXT_TRIAL.md` → Known limits.

### 27B Q6_K unit — ROLLBACK (repo copy: `tts/llama-server-primary-27b-q6k.service`; live 2026-10-02 → 2026-10-24)

Same unit name when installed. `DavidAU/Qwen3.8-27B-TURBO-Fable-Cold-Fusion-735-882-Heretic-Uncensored-NEO-CODER-MAX-MTP-GGUF`, Q6_K MTP quant (24 GB) + `mmproj-F16.gguf`, at `/home/labadmin/models/Qwen3.8-27B-TurboFCF-DavidAU/`, alias `qwen3.8-27b-turbo-q6k`, GPU0 RTX 5090 alone (~30 GB; peak 30.3 GB of 32.6 with a 3024×4032 vision request), same engine. Flags: `-c 131072`, q8_0 K/V, `-fa on`, `--parallel 1`, `--spec-type draft-mtp --spec-draft-n-max 2` (MTP head inside the GGUF; acceptance 70–88 %), same `--jinja` / `reasoning_effort` low / `--reasoning-format auto` / `--metrics`. Measured on the 5090: 106 prose / 122 code / 121 tool-call tok/s, ~2700 tok/s prompt processing, ~4 s warm load, ~60 s cold. Its header carries the rollback steps and the 27B weight sha256s. Rollback from it to vLLM NVFP4: `sudo systemctl disable --now llama-server-primary && sudo systemctl enable --now vllm-primary`; on Jupiter `cp .env.bak-qwen38-nvfp4 .env && docker compose up -d --force-recreate orchestrator`.

### `vllm-primary.service` — older ROLLBACK unit (repo copy: `tts/vllm-primary.service`; live 2026-09-28 → 2026-10-02, now disabled)

`docker run vllm/vllm-openai:v0.27.1`, `--gpus device=0`, host port 8080 → 8000, weights bind-mounted read-only from `/home/labadmin/models/Qwen3.8-27B-NVFP4` (HF revision `319f741cce68d7914884900c138a1fbb70a42f30`, 20.4 GiB, hand-staged; copy also on Jupiter).

| Flag | Value | Why |
|------|-------|-----|
| `--served-model-name` | `qwen3.8-27b-nvfp4` | Matches `MODEL_NAME`/`FALLBACK_MODEL_NAME` in Jupiter `.env` |
| `--max-model-len` | `131072` | Model is 262K native; 131K leaves KV headroom for 2 sequences |
| `--kv-cache-dtype` | `fp8` | The clean pairing with MTP (TurboQuant 4-bit KV + spec decoding corrupts output on stock vLLM, issue #53180; the 262K community config also needs unmerged PR #40914) |
| `--speculative-config` | MTP, 3 tokens | ~70% acceptance |
| (no `--enforce-eager`) | CUDA graphs on | ~111 tok/s decode vs ~36 eager (Qwen3.6 was ~52) |
| `--max-num-seqs` | `2` | Chat, `auto_learn` and scheduled jobs overlap |
| `--tool-call-parser` / `--reasoning-parser` | `qwen3_xml` / `qwen3` | |
| `--default-chat-template-kwargs` | `{"reasoning_effort":"low"}` | Template otherwise defaults to `xhigh`; only `xhigh\|medium\|low` are valid with thinking on — anything else is a hard 400. Thinking-off calls send `off` together with `enable_thinking: false`, which the template never checks (`llm_backend.thinking_off_kwargs()`) |
| (no `--language-model-only`) | vision tower on | Brain serves vision too: `VISION_*` points here since 2026-09-28 (Saturn Qwen3-VL-8B retired from the runtime path) |

Startup ~2m50s (torch.compile + CUDA graphs + the `ExecStartPost` `/v1/models` readiness loop; `TimeoutStartSec=900`).

- **Garbled output (vLLM era):** add `--enforce-eager` first (drops to ~36 tok/s), then check `journalctl -u vllm-primary`.
- **Rollback from the vLLM unit to Qwen3.6:** `sudo cp /etc/systemd/system/vllm-primary.service.qwen36.bak /etc/systemd/system/vllm-primary.service && sudo systemctl daemon-reload && sudo systemctl restart vllm-primary`; on Jupiter `cp .env.bak-qwen36 .env` and recreate the orchestrator. Qwen3.6 weights and the v0.19.1 image remain on Helios. (An older `vllm-primary.service.pre-singlegpu` backup from 2026-07-24 also sits there.)

Full trial + acceptance record: `QWEN38_PREP_RESULTS.md` (same directory).

### History

All eras, removed services and migrations: `HISTORY.md` (same directory). Brain changes in short:

2026-12-04 → 2026-12-08: Qwen4-35B-A3B uncensored Q8_0 on llama.cpp v1.1.1, both GPUs, 262K (now the Qwen4 Q8 rollback unit above). Replaced by Qwen4-35B-A3B-Unbound Q4_K_M on the RTX 5090 alone at 64K, to free the RTX PRO 5000 for picture/video work; no Jess A/B first (owner's call). See `QWEN4_UNBOUND.md`.

2026-10-24 → 2026-12-04: Qwen3.8-Flash-Next UD-Q3_K_XL on llama.cpp build 11358, both GPUs (now the Flash-Next rollback unit above). Replaced by Qwen4-35B-A3B uncensored Q8_0 for the same A/B score with turns about twice as fast; see `QWEN4_TRIAL.md`.

2026-10-02 → 2026-10-24: DavidAU Qwen3.8-27B TURBO Q6_K MTP on llama.cpp, GPU0 alone (now the 27B rollback unit above). Replaced by Qwen3.8-Flash-Next for a better A/B score (66/66 vs 64/66), faster decode (~135–180 vs ~106–122 tok/s), ~0.5 s warm TTFT and a 27 s cold load; costs: 64K context instead of 131K, Qwen3-TTS no longer fits on GPU1, and voice turns need thinking on. See `FLASH_NEXT_TRIAL.md`. Later the live TTS (VoxCPM2) moved from GPU1 to a Jupiter RTX 5080 (Saturn's RTX 3090 was tried first and was too slow), and the context went to 262K (`-ts 40,60 -ub 384`, measured 2026-11-11).

2026-09-28 → 2026-10-02: `RadixArk/Qwen3.8-27B-NVFP4` on vLLM 0.27.1, GPU0 (`vllm-primary.service`, now the older rollback unit above). Replaced by llama.cpp for ~equal decode speed (106–122 vs ~111 tok/s), a ~4 s warm start instead of ~2m50s, a systemd-sandboxed native process instead of a privileged `docker run`, and llama.cpp's `/metrics`.

2026-04-26 → 2026-09-28: `Lorbus/Qwen3.6-27B-int4-AutoRound` on vLLM 0.19.1, GPU0 (Plan A — a bench showed it at only 28–79% of GPU0 throughput on the PRO 5000; see `VLLM_PHASE_3_PLAN.md` → Outcome). By 2026-09 the unit had drifted to 16,384 ctx, `--gpu-memory-utilization 0.70`, `--enforce-eager`, no MTP, and TTS was sharing the 5090.

Disabled units kept on disk: `voxcpm-tts.service` (Helios TTS rollback since the Jupiter move; `ExecStartPre` refuses next to a 262K brain unit, not next to the live 64K one: keep it disabled), `qwen-tts.service` (older rollback TTS, disabled 2026-10-24), `vllm-primary.service` (older rollback target), `llama-server.service` (was the Qwen3.5-27B primary pre-vLLM; uses the old `/home/labadmin/llama.cpp` checkout), `llama-server-moe.service` (Qwen3-VL-30B-A3B trial).

## Egress audit (2026-10-27)

~10 h of overnight packet capture on Helios and Jupiter. **Result: no phone-home by the Qwen model** — no China-linked IPs, ASNs or domains; llama-server's `llama` uid opened no connections; its systemd `IPAddressDeny=any` + LAN/tailnet/Docker allow-list held. The phone-home traffic it did find (Grafana and Loki usage stats / update checks) is off now, and so are Netdata's statistics (below).

Repo changes (units take effect only when installed on Helios):

| Item | Change |
|------|--------|
| `llama-server-primary` (+ Flash-Next and 27B rollback units) | `--api-key-file /etc/llama-server/api-key` — see the flags table above. Installed 2026-10-29; the pre-key copies are `llama-server-primary.service.bak-pre-apikey-20261029` and `llama-server-primary.service.27b-q6k.bak.pre-apikey-20261029` in `/etc/systemd/system` |
| `stt-onnx.service` | `HF_HUB_OFFLINE=1` (model loads from `~/.cache/huggingface`; a model change = download first with it unset, outside the unit), `NoNewPrivileges=yes`, `IPAddressDeny=any` + `IPAddressAllow=127.0.0.0/8 10.0.0.0/24 100.64.0.0/10 172.16.0.0/12` (same list as the brain). It was the only model server on Helios that could reach the internet. Network-only sandbox: still runs as `labadmin` with no filesystem sandbox |
| `voxcpm-tts.service` (Helios copy, now the disabled rollback; the live Jupiter unit runs as its own `voxcpm` user and has its own bearer key) | `InaccessiblePaths=-/etc/llama-server` — runs as the same `llama` user as the brain, so it must not read the key. The `-` skips a missing path: restart `voxcpm-tts` after `/etc/llama-server` is first created |
| `vllm-primary.service` | Header only: no API key in that unit, so rolling back to it turns key enforcement off |
| Grafana / Loki (Jupiter) | Usage stats, update checks, plugin key download/preinstall and news feed off — `monitoring/README.md` → No phone-home |
| `orchestrator/self_investigator.py` | Its read-only file tool refuses `llama_api_key` and any name matching `api[_-]?key` (plus tokens, secrets, `.env*`), so the investigator can't read the key |

Host-side, outside the repo (done 2026-10-27):

- **Helios `mistral_proxy` / `openai_shim`** (:8000 / :8001): stale Aug 2025 services, unauthenticated, nothing used them — disabled.
- **Netdata** (Helios + Jupiter): opted out of anonymous statistics (`/etc/netdata/.opt-out-from-anonymous-statistics`). Helios Netdata was also streaming to a parent `ceres` that doesn't exist — streaming disabled.
- **Jupiter `qwen` CLI wrapper** (`~/.local/bin/qwen`, Qwen Code driven by this brain): reads the brain key from `~/.qwen/brain-api-key` (mode 600).

**Deliberate outbound path (2026-11-24, opt-in):** `brain-orchestrator` → `https://api.anthropic.com` (base URL fixed in code) for the self-audit investigator, only when `SELF_AUDIT_CLAUDE_API_KEY`, `SELF_AUDIT_ENABLED`, `JESS_ADVANCED` and `SELF_AUDIT_INVESTIGATE` are all set. What it sends: `monitoring/README.md` → Self-audit investigator on Claude.

**Remaining gaps:** the key crosses the LAN in plain HTTP (stops callers without it, not a LAN sniffer). The brain's and STT's allow-lists still include the LAN, so DNS through the LAN resolver is the one internet-bound path they keep; narrowing `IPAddressAllow` (`LLAMA_SERVER_REMOTE_MEDIA.md` → Option A) is still open.

## Performance Notes

- Shared `httpx.AsyncClient` (`_http`) reused across all requests — init at startup, closed at shutdown
- HA tool definition cached 300s (`_ha_tool_cache`) — invalidated on entity refresh
- Nemotron agentic loop deduplicated into `_run_nemotron_tool_loop()` — both `call_nemotron_orchestrator()` and `_nemotron_fallback()` call it
- `TERMINAL_TOOLS` set in the loop short-circuits after state-changing tools (start_focus, stop_focus, home_assistant, set_reminder, cancel_reminder, update_data, create_calendar_event) — prevents Nemotron from undoing its own actions in subsequent rounds
- Streaming chunk size: 80 chars (was 20)

## Callisto Kiosk (retired)

Callisto has been unused since 2026-10-14; the closet monitors kiosk on Jupiter replaced it (`scripts/jupiter-kiosk/README.md`). `./pi-kiosk/deploy.sh [restart|status|stop]` is the old deploy script, kept for reference.

## Monitoring

```bash
cd monitoring && docker compose --env-file ../.env -p monitoring up -d
```

Helios's systemd journal (model units, `nut-*`, kernel) is shipped to Loki on Jupiter by `promtail-helios`, which runs from its own compose project `monitoring/promtail/docker-compose.helios.yml`, deployed to `/opt/promtail-helios` on Helios (needs a persistent journal). It pushes over the LAN to `loki-push-gw` on Jupiter `:3101` (push-only nginx; Helios IP + `LOKI_PUSH_TOKEN` bearer). Jupiter Loki stays `127.0.0.1`-only. Deploy:

```bash
rsync -a monitoring/promtail/{docker-compose.helios.yml,promtail-helios.yml} labadmin@helios:/opt/promtail-helios/
# /opt/promtail-helios/.env on Helios, chmod 600: LOKI_PUSH_TOKEN=<same as Jupiter .env>
ssh labadmin@helios 'cd /opt/promtail-helios && docker compose -f docker-compose.helios.yml -p promtail-helios up -d'
```

**Advanced profile gating:** `nebula-sync` (multi-Pi-hole replication) is behind `profiles: ["advanced"]` in `docker-compose.yml`. Default installs skip it; set `COMPOSE_PROFILES=advanced` in `.env` to bring it up. `nut-exporter` (UPS metrics, :9199) runs from its own compose project `/opt/nut-exporter-helios` (`monitoring/nut-exporter/docker-compose.helios.yml`, since 2026-10-21) — never `compose up` the stale `/opt/gateway_mvp` checkout (container_name collision). Deploy: `monitoring/README.md` → Deploy nut-exporter on Helios. `NODE_JUPITER_IP` and `NODE_SATURN_IP` use soft `${VAR:-}` defaults so default installs don't fail compose validation.

See `monitoring/README.md` for full setup details including the two-promtail topology and LogQL examples.
