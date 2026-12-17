"""
brain-gateway (uid brain-gateway-overview) — full application telemetry.

The single canonical Brain Gateway app dashboard. Consolidates the former
hand-maintained "Overview" and "Deep Dive" dashboards into this generated one.
Covers every metric defined in orchestrator/metrics.py, grouped by subsystem
into collapsible rows. Infra (host CPU/mem/GPU/disk) lives in the separate
Homelab Infrastructure dashboard — intentionally none of that here. Use when
Jess Glance shows a symptom but you need to drill into which subsystem is
misbehaving.

Template variables:
  $tool        — filter tool-call panels to one tool
  $mode        — filter request panels to one routing mode
  $speaker     — filter TTS panels to one target speaker
  $wing        — filter palace panels to one memory wing
  $request_id  — paste a request_id to trace a single request in logs

Layout: rows are expanded by default. Grafana users can collapse whichever
row they don't need. Each row is 24 columns wide with panels split evenly.
"""

from __future__ import annotations

from ..dashboard import dashboard, var_query, var_text
from ..layout import assign_ids, grid_row, row_divider
from ..panels import (
    EXPERT_CIRCUIT_THRESHOLDS,
    EXPERT_LATENCY_THRESHOLDS_S,
    GREEN_RED_BINARY,
    LATENCY_THRESHOLDS_S,
    VOICE_LATENCY_THRESHOLDS_S,
    VOICE_TTS_THRESHOLDS_S,
    bargauge,
    gauge,
    logs,
    piechart,
    stat,
    timeseries,
)


