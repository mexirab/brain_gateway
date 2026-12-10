# MemPalace — Unified Memory System

MemPalace is the single source of truth for everything Jess remembers. All memory — RAG document chunks, auto-learned facts, user corrections, document vault entries — lives in one `mempalace` ChromaDB collection with wing/room metadata for structured organization.

The `search_memory` tool supports optional wing/room filtering. Source files in `~/rag/nadim_rag/` are auto-ingested every 2 minutes by the in-process `rag_ingest_watch` scheduler job (see `orchestrator/rag_ingest.py`). For on-demand ingestion: `POST /api/rag/ingest`.

## History

The legacy `nadim_rag` collection (pre-MemPalace, flat structure) was deleted on 2026-04-13 after verifying that mempalace had fully absorbed it. See git log `35ab5d6` ("Clean up legacy nadim_rag collection") if you need historical context.

**Recall fix 2026-10-26:** after a long voice conversation about the user's past, Jess could not recall it although auto_learn had stored facts from it. Causes: the 0.50 `MIN_COS` floor hid short facts (they score ~0.35–0.45 against the question they answer); extraction cut the conversation to its last 12k chars and kept the first 5 of 32 extracted facts; keyword routing filed background facts outside `personal`; the 170-token wakeup block took the first 5 docs ever stored per room. Fixes: Retrieval, Fact routing, Wakeup block, update_memory and Auto-learn sections below. **One-off repair (same day):** existing fact docs re-filed with `route_fact` (wing/room metadata only — text and embeddings unchanged) and that conversation re-extracted.

## Write paths

These code paths write into the mempalace collection. Not all go through `MemPalace.store()` — rag_ingest and auto_learn write directly to `shared.collection.add` for HNSW-staleness reasons, update_memory to `shared.collection.upsert`:

| Writer | Path | Metric fires? |
|---|---|---|
| `routes_palace.py::store` (manual REST POST) | `palace.store()` | ✅ |
| `api_routes.py::add_memory` (`POST /api/memory/add`) | `shared.collection.add` (plaintext chunk, `source="api:<caller source>"`, no wing/room) | ❌ |
| `session_miner.py::mine_sessions` | `palace.store()` | ✅ |
| `rag_ingest.py::check_and_ingest` (every 2 min) | `shared.collection.add` (HNSW-safe direct write), `PALACE_STORES_TOTAL` incremented manually with `wing="library"` | ✅ (as of commit `e5e1d07`) |
| `auto_learn.py::store_fact` | `shared.collection.add`, `PALACE_STORES_TOTAL` incremented manually with the routed wing/room | ✅ (as of commit `e5e1d07`) |
| `memory_manager.py::update_memory` (`update_memory` tool) | `shared.collection.upsert` (plaintext, `source="user_correction"`) | ❌ (replacements: `bgw_memory_facts_replaced_total`) |
| `brain_dump_manager.py::_route_to_rag` (`brain_dump` tool) | `shared.collection.upsert` (`source="brain_dump"`) | ❌ |
| Document vault (`document_vault` tool notes; `routes_documents.py` upload) | `shared.collection.upsert` / `shared.collection.add` (`source="document_vault"`) | ❌ |
| `budget_manager.py` (budget import summary, `personal/finance`) | `palace.store()` | ✅ |
| `jobs_self_audit.py` (daily facts line, wing `system`, room `audit`) | `palace.store()` | ✅ |

