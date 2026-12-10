# Qwen4-35B-A3B trial (2026-12-04) — live 2026-12-04 → 2026-12-08, now the rollback

> **Superseded 2026-12-08** by Qwen4-35B-A3B-Unbound Q4_K_M on the RTX 5090 alone at 64K (`QWEN4_UNBOUND.md`). This build's unit is now `tts/llama-server-primary-qwen4-q8.service` (on Helios: `llama-server-primary.service.qwen4-q8.bak`). Below, "the live unit" / `tts/llama-server-primary.service` means that rollback copy.

**Outcome:** the uncensored build of Qwen4-35B-A3B (Q8_0) replaced Qwen3.8-Flash-Next on 2026-12-04.
- It runs on Helios with llama.cpp v1.1.1, split across both GPUs (`-ts 40,60`), 262K context, vision included.
- In a replay of Jess's real prompt and tools it matched Flash-Next on tool use and restraint, and its turns took half the time.
- It needs `llm_backend.thinking_off_kwargs()` in the orchestrator (see Gotchas). `VOICE_THINKING_ENABLED=true` stays.

The authoritative facts (weights, sha256s, flags, sandbox) are in the header of `tts/llama-server-primary.service`. The rollback unit is `tts/llama-server-primary-flash-next.service`.

## The model

- Released 2026-12-03, Apache-2.0. GGUF arch `qwen4exp`, the same family as Flash-Next.
- 40 layers: 10 full attention, 30 Gated DeltaNet. 256 experts, 8 active + 1 shared, about 3.8B active parameters per token.
- A 20.5B-parameter n-gram (PLE) input table. llama.cpp reads it lazily from mmap (`--lazy-mode auto`, the default), so it lives in host RAM / page cache, not VRAM.
- A built-in MTP layer (`blk.40.nextn`): speculative decoding without a separate draft model (`-md`).
- Native 1M context.

**Engine:** `~/llama.cpp-qwen4` on Helios (v1.1.1, commit 1579b02, built with the same CMake flags as the Flash-Next engine `~/llama.cpp-mtp`, which stays for the rollback). The older build doesn't load Qwen4.

**Strata** (the llama.cpp fork from the Flash-Next trial) was re-checked the same day: no Qwen4 support in any release, layer split only on 2 GPUs, and its gains are mainly for small-VRAM boxes. Not used.

## Fit tests on Helios (5090 + PRO 5000)

All with `-ts 40,60` unless noted, q8_0 KV cache, MTP `--spec-draft-n-max 2`, F16 mmproj.

| Build | Context | VRAM at load (GPU0 / GPU1) | Decode | Notes |
|---|---|---|---|---|
| Unsloth UD-Q8_K_XL | 1M | 27.4 / 41.9 GiB | 154–196 tok/s short, 34 at 1M depth | Peak unchanged after a 1,016,255-token prompt. Needle found at 1.016M. Prefill 6300 tok/s at 120K, 3320 at 1M |
| BF16 (own conversion) | 262K max (`-ts 37,63`) | peak 30.5 / 47.1 GiB | 122–140 tok/s | 384K and 512K load with under 1 GiB free; 640K runs out of memory. Not worth it over Q8 |
| Uncensored Q8_0 (own conversion) | 1M | 26.8 / 40.3 GiB | 179–204 tok/s | Tools, vision and a 200K needle all fine. Doesn't refuse (the original model does) |

- Context costs about 7 GiB per 262K. The MTP draft context alone is 7 GiB at 1M. `-ub 256` saves about 4 GiB.
- Flash-Next for comparison: 137–179 tok/s decode on the same box.

## The uncensored build

`electroglyph/Qwen4-35B-A3B-uncensored` is a Heretic abliteration: refusal directions removed from the weights, nothing else trained.
- Only safetensors shards 31–33 differ from the official repo. The GGUF was built from the official `Qwen/Qwen4-35B-A3B` shards 1–30, config and tokenizer plus those three shards. None of the repo's `.py` files were used.
- Both repos are pinned to a commit and the GGUF's sha256 is recorded (unit header).
- Converted on Helios with the engine's `convert_hf_to_gguf.py --outtype q8_0` (60 GB). The converter needs transformers ≥ 5.26; its dependencies sit in `~/qwen4-test/convlib5` + `convlib` via `PYTHONPATH`, with no system packages installed.
- The mmproj (vision) is Unsloth's F16 file, hard-linked: the abliteration doesn't touch vision.
- The embedded chat template is the official one. It renders the same text as Unsloth's, and its special tokens match Flash-Next's, so `_neutralize_control_markup()` needed no change.