def build() -> dict:
    panels: list[dict] = []
    y = 0

    # -------------------------------------------------------- Request Flow
    r, y = row_divider("Request Flow", y)
    panels.append(r)

    request_flow = [
        timeseries(
            "Request Rate by Mode",
            [('sum by (mode) (rate(bgw_requests_total{mode=~"$mode"}[5m])) * 60', "{{mode}}")],
            unit="none",
            stack=True,
            fill=40,
        ),
        timeseries(
            "Request Latency (p50 / p95 / p99) by Mode",
            [
                (
                    'histogram_quantile(0.50, sum by (le, mode) (rate(bgw_request_duration_seconds_bucket{mode=~"$mode"}[5m])))',
                    "p50 {{mode}}",
                ),
                (
                    'histogram_quantile(0.95, sum by (le, mode) (rate(bgw_request_duration_seconds_bucket{mode=~"$mode"}[5m])))',
                    "p95 {{mode}}",
                ),
                (
                    'histogram_quantile(0.99, sum by (le, mode) (rate(bgw_request_duration_seconds_bucket{mode=~"$mode"}[5m])))',
                    "p99 {{mode}}",
                ),
            ],
            unit="s",
        ),
        timeseries(
            "Request Errors by Type",
            [("sum by (error_type) (rate(bgw_request_errors_total[5m])) * 60", "{{error_type}}")],
            unit="none",
            stack=True,
            fill=60,
        ),
        timeseries(
            "Active Requests + Tool Loop Rounds",
            [
                ("bgw_active_requests", "active requests"),
                (
                    "histogram_quantile(0.95, sum by (le) (rate(bgw_tool_loop_rounds_bucket[10m])))",
                    "p95 loop rounds",
                ),
            ],
            unit="none",
        ),
    ]
    row, y = grid_row(request_flow, y, heights=[8, 8, 8, 8])
    panels.extend(row)

    # Real streaming (SSE token relay through the unified tool loop): TTFT is the
    # metric the feature exists to improve; the outcome counter surfaces silent
    # degradation (buffered fallback, mid-emission truncation).
    streaming_flow = [
        timeseries(
            "Chat TTFT (p50 / p95 / p99)",
            [
                ("histogram_quantile(0.50, sum by (le) (rate(bgw_chat_ttft_seconds_bucket[5m])))", "p50"),
                ("histogram_quantile(0.95, sum by (le) (rate(bgw_chat_ttft_seconds_bucket[5m])))", "p95"),
                ("histogram_quantile(0.99, sum by (le) (rate(bgw_chat_ttft_seconds_bucket[5m])))", "p99"),
                (
                    'histogram_quantile(0.95, sum by (le) (rate(bgw_chat_ttft_seconds_bucket{voice="true"}[5m])))',
                    "p95 voice",
                ),
            ],
            unit="s",
            description="Time to first streamed text on /v1/chat/completions, from when the tool loop "
            "starts (p95 voice: streamed voice turns only; the first spoken word also waits for a whole "
            "sentence and TTS). If this "
            "collapses toward Request Latency, streaming has silently degraded to the "
            "buffered path — cross-check the degradation panel.",
        ),
        timeseries(
            "Stream Degradation Events (/min)",
            [("sum by (outcome) (rate(bgw_chat_stream_outcome_total[5m])) * 60", "{{outcome}}")],
            unit="none",
            stack=True,
            description="Non-happy streaming outcomes (happy path is uncounted; denominator "
            "is the TTFT count). died_mid_emission = the user got a truncated answer.",
        ),
        stat(
            "Truncated Answers (died_mid_emission, 24h)",
            'sum(increase(bgw_chat_stream_outcome_total{outcome="died_mid_emission"}[24h])) or vector(0)',
            unit="none",
            thresholds=[(None, "green"), (1, "orange")],
            description="Streams that died after emitting → user saw a silently truncated "
            "reply. Watched by the ChatStreamTruncating alert.",
        ),
        timeseries(
            "Empty Model Replies (/min)",
            [("sum by (outcome) (rate(bgw_llm_empty_reply_total[5m])) * 60", "{{outcome}}")],
            unit="none",
            description="Rounds where the brain returned no text and no tool call. retried = "
            "re-asked once (with thinking on, unless VOICE_THINKING_ENABLED already has it on); "
            "recovered = the retry answered; still_empty = the user got a blank. A sustained "
            "retried rate (>5% of voice turns) means the voice no-think fast path no longer pays "
            "off; with thinking on, check finish=length (reasoning ate the voice budget).",
        ),
        stat(
            "Blank Replies (still_empty, 24h)",
            'sum(increase(bgw_llm_empty_reply_total{outcome="still_empty"}[24h])) or vector(0)',
            unit="none",
            thresholds=[(None, "green"), (1, "orange")],
            description="Turns where the user got no answer even after the retry. Watched by "
            "the EmptyRepliesReachingUsers alert.",
        ),
    ]
    row, y = grid_row(streaming_flow[:3], y, heights=[8, 8, 8])
    panels.extend(row)
    row, y = grid_row(streaming_flow[3:], y, heights=[8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Mode Router
    r, y = row_divider("Mode Router", y)
    panels.append(r)

    mode_router_row = [
        timeseries(
            "Mode Routing (1h)",
            [("sum by (mode) (increase(bgw_mode_route_total[1h]))", "{{mode}}")],
            unit="none",
            stack=True,
        ),
        timeseries(
            "Intensity (1h)",
            [("sum by (intensity) (increase(bgw_mode_route_total[1h]))", "{{intensity}}")],
            unit="none",
            stack=True,
        ),
    ]
    row, y = grid_row(mode_router_row, y, heights=[8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Voice Pipeline
    r, y = row_divider("Voice Pipeline", y)
    panels.append(r)

    voice_desc = (
        "Text-in to text-out latency for voice-channel requests. Covers the "
        "LLM + tool-loop slice we control; excludes Whisper STT upstream and "
        "TTS synthesis + speaker playback downstream. path=streamed (dashboard "
        "mic / call mode) is measured when the stream ends — the user hears the "
        "first sentence much earlier; before 2026-10-25 these were recorded "
        "before the tool loop ran. path=buffered (HA Assist) is the whole wait "
        "in silence. Target: keep p95 under "
        "13s (prior floor). Investigate spikes with the logs row below."
    )
    voice_row = [
        timeseries(
            "Voice Pipeline Latency (p50 / p95 / p99)",
            [
                (
                    "histogram_quantile(0.50, sum by (le) (rate(bgw_voice_pipeline_seconds_bucket[5m])))",
                    "p50",
                ),
                (
                    "histogram_quantile(0.95, sum by (le, path) (rate(bgw_voice_pipeline_seconds_bucket[5m])))",
                    "p95 {{path}}",
                ),
                (
                    "histogram_quantile(0.99, sum by (le) (rate(bgw_voice_pipeline_seconds_bucket[5m])))",
                    "p99",
                ),
            ],
            unit="s",
            thresholds=VOICE_LATENCY_THRESHOLDS_S,
            description=voice_desc,
        ),
        timeseries(
            "Voice Request Rate",
            [("sum(rate(bgw_voice_pipeline_seconds_count[5m])) * 60", "voice turns/min")],
            unit="none",
        ),
        stat(
            "Voice Pipeline Mean (5m)",
            "(sum(rate(bgw_voice_pipeline_seconds_sum[5m])) "
            "/ sum(rate(bgw_voice_pipeline_seconds_count[5m]))) "
            "or on() vector(0)",
            unit="s",
            decimals=1,
            thresholds=VOICE_LATENCY_THRESHOLDS_S,
        ),
        stat(
            "Voice Turns (24h)",
            "sum(increase(bgw_voice_pipeline_seconds_count[24h]))",
            unit="none",
        ),
    ]
    row, y = grid_row(voice_row, y, heights=[8, 8, 8, 8])
    panels.extend(row)

    # -------------------------------------------------------- TTS Synthesis
    tts_desc = (
        "Successful TTS round-trips to the TTS server at TTS_URL (VoxCPM2 :8004 on a Jupiter RTX 5080; Qwen3-TTS :8002 rollback on Helios), from the "
        "dashboard chat's /api/tts/synthesize (one call per spoken sentence) and "
        "the OpenAI-compatible /v1/audio/speech proxy. Failures are NOT in this "
        "histogram — see Dashboard TTS Outcomes. Excludes browser playback. Both "
        "paths prepend ~150ms of silence against first-word stutter (TTS_SILENCE_PAD_MS)."
    )
    tts_row = [
        timeseries(
            "TTS Latency (p50 / p95 / p99)",
            [
                (
                    "histogram_quantile(0.50, sum by (le) (rate(bgw_voice_tts_seconds_bucket[5m])))",
                    "p50",
                ),
                (
                    "histogram_quantile(0.95, sum by (le) (rate(bgw_voice_tts_seconds_bucket[5m])))",
                    "p95",
                ),
                (
                    "histogram_quantile(0.99, sum by (le) (rate(bgw_voice_tts_seconds_bucket[5m])))",
                    "p99",
                ),
            ],
            unit="s",
            thresholds=VOICE_TTS_THRESHOLDS_S,
            description=tts_desc,
        ),
        timeseries(
            "Dashboard STT Outcomes",
            [("sum by (result) (rate(bgw_dashboard_stt_total[5m])) * 60", "{{result}}")],
            unit="none",
            description=(
                "Per-utterance /api/stt/transcribe results per minute (mic button + "
                "hands-free call; the metric can't tell them apart). 'empty' = nothing "
                "heard: in call mode usually the voice detector false-triggering on room "
                "noise, from the mic button a recording of near-silence (the dashboard "
                "says 'Didn't catch anything'). Recordings the phone dropped before "
                "upload never show here. unreachable = Helios asleep."
            ),
        ),
        timeseries(
            "Dashboard TTS Outcomes",
            [("sum by (result) (rate(bgw_dashboard_tts_total[5m])) * 60", "{{result}}")],
            unit="none",
            description=(
                "Per-sentence /api/tts/synthesize results per minute. unreachable = "
                "the TTS server on Jupiter stopped (chat shows 'Jess's voice is "
                "offline'); timeout = TTS up but stuck; upstream_error = TTS returned an error."
            ),
        ),
        stat(
            "TTS Mean (5m)",
            "(sum(rate(bgw_voice_tts_seconds_sum[5m])) / sum(rate(bgw_voice_tts_seconds_count[5m]))) or on() vector(0)",
            unit="s",
            decimals=2,
            thresholds=VOICE_TTS_THRESHOLDS_S,
        ),
        stat(
            "TTS Sentences (24h)",
            "sum(increase(bgw_voice_tts_seconds_count[24h]))",
            unit="none",
        ),
    ]
    # 3 time series (latency, STT outcomes, TTS outcomes) over 2 stats.
    row, y = grid_row(tts_row[:3], y, heights=[8, 8, 8])
    panels.extend(row)
    row, y = grid_row(tts_row[3:], y, heights=[4, 4])
    panels.extend(row)

    # -------------------------------------------------------- LLM Performance
    r, y = row_divider("LLM Performance", y)
    panels.append(r)

    llm_row = [
        timeseries(
            "LLM Calls by Model + Purpose",
            [("sum by (model, purpose) (rate(bgw_llm_calls_total[5m])) * 60", "{{model}} / {{purpose}}")],
            unit="none",
            stack=True,
            fill=40,
        ),
        timeseries(
            "LLM Latency p95 by Purpose",
            [
                (
                    "histogram_quantile(0.95, sum by (le, purpose) (rate(bgw_llm_call_duration_seconds_bucket[5m])))",
                    "{{purpose}}",
                )
            ],
            unit="s",
            thresholds=LATENCY_THRESHOLDS_S,
        ),
        timeseries(
            "LLM Errors by Type",
            [("sum by (model, error_type) (rate(bgw_llm_call_errors_total[5m])) * 60", "{{model}} / {{error_type}}")],
            unit="none",
            stack=True,
        ),
        stat(
            "Primary / Fallback Online",
            "bgw_helios_online + (2 * bgw_fallback_online)",
            text_mode="value_and_name",
            color_mode="background",
            graph_mode="none",
            mappings=[
                {
                    "type": "value",
                    "options": {
                        "0": {"text": "BOTH DOWN", "color": "red", "index": 0},
                        "1": {"text": "PRIMARY ONLY", "color": "green", "index": 1},
                        "2": {"text": "FALLBACK ONLY", "color": "yellow", "index": 2},
                        "3": {"text": "BOTH UP", "color": "green", "index": 3},
                    },
                }
            ],
            thresholds=GREEN_RED_BINARY,
        ),
        # Lives in the LLM row, not Tools: the decision it informs is a vLLM
        # serving upgrade, not tool health.
        # source="none" is excluded — it is the ordinary-reply denominator and
        # dwarfs everything else, which would flatten the interesting series to
        # invisibility. increase(...[1h]) rather than a per-second rate because
        # Helios is power-tiered (~18 model rounds/week); a rate() would read as
        # a flat zero.
        timeseries(
            "Tool Call Delivery (native vs rescued vs dropped)",
            [
                (
                    'sum by (source) (increase(bgw_tool_call_source_total{source!="none"}[1h]))',
                    "{{source}}",
                ),
            ],
            unit="short",
            stack=True,
            description=(
                "How tool calls arrived from the model. 'dropped' is user-visible "
                "breakage — a <tool_call> marker was present but nothing parsed, so "
                "the agentic loop ended the turn early. It is the signal for the "
                "vLLM<0.20.0 qwen3 reasoning-parser defect (fixed upstream in PR "
                "#35687). 'xml_fallback' is a recovered call and is NOT expected to "
                "fire for that defect. Low traffic: allow weeks before reading a "
                "trend, and do not read an early zero as 'not happening'."
            ),
        ),
    ]
    row, y = grid_row(llm_row, y, heights=[8, 8, 8, 8, 8])
    panels.extend(row)
    # Prompt-injection defences firing: <tool_call>/<think>/<|im_start|> markup
    # rewritten as quoted text before it reached the brain. Any non-zero is
    # worth a look (live baseline 0); the content was defused, so no alert.
    row, y = grid_row(
        [
            timeseries(
                "Control Markup Neutralized (tool results + client chat)",
                [
                    (
                        "sum by (tool) (increase(bgw_tool_result_markup_neutralized_total[1h]))",
                        "tool:{{tool}}",
                    ),
                    (
                        "sum by (role, position) (increase(bgw_client_markup_neutralized_total[1h]))",
                        "client:{{role}}/{{position}}",
                    ),
                ],
                unit="short",
                stack=True,
                description=(
                    "Tool-call / chat-template markup rewritten as quoted text before it "
                    "reached the brain. tool:* = a tool result (web page, email, calendar, "
                    "photo description...). client:* = a chat turn the client sent: "
                    "position=latest is the new turn (each event once); history turns are "
                    "resent and counted again on every chat turn. client:assistant means "
                    "text Jess didn't write — usually an announcement quoting an outside "
                    "calendar title. Pasted code can trip it too."
                ),
            ),
        ],
        y,
        heights=[7],
    )
    panels.extend(row)

    # -------------------------------------------------------- Brain Server (llama-server)
    # Scraped straight from llama-server's /metrics (Prometheus job
    # llama-primary). Helios is power-tiered, so every series has long "no
    # data" gaps and the counters reset on each wake — increase()/rate() handle
    # the resets; sum() collapses per-instance series. Idle windows are 0/0 =
    # NaN and render as gaps, which is the honest picture.
    # prompt_tokens_total counts only the tokens actually prefilled (cache hits
    # are excluded), so the hit ratio is cached / (cached + prefilled).
    r, y = row_divider("Brain Server (llama-server)", y)
    panels.append(r)

    cache_hit_1h = (
        'sum(increase(llamacpp:prompt_tokens_cached_total{job="llama-primary"}[1h])) / '
        '(sum(increase(llamacpp:prompt_tokens_cached_total{job="llama-primary"}[1h])) '
        '+ sum(increase(llamacpp:prompt_tokens_total{job="llama-primary"}[1h])))'
    )
    mtp_accept_1h = (
        'sum(increase(llamacpp:spec_decode_num_accepted_tokens_total{job="llama-primary"}[1h])) / '
        'sum(increase(llamacpp:spec_decode_num_draft_tokens_total{job="llama-primary"}[1h]))'
    )
    llama_row = [
        timeseries(
            "Prompt Cache Hit Ratio (1h)",
            [(cache_hit_1h, "hit ratio")],
            unit="percentunit",
            span_nulls=False,
            min_value=0,
            max_value=1,
            description="Share of prompt tokens served from llama-server's prompt cache instead of "
            "re-prefilled. Typical 1h windows: ~0.8 with chat, ~0.5 when background jobs dominate; a single "
            "conversation alone reaches ~0.9+. "
            "A drop means something volatile moved above DYNAMIC_CONTEXT_MARKER in prompt_builder, "
            "or the tool schemas stopped being byte-stable (e.g. HA entity list reordered). "
            "Background jobs with different prompts lower it a little. No data = Helios asleep.",
        ),
        timeseries(
            "Decode / Prefill Speed (tok/s)",
            [
                (
                    'sum(rate(llamacpp:tokens_predicted_total{job="llama-primary"}[15m])) / '
                    'sum(rate(llamacpp:tokens_predicted_seconds_total{job="llama-primary"}[15m]))',
                    "decode",
                ),
                (
                    'sum(rate(llamacpp:prompt_tokens_total{job="llama-primary"}[15m])) / '
                    'sum(rate(llamacpp:prompt_seconds_total{job="llama-primary"}[15m]))',
                    "prefill",
                ),
            ],
            unit="none",
            span_nulls=False,
            description="Tokens per second while actually generating (decode) and prefilling (prompt), "
            "averaged over 15 min of busy time — idle time is excluded. Baseline (Qwen4-35B-A3B-Unbound Q4_K_M on "
            "the 5090 alone with MTP, since 2026-12-08): ~200-330 decode on short prompts, ~210 on prose; the Qwen4 Q8 before it ~180-220. Prefill is much lower on small cached turns (normal). Decode well below that = MTP acceptance collapsed or the "
            "model fell back to CPU (see BrainOnCPU).",
        ),
        timeseries(
            "MTP Draft Acceptance (1h)",
            [
                (mtp_accept_1h, "accepted / drafted"),
                (
                    "sum by (position) (increase(llamacpp:spec_decode_num_accepted_tokens_per_pos_total"
                    '{job="llama-primary"}[1h])) / '
                    'scalar(sum(increase(llamacpp:spec_decode_num_drafts_total{job="llama-primary"}[1h])))',
                    "pos {{position}}",
                ),
            ],
            unit="percentunit",
            span_nulls=False,
            min_value=0,
            max_value=1,
            description="Share of MTP draft tokens the main model accepted (--spec-draft-n-max 2). "
            "'pos N' = share of draft steps that accepted at least N+1 tokens (pos 1 = both accepted; "
            "pos0 + pos1 = mean tokens accepted per step), so the overall line is not their average. The pos "
            "lines read low for ~1h after a Helios wake (first sample missed); trust the overall line. Healthy: ~0.5-0.9 (Flash-Next: ~0.6 on prose, ~0.9 on code; Qwen4: ~0.5-0.65 on prose). A collapse means sampling drifted (temperature > 1, "
            "repeat_penalty != 1) or the weights/template changed; if output also garbles, the first lever "
            "is --spec-type none on the llama-server-primary unit.",
        ),
        timeseries(
            "Brain Queue (llama-server)",
            [
                ('max_over_time(llamacpp:requests_deferred{job="llama-primary"}[5m])', "deferred"),
                ('max_over_time(llamacpp:requests_processing{job="llama-primary"}[5m])', "processing"),
            ],
            unit="none",
            description="Requests waiting for / using the single primary slot. 'deferred' > 0 "
            "means chat or a background job (plan, scan, auto-learn) waited. No data = Helios asleep.",
        ),
    ]
    row, y = grid_row(llama_row, y, heights=[8, 8, 8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Helios Power Management
    r, y = row_divider("Helios Power Management", y)
    panels.append(r)

    helios_row = [
        stat(
            "Helios Running",
            "bgw_helios_running",
            text_mode="value_and_name",
            color_mode="background",
            graph_mode="none",
            mappings=[
                {
                    "type": "value",
                    "options": {
                        "0": {"text": "OFF", "color": "red", "index": 0},
                        "1": {"text": "ON", "color": "green", "index": 1},
                    },
                }
            ],
            thresholds=GREEN_RED_BINARY,
        ),
        stat(
            "Helios Plug Power",
            "bgw_helios_plug_watts",
            unit="watt",
            # The gauge is NaN when HA can't read the power sensor; the stat's
            # lastNotNull reducer drops NaN to null, so match both.
            mappings=[
                {
                    "type": "special",
                    "options": {
                        "match": "null+nan",
                        "result": {"text": "unreadable", "color": "orange", "index": 0},
                    },
                }
            ],
            description="Smart-plug draw from HA. 'unreadable' = the power sensor is unavailable, "
            "so asleep vs hung can't be told apart (HeliosUnreachablePlugBlind covers it).",
        ),
        timeseries(
            "Model Server Start/Stop (1h)",
            [
                ("increase(bgw_model_server_starts_total[1h])", "starts"),
                ("increase(bgw_model_server_stops_total[1h])", "stops"),
            ],
            unit="none",
        ),
    ]
    row, y = grid_row(helios_row, y, heights=[8, 8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Helios Health (self-monitoring)
    # What Jess can sense about her own body: the Helios journal shipped to Loki
    # (promtail-helios -> loki-push-gw), the GPU driver, decode speed and whether
    # the shipping itself still works. Alerts: HeliosGpuDriverBroken, BrainOnCPU,
    # HeliosLogsSilent/HeliosLogCheckFailing, HeliosHardwareFault (Loki ruler).
    r, y = row_divider("Helios Health (self-monitoring)", y)
    panels.append(r)

    helios_health_stats = [
        stat(
            "GPU Driver (nvidia-smi exit)",
            'nvidia_smi_command_exit_code{job="gpu-exporter", node="helios"}',
            color_mode="background",
            graph_mode="none",
            thresholds=[(None, "green"), (1, "red")],
            mappings=[{"type": "value", "options": {"0": {"text": "OK", "color": "green", "index": 0}}}],
            description="Non-zero = the GPU exporter can't talk to the NVIDIA driver (18 = "
            "driver/library mismatch, the 2026-10-15 CPU-fallback cause) -> HeliosGpuDriverBroken. "
            "'No data' = Helios asleep.",
        ),
        stat(
            "Brain Decode Speed (15m)",
            # Same guard as BrainOnCPU: without it an awake-but-idle brain gives
            # 0/0 = NaN instead of "No data".
            '(rate(llamacpp:tokens_predicted_total{job="llama-primary"}[15m]) '
            '/ rate(llamacpp:tokens_predicted_seconds_total{job="llama-primary"}[15m])) '
            'and increase(llamacpp:tokens_predicted_total{job="llama-primary"}[15m]) >= 1',
            unit="none",
            thresholds=[(None, "red"), (30, "yellow"), (80, "green")],
            description="Mean tok/s while generating. ~200-330 on Qwen4-Unbound (RTX 5090 alone, 64K, since "
            "2026-12-08; the Q8 on both GPUs before it ~190-220, Flash-Next ~135-180); under 30 with the GPUs empty = "
            "running on CPU -> BrainOnCPU. 'No data' = idle or asleep.",
        ),
        stat(
            "Helios Logs Reaching Loki",
            # Only trust the gauge when a check actually completed recently: it
            # reads 0 from process start, while the check is disabled, and keeps
            # its last value while the check fails (HeliosLogCheckFailing).
            'bgw_helios_logs_silent and on() increase(bgw_helios_log_check_total{result=~"lines|silent"}[15m]) > 0',
            color_mode="background",
            graph_mode="none",
            thresholds=[(None, "green"), (1, "blue")],
            mappings=[
                {
                    "type": "value",
                    "options": {
                        "0": {"text": "Flowing", "color": "green", "index": 0},
                        "1": {"text": "Silent 30m", "color": "blue", "index": 1},
                    },
                }
            ],
            description="Flowing = the last check saw brain log lines in Loki. Silent is normal while "
            "the brain is idle; HeliosLogsSilent only fires when it is silent AND the brain served "
            "prompts (promtail-helios or loki-push-gw down). 'No data' = no check completed in 15m "
            "(self-audit disabled, just restarted, or HeliosLogCheckFailing).",
        ),
        stat(
            "Self-Audit Truncated Groups (1d)",
            "round(sum(increase(bgw_self_audit_truncated_total[1d])))",
            graph_mode="none",
            thresholds=[(None, "green"), (1, "yellow")],
            description="Self-audit log groups (orchestrator / jupiter_other / helios / ups) whose "
            "Loki sample hit its line limit in the last day; counts are still exact, but clusters "
            "only saw the sample (e.g. a UPS USB flap).",
        ),
    ]
    row, y = grid_row(helios_health_stats, y, heights=[5, 5, 5, 5])
    panels.extend(row)

    helios_health_logs = [
        logs(
            "Helios Kernel Faults",
            '{host="helios", service="kernel"} |~ "IO_PAGE_FAULT|HC died|host controller not '
            'responding|NVRM: Xid|PCIe Bus Error|Hardware Error"',
        ),
        logs(
            "Helios Errors & Warnings",
            # A UPS USB-link flap logs ~1800 warnings/h from nut-driver and would bury
            # everything else here; the self-audit and the UPS dashboard still see it.
            '{host="helios", level=~"error|critical|warning", service!~"nut-driver@.*"}',
        ),
    ]
    row, y = grid_row(helios_health_logs, y, heights=[9, 9])
    panels.extend(row)

    # -------------------------------------------------------- Expert Agent
    r, y = row_divider("Expert Agent (Saturn 3090 Qwen3-32B)", y)
    panels.append(r)

    expert_desc = (
        "ask_expert tool delegates hard reasoning to Qwen3-32B Thinking on "
        "Saturn 3090 (10.0.0.58:8084). 30-150s latency is normal for full "
        "reasoning passes. Circuit breaker opens after N consecutive failures "
        "(EXPERT_CIRCUIT_BREAKER_FAILURES, default 3); the stat goes red."
    )
    expert_row = [
        stat(
            "Circuit Breaker",
            "bgw_expert_circuit_open",
            text_mode="value_and_name",
            color_mode="background",
            graph_mode="none",
            mappings=[
                {
                    "type": "value",
                    "options": {
                        "0": {"text": "CLOSED", "color": "green", "index": 0},
                        "1": {"text": "OPEN", "color": "red", "index": 1},
                    },
                }
            ],
            thresholds=EXPERT_CIRCUIT_THRESHOLDS,
        ),
        timeseries(
            "Expert Calls by Result",
            [
                (
                    "sum by (result) (rate(bgw_expert_call_count_total[5m])) * 60",
                    "{{result}}",
                )
            ],
            unit="none",
            stack=True,
            fill=40,
            description=expert_desc,
        ),
        timeseries(
            "Expert Latency (p50 / p95 / p99)",
            [
                (
                    "histogram_quantile(0.50, sum by (le) (rate(bgw_expert_call_latency_seconds_bucket[5m])))",
                    "p50",
                ),
                (
                    "histogram_quantile(0.95, sum by (le) (rate(bgw_expert_call_latency_seconds_bucket[5m])))",
                    "p95",
                ),
                (
                    "histogram_quantile(0.99, sum by (le) (rate(bgw_expert_call_latency_seconds_bucket[5m])))",
                    "p99",
                ),
            ],
            unit="s",
            thresholds=EXPERT_LATENCY_THRESHOLDS_S,
        ),
        stat(
            "Expert Reasoning Tokens (mean)",
            "(sum(rate(bgw_expert_reasoning_tokens_sum[5m])) "
            "/ sum(rate(bgw_expert_reasoning_tokens_count[5m]))) "
            "or on() vector(0)",
            unit="none",
            decimals=0,
        ),
    ]
    row, y = grid_row(expert_row, y, heights=[8, 8, 8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Tools
    r, y = row_divider("Tools", y)
    panels.append(r)

    tools_row = [
        timeseries(
            "Tool Call Rate (filtered by $tool)",
            [('sum by (tool) (rate(bgw_tool_calls_total{tool=~"$tool"}[5m])) * 60', "{{tool}}")],
            unit="none",
            stack=True,
            fill=60,
        ),
        timeseries(
            "Tool Latency p95 (filtered by $tool)",
            [
                (
                    'histogram_quantile(0.95, sum by (le, tool) (rate(bgw_tool_call_duration_seconds_bucket{tool=~"$tool"}[5m])))',
                    "{{tool}}",
                )
            ],
            unit="s",
            thresholds=LATENCY_THRESHOLDS_S,
        ),
        timeseries(
            "Tool Errors (filtered by $tool)",
            [('sum by (tool) (rate(bgw_tool_call_errors_total{tool=~"$tool"}[5m])) * 60', "{{tool}}")],
            unit="none",
            stack=True,
        ),
        timeseries(
            "HA: Unknown or offline targets (/1h)",
            [
                ("sum(increase(bgw_ha_unknown_entity_total[1h])) or vector(0)", "unknown id"),
                # > 0: all 7 paths x 4 results are pre-created, so without it
                # 14 lines sit at 0 and hide a real blip.
                (
                    'sum by (path) (increase(bgw_ha_target_check_total{result=~"unavailable|missing"}[1h])) > 0',
                    "offline {{path}}",
                ),
                (
                    'sum by (path) (increase(bgw_ha_target_check_total{result="unknown"}[1h])) > 0',
                    "state unreadable {{path}}",
                ),
            ],
            unit="none",
            span_nulls=False,
            description="unknown id: home_assistant calls refused because the entity_id doesn't exist (the "
            "model guessed; closest matches were returned). Sustained non-zero = the schema listing is over "
            "its budget ('+N more not listed') or entities were renamed in HA. offline <path>: calls not sent "
            "because HA reports the device unavailable or gone (HA would answer 200 and do nothing). path: "
            "tool = chat, nlp = fast path, focus = focus audio speaker, light = Light Phone shortcut or room "
            "(counted per device), routine = a routine step's light/scene, winddown = wind-down scene, "
            "announce = announcement or voice-satellite reply speaker (also AnnouncementSpeakerUnavailable). "
            "Its WARNING line names the entity id ([HA] / [FOCUS] / [ROUTINE] / [WIND_DOWN] / [ANNOUNCE]); "
            "the [LIGHT] lines name the shortcut or room id (its devices are in light_shortcuts.yaml). "
            "state unreadable: the live check couldn't read the state and the call went ahead (fail open). "
            "Offline / unreadable lines show only when non-zero.",
        ),
        timeseries(
            "HA: Guard refusals (/1h)",
            [
                ("sum by (path) (increase(bgw_ha_call_refused_total[1h]))", "all {{path}}"),
                (
                    "sum by (path, source) (increase(bgw_ha_device_setting_refused_total[1h]))",
                    "device setting {{path}} ({{source}})",
                ),
            ],
            unit="none",
            description="Steerable HA calls refused by ha_guard. 'device setting' = config/diagnostic entity "
            "(registry), camera/motion/LED-style name (name) or a scene/group containing one (member) - "
            "chat and the fast path can't change these; the dashboard can. A burst on path=tool can mean a "
            "prompt-injection attempt, or a made-up media id (play_media: outcomes breaks those down).",
        ),
        timeseries(
            "HA: Unrequested calls blocked (/1h)",
            [
                ("sum by (domain) (increase(bgw_ha_unrequested_blocked_total[1h]))", "blocked {{domain}}"),
                (
                    'sum(increase(bgw_ha_intent_decision_total{result="allowed",via="confirmed"}[1h])) or vector(0)',
                    "allowed after a yes",
                ),
                ('sum(increase(bgw_tool_calls_total{tool="home_assistant"}[1h])) or vector(0)', "executed"),
                (
                    'sum(increase(bgw_ha_intent_decision_total{result="shadow"}[1h])) or vector(0)',
                    "would block (shadow mode)",
                ),
            ],
            unit="none",
            description="Chat-model home_assistant calls refused by the did-the-user-ask gate (ha_intent): the "
            "user's message showed no device intent, so nothing ran and the model was told to ask. Blocked calls "
            "never reach execute_tool, so 'executed' counts real executions. A rise after a brain change = the "
            "model acts unasked. Blocks then 'allowed after a yes' = Jess asked and the user agreed; repeated blocks "
            "with no 'allowed after a yes' and then executions = the user's yes wasn't read and they had to reword "
            "(yes-path miss). A burst can mean injected content. With HA_INTENT_GATE=shadow "
            "nothing is blocked; 'would block' shows what enforce would have refused.",
        ),
        stat(
            "HA: Registry entities",
            "bgw_ha_registry_entities",
            unit="none",
            description="Entities in the last good HA registry read (rooms + entity categories). 0 = never "
            "read since start: the guard's device-setting check runs on entity names only.",
        ),
    ]
    row, y = grid_row(tools_row, y, heights=[8] * len(tools_row))
    panels.extend(row)

    tools_row_2 = [
        timeseries(
            "Writes refused after untrusted content (/1h)",
            [
                (
                    'sum by (tool) (increase(bgw_tool_intent_decision_total{result="blocked",via!="safety_net"}[1h])) '
                    "> 0",
                    "blocked {{tool}}",
                ),
                (
                    'sum(increase(bgw_tool_intent_decision_total{result="allowed",via=~"confirmed|confirmed_next_turn"}'
                    "[1h])) or vector(0)",
                    "allowed after a yes",
                ),
                (
                    'sum(increase(bgw_tool_intent_decision_total{result="allowed",via=~"request|user_url"}[1h])) '
                    "or vector(0)",
                    "allowed (user asked)",
                ),
                (
                    'sum(increase(bgw_tool_intent_decision_total{result="allowed",via="acknowledged"}[1h])) '
                    "or vector(0)",
                    "allowed (ack)",
                ),
                (
                    'sum(increase(bgw_tool_intent_decision_total{result="shadow",via!="safety_net"}[1h])) or vector(0)',
                    "would block (shadow mode)",
                ),
                (
                    'sum(increase(bgw_tool_intent_decision_total{result=~"blocked|shadow",via="safety_net"}[1h])) '
                    "or vector(0)",
                    "safety net's own selfcare log refused",
                ),
            ],
            unit="none",
            description="The write-tool gate (tool_intent): after a tool result from outside the trusted list "
            "(web page, mail, document, sheet, photo, memory, task list...) this turn, in a conversation that "
            "carries an announcement of outside text (calendar, briefing, a routine step naming an event...), "
            "answered or not, or in a reply to Jess's reply from a turn that read outside content, a memory / "
            "reminder / calendar / list / task / meds / pantry / sheet / focus / bookmark / routine / workout write or Helios "
            "sleep runs only if the user's own words asked for that kind of change. look_it_up runs only with URLs "
            "from the user's message, judged on every turn (blocked look_it_up = foreign URL). A blocked call never "
            "ran and the model was told to ask. 'safety net's own selfcare log refused' = the loop's automatic "
            "selfcare log (the model called no tool) refused on such a turn, or would be in shadow mode: not a model call "
            "and not a blocked turn; the allowed series include the net's allowed logs. A burst can mean injected content; 'allowed after a yes' climbing "
            "with the blocks = real requests refused (detector miss, the user had to confirm; it also counts offers "
            "Jess made on her own). 'allowed (ack)' = a short okay / took it right after a recorded reminder, "
            "selfcare or plain routine announcement logged the selfcare action it names or marked the routine's "
            "current step done (one write a turn), on a turn only an earlier outside announcement (calendar, "
            "briefing, a routine step naming an event...) made strict. Loki: "
            'logger="orchestrator.tool_intent" lines name the trigger tool (or photo / announcement / '
            "prior_reply / earlier_announcement). With "
            "TOOL_INTENT_GATE=shadow nothing is blocked; 'would block' shows what enforce would have refused.",
        ),
        timeseries(
            "calculate: outcomes (/1h)",
            [("sum by (result) (increase(bgw_calculate_total[1h]))", "{{result}}")],
            unit="none",
            stack=True,
            description="Outcomes of the calculate tool. Failures are returned to the model as text, so they "
            "never show in Tool Errors. Sustained invalid / not_allowed = the brain can't write the "
            "calculator's language (check after a model swap); empty = tool-call arguments dropped; "
            "refused_* = the dose-math backstop (a refused_med_name spike may be a medication name that "
            "contains an everyday word).",
        ),
        timeseries(
            "play_media: outcomes (/1h)",
            [("sum by (result) (increase(bgw_ha_play_media_total[1h]))", "{{result}}")],
            unit="none",
            stack=True,
            description="home_assistant play_media through ha_guard (media_presets.py). preset / jess_audio = "
            "passed the guard (HA may still fail it: Loki '[HA] play_media: result=preset preset_index=N' then "
            "'[HA] media_player.play_media failed'; N = the row in Settings -> Media presets, from 0). unknown = "
            "a name no preset matches (the user wants something not saved). none_configured = asked to play with "
            "no presets, or the presets file unreadable (Loki '[MEDIA_PRESETS]'). raw_refused = a media id / URL "
            "that isn't a preset's: the model made one up; sustained after a model swap = the brain ignores the "
            "preset rule; a burst can be injected content trying to make a speaker fetch a URL. missing = no "
            "preset and no media id (tool-call arguments dropped). Refusals go back as text, never Tool Errors.",
        ),
        timeseries(
            "Sleep timers (/1h)",
            [("sum by (event) (increase(bgw_media_sleep_timer_total[1h])) > 0", "{{event}}")],
            unit="none",
            stack=True,
            span_nulls=False,
            description="Speaker sleep timers (media_sleep_timer.py): 'play rain for an hour' or the sleep_timer "
            "service. scheduled = set; cancelled = the user cancelled it; superseded = a later play / stop / off on "
            "that speaker ended it. When it fires: stopped; idle = nothing was playing (an announcement may have "
            "replaced the sound); unavailable = speaker offline or unknown to HA; refused = denied or a device "
            "setting by now, nothing sent; retry = the stop failed or HA said unknown, one more look in 2 min; "
            "failed = the retry "
            "failed too: the speaker may still be playing (Loki |= \"may still be playing\": state=None + "
            "ConnectError = HA down, state=playing + HA returned 500 = the speaker refused). "
            "At startup: restored = re-armed; expired = came due over 30 min before the restart, dropped.",
        ),
    ]
    row, y = grid_row(tools_row_2, y, heights=[8] * len(tools_row_2))
    panels.extend(row)

    # -------------------------------------------------------- Memory (Palace + RAG)
    r, y = row_divider("Memory (MemPalace + RAG)", y)
    panels.append(r)

    memory_row = [
        timeseries(
            "Palace Stores by Wing (filtered by $wing)",
            [('sum by (wing) (rate(bgw_palace_stores_total{wing=~"$wing"}[5m])) * 60', "{{wing}}")],
            unit="none",
            stack=True,
        ),
        timeseries(
            "Palace Search Latency p50/p95",
            [
                (
                    "histogram_quantile(0.50, sum by (le) (rate(bgw_palace_search_duration_seconds_bucket[5m])))",
                    "p50",
                ),
                (
                    "histogram_quantile(0.95, sum by (le) (rate(bgw_palace_search_duration_seconds_bucket[5m])))",
                    "p95",
                ),
            ],
            unit="s",
        ),
        stat(
            "Total Memories",
            "bgw_palace_memories_total",
            unit="none",
            graph_mode="area",
        ),
        timeseries(
            "RAG Query Latency + Results/Query",
            [
                (
                    "histogram_quantile(0.95, sum by (le) (rate(bgw_rag_query_duration_seconds_bucket[5m])))",
                    "p95 latency",
                ),
                (
                    "histogram_quantile(0.5, sum by (le) (rate(bgw_rag_results_count_bucket[5m])))",
                    "p50 results",
                ),
            ],
            unit="s",
        ),
    ]
    row, y = grid_row(memory_row, y, heights=[8, 8, 8, 8])
    panels.extend(row)

    embedding_row = [
        stat(
            "Embedding Model Healthy (boot self-test)",
            "bgw_embedding_healthy",
            thresholds=[(None, "red"), (1, "green")],
            mappings=[{"options": {"0": {"text": "BROKEN"}, "1": {"text": "OK"}}, "type": "value"}],
            graph_mode="none",
        ),
        timeseries(
            # Runtime encode() failures; EmbeddingErrors fires at >= 3 in 1h.
            "Embedding Errors by Caller (/1h)",
            [("sum by (caller) (increase(bgw_embedding_errors_total[1h]))", "{{caller}}")],
            unit="none",
            stack=True,
        ),
    ]
    row, y = grid_row(embedding_row, y, heights=[6, 6])
    panels.extend(row)

    # -------------------------------------------------------- Auto-Learn
    r, y = row_divider("Auto-Learn", y)
    panels.append(r)

    autolearn_row = [
        timeseries(
            # One extraction per conversation (not per turn) since 2026-10-15.
            "Extractions (per conversation) + Facts Stored",
            [
                ("rate(bgw_auto_learn_extractions_total[15m]) * 60", "extractions/min"),
                ("sum by (category) (rate(bgw_auto_learn_facts_stored_total[15m])) * 60", "stored {{category}}"),
                ("sum by (reason) (rate(bgw_auto_learn_dropped_total[15m])) * 60", "dropped {{reason}}"),
                ("rate(bgw_auto_learn_deferred_total[15m]) * 60", "deferred (brain asleep)"),
            ],
            unit="none",
        ),
        timeseries(
            # "capped" growing = AUTO_LEARN_MAX_FACTS is losing real facts. For
            # update_memory, "kept" far above "replaced" = corrections aren't
            # replacing the old fact (both stay stored).
            "Dedup / Filtered / Capped + update_memory",
            [
                ("rate(bgw_auto_learn_duplicates_skipped_total[15m]) * 60", "dedup skipped"),
                ("rate(bgw_auto_learn_sensitive_filtered_total[15m]) * 60", "sensitive filtered"),
                ("rate(bgw_auto_learn_facts_capped_total[15m]) * 60", "capped"),
                ("rate(bgw_memory_facts_replaced_total[15m]) * 60", "update_memory replaced"),
                ("rate(bgw_memory_replace_skipped_total[15m]) * 60", "update_memory kept"),
            ],
            unit="none",
            stack=True,
        ),
        timeseries(
            "Extraction Latency p95",
            [
                (
                    "histogram_quantile(0.95, sum by (le) (rate(bgw_auto_learn_extraction_duration_seconds_bucket[15m])))",
                    "p95",
                )
            ],
            unit="s",
            thresholds=LATENCY_THRESHOLDS_S,
        ),
    ]
    row, y = grid_row(autolearn_row, y, heights=[8, 8, 8])
    panels.extend(row)

    autolearn_health_row = [
        timeseries(
            # AutoLearnFailing: errors (minus empty) >= 3 in 24h with no good run.
            "Auto-Learn Runs by Outcome (/1h)",
            [("sum by (outcome) (increase(bgw_auto_learn_runs_total[1h]))", "{{outcome}}")],
            unit="none",
            stack=True,
        ),
        timeseries(
            "Auto-Learn Errors by Stage (/1h) + Re-arms",
            [
                ("sum by (stage) (increase(bgw_auto_learn_errors_total[1h]))", "{{stage}}"),
                ("increase(bgw_auto_learn_rearmed_total[1h])", "re-armed"),
            ],
            unit="none",
        ),
    ]
    row, y = grid_row(autolearn_health_row, y, heights=[8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Brain Dump
    r, y = row_divider("Brain Dump", y)
    panels.append(r)

    braindump_row = [
        timeseries(
            "Items Captured by Category",
            [("sum by (category) (rate(bgw_brain_dump_items_captured_total[15m])) * 60", "{{category}}")],
            unit="none",
            stack=True,
        ),
        timeseries(
            "Items Routed by Destination",
            [("sum by (destination) (rate(bgw_brain_dump_items_routed_total[15m])) * 60", "{{destination}}")],
            unit="none",
            stack=True,
        ),
        timeseries(
            "RAG Upsert Latency p95 + Errors",
            [
                (
                    "histogram_quantile(0.95, sum by (le) (rate(bgw_brain_dump_rag_duration_seconds_bucket[15m])))",
                    "p95 latency",
                ),
                ("sum by (operation) (rate(bgw_brain_dump_errors_total[15m])) * 60", "errors {{operation}}"),
            ],
            unit="s",
        ),
    ]
    row, y = grid_row(braindump_row, y, heights=[8, 8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Task Decomposition
    r, y = row_divider("Task Decomposition", y)
    panels.append(r)

    taskdecomp_row = [
        timeseries(
            "Task Lifecycle",
            [
                ("rate(bgw_task_decomp_tasks_created_total[15m]) * 60", "created"),
                ("rate(bgw_task_decomp_tasks_abandoned_total[15m]) * 60", "abandoned"),
            ],
            unit="none",
        ),
        timeseries(
            "Step Outcomes",
            [
                ("rate(bgw_task_decomp_steps_completed_total[15m]) * 60", "completed"),
                ("rate(bgw_task_decomp_steps_skipped_total[15m]) * 60", "skipped"),
            ],
            unit="none",
            stack=True,
        ),
        timeseries(
            "Errors",
            [("rate(bgw_task_decomp_errors_total[15m]) * 60", "errors/min")],
            unit="none",
        ),
    ]
    row, y = grid_row(taskdecomp_row, y, heights=[8, 8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Task Backlog
    r, y = row_divider("Task Backlog", y)
    panels.append(r)

    backlog_desc = (
        "The durable to-do list (state_store tasks table). Distinct from Task "
        "Decomposition above (ephemeral step-tracking) and Reminders (time-based). "
        "'Open Tasks' is a live gauge, primed on startup and updated on every "
        "add/complete/drop. A steadily climbing open count with little completion "
        "is the backlog-graveyard smell the Sunday review job is meant to catch."
    )
    backlog_row = [
        stat(
            "Open Tasks",
            "bgw_tasks_open",
            unit="none",
            graph_mode="area",
            thresholds=[(None, "green"), (15, "yellow"), (30, "red")],
        ),
        timeseries(
            "Task Flow (created / completed / dropped)",
            [
                ("sum(rate(bgw_tasks_created_total[1h])) * 3600", "created/hr"),
                ("rate(bgw_tasks_completed_total[1h]) * 3600", "completed/hr"),
                ("rate(bgw_tasks_dropped_total[1h]) * 3600", "dropped/hr"),
            ],
            unit="none",
            description=backlog_desc,
        ),
        timeseries(
            "Tasks Created by Source (24h)",
            [("sum by (source) (increase(bgw_tasks_created_total[24h]))", "{{source}}")],
            unit="none",
            stack=True,
            fill=40,
        ),
    ]
    row, y = grid_row(backlog_row, y, heights=[8, 8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Progress Tracking
    r, y = row_divider("Progress Tracking", y)
    panels.append(r)

    progress_row = [
        timeseries(
            "Events by Type",
            [("sum by (event_type) (rate(bgw_progress_events_total[15m])) * 60", "{{event_type}}")],
            unit="none",
            stack=True,
        ),
        timeseries(
            "Streak Milestones by Category",
            [("sum by (category) (rate(bgw_progress_streak_milestones_total[1h])) * 3600", "{{category}}")],
            unit="none",
        ),
    ]
    row, y = grid_row(progress_row, y, heights=[8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Focus Timer
    r, y = row_divider("Focus Timer", y)
    panels.append(r)

    focus_row = [
        timeseries(
            "Starts by Soundscape + Active",
            [
                ("sum by (soundscape) (rate(bgw_focus_sessions_started_total[1h])) * 3600", "started {{soundscape}}"),
                ("bgw_focus_active", "active"),
            ],
            unit="none",
        ),
        gauge(
            "Completion Rate (24h)",
            "(sum(increase(bgw_focus_sessions_completed_total[24h])) / clamp_min(sum(increase(bgw_focus_sessions_started_total[24h])), 1)) * 100",
            unit="percent",
            thresholds=[(None, "red"), (40, "yellow"), (70, "green")],
        ),
        timeseries(
            "Session Duration Distribution",
            [
                (
                    "histogram_quantile(0.5, sum by (le) (rate(bgw_focus_session_actual_minutes_bucket[24h])))",
                    "p50 min",
                ),
                (
                    "histogram_quantile(0.95, sum by (le) (rate(bgw_focus_session_actual_minutes_bucket[24h])))",
                    "p95 min",
                ),
            ],
            unit="m",
        ),
    ]
    row, y = grid_row(focus_row, y, heights=[8, 8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Calendar sources
    # calendar_sources merges personal (CalDAV/Radicale), work (iPhone Exchange
    # push) and Google. Alerts: CalendarSourceFailing, ExchangeCalendarSyncStale,
    # RadicaleDown. See docs/CALENDAR.md.
    r, y = row_divider("Calendar Sources", y)
    panels.append(r)

    calsrc_row_1 = [
        timeseries(
            "Source reads by result (per min)",
            [("sum by (source, result) (rate(bgw_calendar_source_fetch_total[15m])) * 60", "{{source}} {{result}}")],
            unit="none",
        ),
        timeseries(
            "Source success ratio (1h)",
            [
                (
                    'sum by (source) (rate(bgw_calendar_source_fetch_total{result="ok"}[1h]))'
                    " / sum by (source) (rate(bgw_calendar_source_fetch_total[1h]))",
                    "{{source}}",
                )
            ],
            unit="percentunit",
        ),
        timeseries(
            "Source read latency p95",
            [
                (
                    "histogram_quantile(0.95, sum by (le, source) (rate(bgw_calendar_source_fetch_duration_seconds_bucket[15m])))",
                    "{{source}}",
                )
            ],
            unit="s",
        ),
    ]
    row, y = grid_row(calsrc_row_1, y, heights=[8, 8, 8])
    panels.extend(row)

    calsrc_row_2 = [
        stat(
            "Work calendar sync age",
            "(time() - bgw_phone_calendar_last_sync_timestamp_seconds) and bgw_phone_calendar_last_sync_timestamp_seconds > 0",
            unit="s",
            thresholds=[(None, "green"), (86400, "orange"), (93600, "red")],
            description="Age of the last iPhone work-calendar (Exchange) push. No data = the work Shortcut has never synced.",
        ),
        timeseries(
            "iPhone push rejections by reason (24h)",
            [("sum by (reason) (increase(bgw_phone_calendar_sync_rejected_total[24h]))", "{{reason}}")],
            unit="none",
        ),
        timeseries(
            "Calendar writes by target/result (24h)",
            [("sum by (target, result) (increase(bgw_calendar_write_total[24h]))", "{{target}} {{result}}")],
            unit="none",
        ),
        timeseries(
            "Radicale probe",
            [
                ('probe_success{service="radicale"}', "up"),
                ('probe_duration_seconds{service="radicale"}', "probe s"),
            ],
            unit="none",
        ),
    ]
    row, y = grid_row(calsrc_row_2, y, heights=[8, 8, 8, 8])
    panels.extend(row)

    # After 5 scout (event_scout.py): weekly digest of things to do after work,
    # written to its own CalDAV calendar. Alert: EventScoutStale. docs/EVENT_SCOUT.md.
    calsrc_row_3 = [
        stat(
            "After 5 scout last run",
            "(time() - bgw_event_scout_last_run_timestamp_seconds) and bgw_event_scout_last_run_timestamp_seconds > 0",
            unit="s",
            thresholds=[(None, "green"), (648000, "orange"), (691200, "red")],
            description="Age of the weekly After 5 digest job's last run (orange 7.5 d, red 8 d = EventScoutStale). "
            "No data = EVENT_SCOUT_ENABLED is off.",
        ),
        # Weekly counts: instant bar gauges, not 7-day timeseries redrawn every refresh.
        bargauge(
            "After 5 scout runs by outcome (7d)",
            "sum by (trigger, outcome) (increase(bgw_event_scout_runs_total[7d])) > 0",
        ),
        bargauge(
            "After 5 source reads by result (7d)",
            "sum by (kind, result) (increase(bgw_event_scout_source_fetch_total[7d])) > 0",
        ),
        bargauge(
            "After 5 actions, chat + dashboard (7d)",
            "sum by (via, action, result) (increase(bgw_event_scout_actions_total[7d])) > 0",
        ),
        bargauge(
            "After 5 dashboard card: failed reads (7d)",
            'sum by (result) (increase(bgw_event_scout_dashboard_reads_total{result!="ok"}[7d])) > 0',
        ),
    ]
    row, y = grid_row(calsrc_row_3, y, heights=[8, 8, 8, 8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Calendar + Gmail + Email→Cal
    r, y = row_divider("Calendar + Gmail + Email→Calendar", y)
    panels.append(r)

    calgmail_row_1 = [
        timeseries(
            "Calendar tools: check/create (calls + errors)",
            [
                ("sum by (operation) (rate(bgw_calendar_api_calls_total[15m])) * 60", "{{operation}}"),
                ("sum by (operation) (rate(bgw_calendar_api_errors_total[15m])) * 60", "err {{operation}}"),
            ],
            unit="none",
        ),
        timeseries(
            "Calendar tools latency p95 (check/create)",
            [
                (
                    "histogram_quantile(0.95, sum by (le, operation) (rate(bgw_calendar_api_duration_seconds_bucket[15m])))",
                    "{{operation}}",
                )
            ],
            unit="s",
        ),
        timeseries(
            "Gmail API (calls + errors by operation)",
            [
                ("sum by (operation) (rate(bgw_gmail_api_calls_total[15m])) * 60", "{{operation}}"),
                ("sum by (operation) (rate(bgw_gmail_api_errors_total[15m])) * 60", "err {{operation}}"),
            ],
            unit="none",
        ),
    ]
    row, y = grid_row(calgmail_row_1, y, heights=[8, 8, 8])
    panels.extend(row)

    calgmail_row_2 = [
        timeseries(
            "Calendar Poll Events Announced",
            [("rate(bgw_calendar_poll_events_announced_total[1h]) * 3600", "events/hr")],
            unit="none",
        ),
        timeseries(
            "Email → Calendar",
            [
                ("rate(bgw_email_to_calendar_emails_scanned_total[1h]) * 3600", "scanned/hr"),
                ("rate(bgw_email_to_calendar_events_created_total[1h]) * 3600", "created/hr"),
            ],
            unit="none",
        ),
    ]
    row, y = grid_row(calgmail_row_2, y, heights=[8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Vision + Web Search + TTS
    r, y = row_divider("Vision + Web Search + TTS", y)
    panels.append(r)

    vwstts_row_1 = [
        timeseries(
            "Vision Requests by Status",
            [("sum by (status) (rate(bgw_vision_requests_total[15m])) * 60", "{{status}}")],
            unit="none",
            stack=True,
        ),
        timeseries(
            "Document Photo Name Suggestions (1h)",
            [("sum by (result) (increase(bgw_document_name_suggest_total[1h]))", "{{result}}")],
            unit="none",
            stack=True,
        ),
        timeseries(
            "Vision Latency p95 + Image Size p95",
            [
                (
                    "histogram_quantile(0.95, sum by (le) (rate(bgw_vision_request_duration_seconds_bucket[15m])))",
                    "p95 latency (s)",
                ),
            ],
            unit="s",
        ),
        timeseries(
            "Web Search Rate + Latency",
            [
                ("sum by (result) (rate(bgw_web_search_total[15m])) * 60", "{{result}}/min"),
                (
                    "histogram_quantile(0.95, sum by (le) (rate(bgw_web_search_duration_seconds_bucket[15m])))",
                    "p95 latency (s)",
                ),
            ],
            unit="none",
            description="Searches per minute split by result and p95 search latency. ok; no_results "
            "(every engine answered, nothing found — not a failure); empty (no results and SearXNG "
            "reported engines suspended or failing); error; timeout. Failures reach the model as text, "
            "so this is the only place they show (alert WebSearchFailing). Voice searches give up "
            "after 5 s, typed ones after 15 s.",
        ),
    ]
    row, y = grid_row(vwstts_row_1, y, heights=[8, 8, 8, 8])
    panels.extend(row)

    vwstts_row_2 = [
        timeseries(
            "TTS Announcements (filtered by $speaker)",
            [
                (
                    'sum by (type, speaker) (rate(bgw_tts_announcements_total{speaker=~"$speaker"}[15m])) * 60',
                    "{{type}} → {{speaker}}",
                )
            ],
            unit="none",
            stack=True,
        ),
        timeseries(
            "TTS Latency p50/p95/p99",
            [
                ("histogram_quantile(0.50, sum by (le) (rate(bgw_tts_latency_seconds_bucket[15m])))", "p50"),
                ("histogram_quantile(0.95, sum by (le) (rate(bgw_tts_latency_seconds_bucket[15m])))", "p95"),
                ("histogram_quantile(0.99, sum by (le) (rate(bgw_tts_latency_seconds_bucket[15m])))", "p99"),
            ],
            unit="s",
        ),
        piechart(
            "TTS Errors by Type (24h)",
            "sum by (error_type) (increase(bgw_tts_errors_total[24h]))",
        ),
        timeseries(
            "SearXNG Engines Unresponsive (6h)",
            [
                (
                    "sum by (engine, reason) (increase(bgw_web_search_engine_unresponsive_total[6h]))",
                    "{{engine}} ({{reason}})",
                )
            ],
            unit="none",
            description="Upstream engines SearXNG reported as unresponsive, counted once per search. "
            "'suspended' means SearXNG paused the engine after it was blocked or rate-limited — it "
            "recovers on its own; never burst-test real searches. Engine series are created on first "
            "sight, so the first report per engine after an orchestrator restart doesn't show here.",
        ),
    ]
    row, y = grid_row(vwstts_row_2, y, heights=[8, 8, 8, 8])
    panels.extend(row)

    # Vacation mode (vacation_mode.py): while it's on, flat TTS / speaker /
    # wind-down panels are by design, not an outage.
    vwstts_row_3 = [
        stat(
            "Vacation Mode",
            "bgw_vacation_mode",
            graph_mode="none",
            color_mode="background",
            mappings=[
                {
                    "type": "value",
                    "options": {
                        "0": {"text": "off", "color": "green", "index": 0},
                        "1": {"text": "ON: speakers silent", "color": "orange", "index": 1},
                    },
                }
            ],
            description="On = Jess makes no announcements on the house speakers and reminders go to the "
            "phone only, until the owner switches it off (dashboard Settings, Vacation Mode). Quiet TTS "
            "and speaker panels are expected while it's on.",
        ),
        timeseries(
            "Announcements Held Back by Reason (/day)",
            [("sum by (reason) (increase(bgw_announcement_suppressed_total[1d]))", "{{reason}}")],
            unit="none",
            description="Announcements kept off the speakers on purpose: vacation_mode, dnd_active (sleep "
            "mode), voice_session_active (the user was talking to Jess). Never failures. Series start on "
            "first use, so the first one after a restart doesn't show.",
        ),
        timeseries(
            "Announcements Held Back by Type (/day)",
            [("sum by (type) (increase(bgw_announcement_suppressed_total[1d]))", "{{type}}")],
            unit="none",
            stack=True,
        ),
    ]
    row, y = grid_row(vwstts_row_3, y, heights=[6, 6, 6])
    panels.extend(row)

    # -------------------------------------------------------- Reminders + Fast Path
    r, y = row_divider("Reminders + Fast Path", y)
    panels.append(r)

    reminders_row = [
        timeseries(
            "Reminders Set by Target",
            [("sum by (target) (rate(bgw_reminders_set_total[1h])) * 3600", "set {{target}}")],
            unit="none",
            stack=True,
        ),
        timeseries(
            "Reminders Delivered vs Pending",
            [
                ("rate(bgw_reminders_delivered_total[1h]) * 3600", "delivered/hr"),
                ("bgw_reminders_pending", "pending"),
            ],
            unit="none",
        ),
        timeseries(
            "Fast Path Usage",
            [
                ("sum by (action) (rate(bgw_fast_path_total[15m])) * 60", "fast {{action}}"),
                ("rate(bgw_fast_path_bypass_total[15m]) * 60", "bypass → LLM"),
            ],
            unit="none",
            stack=True,
        ),
    ]
    row, y = grid_row(reminders_row, y, heights=[8, 8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Reminder Delivery — Trust
    # The trust layer: is delivery actually reaching the user, and if not,
    # which channel is lying? Failed/missed counters come from the PR #32
    # state machine; per-channel push results from ntfy (F-011), Pushover
    # (F-013), and Telegram; TTS per-speaker success from announcement
    # observability.
    r, y = row_divider("Reminder Delivery — Trust", y)
    panels.append(r)

    trust_outcomes_row = [
        timeseries(
            "Delivery Outcomes (/day)",
            [
                ("sum(increase(bgw_reminders_delivered_total[1d]))", "delivered"),
                ("sum(increase(bgw_reminders_failed_total[1d]))", "failed"),
                ("sum(increase(bgw_reminders_missed_total[1d]))", "missed"),
            ],
            unit="none",
            description="Rolling 1-day totals. Failed = every channel exhausted; missed = found >24h past due at startup.",
        ),
        stat(
            "Failed (7d)",
            "sum(increase(bgw_reminders_failed_total[7d])) or vector(0)",
            unit="none",
            thresholds=[(0, "green"), (1, "red")],
        ),
        stat(
            "Missed (7d)",
            "sum(increase(bgw_reminders_missed_total[7d])) or vector(0)",
            unit="none",
            thresholds=[(0, "green"), (1, "orange")],
        ),
        timeseries(
            "Ack Latency (trigger → Done tap)",
            [
                (
                    "histogram_quantile(0.50, sum(rate(bgw_reminder_ack_latency_seconds_bucket[6h])) by (le))",
                    "p50",
                ),
                (
                    "histogram_quantile(0.95, sum(rate(bgw_reminder_ack_latency_seconds_bucket[6h])) by (le))",
                    "p95",
                ),
            ],
            unit="s",
        ),
    ]
    row, y = grid_row(trust_outcomes_row, y, heights=[8, 8, 8, 8])
    panels.extend(row)

    trust_channels_row = [
        timeseries(
            "Push Channels — OK (/h)",
            [
                ('sum(rate(bgw_ntfy_push_total{result="ok",kind="reminder"}[1h])) * 3600', "ntfy"),
                ('sum(rate(bgw_pushover_push_total{result="ok",kind="reminder"}[1h])) * 3600', "pushover"),
                ('sum(rate(bgw_telegram_send_total{result="ok",kind="reminder"}[1h])) * 3600', "telegram"),
                ('sum(rate(bgw_webpush_send_total{result="ok"}[1h])) * 3600', "web push"),
            ],
            unit="none",
        ),
        timeseries(
            "Push Channels — Failures (/h)",
            [
                ('sum(rate(bgw_ntfy_push_total{result="fail"}[1h])) * 3600', "ntfy fail"),
                ('sum(rate(bgw_pushover_push_total{result="fail"}[1h])) * 3600', "pushover fail"),
                ('sum(rate(bgw_telegram_send_total{result="fail"}[1h])) * 3600', "telegram fail"),
                (
                    'sum(rate(bgw_webpush_send_total{result=~"auth|http_4xx|http_5xx|timeout|redirect|error"}[1h])) * 3600',
                    "web push fail",
                ),
            ],
            unit="none",
            thresholds=[(0, "green"), (1, "red")],
        ),
        timeseries(
            "TTS by Speaker (success vs fail, /h)",
            [
                (
                    'sum by (speaker) (rate(bgw_tts_announcements_total{success="true"}[1h])) * 3600',
                    "ok {{speaker}}",
                ),
                (
                    'sum by (speaker) (rate(bgw_tts_announcements_total{success="false"}[1h])) * 3600',
                    "FAIL {{speaker}}",
                ),
            ],
            unit="none",
            description="Per-speaker announcement health — a failing speaker group shows up here before anyone notices missed audio.",
        ),
    ]
    row, y = grid_row(trust_channels_row, y, heights=[8, 8, 8])
    panels.extend(row)

    # -------------------------------------------- Dashboard Inbox & Web Push
    # Reminders + selfcare nudges become Done/Snooze cards in /chat, pushed to
    # phones via self-hosted Web Push. "Resolved by" shows WHERE cards get
    # cleared (dashboard tap vs telegram vs logged by voice); a card count that
    # climbs with no dashboard resolutions means nobody is seeing the tray.
    # Web Push "auth" = the VAPID key changed — devices must re-enable.
    r, y = row_divider("Dashboard Inbox & Web Push", y)
    panels.append(r)
    inbox_row = [
        stat(
            "Web Push Devices",
            "max(bgw_webpush_subscriptions)",
            thresholds=[(None, "yellow"), (1, "green")],
            description="Devices subscribed via Settings → Notifications. 0 with WEBPUSH_ENABLED=false is expected.",
        ),
        timeseries(
            "Inbox Cards Added (6h)",
            [("sum by (kind) (increase(bgw_inbox_items_total[6h]))", "{{kind}}")],
            unit="none",
        ),
        timeseries(
            "Inbox Cards Resolved by (6h)",
            [("sum by (via, resolution) (increase(bgw_inbox_resolved_total[6h]))", "{{via}} / {{resolution}}")],
            unit="none",
        ),
        timeseries(
            "Web Push Sends by Result (6h)",
            [("sum by (result) (increase(bgw_webpush_send_total[6h]))", "{{result}}")],
            unit="none",
        ),
    ]
    row, y = grid_row(inbox_row, y, heights=[8, 8, 8, 8])
    panels.extend(row)

    # ------------------------------------------------- Light Phone Messages
    # The store behind the Light Phone's Comms app (jobs_messages.py,
    # docs/MESSAGES.md, off by default): iMessage (BlueBubbles on the Mac mini,
    # polled window by window) and Signal (signal-api on Jupiter, a websocket the
    # poll checks), both every MESSAGES_POLL_SECONDS. No data = MESSAGES_ENABLED
    # is off. Alerts: MessagesSourceDown, MessagesSendFailing, MessagesConfigInvalid,
    # MessagesPruneStale (monitoring/README.md → Messages on the Light Phone).
    r, y = row_divider("Light Phone Messages", y)
    panels.append(r)
    messages_stats = [
        stat(
            "Message Sources",
            "max by (source) (bgw_messages_source_up)",
            legend="{{source}}",
            graph_mode="none",
            color_mode="background",
            mappings=[
                {
                    "type": "value",
                    "options": {
                        "0": {"text": "DOWN", "color": "red", "index": 0},
                        "1": {"text": "UP", "color": "green", "index": 1},
                    },
                }
            ],
            description=(
                "Last poll worked (UP) or failed / not run yet (DOWN). No data = messages are off. Signal UP = its "
                "websocket to signal-api is open, not dropping every run, and Jupiter is still linked (checked every "
                "10 min): not proof a message arrived (see Last Frame / Event). WhatsApp UP = linked, connected, "
                "its events accepted and stored (status checked every 10 min)."
            ),
        ),
        stat(
            "Since Last Good Poll",
            "time() - max by (source) (bgw_messages_last_ok_timestamp_seconds)",
            legend="{{source}}",
            unit="s",
            graph_mode="none",
            thresholds=[(None, "green"), (600, "yellow"), (1800, "red")],
            description="MessagesSourceDown fires after 30 min (also when the poller stops).",
        ),
        stat(
            "Stored",
            "sum by (kind) (bgw_messages_stored)",
            legend="{{kind}}",
            graph_mode="none",
            description="Threads and messages in the store; refreshed at start, after the nightly prune, "
            "after disappearing messages expire and after a conversation is removed from the phone.",
        ),
        stat(
            "Since Last Prune",
            "time() - (bgw_messages_last_prune_timestamp_seconds > 0)",
            unit="s",
            graph_mode="none",
            thresholds=[(None, "green"), (93600, "red")],
            description="Prune runs at start and 03:30; over 26 h → MessagesPruneStale (messages outliving MESSAGES_KEEP_DAYS).",
        ),
    ]
    messages_stats.append(
        stat(
            "Config Problems",
            "max(bgw_messages_config_problems)",
            graph_mode="none",
            thresholds=[(None, "green"), (1, "red")],
            description="Messages asked for but not running: a refused setting, a store that didn't open, or Light off (MessagesConfigInvalid).",
        )
    )
    messages_stats.append(
        stat(
            "Last Frame / Event",
            "time() - max by (source) (bgw_messages_last_frame_timestamp_seconds)",
            legend="{{source}}",
            unit="s",
            graph_mode="none",
            description=(
                "When signal-api last delivered anything (a message, a receipt, typing), or whatsapp-api's "
                "webhook last delivered an event. Hours on an active account with the source UP: check "
                "/api/messages/status → sources.signal.listener / sources.whatsapp.device. No data = off."
            ),
        )
    )
    row, y = grid_row(messages_stats, y, heights=[5, 5, 5, 5, 5, 5])
    panels.extend(row)
    messages_graphs = [
        timeseries(
            "Poll Errors by Reason (1h)",
            [("sum by (source, reason) (increase(bgw_messages_poll_errors_total[1h])) > 0", "{{source}} {{reason}}")],
            unit="none",
            description=(
                "iMessage: timeout/unreachable: Mac asleep or its IP changed. bad_password: BLUEBUBBLES_PASSWORD "
                "changed. http_5xx: macOS reset Full Disk Access. bad_response: BlueBubbles' API changed. "
                "poll_timeout: a backlog (it catches up window by window). Signal: disconnected/unreachable/"
                "connecting: the websocket to signal-api is down; flapping: 3 drops within 10 min; not_linked: "
                "link again; check_failed: signal-cli can't reach Signal (no internet, or too old: bump the image); "
                "store_failed: the store refuses writes (nothing is fetched). WhatsApp: not_linked: link again "
                "(or the device slot is missing); banned: a temporary ban; store_failed: the store refuses its "
                "events (GOWA retries); webhook_refused: the webhook secret differs between the containers; "
                "disconnected: linked but offline 5+ min; unreachable: whatsapp-api down. error: Jupiter side, "
                "see the [MESSAGES] ERROR line."
            ),
        ),
        timeseries(
            "Poll Duration p50 / p95 (1h)",
            [
                (
                    "histogram_quantile(0.5, sum by (le, source) (rate(bgw_messages_poll_duration_seconds_bucket[1h])))",
                    "{{source}} p50",
                ),
                (
                    "histogram_quantile(0.95, sum by (le, source) (rate(bgw_messages_poll_duration_seconds_bucket[1h])))",
                    "{{source}} p95",
                ),
            ],
            unit="s",
            description="One run's budget is 80 % of MESSAGES_POLL_SECONDS (24 s at the default 30 s).",
        ),
        timeseries(
            "Messages In / Out (1h)",
            [("sum by (source, direction) (increase(bgw_messages_ingested_total[1h]))", "{{source}} {{direction}}")],
            unit="none",
            description="in = from others; out = sent by the owner from the iPhone or Mac (Light replies: next panel).",
        ),
        timeseries(
            "Light Replies by Result (1d)",
            [("sum by (source, result) (increase(bgw_messages_sent_total[1d])) > 0", "{{source}} {{result}}")],
            unit="none",
            description=(
                "sent = out. timeout/transport_error/http_5xx/bad_response = may have gone out (left 'sending'; "
                "iMessage: until the poll sees its copy; Signal: no copy ever comes, so it reads failed after 15 "
                "min). untrusted_identity/not_linked/throttled (Signal) = refused. busy/rate_limited = the "
                "phone's limits."
            ),
        ),
    ]
    messages_graphs.append(
        timeseries(
            "Skipped / Contact Lookups (1d)",
            [
                (
                    "sum by (source, reason) (increase(bgw_messages_skipped_total[1d])) > 0",
                    "{{source}} skipped {{reason}}",
                ),
                (
                    "sum by (source, result) (increase(bgw_messages_contact_lookups_total[1d])) > 0",
                    "{{source}} lookups {{result}}",
                ),
                ("sum by (source) (increase(bgw_messages_expired_total[1d])) > 0", "{{source}} expired"),
                (
                    "sum by (source) (increase(bgw_messages_reconnects_total[1d])) > 0",
                    "{{source}} reconnects",
                ),
                (
                    'sum by (source, result) (increase(bgw_messages_webhook_total{result!="ok"}[1d])) > 0',
                    "{{source}} webhook {{result}}",
                ),
                ("sum(increase(bgw_whatsapp_guard_blocked_total[1d])) > 0", "whatsapp-net blocked"),
            ],
            unit="none",
            description=(
                "skipped: tapbacks and group events are normal; a jump in malformed/empty means the source's "
                "answers changed; removed = copies of a conversation the owner removed from the Light (a jump = "
                "a re-backfill); store_failed (Signal) = received but lost. lookups error: the source can't read "
                "contacts (threads show numbers). expired = disappearing messages deleted on time. reconnects "
                "(Signal's websocket): a few a day is normal (deploys). webhook_dropped (WhatsApp) = events GOWA "
                "gave up delivering (read back from its chat store); expired / catch_up_cut = catch-up skips. "
                "webhook (WhatsApp): duplicate = retries, normal; bad_signature = WHATSAPP_WEBHOOK_SECRET "
                "differs between the two containers; store_failed = the store refused (GOWA retries); "
                "wrong_peer = something else on whatsapp-net."
            ),
        )
    )
    row, y = grid_row(messages_graphs, y, heights=[8, 8, 8, 8, 8])
    panels.extend(row)

    # ------------------------------------------------- Research Helper (look_it_up)
    # Jess's sandboxed research helper (research_helper.py, off by default):
    # its own tool loop over Context7 / SearXNG / public pages, inside the chat
    # turn. Duration is what the user waits; screened_* = questions refused for
    # personal/system details; not_from_results = read_page refused a URL the
    # lookup's own results didn't produce (an injected page trying to exfiltrate).
    r, y = row_divider("Research Helper (look_it_up)", y)
    panels.append(r)
    research_row = [
        timeseries(
            "Lookups by Result (6h)",
            [("sum by (result) (increase(bgw_research_lookups_total[6h]))", "{{result}}")],
            unit="none",
        ),
        timeseries(
            "Lookup Duration p50 / p95 (6h)",
            [
                (
                    "histogram_quantile(0.5, sum by (le) (rate(bgw_research_lookup_duration_seconds_bucket[6h])))",
                    "p50",
                ),
                (
                    "histogram_quantile(0.95, sum by (le) (rate(bgw_research_lookup_duration_seconds_bucket[6h])))",
                    "p95",
                ),
            ],
            unit="s",
            description="Wall time of a lookup; the chat turn shows nothing meanwhile. Budget 75 s.",
        ),
        timeseries(
            "Source Calls by Tool / Result (6h)",
            [("sum by (tool, result) (increase(bgw_research_source_calls_total[6h]))", "{{tool}} / {{result}}")],
            unit="none",
        ),
    ]
    row, y = grid_row(research_row, y, heights=[8, 8, 8])
    panels.extend(row)

    # ------------------------------------------------- Pictures + Videos (make_media)
    # make_media (media_maker.py, off by default): ComfyUI on the GPU box draws
    # them; a watcher collects the file and posts an inbox card. Refusals before
    # the box (busy / no_photo / unsafe / invalid / off) count here too: the
    # tool returns them as text. Duration includes the wait in ComfyUI's queue,
    # which other apps share.
    r, y = row_divider("Pictures + Videos (make_media)", y)
    panels.append(r)
    media_row = [
        timeseries(
            "Jobs by Kind / Outcome (24h)",
            [("sum by (kind, outcome) (increase(bgw_media_jobs_total[24h])) > 0", "{{kind}} {{outcome}}")],
            unit="none",
            description=(
                "started/done = jobs; timeout/lost/error/bad_file = a started job that failed; "
                "unreachable/rejected/rejected_models = ComfyUI didn't take it (rejected_models: a model file "
                "named in .env is missing on the box); busy/no_photo/unsafe/invalid/off = refused before the "
                "box. No data = COMFYUI_ENABLED is off or nothing was asked for."
            ),
        ),
        timeseries(
            "Queue → Stored p50 / p95 (24h)",
            [
                (
                    "histogram_quantile(0.5, sum by (le, kind) (rate(bgw_media_job_duration_seconds_bucket[24h])))",
                    "{{kind}} p50",
                ),
                (
                    "histogram_quantile(0.95, sum by (le, kind) (rate(bgw_media_job_duration_seconds_bucket[24h])))",
                    "{{kind}} p95",
                ),
            ],
            unit="s",
            description=(
                "Measured on the 3090 with an idle queue: picture ~1 min, video 1 s ~2 min, 5 s ~11 min. "
                "Deadlines: picture 20 min, video 60 min (then outcome=timeout)."
            ),
        ),
    ]
    row, y = grid_row(media_row, y, heights=[8, 8])
    panels.extend(row)

    # ------------------------------------------------- Songs (make_music)
    # make_music (music_maker.py, off by default): ACE-Step on Saturn's 3090
    # writes and sings the song inside one request; Jess downloads the mp3 and
    # posts an inbox card. Refusals before the box (busy / unsafe / invalid /
    # off) count here too: the tool returns them as text.
    r, y = row_divider("Songs (make_music)", y)
    panels.append(r)
    music_row = [
        timeseries(
            "Song Jobs by Outcome (24h)",
            [("sum by (outcome) (increase(bgw_music_jobs_total[24h])) > 0", "{{outcome}}")],
            unit="none",
            description=(
                "started/done = jobs; timeout/lost/error/bad_file = a started job that failed (lost = an "
                "orchestrator restart cut it off); unreachable/rejected_key = ACE-Step didn't answer or refused "
                "the key, either before the job (refused in chat) or during it (a failure card); rejected_key: "
                "MUSIC_API_KEY differs from the box's /etc/acestep.env; busy/unsafe/invalid/off = refused before "
                "the box. The failed step + HTTP status are in the [MUSIC] log line. No data = MUSIC_ENABLED is "
                "off or nothing was asked for."
            ),
        ),
        timeseries(
            "Request → Stored p50 / p95 (24h)",
            [
                ("histogram_quantile(0.5, sum by (le) (rate(bgw_music_job_duration_seconds_bucket[24h])))", "p50"),
                ("histogram_quantile(0.95, sum by (le) (rate(bgw_music_job_duration_seconds_bucket[24h])))", "p95"),
            ],
            unit="s",
            description=(
                "Measured on the 3090 (XL turbo + 4B songwriter): 30 s of audio ~15 s, 60 s ~17 s; a second "
                "song waits for the first. Deadline 15 min (then outcome=timeout)."
            ),
        ),
    ]
    row, y = grid_row(music_row, y, heights=[8, 8])
    panels.extend(row)

    # ------------------------------------------------- Paperless (documents)
    # Paperless bridge (F-012, off by default): paperless_save + the dashboard
    # upload route push files; paperless_search / paperless_read read the
    # archive. Every failure reaches the model as text, so these counters are
    # the only signal. Tag / correspondent / type names are looked up and sent
    # as ids; a name that doesn't resolve uploads the file without it.
    r, y = row_divider("Paperless (documents)", y)
    panels.append(r)
    paperless_row = [
        timeseries(
            "Uploads by Result / Reason (24h)",
            [("sum by (result, reason) (increase(bgw_paperless_upload_total[24h])) > 0", "{{result}} {{reason}}")],
            unit="none",
            description=(
                "ok = Paperless accepted the file (OCR runs after); fail = http_4xx/http_5xx/timeout/"
                "connect_error/other (PaperlessUploadFailing); skipped = disabled/missing_url/missing_token/"
                "file_too_large. No data = PAPERLESS_ENABLED is off or nothing was uploaded."
            ),
        ),
        timeseries(
            "Upload Names by Field / Result (24h)",
            [
                (
                    "sum by (field, result) (increase(bgw_paperless_upload_names_total[24h])) > 0",
                    "{{field}} {{result}}",
                ),
                ("sum by (result) (increase(bgw_paperless_uploads_with_names_total[24h])) > 0", "uploads {{result}}"),
            ],
            unit="none",
            description=(
                "Tag / correspondent / document-type names on uploads. applied = sent as an id; unknown = "
                "Paperless has no such name or Jess's Paperless user can't see it; lookup_failed = the lookup "
                "errored (PaperlessNameLookupFailing); too_many = tags past the 10-tag cap. 'uploads' series "
                "count uploads that carried names: applied (one or more matched), none_known, lookup_failed "
                "(PaperlessNamesNeverResolve: 2+ none_known uploads in 7 days, none applied)."
            ),
        ),
        timeseries(
            "Archive Reads by Op / Result (24h)",
            [("sum by (op, result) (increase(bgw_paperless_read_total[24h])) > 0", "{{op}} {{result}}")],
            unit="none",
            description="paperless_search (search) and paperless_read (get) calls by result.",
        ),
    ]
    row, y = grid_row(paperless_row, y, heights=[8, 8, 8])
    panels.extend(row)

    # ------------------------------------------------- Coder Box (jess-coder)
    # Sandboxed Qwen Code boxes (docs/CODER.md, off by default) reach the brain
    # only through the coder gate (coder_gate.py). Chat goes first: wait = time a
    # request held for idle chat, preempted = aborted + re-sent because chat (or
    # a photo) needed the slot. Guard blocked = a request from coder-net to any
    # path but the gate's two (a box poking at the API). Self-test = the in-box
    # isolation test the launcher and the deploy run (node_exporter textfile).
    r, y = row_divider("Coder Box (jess-coder)", y)
    panels.append(r)
    coder_row = [
        timeseries(
            "Gate Requests by Result (6h)",
            [("sum by (origin, result) (increase(bgw_coder_requests_total[6h])) > 0", "{{origin}} {{result}}")],
            unit="none",
            description="origin = session (jess-coder) or job. No data = CODER_ENABLED is off or no box has run.",
        ),
        timeseries(
            "Wait for Chat / Brain Time p95 (6h)",
            [
                (
                    "histogram_quantile(0.95, sum by (le) (rate(bgw_coder_wait_seconds_bucket[6h])))",
                    "wait p95",
                ),
                (
                    "histogram_quantile(0.95, sum by (le) (rate(bgw_coder_upstream_seconds_bucket[6h])))",
                    "brain p95",
                ),
            ],
            unit="s",
        ),
        timeseries(
            "Preempted / Guard Blocked / Refused (1h)",
            [
                ("sum(increase(bgw_coder_preempted_total[1h]))", "preempted by chat"),
                ("sum(increase(bgw_coder_guard_blocked_total[1h]))", "guard blocked"),
                ("sum by (reason) (increase(bgw_coder_rejected_total[1h])) > 0", "refused: {{reason}}"),
            ],
            unit="none",
        ),
        timeseries(
            "Brain Tokens for Boxes (1h)",
            [("sum by (type) (increase(bgw_coder_brain_tokens_total[1h]))", "{{type}}")],
            unit="none",
        ),
        stat(
            "Isolation Self-Test",
            "max(jess_coder_selftest_ok)",
            thresholds=[(None, "red"), (1, "green")],
            mappings=[
                {
                    "options": {"0": {"text": "FAILED", "color": "red"}, "1": {"text": "PASS", "color": "green"}},
                    "type": "value",
                }
            ],
            graph_mode="none",
            description="Last box self-test (launcher or deploy). No data = never run here (CODER_ENABLED off).",
        ),
    ]
    row, y = grid_row(coder_row, y, heights=[8, 8, 8, 8, 8])
    panels.extend(row)
    # Does a coding session slow Jess down? Chat should stay flat while boxes run.
    coder_effect_row = [
        timeseries(
            "Box Requests In Flight vs Brain Queue",
            [
                ("max(bgw_coder_requests_admitted)", "box requests admitted"),
                ("max(llamacpp:requests_deferred)", "brain requests waiting"),
            ],
            unit="none",
            description="Brain queue > 0 while a box request is admitted means someone waited for the single slot.",
        ),
        timeseries(
            "Chat TTFT p95 (15m)",
            [("histogram_quantile(0.95, sum by (le) (rate(bgw_chat_ttft_seconds_bucket[15m])))", "chat TTFT p95")],
            unit="s",
            description="Jess's time to first token. Should not move when a coder box is busy (the gate gives way).",
        ),
        stat(
            "Self-Test Age",
            "time() - max(jess_coder_selftest_last_run_timestamp_seconds)",
            unit="s",
            thresholds=[(None, "green"), (7 * 86400, "yellow")],
            graph_mode="none",
            description="Since the last box self-test (each session start and each deploy with CODER_ENABLED).",
        ),
    ]
    row, y = grid_row(coder_effect_row, y, heights=[8, 8, 8])
    panels.extend(row)

    # ------------------------------------------------------ Voice Satellite
    # ATOM Echo → Jess without HA's voice pipeline (voice_satellite.py, off by
    # default). Connected = the bridge holds the device's API connection; connect
    # results tell unplugged (unreachable/timeout) from a wrong key or device.
    # no_speech + empty_transcript per wake word ≈ false wakes (tuning signal for
    # each wake word's probability_cutoff). Latency is split by helios=awake|woken
    # so 60-180 s wake turns don't swamp normal ones; it starts when listening
    # ended and ends when HA accepted play_media (Cast adds 1-3 s). How listening
    # ended is its own panel: a run that hits the 15 s cap still counts as an ok
    # turn, so max_utterance is the only place the "she never heard me stop"
    # failure of 2026-11-11 shows. Long replies stream (audio_stream.py): the
    # turn is ok once the first ~8 s play, so a reply cut short later only
    # shows in Reply Audio Outcomes. No data at all = feature disabled.
    r, y = row_divider("Voice Satellite", y)
    panels.append(r)
    satellite_row = [
        timeseries(
            "Connected",
            [
                ("max by (device) (bgw_satellite_connected)", "{{device}}"),
                ("max by (device) (bgw_satellite_voice_match_ready)", "{{device}} voice match ready"),
            ],
            unit="none",
            description=(
                "1 = the bridge holds the device's API connection. No data = VOICE_SATELLITE_ENABLED is off. "
                "voice match ready (VOICE_MATCH_DEVICES rooms only): 1 = model + voiceprints loaded, 0 = that "
                "room answers any voice (alert VoiceMatchFailing)."
            ),
        ),
        timeseries(
            "Connect Attempts by Result (1h)",
            [("sum by (device, result) (increase(bgw_satellite_connect_total[1h]))", "{{device}} {{result}}")],
            unit="none",
        ),
        timeseries(
            "Turns by Result (6h)",
            [("sum by (device, result) (increase(bgw_satellite_turn_total[6h]))", "{{device}} {{result}}")],
            unit="none",
            description=(
                "duplicate = another device heard the same wake word first and answered; this one stayed quiet. "
                "vacation = vacation mode ended the turn silently (no STT, brain or reply)."
            ),
        ),
        timeseries(
            "Wakes vs. False Wakes by Wake Word (24h)",
            [
                (
                    'sum by (wake_word) (increase(bgw_satellite_turn_total{result!="duplicate"}[24h]))',
                    "{{wake_word}} wakes",
                ),
                (
                    'sum by (wake_word) (increase(bgw_satellite_turn_total{result=~"no_speech|empty_transcript|not_recognized"}[24h]))',
                    "{{wake_word}} nothing said / not a known voice",
                ),
            ],
            unit="none",
            description=(
                "A wake followed by nothing said is almost always a false wake. In voice-match rooms a TV "
                "or game wake ends as not_recognized (not a known voice) instead — a guest does too. "
                "In vacation mode turns end before STT, so this ratio means nothing while it's on."
            ),
        ),
        timeseries(
            "How Listening Ended (24h)",
            [("sum by (device, reason) (increase(bgw_satellite_listen_end_total[24h]))", "{{device}} {{reason}}")],
            unit="none",
            description=(
                "Per device: each room has its own noise level. speech_end = heard you stop (normal). "
                "max_utterance = ran to the 15 s cap: the VAD never heard you stop (or a TV) — answers then "
                "come 15 s late. wall_timeout = audio stalled. duplicate = another device answered."
            ),
        ),
        timeseries(
            "Listening End → Reply Playing p50 / p95 (6h)",
            [
                (
                    "histogram_quantile(0.5, sum by (le, helios) (rate(bgw_satellite_turn_seconds_bucket[6h])))",
                    "p50 {{helios}}",
                ),
                (
                    "histogram_quantile(0.95, sum by (le, helios) (rate(bgw_satellite_turn_seconds_bucket[6h])))",
                    "p95 {{helios}}",
                ),
            ],
            unit="s",
            description=(
                "ok turns only, from the VAD's end-of-listening decision until HA accepted play_media; "
                "the time spent listening and the Cast speaker's 1-3 s are not included. Replies over "
                "200 characters stream: this then ends when the first ~8 s of audio are ready, not the "
                "whole reply (a step drop after that change is the streaming, not a faster TTS)."
            ),
        ),
        timeseries(
            "Reply Audio Outcomes (24h)",
            [('sum by (result) (increase(bgw_tts_progressive_total{result!="not_wav"}[24h]))', "{{result}}")],
            unit="none",
            description=(
                "Long replies streamed to the speaker while the rest is synthesized. complete = played to "
                "the end. Cut short although the turn counts ok: chunk_failed (a later sentence's TTS failed "
                "or hung), stalled, never_read (speaker never fetched), format_mismatch, too_long, deadline "
                "— alert VoiceReplyCutShort. abandoned = the speaker hung up with audio left (stopped, or "
                "something else played); superseded = a newer reply took the speaker; not_played = no "
                "speaker accepted play_media. Short replies (one clip) aren't counted here."
            ),
        ),
        timeseries(
            "Reply Stream Underruns (24h)",
            [("sum(increase(bgw_tts_progressive_underruns_total[24h]))", "underruns")],
            unit="none",
            description=(
                "A sentence arrived when the speaker had < 0.7 s left, so it paused to re-buffer. "
                "Estimated from the speaker's first read (pessimistic by Cast's start-up delay). Rising = "
                "the TTS is slower than speech (contention with other TTS callers, or a slower voice)."
            ),
        ),
        timeseries(
            "Voice Match Results (24h)",
            [
                ("sum by (device, result) (increase(bgw_satellite_voice_match_total[24h]))", "{{device}} {{result}}"),
                ("sum by (device) (increase(bgw_satellite_voice_match_retry_total[24h]))", "{{device}} retried"),
            ],
            unit="none",
            description=(
                "Rooms in VOICE_MATCH_DEVICES only (no data = voice match off). recognized = an enrolled voice, "
                "answered. Turned away silently: not_recognized (TV, game, a guest), contested (another device "
                "heard the wake word too — maybe the owner from the next room), too_short. unavailable / failed "
                "= it could not check, so the turn went ahead unchecked (fail open; alert VoiceMatchFailing). "
                "retried = turned away, then recognized within 30 s: most likely a false reject of the owner — "
                "a rising count means the threshold is too strict for that room."
            ),
        ),
        timeseries(
            "Voice Match Scores by Band (24h)",
            [
                (
                    'sum by (device) (increase(bgw_satellite_voice_match_score_bucket{le="0.25"}[24h]))',
                    "{{device}} < 0.25 (clearly not enrolled)",
                ),
                (
                    'sum by (device) (increase(bgw_satellite_voice_match_score_bucket{le="0.45"}[24h])) - '
                    'sum by (device) (increase(bgw_satellite_voice_match_score_bucket{le="0.25"}[24h]))',
                    "{{device}} 0.25-0.45 (near the threshold)",
                ),
                (
                    "sum by (device) (increase(bgw_satellite_voice_match_score_count[24h])) - "
                    'sum by (device) (increase(bgw_satellite_voice_match_score_bucket{le="0.45"}[24h]))',
                    "{{device}} > 0.45 (clearly enrolled)",
                ),
            ],
            unit="none",
            description=(
                "How many questions scored in each band (1 = same voice as an enrolled one). Measured: owner "
                "~0.4-0.8, TV <= 0.3; VOICE_MATCH_THRESHOLD (default 0.35) sits in the middle band. A big "
                "middle band = the threshold decides a lot of questions — check retried and the per-question "
                "`voice match ... score=` lines in Loki before moving it."
            ),
        ),
    ]
    row, y = grid_row(satellite_row[:3], y, heights=[8, 8, 8])
    panels.extend(row)
    row, y = grid_row(satellite_row[3:6], y, heights=[8, 8, 8])
    panels.extend(row)
    row, y = grid_row(satellite_row[6:8], y, heights=[8, 8])
    panels.extend(row)
    row, y = grid_row(satellite_row[8:], y, heights=[8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Telegram Bot
    # The away-from-home surface: inbound updates, media (voice→STT / photo→vision
    # / spoken walkie-talkie reply), and Done/Snooze button taps. The callback
    # panel is the forensic view for "I tapped Done but kept getting nagged" — a
    # rising ack{result=not_found} or a flat callback rate during active reminders
    # is the signal. Media failures while Helios sleeps (stt_unreachable) are
    # expected; tts_failed/vision_failed are the actionable ones.
    r, y = row_divider("Telegram Bot", y)
    panels.append(r)

    telegram_row = [
        timeseries(
            "Inbound Updates (6h)",
            [("sum by (kind, result) (increase(bgw_telegram_update_total[6h]))", "{{kind}} / {{result}}")],
            unit="none",
        ),
        timeseries(
            "Media: voice / photo / reply (6h)",
            [("sum by (kind, result) (increase(bgw_telegram_media_total[6h]))", "{{kind}} / {{result}}")],
            unit="none",
            description=(
                "Inbound voice (STT) + photo (vision) + spoken voice_reply (TTS) outcomes. "
                "voice/result=stt_unreachable is expected when Helios is asleep; "
                "tts_failed / vision_failed / send_failed are actionable."
            ),
        ),
        timeseries(
            "Button Taps: Done / Snooze (6h)",
            [("sum by (action, result) (increase(bgw_telegram_callback_total[6h]))", "{{action}} / {{result}}")],
            unit="none",
            description=(
                "Done/Snooze/selfcare taps. ack/snooze result=not_found or a flat rate while "
                "reminders fire points at taps not landing (the 'Done didn't stick' class)."
            ),
        ),
    ]
    row, y = grid_row(telegram_row, y, heights=[8, 8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Light Phone
    # The other away-from-home surface: the Light Phone III bridge (/light/v1,
    # published off the tailnet through Funnel; docs/LIGHT_PHONE.md, default-off
    # LIGHT_ENABLED). Alerts: LightBridgeOff (the bridge stat's red),
    # LightPhoneSilent (the age stat's 12h red), LightPushFailing,
    # LightAuthLockout. Usage is tens of turns a day at most,
    # so the turn/push panels use 6h windows; refusals are bursty, so 1h. Every
    # Light series is pre-created at 0, so the count panels drop zero series
    # (`> 0`, like the make_media / Paperless rows): 20 flat voice lines would
    # bury the one that moved. No data on a count panel = nothing in the window.
    # With the bridge off the device stats read 0 and the age stat shows No
    # data. The bridge stat tells off-in-.env from the bridge switching ITSELF
    # off at startup (config validator, edge network check or init failure),
    # which LightPhoneSilent can't see: that is LightBridgeOff.
    # span_nulls=False everywhere here: a quiet night must show as a gap, not a
    # line drawn across it.
    r, y = row_divider("Light Phone", y)
    panels.append(r)

    light_stats = [
        # configured + effective as one number (both 0/1, set at startup):
        # 0 = off in .env, 1 = on, 2 = on in .env but off (LightBridgeOff).
        # effective without configured can't happen (it would read -1, unmapped).
        stat(
            "Light Bridge",
            '2 * max(bgw_light_enabled{state="configured"}) - max(bgw_light_enabled{state="effective"})',
            text_mode="value",
            color_mode="background",
            graph_mode="none",
            mappings=[
                {
                    "type": "value",
                    "options": {
                        "0": {"text": "OFF IN .ENV", "color": "blue", "index": 0},
                        "1": {"text": "ON", "color": "green", "index": 1},
                        "2": {"text": "TURNED ITSELF OFF", "color": "red", "index": 2},
                    },
                }
            ],
            thresholds=[(None, "blue")],
            description="Whether the Light Phone bridge serves /light/v1. OFF IN .ENV = "
            "LIGHT_ENABLED=false (expected if you don't use the phone). TURNED ITSELF OFF = .env "
            "has LIGHT_ENABLED=true but the orchestrator switched the bridge off at startup, so the "
            "phone gets 404 on every call and LightPhoneSilent can't fire: LightBridgeOff. The "
            "cause is one ERROR line: docker logs brain-orchestrator 2>&1 | grep 'bridge OFF' "
            "(a refused Light setting, the orchestrator not on light-edge-net, or an init "
            "failure). Fix it, then docker compose up -d --force-recreate orchestrator. Set "
            "once at startup. No data = orchestrator down.",
        ),
        stat(
            "Since the Light Phone Last Called",
            "(time() - bgw_light_last_seen_timestamp_seconds) and bgw_light_devices_approved > 0",
            unit="dtdurations",
            decimals=1,
            graph_mode="none",
            thresholds=[(None, "green"), (6 * 3600, "orange"), (12 * 3600, "red")],
            description="How long since an approved Light Phone last called /light/v1 (any call: "
            "status, sync, chat, voice). The tool polls about every 15 min while the phone is on, "
            "but Android's Doze can space that hours apart on a phone lying still, and the phone "
            "may be off overnight. Orange at 6h; red at 12h = LightPhoneSilent's threshold (it "
            "fires 30 min later). One timestamp for all phones: a second phone that keeps calling "
            "hides a silent one. 'No data' = no approved phone, or the bridge is off (the "
            "Light Bridge stat says which kind of off).",
        ),
        stat(
            "Approved Light Phones",
            "bgw_light_devices_approved",
            graph_mode="none",
            thresholds=[(None, "yellow"), (1, "green")],
            description="Approved phones, push or not (LightPhoneSilent's gate). 0 with "
            "LIGHT_ENABLED=false is expected. 0 while .env has LIGHT_ENABLED=true: either the "
            "phone was removed or never approved (python3 scripts/light_pair.py --list), or the "
            "bridge switched itself off at startup (Light Bridge stat red, LightBridgeOff).",
        ),
        stat(
            "Push-Capable Light Phones",
            "bgw_light_devices",
            graph_mode="none",
            thresholds=[(None, "blue")],
            description="Approved phones with a working push endpoint. 0 is normal while LightOS "
            "gives the phone no push endpoint (it still polls). A drop after a push came back "
            "'gone' is the lasting sign behind LightPushFailing, which clears by itself 6h later.",
        ),
    ]
    row, y = grid_row(light_stats, y, heights=[5, 5, 5, 5])
    panels.extend(row)

    light_turns = [
        timeseries(
            "Light Chat Turns (6h)",
            [("sum by (result) (increase(bgw_light_chat_turns_total[6h])) > 0", "{{result}}")],
            unit="none",
            span_nulls=False,
            description="done = answered while the phone waited; late = answered after it stopped "
            "waiting (a push wake when the phone has push, else the reply arrives at the next "
            "/sync, ~15 min); asleep = brain asleep and no wake (off, or it couldn't be sent); "
            "asleep_timeout = a woken brain never came up; busy = 2 turns already running; "
            "rate_limited / duplicate / error. A voice turn's think stage counts here too. "
            "No data = no turns in 6h.",
        ),
        timeseries(
            "Light Voice Turns (6h)",
            [
                (
                    "sum by (kind, result) (increase(bgw_light_voice_turns_total[6h])) > 0",
                    "{{kind}} / {{result}}",
                )
            ],
            unit="none",
            span_nulls=False,
            description="kind: turn = the phone spoke; speak = 'Hear it' on a typed reply. "
            "empty = nothing heard. stt_down, by the WARNING's reason: wake_off = speech-to-text "
            "unreachable and wake off; wake_failed = the wake call failed; wake_timeout = woken "
            "but not ready in time; stt_error = reachable but the transcription failed. "
            "brain_error = the chat turn was refused, timed out (chat_timeout), or ended asleep / "
            "asleep_timeout / error (the apology is still spoken). tts_down = the voice failed, "
            "the text reply still stands. bad_audio / busy / rate_limited / duplicate / error. "
            "Each failed job logs one WARNING '[LIGHT] Voice job … ended <result> (<reason>)'. "
            "No data = no voice turns in 6h.",
        ),
        timeseries(
            "Light Shortcuts and Rooms (6h)",
            [
                ("sum by (result) (increase(bgw_light_shortcut_runs_total[6h])) > 0", "shortcut {{result}}"),
                (
                    "sum by (action, result) (increase(bgw_light_room_changes_total[6h])) > 0",
                    "room {{action}} {{result}}",
                ),
            ],
            unit="none",
            span_nulls=False,
            description="Home Assistant shortcuts and room lights (on / off / dim) from the phone. "
            "refused = ha_guard said no; unknown / unknown_room = no such shortcut or room; "
            "unknown_entity = HA doesn't know a device in it; offline = HA reports a device in it "
            "unavailable (nothing sent, 409); ha_error = the HA call failed; "
            "config_error = HA not configured. No data = nothing in 6h.",
        ),
        timeseries(
            "Light Turn Time p95 (6h)",
            [
                (
                    "histogram_quantile(0.95, sum by (le) (rate(bgw_light_chat_duration_seconds_bucket[6h])))",
                    "chat turn",
                ),
                (
                    "histogram_quantile(0.95, sum by (le, stage) (rate(bgw_light_voice_stage_seconds_bucket[6h])))",
                    "voice {{stage}}",
                ),
            ],
            unit="s",
            span_nulls=False,
            description="Chat turn = message in to reply ready; it includes voice turns' think "
            "stage. Voice stages: transcribe (includes a Helios wake, so 1-3 min after a sleep is "
            "normal), think (the chat turn), speak (all TTS segments together). Gaps = no turns "
            "in the window.",
        ),
    ]
    row, y = grid_row(light_turns, y, heights=[8, 8, 8, 8])
    panels.extend(row)

    light_edge = [
        timeseries(
            "Light Push Wake-ups (6h)",
            [("sum by (reason, result) (increase(bgw_light_push_total[6h])) > 0", "{{reason}} {{result}}")],
            unit="none",
            span_nulls=False,
            description="One per device per wake, by why: inbox (a new card), chat_reply (a reply "
            "that missed its request), messages (a new unread iMessage; Jess apps only). Sent: ok; "
            "gone = the endpoint was dropped (404/410); http_4xx / http_5xx / timeout / redirect "
            "(refused) / error. Not a send: debounced; no_devices (no eligible phone has push, "
            "messages: Jess apps only; the live phone today); stale = during the debounce the phone was removed, unapproved or lost "
            "its push endpoint. LightPushFailing fires on failures with no ok in 6h.",
        ),
        timeseries(
            "Light Auth Refusals (1h)",
            [
                ("sum by (reason) (increase(bgw_light_auth_failures_total[1h])) > 0", "{{reason}}"),
                ("sum(increase(bgw_light_lockouts_total[1h])) > 0", "lockouts"),
                ("sum(increase(bgw_light_edge_blocked_total[1h])) > 0", "edge: path outside /light/v1"),
            ],
            unit="none",
            span_nulls=False,
            description="Refused /light/v1 requests. missing / bad_token = no or wrong LIGHT_TOKEN: "
            "Funnel is public, so some of this is the internet; locked_out = a bad token during a "
            "lockout; lockouts = more than 20 bad tokens in a minute (LightAuthLockout). "
            "bad_device (a bad X-Light-Device header) and rate_limited (a phone over its "
            "per-minute budget) need the real token, so they are never internet noise. A steady "
            "bad_token at the poll rate (~4/h) while the age stat grows = the phone holds a "
            "rotated token: re-pair it. The edge line should never appear: light-edge forwarded "
            "a path outside /light/v1. No data = nothing refused in the hour.",
        ),
        timeseries(
            "Request Bodies Refused Before Auth, All Routes (1h)",
            [
                (
                    "sum by (surface, reason) (increase(bgw_request_body_refused_total[1h])) > 0",
                    "{{surface}} / {{reason}}",
                )
            ],
            unit="none",
            span_nulls=False,
            description="RequestSizeLimitMiddleware refusals, before any auth. surface: light = "
            "any /light/ path (from Funnel, the LAN or the tailnet), api = every other route. "
            "reason: length_required (411: no length where one is needed, or any "
            "Transfer-Encoding on /light/), too_large (413), bad_length (400). No alert on "
            "purpose: anyone on the internet can drive surface=light. A steady light / "
            "length_required line right after a phone update = the app started sending chunked "
            "bodies. No data = nothing refused in the hour.",
        ),
        timeseries(
            "Light Tool Actions (1d)",
            [
                (
                    "sum by (tool, action, result) (increase(bgw_light_tool_actions_total[1d])) > 0",
                    "{{tool}} {{action}} / {{result}}",
                )
            ],
            unit="none",
            span_nulls=False,
            description="The single-purpose Light tools (Shopping, Workout, Pantry, Budget, Comms; "
            "routes_light_<tool>.py, Comms = routes_light_messages.py), no LLM. ok / replay (a "
            "retried client_msg_id got the first answer; Comms reply: answered from the reply's "
            "row, nothing sent) / resent (Comms: a failed reply sent again on the owner's 'send "
            "again') / duplicate or merged (an add that matched an item already there) / "
            "already_exists, already_ended (Workout: start or end a second time) / not_found (the "
            "phone's list was stale) / list_full, too_many_lists, pantry_full (growth caps for "
            "phone adds) / bad_location, no_plan (Workout: unknown place, nothing fits its gear) / "
            "daily_limit (a paired device spent its 1000 pantry writes today: refused until "
            "midnight; never normal: LightPantryDailyLimit, WARNING '[LIGHT] Pantry writes from "
            "<id8> hit the daily limit') / feature_off (the tool's feature off on Jupiter, at the "
            "poll rate while the tool is open) / "
            "bad_request / error (a database failure answered 503, logged ERROR '[LIGHT] <Tool> "
            "<action> … failed: <Class> at <file:line>'; Comms: an exception answered 500). Comms "
            "and Budget results are the error code the phone got: tool_not_allowed / not_allowed "
            "(another app's pairing tried them: WARNING 'not the Comms|Budget app's pairing'), "
            "busy / rate_limited (Comms replies), bad_client_msg_id, empty_message, "
            "message_too_long, source_off, reply_sending (Comms remove: a reply still on its way). "
            "A Comms reply's send outcome: Light Phone Messages row. "
            "No data = no tool used in a day.",
        ),
    ]
    row, y = grid_row(light_edge, y, heights=[8, 8, 8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Sleep Wind-Down
    # The wind-down ladder (PR #56): T-60 lights rung + T-30 nudge rung ahead
    # of bedtime. The T-30 nudge is watched by the WindDownNudgeStale alert
    # (quiet Pushover) because a missing spoken nudge is invisible by omission;
    # the T-60 lights rung has no alert (a failed dim is self-evident in the
    # house), so its heartbeat panel here is the only place a silently-dropped
    # dim job shows up.
    r, y = row_divider("Sleep Wind-Down", y)
    panels.append(r)

    wind_down_row = [
        stat(
            "Nudge Heartbeat Age (T-30)",
            # The > 0 guard mirrors the briefing stale-alert rules: the gauge is
            # unseeded (default 0) until the job first stamps it, so this shows
            # "No data" instead of a ~56-year orange before the first real run.
            "time() - (bgw_wind_down_last_run_timestamp_seconds > 0)",
            unit="s",
            # 25.5h, not 25h: the largest legitimate gap is 25h (the DST
            # fall-back night) + 300s misfire grace; 25.5h adds ~25m of headroom.
            thresholds=[(None, "green"), (91800, "orange")],
            description="Seconds since the T-30 screens-away nudge job last fired. "
            "Fires nightly; > 25.5h (orange) means the scheduler dropped a rung. "
            "Also alerts (WindDownNudgeStale, quiet Pushover) since a missing "
            "spoken nudge is invisible in the house. NOT seeded at startup (as of "
            "2026-07-08): 'No data' means the job hasn't fired since the last "
            "restart, or wind-down is disabled — the gauge only stamps on a real run.",
        ),
        stat(
            "Dim Heartbeat Age (T-60)",
            # Stamped at the top of wind_down_dim before its early returns, so
            # this ticks even on DND / no-scene nights. Unseeded (default 0)
            # until the first real run, same > 0 guard as the nudge panel.
            "time() - (bgw_wind_down_dim_last_run_timestamp_seconds > 0)",
            unit="s",
            thresholds=[(None, "green"), (91800, "orange")],
            description="Seconds since the T-60 lights-dim job last fired. "
            "Ticks nightly regardless of whether it attempted a scene, so an "
            "orange here means the scheduler dropped ONLY the dim rung while the "
            "Scene Outcomes panel would otherwise stay silently empty. No alert "
            "watches this rung — a failed dim is self-evident in the house. "
            "NOT seeded at startup: 'No data' means the dim job hasn't fired since "
            "the last restart, or wind-down is disabled.",
        ),
        timeseries(
            "Scene Outcomes (T-60 lights, /day)",
            [
                (
                    # > 0: every configured scene x outcome is pre-created at startup.
                    "sum by (scene, result) (increase(bgw_wind_down_scene_result_total[1d])) > 0",
                    "{{scene}} {{result}}",
                )
            ],
            unit="none",
            span_nulls=False,
            description="Rolling 1-day scene activations by outcome (ok | failed | error | offline); "
            "only non-zero outcomes show. "
            "offline = HA reported the scene unavailable or gone, so it wasn't sent (HA would answer 200 "
            "and do nothing). The forensic answer to 'lights didn't dim last night'.",
        ),
        stat(
            "Scene Failures (7d)",
            'sum(increase(bgw_wind_down_scene_result_total{result=~"failed|error|offline"}[7d])) or vector(0)',
            unit="none",
            thresholds=[(None, "green"), (1, "orange")],
            description="Green 0 alongside an empty Scene Outcomes panel means the "
            "T-60 rung isn't attempting scenes (WIND_DOWN_SCENE unset, or the job "
            "isn't firing) — not that scenes are healthy.",
        ),
    ]
    row, y = grid_row(wind_down_row, y, heights=[8, 8, 8, 8])
    panels.extend(row)

    # -------------------------------------------------- Movement From the Phone
    # The movement nudge reads the HA iPhone app's Apple Health sensors
    # (MOVEMENT_STEPS_ENTITY / MOVEMENT_STAND_ENTITY) so walking resets the
    # sitting clock. MovementSensorFailing (quiet) fires when a sensor has had
    # no good read for 6h; the age panel shows the phone's last report.
    r, y = row_divider("Movement From the Phone", y)
    panels.append(r)

    movement_row = [
        stat(
            "Phone Steps Sensor Age",
            'time() - (bgw_movement_health_last_update_timestamp_seconds{kind="steps"} > 0)',
            unit="s",
            thresholds=[(None, "green"), (10800, "orange")],
            description="Seconds since the phone last reported the steps sensor to Home "
            "Assistant (HA's last_reported, which moves even when the count didn't). "
            "The phone reports roughly hourly by day; can grow overnight while it "
            "sleeps. Hours old in the daytime means the HA iPhone app stopped "
            "reporting (open the app, check Background App Refresh) and Jess is back "
            "on the plain sitting timer. 'No data' = MOVEMENT_STEPS_ENTITY unset, or "
            "no good read since the last restart.",
        ),
        timeseries(
            "Sensor Reads (/hour)",
            [
                (
                    "sum by (kind, result) (increase(bgw_movement_health_read_total[1h]))",
                    "{{kind}} {{result}}",
                )
            ],
            unit="none",
            description="One read per sensor every 15 min (the selfcare check). "
            "unavailable = sensor off or Health access denied on the phone; "
            "not_found = the entity id is wrong or was renamed; http_error / "
            "unreachable = HA down or token rejected; bad_value = not a plausible "
            "number.",
        ),
        timeseries(
            "Movement Detected (/day)",
            [
                (
                    "sum by (source) (increase(bgw_movement_auto_detected_total[1d]))",
                    "{{source}}",
                )
            ],
            unit="none",
            description="Checks where the phone showed movement (steps gained >= "
            "MOVEMENT_STEPS_THRESHOLD, or one more Watch stand hour) newer than the "
            "last logged movement, so the sitting clock moved. Labelled by the sensor "
            "with the newest movement.",
        ),
    ]
    row, y = grid_row(movement_row, y, heights=[8, 8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Budget Sync
    # Actual Budget sync (read-only, replaced YNAB 2026-10) and the one write
    # path (actual_writer.py, the Light Phone's Budget tool). The
    # BudgetSyncFailing alert (quiet Pushover) is counter-based so it also
    # fires for a sync that has never succeeded since a restart;
    # ActualWritesFailing watches the writes. These panels are the forensic view.
    r, y = row_divider("Budget Sync (Actual)", y)
    panels.append(r)

    budget_row = [
        stat(
            "Budget Sync Age",
            "time() - (bgw_budget_sync_last_success_timestamp_seconds > 0)",
            unit="s",
            thresholds=[(None, "green"), (7200, "orange"), (21600, "red")],
            description="Seconds since the last successful Actual Budget sync (every "
            "ACTUAL_SYNC_INTERVAL, default 30 min). 'No data' means no success since "
            "the orchestrator last started, or the sync is not configured — check "
            "Budget Sync Outcomes and GET /api/finance/sync/status (last_error). "
            "Refused syncs (mass-delete guard) also make it climb.",
        ),
        timeseries(
            "Budget Sync Outcomes (/h)",
            [("sum by (result) (increase(bgw_budget_sync_total[1h]))", "{{result}}")],
            unit="none",
            description="ok | error | busy | refused per hour. 'busy' = a manual sync, the "
            "settings page or a Light Phone purchase being written overlapped a running "
            "Actual operation (harmless); sustained 'error' "
            "with no 'ok' triggers BudgetSyncFailing. 'refused' = the snapshot would "
            "have mass-deleted synced rows, so nothing was applied (see Degraded).",
        ),
        timeseries(
            "Budget Sync Degraded (/h)",
            [("sum by (reason) (increase(bgw_budget_sync_degraded_total[1h]))", "{{reason}}")],
            unit="none",
            description="Syncs that counted as ok but carried bad data, or were refused. "
            "month_stats_failed = this month's budget figures could not be evaluated "
            "(category figures 0, health bar not refreshed); fun_money_missing = "
            "ACTUAL_FUN_MONEY_CATEGORY matched nothing; mass_delete = refused, the "
            "Quest Board is frozen at the last good sync. Persisting 2h+ triggers "
            "BudgetSyncDegraded (on the bgw_budget_sync_degraded_state gauge).",
        ),
        timeseries(
            "Actual Writes (6h)",
            [("sum by (result) (increase(bgw_actual_writes_total[6h])) > 0", "{{result}}")],
            unit="none",
            span_nulls=False,
            description="Purchases the Light Phone's Budget tool wrote to Actual "
            "(actual_writer.py; off unless ACTUAL_WRITE_ENABLED). ok; duplicate = that "
            "purchase was already written (a resend: nothing sent); refused = Actual said no "
            "(closed/unknown account or category); busy / timeout / error = not written, the "
            "phone keeps it and tries again. Two failures and no ok in 6h = "
            "ActualWritesFailing. A duplicate with no failure before it = the app reused an id. "
            "No data = no writes in the window.",
        ),
    ]
    row, y = grid_row(budget_row, y, heights=[8, 8, 8, 8])
    panels.extend(row)
    row, y = grid_row(
        [logs("Budget Sync Logs", '{container="brain-orchestrator"} |~ "\\\\[ACTUAL\\\\]|\\\\[LIGHT\\\\] Budget"')],
        y,
        heights=[8],
    )
    panels.extend(row)

    # -------------------------------------------------------- Pantry & Meal Plan
    # F-015. Vision stock-take scans (phase 1) and the weekly meal planner
    # (phase 2). Both put long calls on the single llama.cpp slot, so the
    # planner latency and llama's own queue are shown side by side. Scans and
    # plans are ~weekly, so no rate alerts on them; the ledger itself has
    # PantryWriteRateHigh (and Light writes LightPantryDailyLimit) — this row is
    # the forensic view.
    r, y = row_divider("Pantry & Meal Plan", y)
    panels.append(r)

    pantry_row = [
        timeseries(
            "Meal Plan Generations (/d)",
            [("sum by (result) (increase(bgw_meal_plan_generated_total[1d]))", "{{result}}")],
            unit="none",
            description="ok | retry_ok (first reply unusable, retry worked) | invalid | "
            "llm_error | asleep (Helios off) | error (bug — check logs) | interrupted.",
        ),
        timeseries(
            "Meal Plan Latency",
            [
                ("histogram_quantile(0.5, sum by (le) (rate(bgw_meal_plan_latency_seconds_bucket[1d])))", "p50 plan"),
                ("histogram_quantile(0.95, sum by (le) (rate(bgw_meal_plan_latency_seconds_bucket[1d])))", "p95 plan"),
                (
                    "histogram_quantile(0.95, sum by (le) (rate(bgw_meal_plan_swap_latency_seconds_bucket[1d])))",
                    "p95 swap",
                ),
            ],
            unit="s",
            description="Whole-plan generation (thinking on, waits for chat to go idle first) and "
            "single-meal swaps. Long plans hold the one model slot.",
        ),
        timeseries(
            "Pantry Scans & Swaps (/d)",
            [
                ("sum by (kind, result) (increase(bgw_pantry_scan_total[1d]))", "{{kind}} {{result}}"),
                ("sum by (result) (increase(bgw_meal_plan_swap_total[1d]))", "swap {{result}}"),
            ],
            unit="none",
            description="Photo stock-takes (proposed/empty/failed/committed/discarded) and meal swaps.",
        ),
        logs(
            "Pantry & Meal Plan Logs",
            '{container="brain-orchestrator"} |~ "\\\\[(PANTRY|MEALPLAN)\\\\]|\\\\[LIGHT\\\\] Pantry"',
        ),
    ]
    pantry_row += [
        timeseries(
            "Receipt Lines (/7d)",
            [("sum by (result) (increase(bgw_pantry_receipt_lines_total[7d]))", "{{result}}")],
            unit="none",
            description="How receipt lines were matched: matched_alias (a correction Jess remembered — "
            "should grow over time), matched_inventory, new, non_food.",
        ),
        timeseries(
            "Scan Latency p95 by Kind",
            [
                (
                    "histogram_quantile(0.95, sum by (le, kind) (rate(bgw_pantry_scan_latency_seconds_bucket[1d])))",
                    "{{kind}}",
                )
            ],
            unit="s",
            description="Photo stock-takes and receipts, end to end (all photos of a scan, one at a time).",
        ),
    ]
    row, y = grid_row(pantry_row, y, heights=[8, 8, 8, 8, 8, 8])
    panels.extend(row)

    # Phase 4: consumption tracking. Weekly volume — no alerts (but the ledger
    # prune row below has PantryLedgerPruneFailing).
    consumption_row = [
        timeseries(
            "Cooked & Portions Eaten (/7d)",
            [
                ("sum by (slot, source) (increase(bgw_pantry_cook_events_total[7d]))", "cooked {{slot}} {{source}}"),
                ("sum by (source) (increase(bgw_pantry_portions_eaten_total[7d]))", "ate {{source}}"),
            ],
            unit="none",
            description="Meals marked cooked — planned prep/dinner or an off-plan meal (slot=other); dashboard / chat / push = reminder Done — and prepped "
            "portions eaten. source=undo is the mis-tap rate.",
        ),
        timeseries(
            "Cooking Reminder Done + Fridge Check (/30d)",
            [
                ("sum by (result) (increase(bgw_pantry_reminder_done_total[30d]))", "done {{result}}"),
                ("sum by (result) (increase(bgw_pantry_fridge_check_nudge_total[30d]))", "fridge {{result}}"),
                ("sum by (kind) (increase(bgw_pantry_decay_total[30d]))", "decay {{kind}}"),
            ],
            unit="none",
            description="Done taps on cooking reminders: unlinked = reminder from before phase 4, refused = plan "
            "replaced. Weekly fridge-check nudges. Items/batches the daily expiry pass retired.",
        ),
        stat(
            "Pantry Decay Heartbeat Age",
            "time() - (bgw_pantry_decay_last_run_timestamp_seconds > 0)",
            unit="s",
            thresholds=[(None, "green"), (91800, "orange"), (176400, "red")],
            description="Seconds since the 04:15 expiry pass last completed (re-seeded from the DB at startup, "
            "so a restart doesn't hide a dead job). If it stops, the morning 'use today' line goes stale. "
            "Stamped by the expiry pass only: stale while Prune Runs keeps growing = only the expiry pass "
            "fails ('[PANTRY] Decay failed'); a job that stopped running stops both. "
            "No data = it hasn't completed since the feature was deployed.",
        ),
    ]
    row, y = grid_row(consumption_row, y, heights=[8, 8, 8])
    panels.extend(row)

    # Ledger retention (pantry_consumption.prune_events, same 04:15 job).
    prune_row = [
        stat(
            "Pantry Ledger Rows Pruned (/30d)",
            "sum(increase(bgw_pantry_events_pruned_total[30d]))",
            unit="none",
            description="pantry_events rows older than PANTRY_EVENTS_RETENTION_DAYS deleted by the 04:15 job. Nothing "
            "is kept past the window: every undo works only on rows younger than the 30-day floor (Undo cooked 14 "
            "days, off-plan undo 48 h), so a refused 'too long ago to undo' is the undo's own age limit, not the "
            "prune. 0 is normal until the ledger is older than the window.",
        ),
        timeseries(
            "Pantry Ledger Prune Runs (/30d)",
            [("sum by (result) (increase(bgw_pantry_events_prune_runs_total[30d]))", "{{result}}")],
            unit="none",
            description="Daily prune outcomes: healthy = ok about 30. error = failed (logs: '[PANTRY] Ledger prune "
            "failed'; alert PantryLedgerPruneFailing after two in a row); held_back = an out-of-order row stops "
            "the walk, rows behind it wait (fails safe, no alert: check the clock); capped = over 2M rows in one "
            "run, the rest goes the next day. Runbook: monitoring/README.md → Pantry ledger prune.",
        ),
    ]
    row, y = grid_row(prune_row, y, heights=[6, 6])
    panels.extend(row)

    # -------------------------------------------------------- Background Jobs
    r, y = row_divider("Background Jobs", y)
    panels.append(r)

    bg_desc = (
        "Nightly training-corpus drain: in-process counter only — records "
        "written by the out-of-process manual backfill are not counted here. "
        "A flat-zero series on days you used Jess via the dashboard / voice means the "
        "drain broke; investigate via the logs row."
    )
    background_row = [
        stat(
            "Training Corpus Records (cumulative, in-process)",
            "sum(bgw_training_corpus_records_total)",
            unit="none",
        ),
        timeseries(
            "Training Corpus New Records (daily, by source)",
            [
                (
                    "sum by (source) (increase(bgw_training_corpus_records_total[1d]))",
                    "{{source}}",
                )
            ],
            unit="none",
            stack=True,
            fill=40,
            description=bg_desc,
        ),
        stat(
            "Training Corpus Records (by source)",
            "sum by (source) (bgw_training_corpus_records_total)",
            unit="none",
            text_mode="value_and_name",
        ),
    ]
    row, y = grid_row(background_row, y, heights=[8, 8, 8])
    panels.extend(row)

    # Scheduler reliability: APScheduler drops any job whose 300s
    # misfire_grace_time lapses during an event-loop stall (shared.py
    # job_defaults). One-shot date jobs (reminder delivery, focus break,
    # dnd_auto_unmute) have no next occurrence, so a drop is a permanently lost
    # action. The EVENT_JOB_MISSED listener (orchestrator.py startup) turns each
    # drop into an ERROR log + a bgw_scheduler_jobs_missed_total bump, collapsed
    # to a bounded job_family label. Any non-zero series here means a job was
    # silently discarded — cross-reference the Errors + Warnings logs panel.
    sched_missed_desc = (
        "Jobs APScheduler dropped after their 300s misfire grace lapsed during an "
        "event-loop stall. One-shot families (reminder, focus) are lost permanently — "
        "there is no runtime re-schedule. Any bar here is a dropped job; 0/flat is healthy."
    )
    scheduler_reliability_row = [
        timeseries(
            "Scheduler Missed Jobs (by family, /day)",
            [
                (
                    "sum by (job_family) (increase(bgw_scheduler_jobs_missed_total[1d]))",
                    "{{job_family}}",
                )
            ],
            unit="none",
            stack=True,
            fill=40,
            thresholds=[(None, "green"), (1, "red")],
            description=sched_missed_desc,
        ),
        stat(
            "Missed Jobs (7d)",
            "sum(increase(bgw_scheduler_jobs_missed_total[7d])) or vector(0)",
            unit="none",
            thresholds=[(None, "green"), (1, "red")],
            description="Total scheduler jobs dropped in the last 7 days across all "
            "families. Non-zero = the event loop stalled past the misfire grace and "
            "silently discarded work.",
        ),
        stat(
            "Missed Jobs (by family, total)",
            "sum by (job_family) (bgw_scheduler_jobs_missed_total)",
            unit="none",
            text_mode="value_and_name",
            thresholds=[(None, "green"), (1, "red")],
            description="Cumulative drops per family since orchestrator start. "
            "Which family is being lost points at where to look first.",
        ),
        # Same kind of silent loss for logs: redaction.RedactSecretsFilter
        # replaced a line it could not render or scrub with a withheld notice.
        stat(
            "Log Lines Withheld (7d)",
            "sum(increase(bgw_log_lines_withheld_total[7d])) or vector(0)",
            unit="none",
            thresholds=[(None, "green"), (1, "orange")],
            description="Log lines the redacting filter could not render or scrub, written as "
            "'[log line withheld: ...]: <Class> (<module>:<line>)' instead. Usually a format-args "
            'bug at that line; find it in Loki with |= "log line withheld". 0 is healthy.',
        ),
    ]
    row, y = grid_row(scheduler_reliability_row, y, heights=[8, 8, 8, 8])
    panels.extend(row)

    # Daily self-audit (F-014). Silently dead from ~June to 2026-10-02 (wrong
    # Loki label + broken probe) with nothing on any dashboard. Heartbeat is
    # persisted in app_state and re-seeded from the real last-run time (first
    # enable stamps once), so unlike the wind-down gauges it survives deploys.
    self_audit_row = [
        stat(
            "Self-Audit Heartbeat Age",
            "time() - (bgw_self_audit_last_run_timestamp_seconds > 0)",
            unit="s",
            thresholds=[(None, "green"), (91800, "orange")],
            description="Seconds since the daily self-audit last completed a run "
            "(ok, partial or failed). > 25.5h (orange) = SelfAuditStale. 'No data' = "
            "self-audit disabled (SELF_AUDIT_ENABLED / JESS_ADVANCED).",
        ),
        timeseries(
            "Self-Audit Runs (by result, /day)",
            [("sum by (result) (increase(bgw_self_audit_runs_total[1d]))", "{{result}}")],
            unit="none",
            stack=True,
            fill=40,
            description="ok = logs read + diagnosed; partial = logs read, Helios asleep so no "
            "LLM diagnosis (healthy); failed = Loki unreachable/empty (2 in 2d with no "
            "ok/partial = SelfAuditFailing). A run of partials means the audit never gets a diagnosis "
            "(Helios asleep, or the investigator failed — see SelfInvestigatorFailing).",
        ),
        timeseries(
            "Investigator & Alert Webhook (/day)",
            [
                (
                    "sum by (trigger, result, backend) (increase(bgw_self_investigator_runs_total[1d]))",
                    "run {{trigger}} {{result}} ({{backend}})",
                ),
                ("sum by (result) (increase(bgw_self_audit_alert_trigger_total[1d]))", "webhook {{result}}"),
                (
                    'sum by (tool, result) (increase(bgw_self_investigator_tool_calls_total{result=~"denied|capped|error|duplicate"}[1d]))',
                    "tool {{tool}} {{result}}",
                ),
            ],
            unit="none",
            description="Read-only investigator runs (daily / alert-triggered) and Alertmanager "
            "webhook deliveries, plus tool calls that were denied/capped/errored/duplicated (a growing count = the model is fighting its allow-list or looping). On since 2026-10-21; SelfInvestigatorFailing alerts on repeated daily errors.",
        ),
    ]
    row, y = grid_row(self_audit_row, y, heights=[8, 8, 8])
    panels.extend(row)

    # Investigator on Claude (SELF_AUDIT_CLAUDE_API_KEY). The spend is the
    # orchestrator's estimate from token usage; the Anthropic Console is the truth.
    claude_row = [
        stat(
            "Claude Investigator Spend (this month)",
            "bgw_self_investigator_claude_spend_usd",
            unit="currencyUSD",
            decimals=2,
            graph_mode="none",
            description="Estimated USD the investigator spent on Claude this calendar month (UTC), from "
            "token usage x a price table in self_investigator.py. At SELF_AUDIT_CLAUDE_MONTHLY_USD the "
            "investigator goes back to the local brain until the 1st. Check against the Anthropic Console.",
        ),
        stat(
            "Claude Cap Used",
            "100 * bgw_self_investigator_claude_spend_usd / (bgw_self_investigator_claude_cap_usd > 0)",
            unit="percent",
            thresholds=[(None, "green"), (80, "orange"), (100, "red")],
            graph_mode="none",
            description="Share of SELF_AUDIT_CLAUDE_MONTHLY_USD used. 'No data' = Claude investigator off "
            "(no SELF_AUDIT_CLAUDE_API_KEY). 100% = runs use the local brain until next month.",
        ),
        timeseries(
            "Claude Tokens (/day)",
            [("sum by (kind) (increase(bgw_self_investigator_claude_tokens_total[1d]))", "{{kind}}")],
            unit="short",
            description="Tokens per day by kind. cache_read should dominate input (the prompt cache works); "
            "output includes thinking, which Opus 5.5 always does.",
        ),
        timeseries(
            "Claude Skipped → Local Brain (/day)",
            [("sum by (reason) (increase(bgw_self_investigator_claude_fallback_total[1d])) > 0", "{{reason}}")],
            unit="none",
            description="Runs that wanted Claude but ran on the local brain. cap = monthly cap (or the "
            "counter unreadable), daily_cap = 8 paid runs today; the first call failed with auth (bad key), "
            "billing (credit / Console spend limit), model (404), rate_limit, server, connection, "
            "bad_request, refusal, other. auth/billing/model/bad_request/other for 3 days = "
            "SelfInvestigatorClaudeUnavailable.",
        ),
    ]
    row, y = grid_row(claude_row, y, heights=[5, 5, 8, 8])
    panels.extend(row)

    # -------------------------------------------------------- Deploys (CI → Jupiter)
    # jobs_deploy_drift.py (every 10 min, only while DEPLOY_DRIFT_REPO is set):
    # the commit in the deploy job's .last-deployed-sha marker vs. newer pushes
    # to main whose CI passed. NaN / "No data" = check off or not run yet.
    r, y = row_divider("Deploys (CI → Jupiter)", y)
    panels.append(r)

    # NaN = no check yet since the orchestrator started, or a check failed
    # right after a new deploy.
    nan_unknown = [{"type": "special", "options": {"match": "nan", "result": {"text": "unknown"}}}]

    deploy_row = [
        stat(
            "Deployed Commit",
            "bgw_deployed_commit_info",
            legend="{{commit}}",
            text_mode="name",
            color_mode="none",
            graph_mode="none",
            description="The commit the CI deploy job last shipped to Jupiter (its "
            ".last-deployed-sha marker). The orchestrator image is only rebuilt when its own "
            "files change, so this, not the image, is what is live.",
        ),
        stat(
            "Since Last Deploy",
            "time() - bgw_deployed_commit_timestamp_seconds",
            unit="s",
            graph_mode="none",
            mappings=nan_unknown,
            description="Age of the deploy marker. Long stretches are normal when nothing "
            "merges; what matters is the drift panels next to it.",
        ),
        stat(
            "Undeployed Green Commits",
            "bgw_deploy_undeployed_green_commits",
            thresholds=[(None, "green"), (1, "orange")],
            graph_mode="none",
            mappings=nan_unknown,
            description="Pushes to main newer than the deployed commit whose CI passed. "
            "1 for a few minutes while a deploy runs is normal.",
        ),
        stat(
            "Oldest Undeployed Green Commit",
            "(time() - (bgw_deploy_undeployed_green_since_timestamp_seconds > 0))"
            " or (bgw_deploy_undeployed_green_since_timestamp_seconds * 0)",
            unit="s",
            thresholds=[(None, "green"), (900, "orange"), (2400, "red")],
            graph_mode="none",
            mappings=nan_unknown,
            description="How long ago the oldest undeployed green commit passed CI (0 = in sync). "
            "Red (40 min) for 10 min = DeployDrift: a cancelled, failed or timed-out deploy, "
            "or a stopped runner. Runbook: monitoring/README.md → Deploy drift.",
        ),
        timeseries(
            "Drift Checks (by result, /h)",
            [("sum by (result) (increase(bgw_deploy_drift_check_total[1h]))", "{{result}}")],
            unit="none",
            stack=True,
            fill=40,
            description="in_sync / behind / not_on_main = the check worked. marker_missing, "
            "marker_invalid, github_error, rate_limited = it could not tell (DeployDriftCheckFailing).",
        ),
    ]
    row, y = grid_row(deploy_row, y, heights=[6, 6, 6, 6, 6])
    panels.extend(row)

    # -------------------------------------------------------- Logs (with $request_id trace)
    r, y = row_divider("Logs", y)
    panels.append(r)

    logs_row = [
        logs(
            "Trace Request (paste $request_id)",
            '{container="brain-orchestrator"} | json | request_id="$request_id"',
        ),
        logs(
            "Errors + Warnings",
            '{container="brain-orchestrator"} | json | level=~"error|critical|warning"',
        ),
    ]
    row, y = grid_row(logs_row, y, heights=[10, 10])
    panels.extend(row)

    assign_ids(panels)

    templating = [
        var_query("tool", "Tool", "label_values(bgw_tool_calls_total, tool)"),
        var_query("mode", "Mode", "label_values(bgw_requests_total, mode)"),
        var_query("speaker", "Speaker", "label_values(bgw_tts_announcements_total, speaker)"),
        var_query("wing", "Palace Wing", "label_values(bgw_palace_stores_total, wing)"),
        var_text("request_id", "Request ID"),
    ]

    return dashboard(
        title="Brain Gateway",
        uid="brain-gateway-overview",
        description=(
            "Full application telemetry for Brain Gateway — the single canonical "
            "app dashboard (merged from the former Overview + SRE + Deep Dive). "
            "Every metric in orchestrator/metrics.py is covered here, grouped by "
            "subsystem. Infra lives in the Homelab Infrastructure dashboard. "
            "Use filters at the top to drill into a specific tool, mode, "
            "speaker, or palace wing. Paste a request_id into the text "
            "variable to trace a single request end-to-end in the logs row. "
            "Generated — edit monitoring/grafana/dashgen/dashboards/brain_gateway_sre.py, not the JSON."
        ),
        tags=["brain-gateway", "sre"],
        refresh="30s",
        time_from="now-3h",
        templating=templating,
        panels=panels,
    )