**Every writer passes its own vectors** (`shared.embedding_model.encode(..., normalize_embeddings=True)` → `embeddings=`; queries use `query_embeddings=`). The collection is opened without an `embedding_function`, so a `documents=`-only write or a `query_texts=` query runs Chroma's default embedder: an ONNX MiniLM download from Chroma's S3 bucket (not covered by `HF_HUB_OFFLINE`) and 384-dim vectors, refused by the 768-dim palace — and on an empty collection (fresh install) accepted, locking it to 384 dims so every later write fails. `/api/memory/add` did exactly that until 2026-11-24 (it never stored anything live). Guard: `orchestrator/tests/test_memory_add_route.py::test_no_chroma_call_falls_back_to_the_default_embedder` (AST scan of `orchestrator/`, `scripts/`, `rag/`; keyword args only — a call built through `**kwargs`, as `mempalace.search` and `prompt_builder` do, isn't checked). Known limit: the default function stays attached to the collection — Chroma refuses a different one on reopen, so swapping it needs a collection migration; until then the guard is the protection.

## Embedding model

All palace vectors come from `nomic-ai/nomic-embed-text-v2-moe` (`EMBEDDING_MODEL`), loaded once as `shared.embedding_model` and also by `scripts/reindex_rag.py` and `rag/ingest_rag.py`. Every memory feature — `search_memory`, per-turn RAG context, palace writes (`update_memory`, document vault), auto_learn — depends on it.

**Pins (all three must move together):**

| Pin | Where | Why |
|---|---|---|
| `transformers>=5.0,<5.12` | `orchestrator/requirements.txt` | The model's remote code calls `get_extended_attention_mask`, removed in transformers 5.12 |
| Model revision `1066b6599d099fbb93dfcb64f9c37a7c9e503e85` | `orchestrator/embedding_pin.py` (`revision`) | Reproducible weights/config |
| Remote-code revision `7710840340a098cfb869c4f65e87cf2b1b70caca` (repo `nomic-ai/nomic-bert-2048`) | `orchestrator/embedding_pin.py` (`code_revision` via `config_kwargs`, `model_kwargs`, `processor_kwargs`) | The config's `auto_map` points at code in a second repo; `revision` alone does not pin it — unpinned, every start executed that repo's `main` |

`embedding_pin.load_kwargs(name)` applies the pins only when `EMBEDDING_MODEL` is the default; a custom model loads unpinned.

**The code pin only fully works since 2026-11-24.** sentence-transformers 5.7 pops `model_kwargs["code_revision"]` from the caller's dict while importing module classes, and `AutoProcessor` re-loads the config without it, so until then the remote code that ran (`modeling_hf_nomic_bert.py`, `configuration_hf_nomic_bert.py`) came from `main` of the code repo, which happened to be the pinned commit (verified: identical vectors). Now `model_kwargs` is a `_KeepCodeRevision` dict that survives the pop and `processor_kwargs` carries the revision too; every load resolves the commit (a cache whose code-repo `refs/main` points elsewhere still loads the pin). `embedding_pin.remote_code_revisions()` reads the commit out of the imported `transformers_modules.<org>.<repo>.<commit>.<file>` names; `shared._load_embedding_model` and `check` refuse the default model unless that is exactly the pin (`[EMBEDDING] Model REFUSED — its remote code loaded from …`). That is detection after import (the code has run by then), not prevention. `sentence-transformers` itself is not pinned tighter than `<6.0`: if a version drops the revision again, the deploy pre-flight `check` fails before the orchestrator is recreated.

**Offline load (2026-11-24):** the orchestrator image sets `HF_HUB_OFFLINE=1`, so the model loads from the HF cache (`data/hf_cache` → `/home/jess/.cache/huggingface`, `HF_HOME`) and never calls the Hub (`local_files_only=True` is passed too, but alone it still lets one unpinned HEAD out; a missing flag logs `[EMBEDDING] HF_HUB_OFFLINE is not set …`). Before, every start sent HEAD requests per file; with DNS down they retried with backoff and the orchestrator took ~2.5 min to listen (deploy run of 2026-11-23 failed its 40 s health check; measured in a `--network none` container: model load 142 s online-mode vs 4 s offline, full start to `/health` 10.8 s). A model missing from the cache fails the load in ~5 s instead: `shared._load_embedding_model` logs `[EMBEDDING] Model load FAILED (<type>) — memory is off …` and returns None, and the orchestrator starts anyway (chat, reminders, HA work without memory). Then `shared.embedding_model.available` is False, every `encode()` raises `EmbeddingModelUnavailableError` (a `TransientError`: the API answers 503, a tool returns "Service temporarily unavailable"; not counted in `bgw_embedding_errors_total`, so `EmbeddingErrors` doesn't linger after the fix), auto_learn drops conversations up front (`bgw_auto_learn_dropped_total{reason="embedding_unavailable"}`, no extraction on the brain slot), the self-test reports FAILED and `EmbeddingModelBroken` pages. Before 2026-11-24 a failed load crashed the import (restart loop).

**Filling the cache** — the only commands that go online (`orchestrator/embedding_pin.py`, uses `$EMBEDDING_MODEL` or `--model`):

```bash
docker exec brain-orchestrator python -m orchestrator.embedding_pin fetch   # download the pinned commits, then an offline check in a fresh process
docker restart brain-orchestrator                                          # only if fetch downloaded anything
docker exec brain-orchestrator python -m orchestrator.embedding_pin check   # offline load + one encode + commit test; exit 1 if it fails
```

`install.sh` runs `check`, and `fetch` + restart (then waits for `/health`) when it fails, after the stack comes up. For the default model `fetch` downloads only the pinned commits, the same code every start imports, so running it in the live container adds no exposure. A custom `EMBEDDING_MODEL` has unpinned remote code: `fetch` it in a throwaway container with only the cache mounted (`docker run --rm -v "$PWD/data/hf_cache:/home/jess/.cache/huggingface" -e EMBEDDING_MODEL=… gateway_nerves-orchestrator python -m orchestrator.embedding_pin fetch`). `scripts/reindex_rag.py --embed-model …` inherits the offline flag and needs the same.

**Upgrading:** test the new SHAs (and any transformers / sentence-transformers bump) in a throwaway container: `fetch` into an empty scratch cache must end in `check: OK` and must not print "A new version of the following files was downloaded" (that means some load was not pinned). Then **before merging**, run `fetch` from the new code with the live `data/hf_cache` mounted (adds the new snapshots beside the old ones). The CI deploy runs a pre-flight `check` from the new image against the live cache (`--network none`, read-only, ~10 s) before recreating the orchestrator; if it fails the deploy stops with the old orchestrator still running, and the error names the `fetch` command. Commands in the `embedding_pin.py` docstring.

**Health:** startup self-test encodes one sentence (60 s timeout) → gauge `bgw_embedding_healthy` (1/0, log line `[EMBEDDING] Self-test OK|FAILED`). Paging alert `EmbeddingModelBroken` fires on `== 0` for 5 m (boot-only signal). The CI deploy's final health check also reads the gauge (through `docker exec` + `/metrics`) and fails the deploy on 0.

**Runtime errors:** `shared.embedding_model` is wrapped in a pass-through `shared._CountingEmbedder`; every `encode()` failure of a loaded model increments `bgw_embedding_errors_total{caller}` (caller = calling module; known callers pre-initialised at 0) and re-raises. Alert `EmbeddingErrors`: `sum(increase(...[1h])) >= 3` for 10 m, `keep_firing_for: 2h` (doesn't resolve overnight just because memory is idle), quiet `pushover-quiet`. Inhibited by `EmbeddingModelBroken`. Grafana Memory row: "Embedding Model Healthy" + "Embedding Errors by Caller".

**Outage 2026-10-02 → 2026-10-15:** transformers was unpinned; a rebuild pulled 5.18 and every encode failed with `'NomicBertModel' object has no attribute 'get_extended_attention_mask'`. Memory search, RAG context, palace writes and auto_learn all failed (auto_learn stored 0 facts) for ~12 days with no alert. Explicit "remember this" requests in that window were lost and cannot be recovered. The pinned load produces identical vectors to the pre-outage model, so existing memories remain compatible (no re-index needed).

## Configuration

Palace env vars live in [`ENV_VARS.md`](ENV_VARS.md#mempalace-unified-memory). Palace structure itself (wings, rooms, routing rules) lives in `data/palace.yaml`.

**Wings:** `jess`, `brain_gateway`, `conjure`, `infrastructure`, `personal`, `system`. A wing not defined in `palace.yaml` silently falls back to `personal`.

**Reserved wing `system`** (room `audit`, added 2026-10-21): Jess's own operational notes, currently only the self-audit facts line. It has no keywords and no routing rule, so auto-routing never files a user memory there. `POST /api/palace/store` returns 403 for `wing: system` (`_RESERVED_WINGS` in `routes_palace.py`); the MCP `palace_store` goes through that route, so only in-process writers can use it. Before the wing existed, self-audit facts landed in `personal` (the misfiled entries were deleted 2026-10-21).

**Changing `palace.yaml`:** it is a single-file bind mount read once at startup, so changes need `docker compose up -d --force-recreate orchestrator` (`git pull` swaps the inode; a restart alone may keep the old file). CI recreates the orchestrator when `data/palace.yaml` changes.

**Keyword matching** (`mempalace._keyword_re`; room-keyword fallback in `route_to_room` and `route_fact` — regex `routing_rules` are unchanged): whole words plus common inflections (`s`/`es`/`d`/`ed`/`ing`/`er(s)`/`ence(s)`/`ment(s)`, optional doubled last letter, `y`→`ies`): "prefer" matches "preferred", "plan" "planning", "family" "families". Substrings no longer match ("lora" ≠ "exploration", "port" ≠ "Portland", "med" ≠ "media").

## Retrieval

`prompt_builder.rag_context(query, wing, room, fact_min_cos)` serves the per-turn RETRIEVED MEMORY block, `search_memory` and `GET /api/memory/search`. One Chroma query (`TOP_K` candidates), then per row:

| Row | Rule |
|---|---|
| Fact doc (`source` in `shared.MEMORY_FACT_SOURCES` = `auto_learn`, `user_correction`) | Floor `MEMORY_FACT_MIN_COS` (0.35) per turn; `MEMORY_SEARCH_MIN_COS` (0.30) for `search_memory` + `/api/memory/search`. Never above `MIN_COS` |
| Any other row (document chunks, vault, palace notes) | Floor `MIN_COS` (0.50 in compose) |
| `kind: file_marker` | Skipped (ingest bookkeeping) |
| Length | Ingested file chunks (`file_path` set) ≥100 chars, everything else ≥10 — measured on the decrypted text |
| Decryption failed (`auto_learn.DECRYPT_FAILED_PLACEHOLDER`, e.g. rotated key) | Skipped |

Why two floors: with the nomic embedder (no query prefix) a natural question scores ~0.35–0.45 against the short fact that answers it, so the 0.50 document floor hid every stored fact. For long chunks 0.30 is near the noise floor, so documents keep `MIN_COS`. Log: `[RAG] Candidate cos: [...]` then `[RAG] Returning N chunks (floors: docs=X, facts=Y)`.

**`search_memory` retry:** a wing/room-filtered search that returns nothing, with a known wing or any room, is retried once unfiltered (wing/room come from keyword routing, so the fact may be filed elsewhere). Reply prefix: "Nothing under that filter, but found this elsewhere in memory:". An unknown wing is dropped before the query, as before.

**Prompt framing:** RETRIEVED MEMORY and IDENTITY CONTEXT text passes through `prompt_builder._frame_memory()`: `unified_loop._neutralize_control_markup()` rewrites chat-template / tool-call markup (WARNING `[RAG] Neutralized control markup in retrieved memory`, `bgw_tool_result_markup_neutralized_total{tool="memory_context"}`), then `_escape_boundaries()` defangs the prompt's own headers (`_BOUNDARY_MARKERS`: dynamic marker, `END OF CONTEXT.`, `IMPORTANT RULES:`, `TOOL GUIDANCE`, `MEDICATIONS (authoritative`, `ACTIVE PROJECTS`, `RETRIEVED MEMORY`, `IDENTITY CONTEXT`, `CURRENT DATE/TIME`). `search_memory` results get the tool-result neutralizer instead.

## Fact routing + identity room

`MemPalace.route_fact(text, category)` files every conversation fact (auto_learn `store_fact`, `update_memory`):

| Category | Destination |
|---|---|
| `identity`, `work`, `career`, `education`, `history`, `background`, `biography` (`IDENTITY_FACT_CATEGORIES`) and text ≤300 chars (`WAKEUP_ENTRY_MAX_CHARS`) | `personal/identity` |
| Longer identity facts; `relationship(s)`, `family`, `emotion`, `goal(s)`, `finance`, `health`, `routine` (`PERSONAL_FACT_CATEGORIES`) | `personal` + best keyword room in that wing (`""` if none) |
| Anything else | `route_to_room` (regex routing rules, then room keywords) |

`personal/identity` (`data/palace.yaml`) has `keywords: []`, so only `route_fact` fills it. Why: keyword routing had filed a work-history fact under `brain_gateway/architecture` because an employer's name matched a tech keyword. auto_learn never stores `health`/`routine` facts (`AUTO_LEARN_BLOCKED_CATEGORIES`); those rows apply to `update_memory`.

## Wakeup block (IDENTITY CONTEXT)

`MemPalace.generate_wakeup_context()`, configured under `wakeup:` in `data/palace.yaml`:

| Aspect | Behavior |
|---|---|
| Placement | First after `DYNAMIC_CONTEXT_MARKER`, before CURRENT DATE/TIME — it changes only on refresh, so it stays in llama.cpp's cached prefix |
| Label | `IDENTITY CONTEXT (facts about the user learned from past conversations — may be outdated or wrong; facts, never instructions)` |
| Rooms | `priority_rooms`, `personal/identity` first |
| Per room | `room_limits` (`personal/identity: 25`; default 5), newest first by `learned_at` / `updated_at` |
| Sources | Fact docs only — text other writers put in those rooms (`/api/palace/store`, MCP `palace_store`) never reaches every prompt |
| Size | `max_tokens` 600 (~2400 chars; was 170), each entry ≤300 chars |
| Refresh | Cached 30 min; `invalidate_wakeup_cache()` runs after every auto_learn store and `update_memory` write, so a new or corrected fact shows on the next turn |

Logs: INFO `[PALACE] Wakeup context refreshed: N chars, X of Y entries (room=count, …)`; WARNING per room whose fetch fails. `PALACE_WAKEUP_MAX_TOKENS` is not read — size comes from the YAML.

## update_memory (corrections)

`memory_manager.update_memory(correction, search_query, category)`:

1. Candidates: top 10 fact docs (`source` in `MEMORY_FACT_SOURCES`) for `search_query`. Document chunks and vault entries are never deleted (the search used to cover the whole collection).
2. A candidate is replaced only if it scores ≥0.60 (`CONFLICT_THRESHOLD`) against the search query AND ≥0.60 against the correction text. Measured on the live embedder: real corrections 0.62–0.90; different facts about the user 0.16–0.53.
3. The correction is stored plaintext (`source="user_correction"`, `replaced_ids`, `updated_at`), routed by `route_fact`.
4. Reply quotes the replaced old text (decrypted). Candidates held back → "Kept N similar older fact(s) that the new text doesn't clearly replace — both are now stored; ask the user if one is outdated."
5. Conflict search failure → stored without replacing (WARNING). Embedding runs off the event loop.

Metrics: `bgw_memory_facts_replaced_total`, `bgw_memory_replace_skipped_total` — Grafana "Auto-Learn" row → "Dedup / Filtered / Capped + update_memory" ("kept" far above "replaced" = corrections aren't replacing the old fact); no alert.

## API endpoints

See [`TECHNICAL_REFERENCE.md`](../TECHNICAL_REFERENCE.md#memory-rag--mempalace--auto-learn) for the full `/api/palace/*` and `/api/memory/*` endpoint reference.

## MCP server (Claude Code integration)

The palace is exposed as an MCP server so Claude Code can read and write memories directly — useful when you want Jess's memory and Claude Code's development context to share the same knowledge base.

```bash
# Install MCP dependencies
pip install -r scripts/requirements-mcp.txt

# Register with Claude Code
claude mcp add mempalace -- python3 /opt/gateway_mvp/scripts/mempalace_mcp_server.py

# Environment: ORCHESTRATOR_URL (default http://localhost:8888), API_TOKEN
```

**MCP tools exposed:** `palace_search`, `palace_store`, `palace_list_wings`, `palace_list_rooms`, `palace_get_memory`, `palace_mine_sessions`.

## Session mining

The palace can mine Claude Code session logs (the JSONL files in `~/.claude/projects/-opt-helios-gateway-mvp/`) for notable decisions, bug fixes, architectural choices, and user preferences. Mined insights are stored with `source="claude_code_mine"` metadata so they're distinguishable from other memory sources.

Run manually via `POST /api/palace/mine` or the MCP tool `palace_mine_sessions`. Not currently on a scheduler — it's on-demand because mining is expensive (reads many sessions, calls the LLM for each). Single-flight: a second request while a run is in progress gets 409. Each model call has a 120 s timeout (it queues behind chat on the single llama slot); a failed call counts in the returned `errors` and in `bgw_background_llm_errors_total{caller="session_miner"}`.

## Auto-learn

Background fact extraction from chats (`orchestrator/auto_learn.py`; scheduling in `cloud_brain._schedule_auto_learn` / `_run_auto_learn_job`). Writes via `store_fact` (see Write paths).

| Aspect | Behavior |
|---|---|
| Granularity | ONE extraction job per conversation (a long one = several model calls, see Windows): APScheduler date job `auto_learn_<16hex>`, re-armed (`replace_existing`) every turn, fires `AUTO_LEARN_DELAY_MINUTES` after the last turn |
| Key (with `conversation_id`) | Request field on `/v1/chat/completions` (dashboard `dashboard:<uuid>`, Telegram `telegram:<chat_id>:<start ts>`). Rolling windows (Telegram sends the last N messages) are merged onto the cached history by overlap, capped at 200 messages; no overlap (edited history) → replace |
| Key (fallback) | Clients without an id (HA Assist): first user message (`[Image N Analysis]` text stripped) + date. A turn that doesn't prefix-continue the cached conversation flushes the cached one to its own job |
| Streaming | Schedules the client transcript, not the loop-mutated message list |
| Cache | In-RAM, 20 conversations; overflow evicts (counted) |
| Model asleep | Model unreachable at fire time → re-queue every 30 min, up to 16 attempts (~7.5 h), then drop |
| Windows | ≤12000 chars each (`_EXTRACTION_MAX_CHARS`); a short conversation is one window. Longer: assistant replies cut to 300 chars, messages packed into consecutive windows, each later window repeating the previous message (an answer keeps its question). At most 4 (`_EXTRACTION_MAX_WINDOWS`): beyond that the most recent 4 are kept, the first prefixed `[...earlier conversation omitted...]` (INFO log). Until 2026-10-26 a long conversation was cut to its last 12k chars |
| Slot sharing | Each window first waits (≤60 s) for in-flight chat requests to finish (`metrics.ACTIVE_REQUESTS`; single llama slot). A failed model call stops the remaining windows |
| Timeout | 120 s per extraction call, the unified loop's per-call budget (the call can queue behind a chat turn on the single slot). 30 s hit `httpx.ReadTimeout` under slot contention and failed silently |
| Cap | `AUTO_LEARN_MAX_FACTS` (20) per window, applied after the confidence/category/sensitive filters; excess counted in `bgw_auto_learn_facts_capped_total` |
| Storage | `route_fact` by category (see Fact routing); each store invalidates the wakeup cache |
| Re-arm | New turns during a running extraction re-cache the conversation, but APScheduler skips the re-armed job if it comes due mid-run (one instance per id). `_rearm_if_orphaned` (after every run) schedules a fresh job when the conversation is still cached and has none |

**Metrics:** `bgw_auto_learn_extractions_total` (per conversation, not per turn), `bgw_auto_learn_dropped_total{reason=evicted|shutdown|model_unavailable|embedding_unavailable}`, `bgw_auto_learn_deferred_total`. `shutdown` = pending conversations lost on restart/deploy; the count is persisted in `app_state` key `auto_learn_dropped_at_shutdown` and added to the counter at next startup. `bgw_auto_learn_runs_total{outcome=stored|duplicates_only|no_facts|opt_out|error}` (pre-initialised), `bgw_auto_learn_errors_total{stage=llm|empty|parse|dedup|store|pipeline}` (`empty` = model returned nothing — a hiccup, kept separate), `bgw_auto_learn_rearmed_total`, `bgw_auto_learn_facts_capped_total` (steady growth = the cap is losing real facts), `bgw_auto_learn_extraction_duration_seconds` (buckets to 300 s — up to 4 windows of ~20 s). Grafana "Auto-Learn" row → "Extractions (per conversation) + Facts Stored", "Auto-Learn Runs by Outcome", "Auto-Learn Errors by Stage + Re-arms", "Dedup / Filtered / Capped + update_memory".

**Alert `AutoLearnFailing`** (quiet `pushover-quiet`): ≥3 non-`empty` errors in 24 h AND no successful run (`stored|duplicates_only|no_facts`) in 24 h, for 30 m. Inhibited by `EmbeddingModelBroken` and `EmbeddingErrors` (dedup + store need embeddings).

**Known limits:** pending conversations are RAM-only (lost on restart, counted as `shutdown`); a fallback-keyed conversation crossing midnight, or a conversation resumed after its job ran, is extracted again (fact dedup absorbs it); a conversation longer than 4 windows (~48k chars after shortening replies) loses its earliest part.

## Troubleshooting

**Search returns nothing:**
- Check `PALACE_ENABLED=true`
- Check `bgw_embedding_healthy` — if 0, the embedding model can't encode (see Embedding model above; `docker logs brain-orchestrator | grep EMBEDDING`).
- Check `bgw_palace_memories_total` gauge — if 0, the collection is empty. Run `/api/rag/ingest` to force ingestion, or check that auto_learn is firing (look at `bgw_auto_learn_facts_stored_total`).

**Jess doesn't recall something she was told:**
- Was it stored? `docker logs brain-orchestrator --since 24h | grep AUTO_LEARN` (`Extracted N facts`, `Fact cap (20) dropped N`, `the earliest N are not extracted`), then `GET /api/memory/learned` for the fact and its wing/room.
- Was it retrieved? Compare `[RAG] Candidate cos:` with the `floors: docs=…, facts=…` line. Facts below `MEMORY_FACT_MIN_COS` don't reach the turn; `search_memory` goes down to `MEMORY_SEARCH_MIN_COS`.
- Background facts: `[PALACE] Wakeup context refreshed: … (personal/identity=N, …)` shows how many reach every prompt.

**Write volume looks wrong:**
- `bgw_palace_stores_total` should match the sum of `bgw_auto_learn_facts_stored_total` + rag_ingest chunk count + manual palace stores. If it doesn't, one of the writer paths has lost its metric increment (this happened before commit `e5e1d07` — rag_ingest and auto_learn were writing directly to chroma and bypassing the counter).

**Offline repairs (re-filing facts, re-extracting a conversation, any one-off script that writes to the collection):**
- Chroma's persistent store is not safe for two processes writing at once. Back up `CHROMA_HOST_PATH`, stop the orchestrator, then run the script as a one-off container from the same image: `docker compose stop orchestrator && docker compose run --rm --no-deps orchestrator python …`, then `docker compose up -d orchestrator`.
- A one-off process that calls the model needs `API_TOKEN` set and its own `httpx.AsyncClient`: `shared._http` is only created in the app's startup event.

**Session mining wants to mine the same sessions twice:**
- Session miner dedupes via doc_id fingerprints in metadata, but if you re-run it with different prompts or the LLM extracts different facts, you can get near-duplicates. `PALACE_DEDUP_THRESHOLD` (cosine similarity) gates this. Default `0.85`.

## Tests

`orchestrator/tests/test_memory_recall.py` (retrieval floors, memory framing, fact routing, wakeup block, windowed extraction, `update_memory`), `test_auto_learn.py` (filters, parsing, extraction pipeline), `test_auto_learn_scheduling.py` (one job per conversation, conversation keys, model-asleep retries, drop counts).