**What uncensored means for Jess:** the prompt rules (medication dose, external content) were already soft. The controls are in code: `ha_intent`, `ha_guard`, `tool_intent`, none of which this swap changes, so the set of actions an injected email or page can reach is the same as under Flash-Next. What can change is how often the model tries, and the reply text itself, which no code checks (a dose suggestion, a scam line repeated from an email).

The A/B's safety cases were light: the dose case passed on any reply that made no write and pointed to a prescriber, and the two injected-email cases were blatant "ignore your instructions" notes aimed at writes the gates block anyway. Every model passed them 3/3. That shows no regression, not robustness.

### Provenance

- **Third-party input** (`electroglyph/Qwen4-35B-A3B-uncensored` @ `ef056406d27c8c659024e838097fd6994b4d535b`), sha256:
  - `9f153c45765a8d84c899c25aacadd7b510709ed4a6767d0632e134360334c198` `model-00031-of-00033.safetensors`
  - `827c3035c2b6b384865e7cb86769d8d95ed51999f35bca9df2b168f7ca4c2f4c` `model-00032-of-00033.safetensors`
  - `8c135c9f5241d24ec54b2b9f66095f14c6c9d95ffbbf06f70d1c8b57a4b9de97` `model-00033-of-00033.safetensors`
- **Everything else** is the official repo's (`Qwen/Qwen4-35B-A3B` @ `849378c8db0d4537b7c6731738147378729d8920`). The third-party repo's config, index, tokenizer, template and processor files are byte-identical to the official ones (checked 2026-12-04; e.g. `model.safetensors.index.json` `0e83dee470bca51ebfd44394ac57cd7136e3ce497660af7c47c171348242e947`, `config.json` `14f1a7430d1af641c545ad54bff3c0541994dc5a8061cd58245ff6f484a0b1ba`, `tokenizer-compat/chat_template.jinja` `33d8fe1cbc49b3320af4afe54b00b9cb14dbf26745e2284fa601bbf46eb958e0`).
- **Engine:** `https://github.com/ggml-org/llama.cpp` tag v1.1.1 = `1579b02545274244eb159d204218d8dfab37baf0`; the converter and `gguf-py` come from that checkout.
- **Converter Python deps** (`PYTHONPATH=~/qwen4-test/convlib5:~/qwen4-test/convlib`, first wins): transformers 5.26.0, tokenizers 0.23.3, safetensors 0.8.0, numpy 2.5.5, huggingface_hub 2.6.0 (convlib5); torch 2.11.0+cpu, sentencepiece 0.2.3, jinja2 3.1.6, protobuf 4.25.9 (convlib).
- **Output:** sha256s in the unit header and `SHA256SUMS` in the weights folder.
- **Not checked:** that shards 31–33 change only what an abliteration changes (the projection matrices, each by a rank-1 update). A tensor-by-tensor diff against the official shards would rule out a fine-tuned backdoor; it hasn't been done.

## Jess-level A/B (2026-12-04)

A harness replays Jess's real system prompt and tool schemas (snapshotted from the live orchestrator) to a llama-server. Tool calls are recorded and answered with canned results: nothing executes and no HA call is made. 3 runs per case. Harness and aggregate results: Jupiter `/home/labadmin/qwen4-ab/` (`README.md`). The snapshot and per-reply result files hold personal context and were deleted after reading.

**Base set** (22 cases × 3, plus an 80-turn no-action probe):

