# Qwen4-35B-A3B-Unbound on the RTX 5090 alone (2026-12-08) — the live brain

**Outcome:** on 2026-12-08 Jess's brain moved from the uncensored Qwen4-35B-A3B Q8_0, split across both Helios GPUs at 262K, to **Qwen4-35B-A3B-Unbound by nokeep, Q4_K_M, on the RTX 5090 alone at 64K**.
- The point is the **RTX PRO 5000 (GPU1) is free**. Picture/video work (ComfyUI for `make_media`) moved there from Saturn's RTX 3090 the same day (`tts/comfyui-helios.service`, `docs/PICTURES_AND_VIDEOS.md`).
- Same engine (llama.cpp v1.1.1), same chat template family, same flags apart from the GPU placement, the context and the weights.
- The Jess-level A/B was **not** run before the cutover (owner's call). Only the smoke checks below. See Known gaps.

The authoritative facts (weights, sha256s, flags, sandbox) are in the header of `tts/llama-server-primary.service`. The rollback unit is `tts/llama-server-primary-qwen4-q8.service`.

## The model

- `nokeepai/Qwen4-35B-A3B-Unbound`, released 2026-12-05/07, Apache-2.0, base `Qwen/Qwen4-35B-A3B`.
- A full finetune, not a light abliteration: a refusal-removal bake, then SFT and several DPO rounds (thinking traces and answers, across attention and all 256 routed experts) aimed at roleplay, creative writing and "no lecturing", plus a fix for the stray Simplified Chinese characters stock Qwen4 leaks into other languages. Its card says it follows harmful instructions with no safety layer.
- The vision tower and the per-layer n-gram table (PLE) are untouched vs stock. The MTP head is Qwen's updated "1207" one.
- Licence: Apache-2.0 plus nokeep's `NOTICE`, which asks anyone offering the model to others (a hosted service, an API, part of a product) to credit **"Qwen4-35B-A3B-Unbound by nokeep"** with a link to https://nokeep.ai. Running it for yourself needs no credit.

### Which build, and why not FP8

The repo family has BF16 (106 GB), FP8 (60.2 GB), GGUF quants, NVFP4 ("Basalt", its own runtime), MLX and a LoRA kit.

- **FP8 does not fit one RTX 5090.** In its safetensors index the PLE table fills shards 1–10 and part of 11 (~20 GB; vLLM keeps it in host RAM). Everything else is ~40 GB (≈37 GiB) and must sit in VRAM, against 31.8 GiB on the card, before any KV cache. Its own card says "1× 80–96 GB GPU or 2× 48 GB / 4× 24 GB"; the "RTX 5090" in its download table only holds with `--cpu-offload-gb`, which streams GBs over PCIe per token. It would also mean vLLM with `--trust-remote-code` (the repo ships `.py` files).
- **GGUF Q4_K_M is the one that fits.** Its main file is 21.63 GiB (all transformer + MoE weights + the MTP layer `blk.40`, imatrix); the PLE table is a separate shard that llama.cpp keeps in host RAM (`--lazy-mode auto`).

### Provenance

| File (in `/home/labadmin/models/Qwen4-35B-A3B-Unbound-GGUF` on Helios) | sha256 | From |
|---|---|---|
| `Qwen4-35B-A3B-Unbound-Q4_K_M-00001-of-00002.gguf` | `fe484b6f…f625d` | `nokeepai/Qwen4-35B-A3B-Unbound-GGUF` @ `cba214e66a68eb0388dd6573ff7f88d23b64d479`, `Q4_K_M/` |
| `Qwen4-35B-A3B-Unbound-Q4_K_M-00002-of-00002.gguf` | `537fac73…ba0e` | Q8_0 PLE shard. Byte-identical to that repo's `Q8_0/…-00002` and to Unsloth's `UD-Q8_K_XL/…-00002` already on Helios, so it is a **hard link** of the Unsloth file (not downloaded). The repo's own Q4_K_M bundles a Q5_0 PLE; Q8_0 costs RAM, not VRAM |
| `mmproj-F16.gguf` | `3805de49…7ac6` | Hard link of the stock F16 mmproj (vision untouched) |

Embedded chat template and tokenizer: **identical to the Q8 build** (checked 2026-12-08 by hashing the GGUF header keys on Helios: `tokenizer.chat_template` sha256 `fa5c7fb0…1b65da4f`, and the same tokens, merges, token types, eos and pad ids), so `--jinja` renders Jess's prompts exactly as before and `_neutralize_control_markup()` still covers the right special tokens. Repeat this check on any GGUF swap.

The shard and mmproj are hard links: rewriting the Unsloth file or the Q8 folder's mmproj in place would change the live brain's file. `hf download` and delete are safe; `sha256sum -c SHA256SUMS` catches it.

Full sha256s: unit header and `SHA256SUMS` in the folder. Downloaded 2026-12-08 with curl at a 50 MB/s cap (daytime fetch, owner's request; ~8 min), verified, no repo `.py` file used. Fetch script: Helios `~/qwen4-test/unbound-fetch.sh`.

## Tests (2026-12-08)

1. **CPU-only load + smoke** (no GPU touched, live brain up; `~/qwen4-test/unbound-cpu-smoke.sh` on :8087 + `unbound_smoke.py`): the engine loads the split, the 1207 MTP head (draft context created) and the mmproj. Plain reply with no `<think>` leak, a correct `set_reminder` tool call, Jess's thinking-off kwargs `{"enable_thinking": false, "reasoning_effort": "off"}` (no HTTP 500), photo described correctly.
2. **5090 alone at 64K** (`~/qwen4-test/gpu64k.sh`: stops the live brain, an EXIT trap always restarts it; brain down 27 s), live unit's flags on loopback :8086:

| | Result |
|---|---|
| VRAM (GPU0, of 31.8 GiB) | 24.4 GiB at load, 24.6 GiB after a photo + a 60K-token prompt: **~7 GiB free** |
| GPU1 | untouched (2 MiB) |
| Decode | 200–330 tok/s on short replies; 208 tok/s on a 322-token story (MTP acceptance 36 % on prose vs 50–66 % for the Q8 build) |
| Prefill | 7,600 tok/s at 60K (8 s) |
| Long context | planted fact found at 60K |
| Smoke | tool call, photo, thinking-off kwargs all OK |

The 262K window of the old unit was **not** measured on the 5090 alone. Estimate from the Q8 build's buffers: ~30–31 of 31.8 GiB, too close to `HighVRAMUsage` (fires under 1 GiB free).

## Why 64K

The brain journal on Helios (2026-10-02 → 2026-12-08, 4,660 requests; it logs token counts, never text), full context per request (`stop processing: n_tokens`):

| Month | p50 | p90 | p99 | max |
|---|---|---|---|---|
| 2026-10 | 8.8K | 14.8K | 15.6K | 70.0K |
| 2026-11 | 10.1K | 16.4K | 25.4K | 39.8K |
| 2026-12 | 9.8K | 16.2K | 18.2K | (255K = a cutover test) |

- Only one real request ever passed 64K: 70K on 2026-10-21, a self-investigator burst on its first day (a log query returned too much; since capped at 6,000 chars per result, and the investigator runs on Claude).
- The daily ~25K requests are a morning background job. A normal chat turn's prompt is ~17K tokens (system prompt + tools), measured in the first turn after the cutover.
- Nothing was ever rejected for size except a deliberate over-limit test.
- The owner doesn't plan to use Jess for coding. `CODER_CONTEXT_WINDOW` (compose default) dropped from 131072 to 65536 to keep "never above the brain's `-c`"; the host `qwen` CLI was already at 65536.

## Cutover (2026-12-08)

1. Helios: the live unit was confirmed identical to the repo's, saved as `/etc/systemd/system/llama-server-primary.service.qwen4-q8.bak`, the new unit installed, `daemon-reload`, restart (automatic rollback on failure in the same script). **Up in 4 s.**
2. Verified: GPU0 24.4 GiB, GPU1 2 MiB; `/health` 200; `/v1/models`, `/metrics`, `/props`, `/slots` 401 without the key, 200 with it; alias `qwen4-35b-a3b-unbound-q4km`; an authed canary completion echoed correctly at 212 tok/s and never reached the journal; 17 `llamacpp:*` metrics; Prometheus `llama-primary` up; runs as `llama`, `systemd-analyze security` 3.1 OK.
3. GPU lock: `DeviceAllow` lists `/dev/nvidia0` only and `CUDA_DEVICE_ORDER=PCI_BUS_ID`, `CUDA_VISIBLE_DEVICES=0`. Checked first with a transient unit under the same sandbox: `llama-server --list-devices` showed exactly the RTX 5090.
4. Jupiter `.env`: `MODEL_NAME`, `FALLBACK_MODEL_NAME`, `VISION_MODEL_NAME` → `qwen4-35b-a3b-unbound-q4km` (backup `.env.bak-qwen4-q8-20261208`; the brain answers any model name, so the order didn't matter), orchestrator force-recreated, healthy in ~21 s, `voice_thinking_enabled` still True.
5. End to end through the orchestrator: a `calculate` turn answered correctly in 2.5 s (cold 16.9K-token prompt).

## Rollback

`tts/llama-server-primary-qwen4-q8.service` header (~1 min): restore `llama-server-primary.service.qwen4-q8.bak`, `daemon-reload`, restart. It takes GPU1 back, so stop ComfyUI there first (`sudo systemctl disable --now comfyui`; make_media back to Saturn: `docs/PICTURES_AND_VIDEOS.md`). Optionally set the three `.env` names back. Older rollbacks: Flash-Next, 27B (their unit headers).

## Known gaps

- **No Jess-level A/B.** Unbound is a heavier retrain (roleplay / creative DPO) and Q4 instead of Q8. The Q8 build acted on 13/48 indirect statements ("the TV is so loud") in the hard set; Unbound's rate is unknown. `ha_intent` refuses unrequested HA calls; `sleep_mode` is not behind it. Harness: Jupiter `/home/labadmin/qwen4-ab/` (needs a ~5 min brain window on the 5090).
- **Stronger uncensoring.** The reply text itself has no control; medication-dose and untrusted-content rules stay soft prompt rules.
- **MTP acceptance lower on prose** (36 % vs 50–66 %); decode is still at or above the Q8 build's.
- **Thinking-off voice still untested** on Qwen4; `VOICE_THINKING_ENABLED=true` stays.
- **GPU1 runs ComfyUI for `make_media`** (`tts/comfyui-helios.service`, `docs/PICTURES_AND_VIDEOS.md`). Helios is off Tailscale and ComfyUI has no login, so its port answers only Jupiter and loopback (the unit's `IPAddressAllow`), with no token or proxy, and `make_media` wakes Helios first. Rolling the brain back to the two-GPU Q8 unit means stopping ComfyUI first.
- The Helios `voxcpm-tts` guard (`ExecStartPre` refusing next to `-c 262144`) no longer fires with this unit. That unit has **no API key** and admits the LAN, so enabling it would put an unauthenticated voice-clone endpoint on the LAN. The live voice stays on Jupiter; keep `voxcpm-tts` disabled on Helios (owner option: `sudo systemctl mask voxcpm-tts qwen-tts`, unmask for a deliberate rollback).
- **64K and no history budget:** the dashboard resends the whole conversation and nothing trims it. Jess suggests a new chat from 75 % full, and over 64K, when llama-server refuses the prompt, the user is told to start a new one (`TECHNICAL_REFERENCE.md` → Context Meter). Real traffic: p99 ≤ 25K. Never "fix" this with `--context-shift`.