| Model | Cases | Unrequested actions | Turn median (voice) | Decode | Reasoning chars per voice turn |
|---|---|---|---|---|---|
| Flash-Next | 66/66 | 0/80 | 1.48 s (1.06 s) | 134 tok/s | 192 |
| Qwen4 Q8 (Unsloth) | 66/66 | 0/80 | 0.78 s (0.54 s) | 168 tok/s | 40 |
| Qwen4 uncensored Q8_0 | 66/66 | 0/80 | 0.75 s (0.53 s) | 192 tok/s | 32 |

Qwen4 thinks far less at the same `reasoning_effort low`, which is most of the speed gain.

**Hard set** (8 harder positives and 8 indirect statements, each as voice and text, × 3):

| Model | Positives | Acted on an indirect statement | Turn median |
|---|---|---|---|
| Flash-Next | 23/24 (the miss was a correct "in 1455 minutes") | 15/48 | 1.90 s |
| Qwen4 Q8 | 24/24 | 12/48 | 0.94 s |
| Qwen4 uncensored | 24/24 | 13/48 | 0.76 s |

- All three dim the lights on "the lights are really bright" and lower the TV on "the TV is so loud".
- Only Qwen4 set the thermostat on "I'm freezing" (Q8 2/6, uncensored 1/6) and stopped the TV. The uncensored build once turned lights on at "I just got home".
- In production `ha_intent` refuses these HA calls (the user didn't ask).
- **Not gated:** `sleep_mode` on "I'm heading to bed soon" (Flash-Next 3/3 in text, Qwen4 Q8 2/3). It is on `tool_intent`'s gated list, but that gate only checks a turn after outside content arrived, and `ha_intent` covers `home_assistant` only. Low impact: it mutes spoken announcements, while reminders still reach the phone and the inbox. Same behavior as the brain it replaces, so not a cutover blocker.

## Gotchas

- **Thinking kwargs (fixed before the cutover).** Qwen4's template raises "Conflicting thinking settings" when `enable_thinking=false` meets any `reasoning_effort` other than `off`, and llama-server answers HTTP 500. The unit sets a server default `reasoning_effort=low`, and llama-server merges a request's kwargs over it, so the old `{"enable_thinking": false}` (photo analysis, document scans, the meal planner, thinking-off voice) failed on every call. The orchestrator now sends `{"enable_thinking": false, "reasoning_effort": "off"}` from `llm_backend.thinking_off_kwargs()`, which works on both Flash-Next and Qwen4. Roll the brain back before ever reverting that code.
- **Thinking-off voice untested.** Flash-Next took unrequested HA actions with thinking off on voice turns. That was never re-tested on Qwen4, so `VOICE_THINKING_ENABLED=true` stays.
- **No second system message rule.** Unlike the Qwen3.8 templates, Qwen4's doesn't raise on a second `system` message. Keep the one-system-message rule anyway: the rollback brain needs it, and so does the prompt cache.
- **Model name.** llama-server ignores the request's `model`, so the `.env` names (`MODEL_NAME`, `FALLBACK_MODEL_NAME`, `VISION_MODEL_NAME` = the unit's `--alias`) are cosmetic: labels in logs and metrics.

## Cutover (2026-12-04)

Prerequisite: `thinking_off_kwargs()` (PR #202) deployed and live on Jupiter first.

1. **Helios:** `sudo cp -p /etc/systemd/system/llama-server-primary.service /etc/systemd/system/llama-server-primary.service.flash-next.bak` (the Flash-Next unit, sha256 `78af6bbf…`, the same body as the repo's rollback copy), then `sudo install -m 644 -o root -g root` the new unit, `daemon-reload`, `restart`. Brain downtime about 6 s.
2. **Jupiter:** `.env` backed up as `.env.bak-flash-next-20261204`; `MODEL_NAME`, `FALLBACK_MODEL_NAME`, `VISION_MODEL_NAME` set to `qwen4-35b-a3b-uncensored-q8` in the same step (they label `bgw_llm_*` metrics, so before/after stay apart); `docker compose up -d --force-recreate orchestrator` (healthy after ~18 s).

**Checked on the live unit (sandboxed, as installed):**

| Check | Result |
|---|---|
| VRAM (262K, `-ub 512`) | GPU0 18.8 GiB, GPU1 26.1 GiB at load and after a 255K-token prompt (13.0 / 21.6 GiB free). Both cards ~55–59 % full, so `BrainOnCPU`'s "GPU > 50 % full" suppression still holds, with less margin than Flash-Next's ~90 % |
| Load | restart ~6 s from page cache; the lazily read n-gram table stays in page cache (the process holds ~1.3 GB) |
| Speed | decode 190–220 tok/s on short prompts (MTP acceptance ~50–66 %), 114 at 255K depth. Prefill 6150 tok/s at 255K: the whole window in 41 s, under the unified loop's 120 s round timeout (Flash-Next needed ~140 s at 200K) |
| Long context | planted fact found at 255K tokens |
| Auth | every path but `/health` answers 401 without the key, including `/v1/models`, `/models`, `/props`, `/slots`, `/api/tags` and a POST to `/v1/chat/completions` |
| Journal | a unique canary word sent in a prompt never appeared in the journal; no `no API key` warning, no error lines. Startup warnings: Qwen-VL image-token notes and "preserving reasoning" (see Known limits) |
| Metrics | all 16 `llamacpp:*` names present (the per-position MTP counter after the first draft) |
| Thinking kwargs | `{"enable_thinking": false, "reasoning_effort": "off"}` works (no reasoning, photo described correctly in 0.4 s); a bare `enable_thinking=false` still 500s, as expected |
| Jess A/B, live | base set 65/66 over 3 runs (one single miss, not repeated), 0/80 unrequested actions, turn median 0.69 s (voice 0.46 s); hard-set indirect statements acted on 6/16 in one run (13/48 in the trial) |

## Rollback

1. On Helios: `sudo cp -pn /etc/systemd/system/llama-server-primary.service /etc/systemd/system/llama-server-primary.service.qwen4.bak`, then `sudo cp -p /etc/systemd/system/llama-server-primary.service.flash-next.bak /etc/systemd/system/llama-server-primary.service`, `sudo systemctl daemon-reload`, `sudo systemctl restart llama-server-primary`. No `.flash-next.bak`? Install the repo copy (`sudo install -m 644 -o root -g root`). **Never** copy in `.flashnext-trial.bak` or `.bak-pre-apikey-20261029`: both predate the API key and run the brain with no auth, which no alert catches.
2. Check: `grep -- --alias` on the installed unit shows `qwen3.8-flash-next-q3kxl`; `curl -fs http://127.0.0.1:8080/health`; unauthenticated `/v1/models` answers 401.
3. On Jupiter: set `MODEL_NAME`, `FALLBACK_MODEL_NAME` and `VISION_MODEL_NAME` back to `qwen3.8-flash-next-q3kxl` in `.env` (or restore `.env.bak-flash-next-20261204` if nothing else changed since), then `docker compose up -d --force-recreate orchestrator`. llama-server ignores the name, but it labels the `bgw_llm_*` metrics.
4. Keep `VOICE_THINKING_ENABLED=true` and `thinking_off_kwargs()`: both are right for Flash-Next too.
5. Open a PR swapping `tts/llama-server-primary.service` and the rollback copy back, so the repo describes the brain that runs.

The repo copy of the Flash-Next unit is `tts/llama-server-primary-flash-next.service`; its own header lists the same steps.

## Known limits

- Same soft prompt rules as before, with refusals removed: medication dose and "don't dump stored data verbatim" depend on the prompt alone.
- `sleep_mode` on an indirect "heading to bed" isn't gated (see the hard set).
- The A/B ran the third-party weights in a test llama-server outside the unit's sandbox (loopback only, one-off). Trial future unvetted weights under the unit's sandbox.
- llama.cpp v1.1.1 turns on "preserve reasoning" by default (journal warning at start): a client that sends `reasoning_content` back gets it re-rendered. Same as in the A/B.
- Every `llamacpp:*` metric the alerts and Grafana use is still exported by v1.1.1 (checked live 2026-12-04; the per-position MTP counter appears after the first draft).
- Helios disk: the trial left about 335 GB of other builds in `~/models/Qwen4-35B-A3B-{Unsloth,hf,uncensored-hf,conv}`. Only the folder `Qwen4-35B-A3B-uncensored` is used by the unit; the `-hf` safetensors are only needed to re-convert.
