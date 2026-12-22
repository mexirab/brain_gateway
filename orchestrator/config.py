"""
Centralized configuration for Brain Gateway.

All environment variables are defined here with typed defaults.
Import `settings` to access configuration anywhere:

    from orchestrator.config import settings
    url = settings.model_url
"""

import math
import os
import re
from dataclasses import dataclass
from typing import Callable, Dict, List

from dotenv import load_dotenv
from pydantic import PrivateAttr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings

# Load .env before Settings reads os.environ
load_dotenv("/app/.env", override=False)

_GRIST_NICK_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_GRIST_DOC_ID_RE = re.compile(r"^[A-Za-z0-9]{10,64}$")


def parse_grist_docs(raw: str) -> Dict[str, str]:
    """GRIST_DOCS ("nickname=docId,...") → {nickname: doc_id}. Malformed
    entries are dropped; nicknames are lower-cased. Lives here (not in
    grist_client) so the config validator can use it without a circular import."""
    docs: Dict[str, str] = {}
    for part in (raw or "").split(","):
        nick, sep, doc_id = part.strip().partition("=")
        nick, doc_id = nick.strip().lower(), doc_id.strip()
        if sep and _GRIST_NICK_RE.match(nick) and _GRIST_DOC_ID_RE.match(doc_id):
            docs[nick] = doc_id
    return docs


def voice_satellite_key_ok(key: str) -> bool:
    """True when ``key`` is a base64 32-byte ESPHome API (noise PSK) key."""
    import base64
    import binascii

    try:
        return len(base64.b64decode(key or "", validate=True)) == 32
    except (binascii.Error, ValueError):
        return False


# ESPHome node name, and the reply speaker (interpolated into an HA path).
_SAT_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
_SAT_SPEAKER_RE = re.compile(r"media_player\.[a-z0-9_]+")
MAX_VOICE_SATELLITES = 8


@dataclass(frozen=True)
class SatelliteDevice:
    """One voice satellite: ESPHome node name, device IP, its room's reply speaker."""

    name: str
    host: str
    speaker: str


def _ip_or_none(host: str) -> str | None:
    """Normalized IP address, or None. A .local / DNS name would make
    aioesphomeapi open mDNS sockets in the container; an IPv6 scope id
    ("fe80::1%eth0") is free text, so it's refused too."""
    import ipaddress

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    if getattr(ip, "scope_id", None):
        return None
    return str(ip)


def _split_names(raw: str) -> List[str]:
    """Comma-separated names, stripped, empties dropped (VOICE_MATCH_DEVICES)."""
    return [n.strip() for n in (raw or "").split(",") if n.strip()]


def parse_voice_satellite_devices(raw: str) -> tuple[List[SatelliteDevice], List[str]]:
    """VOICE_SATELLITE_DEVICES ("name@host=speaker,...") → (devices, problems).

    A bad entry is skipped (and named by its position in ``problems``, never by
    its text) so one typo doesn't take the other rooms down. Names and hosts
    must be unique; at most MAX_VOICE_SATELLITES devices.
    """
    devices: List[SatelliteDevice] = []
    problems: List[str] = []
    names: set[str] = set()
    hosts: set[str] = set()
    entries = [e.strip() for e in (raw or "").split(",") if e.strip()]
    for i, entry in enumerate(entries, 1):
        name, at, rest = entry.partition("@")
        host, eq, speaker = rest.partition("=")
        name, host, speaker = name.strip(), host.strip(), speaker.strip()
        ip = _ip_or_none(host)
        if not (at and eq):
            problem = "is not name@host=speaker"
        elif not _SAT_NAME_RE.fullmatch(name):
            problem = "has a name that is not an ESPHome node name"
        elif ip is None:
            problem = "has a host that is not an IP address"
        elif not _SAT_SPEAKER_RE.fullmatch(speaker):
            problem = "has a speaker that is not one media_player entity id"
        elif name in names:
            problem = "repeats an earlier device name"
        elif ip in hosts:
            problem = "repeats an earlier device IP"
        elif len(devices) >= MAX_VOICE_SATELLITES:
            problem = f"is past the {MAX_VOICE_SATELLITES}-device limit"
        else:
            devices.append(SatelliteDevice(name=name, host=ip, speaker=speaker))
            names.add(name)
            hosts.add(ip)
            continue
        problems.append(f"entry {i} {problem}")
    return devices, problems


# Where a message bridge (BlueBubbles) may live: LAN ranges, the tailnet, IPv6 ULA.
def _messages_networks():
    import ipaddress

    return tuple(
        ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7")
    )


_MESSAGES_NETWORKS = _messages_networks()


class Settings(BaseSettings):
    """
    Brain Gateway configuration.

    Values come from environment variables (case-insensitive).
    Empty string means "not configured / disabled" for optional services.
    """

    # -- API / Auth --------------------------------------------------------------
    api_token: str = ""
    log_level: str = "INFO"
    tz: str = "America/Chicago"

    # The box's LAN IP, set by install.sh on Stage 2. Used by the first-chat
    # welcome message to render a clickable /settings URL — Docker network
    # NAT means the orchestrator container can't enumerate the host's LAN IP
    # from inside, so host-side detection is required. Empty if unknown.
    jess_lan_ip: str = ""

    # -- Distribution profile ----------------------------------------------------
    # JESS_ADVANCED gates owner-specific tools and integrations from the
    # shippable single-box build (e.g. ask_expert, query_budget,
    # finance_status, check_claude_activity). Default OFF so a fresh install
    # only exposes the core ADHD toolset; flip to true in .env to unlock the
    # full advanced surface used in development.
    jess_advanced: bool = False

    # Optional feature areas — default OFF in the shippable build (productization
    # 2026-06-14). Workout generation/logging and calorie meal logging are
    # opt-in; the owner's box flips these true in .env. Core self-care logging
    # (selfcare_log: meals/meds/water/movement) is unaffected and stays on.
    # Gating spans tool schemas, tool handlers, API routers, and dashboard nav.
    workouts_enabled: bool = False
    meals_enabled: bool = False
    # Pantry & meal prep (F-015). Inventory from fridge/pantry photos, barcode
    # lookups, chat updates. Default OFF like workouts/meals.
    pantry_enabled: bool = False
    pantry_photos_dir: str = "/app/data/pantry_photos"
    pantry_max_upload_mb: int = 15  # per photo
    # Barcode → product name via Open Food Facts. Only the barcode digits leave
    # the network; results are cached in barcode_cache. Separate opt-in.
    pantry_barcode_lookup_enabled: bool = False
    pantry_off_url: str = "https://world.openfoodfacts.org"
    # Days of pantry_events ledger kept; the daily pantry_decay job deletes
    # older rows (pantry_consumption.prune_events). 30..3650; below 30 falls
    # back to 365 (undo + "recent meals" read up to 14 days back).
    pantry_events_retention_days: int = 365
    # Weekly meal planning (F-015 phase 2): diet profile + schedule YAML.
    diet_profile_path: str = "/app/data/diet_profile.yaml"
    # Exercise how-to library (photos + steps), filled by
    # `python -m orchestrator.exercise_library fetch`. Empty dir = feature dark.
    exercise_library_path: str = "/app/data/exercise_library"

    # -- Primary LLM -------------------------------------------------------------
    # backend selects the wire protocol: "openai_compatible" (vLLM / Ollama /
    # LM Studio / any OpenAI-shaped server — the local-first default), "anthropic",
    # or "openai". api_key is only needed for cloud backends (or a secured local
    # endpoint); leave empty for local. Both can also be set per-model in
    # user_profile.yaml, which takes precedence over these env vars.
    model_backend: str = "openai_compatible"
    model_url: str = "http://localhost:8080/v1"
    model_name: str = ""
    model_api_key: str = ""

    # -- Fallback LLM (empty = disabled) -----------------------------------------
    fallback_model_backend: str = "openai_compatible"
    fallback_model_url: str = ""
    fallback_model_name: str = ""
    fallback_model_api_key: str = ""

    # -- Embedding ---------------------------------------------------------------
    embedding_model: str = "nomic-ai/nomic-embed-text-v2-moe"

    # -- Agentic loop ------------------------------------------------------------
    max_tool_rounds: int = 5
    # Real token streaming: relay the model's tokens through SSE as they
    # generate (vLLM primary only; fallback backends stay buffered). Kill
    # switch — flip to false to restore chunk-the-finished-string behavior
    # without a code change.
    real_streaming_enabled: bool = True
    # Thinking on voice turns. Off (default) sends llm_backend.thinking_off_kwargs()
    # for the fastest first spoken word; turn on for a brain that takes
    # unrequested actions with thinking off (see unified_loop voice mode).
    voice_thinking_enabled: bool = False
    # The brain's context window in tokens, for the context meter
    # (context_usage.py). 0 = ask the model server (llama.cpp and vLLM say it).
    brain_context_window: int = 0
    # How full (percent) a chat may get before Jess suggests a new one; from
    # context_usage.CRITICAL_PCT (90) she says it on every reply.
    context_warn_pct: int = 75

    # -- Home Assistant (empty = disabled) ----------------------------------------
    ha_url: str = ""
    ha_token: str = ""
    # Comma-separated entity ids / fnmatch globs the chat home_assistant tool
    # may never call (e.g. "switch.router_*,switch.*_camera_enabled"). The
    # Helios plug (helios_plug_entity) is always denied on top of this list —
    # it is controlled only through the gated helios_power tool.
    ha_tool_deny_entities: str = ""
    # "Did the user ask?" gate on the chat model's home_assistant calls
    # (ha_intent): enforce (refuse unrequested calls) | shadow (count + log
    # "would block", still execute) | off. Read at process start.
    ha_intent_gate: str = "enforce"
    # Write-tool gate (tool_intent): after a tool returned someone else's text
    # this turn, state-changing tools (memory, reminders, calendar, lists,
    # tasks, meds, pantry, sheets...) run only when the user's own words ask
    # for that kind of change; look_it_up URLs must come from the user's
    # message. enforce | shadow (count + log "would block", still execute) |
    # off. Read at process start.
    tool_intent_gate: str = "enforce"

    # -- Helios wake-on-demand (PT-C) --------------------------------------------
    # Power-tier the GPU box: Helios runs only the model layer (vLLM/TTS/STT) and
    # is powered off most of the time to save electricity. Its NIC Wake-on-LAN is
    # a dead end (Aquantia atlantic driver), so remote wake is a power-cycle via a
    # TP-Link Tapo smart plug, controlled through Home Assistant (reuses HA_URL /
    # HA_TOKEN — no python-kasa, no TP-Link creds). BIOS AC Back = Last State, so
    # restoring plug power auto-boots Helios only if it was running when cut →
    # "sleep" = turn the plug OFF while running (a hard power-cut, acceptable now
    # that Helios is stateless: all DBs/ChromaDB live on Jupiter, it just reloads
    # model servers on boot). Wake is automatic from the brain-asleep chat path;
    # sleep is manual only. Default OFF so the shippable build is unaffected.
    helios_wake_enabled: bool = False
    helios_plug_entity: str = "switch.helios_monitoring_plug"
    helios_plug_power_sensor: str = "sensor.helios_monitoring_plug_current_consumption"
    # Debounce window: repeated chat attempts while Helios is booting must not
    # spam switch.turn_on. A wake within this many seconds of a prior wake no-ops.
    helios_wake_debounce_seconds: int = 300
    # Read-only plug polling, independent of wake: keeps bgw_helios_plug_watts /
    # bgw_helios_running fresh (60s job) for the HeliosPoweredButUnreachable alert
    # even while auto-wake is switched off. Never turns the plug on or off.
    helios_plug_monitor_enabled: bool = False

    # -- RAG / ChromaDB ----------------------------------------------------------
    chroma_persist: str = "/app/data/chroma"
    chroma_collection: str = "personal_rag"  # legacy collection name (for migration)
    min_cos: float = 0.30
    top_k: int = 6
    # Lower floors for short personal facts (auto-learned facts and
    # update_memory saves). Against the un-prefixed nomic embedder a natural
    # question scores ~0.35-0.45 on the fact that answers it, so MIN_COS (0.50
    # in compose, tuned to keep long document chunks out of voice prefill) hid
    # every stored fact. Document chunks keep MIN_COS everywhere (0.30 is near
    # this embedder's noise floor for long chunks).
    memory_fact_min_cos: float = 0.35  # facts, per-turn context
    memory_search_min_cos: float = 0.30  # facts, explicit search (search_memory tool, /api/memory/search)
    rag_base: str = "/app/data/rag"

    # -- TTS (empty = disabled) --------------------------------------------------
    tts_url: str = ""
    tts_voice: str = "default"
    # Bearer key for the VoxCPM2 server at TTS_URL (its VOXCPM_API_KEY_FILE). Sent by
    # model_auth only to requests for TTS_URL's origin. Empty = no header (the
    # Helios rollback unit has no key).
    tts_api_key: str = ""
    # Send a style note ("calm, gentle and reassuring") with each synthesis,
    # chosen from the mode_router mode / announcement type (voice_style.py).
    # Honored by the VoxCPM2 server (tts/voxcpm_server.py); the Qwen3-TTS
    # server ignores it, so leaving this on is harmless there.
    tts_style_enabled: bool = True

    # -- STT (empty = disabled) --------------------------------------------------
    stt_url: str = ""

    # -- Orchestrator callback URL -----------------------------------------------
    orchestrator_url: str = "http://localhost:8888"

    # -- SSH model server management (empty = disabled) --------------------------
    model_server_ip: str = ""
    model_ssh_user: str = ""
    model_ssh_key: str = "/home/jess/.ssh/id_ed25519"
    # Default to the live primary unit (llama-server-primary since 2026-10-02).
    # The bare `llama-server` unit is the disabled April-2026 Qwen3.5 checkout.
    model_start_cmd: str = "sudo systemctl start llama-server-primary"
    model_stop_cmd: str = "sudo systemctl stop llama-server-primary"

    # -- Reminders / speakers (empty = skip TTS) ---------------------------------
    reminder_speaker: str = ""
    fallback_speaker: str = ""
    # Writable shadow for the per-category speaker map written by the
    # `/settings → Speakers` panel. Loader prefers this when present;
    # missing categories fall back to reminder_speaker / morning_briefing_speaker
    # / focus_audio_player as appropriate.
    announcement_routes_path: str = "/app/data/announcement_routes.yaml"
    # Sounds / music Jess may play by name (`/settings → Media presets`,
    # media_presets.py). Read via settings in media_presets.py.
    media_presets_path: str = "/app/data/media_presets.yaml"

    # -- Focus -------------------------------------------------------------------
    focus_audio_player: str = ""
    endel_enabled: bool = True
    focus_audio_lofi_url: str = ""
    focus_audio_coffee_url: str = ""
    focus_blocking_enabled: bool = False

    # -- Pi-hole (empty = disabled) ----------------------------------------------
    pihole_urls: str = ""
    pihole_password: str = ""
    pihole_focus_group: str = "focus_blocklist"

    # -- SearXNG -----------------------------------------------------------------
    searxng_url: str = "http://searxng:8080"
    searxng_max_results: int = 5

    # -- Google Calendar / Gmail -------------------------------------------------
    google_credentials_path: str = "/app/credentials/google_credentials.json"
    google_token_path: str = "/app/credentials/google_token.json"
    calendar_poll_interval: int = 5
    calendar_tiered_alerts: bool = True
    calendar_alert_tiers: str = "60,30,15,5"
    morning_briefing_time: str = "07:00"
    # On by default (product decision 2026-06-14). No-ops safely until a calendar
    # is connected and a speaker/push route is set, so it's harmless on a fresh
    # install and "just works" once those are configured.
    morning_briefing_enabled: bool = True
    morning_briefing_speaker: str = ""
    # Volume floor (0.0–1.0) the morning briefing forces on its target speaker
    # before play_media. Defeats "speaker still at sleep-sound volume" — see
    # the 2026-04-30 incident where the briefing played at volume_level=0.10.
    # Set to 0 to disable the floor entirely.
    morning_briefing_min_volume: float = 0.4
    # Evening shutdown ritual: tomorrow's first event + leave-by, evening meds
    # check, park one unfinished thing (F-007). Mirror of the morning briefing,
    # same on-by-default rationale — no-ops safely until routes are configured.
    # Default 21:30 keeps it ahead of the 22:00 quiet-hours start.
    evening_briefing_time: str = "21:30"
    evening_briefing_enabled: bool = True

    # -- Sleep wind-down ladder ----------------------------------------------------
    # Two rungs ahead of the bedtime anchor: T-60 dims the house via HA scene(s)
    # (silent), T-30 speaks a screens-away nudge. The evening briefing is the
    # ladder's spoken tomorrow-preview anchor. Lights rung no-ops until
    # WIND_DOWN_SCENE is set (comma-separated scene entity ids). Short nights
    # (goodnight → morning briefing under the threshold) soften the briefing.
    wind_down_enabled: bool = True
    wind_down_bedtime: str = "22:30"
    wind_down_scene: str = ""
    wind_down_short_night_hours: float = 6.5

    # -- Email -------------------------------------------------------------------
    # Email-to-calendar autonomy is dormant by default. Implementation is
    # complete (see jobs_calendar.process_emails_for_events) and the
    # scheduler trigger is wired in orchestrator.py startup, gated on this
    # flag. Flip to true in .env when ready to turn on; no code change needed.
    email_to_calendar_enabled: bool = False
    email_to_calendar_interval: int = 60

    # -- Phone calendar sync -----------------------------------------------------
    # iPhone Shortcut → POST /api/calendar/sync. Since the self-hosted calendar
    # (2026-10) it carries the WORK (Exchange) calendar only. A push older than
    # phone_calendar_max_age_hours (26h — one missed daily run, matching the
    # ExchangeCalendarSyncStale alert) is treated as stale and not shown.
    phone_calendar_sync_enabled: bool = True
    phone_calendar_max_age_hours: float = 26.0

    # -- Self-hosted calendar (CalDAV / Radicale) ---------------------------------
    # The personal calendar source of truth (docs/CALENDAR.md). Active only when
    # URL + username + password are all set. calendar_home is the collection
    # that holds the owner's calendars (default /<username>/); calendars is an
    # optional comma list of calendar ids/display names to read (empty = all);
    # default_calendar picks where Jess writes new events.
    caldav_enabled: bool = True
    caldav_url: str = ""
    caldav_username: str = ""
    caldav_password: str = ""
    caldav_calendar_home: str = ""
    caldav_calendars: str = ""
    caldav_default_calendar: str = ""
    # Link the dashboard's calendar card opens (e.g. Radicale's web UI over
    # Tailscale). Empty = no link. Must be http(s); never fetched server-side.
    calendar_web_url: str = ""
    # Google Calendar as an event source (read, and write when CalDAV is off).
    # Turn off once the CalDAV migration is done (plan milestone 5).
    calendar_google_enabled: bool = True

    # -- After 5 scout (event_scout.py; docs/EVENT_SCOUT.md) ----------------------
    # Once a week it reads the public event pages listed in the scout's YAML
    # (event_scout_config_path: sources, interests, time windows), puts the best
    # few on their own CalDAV calendar (event_scout_calendar, which the owner
    # creates once and must name here) and posts a digest. A calendar named here
    # is left out of every other calendar read and write, with the scout on or
    # off, so a pick nobody kept never gets a countdown, a briefing line or a new
    # event written into it. Empty (the default) hides nothing.
    event_scout_enabled: bool = False
    event_scout_calendar: str = ""
    event_scout_config_path: str = "/app/data/event_scout.yaml"
    event_scout_day: str = "sun"  # mon..sun
    event_scout_time: str = "17:00"  # HH:MM, local
    event_scout_speak: bool = True  # also say a short version on the speakers

    # -- Travel time (Google Maps) -----------------------------------------------
    google_maps_api_key: str = ""
    home_address: str = ""
    travel_time_buffer: int = 10

    # -- Finance -----------------------------------------------------------------
    finance_db_path: str = "/app/data/finance.db"
    # Actual Budget (self-hosted, https://actualbudget.org) — replaced YNAB in
    # 2026-10. Read-only sync via actualpy; empty URL = disabled (finance then
    # runs in manual-entry mode). See orchestrator/actual_client.py.
    actual_server_url: str = ""
    actual_password: str = ""
    # Budget name as shown in Actual's file picker, or its sync id.
    actual_budget_file: str = ""
    # Only needed for end-to-end-encrypted budget files.
    actual_encryption_password: str = ""
    actual_sync_interval: int = 30  # minutes
    # Months mirrored into finance.db, including the current one.
    actual_sync_months: int = 3
    # Months of Actual history (incl. the current one) the query_budget tool
    # can see, as the reserved dataset "actual". See budget_manager.refresh_actual_dataset.
    actual_history_months: int = 24
    # Case-insensitive substring match ("Fun Money" matches "🎮 Fun Money").
    actual_fun_money_category: str = "Fun Money"
    # The one write path (actual_writer.py): the Light Phone's Budget tool adds a
    # single transaction. Off by default; everything else stays read-only.
    actual_write_enabled: bool = False

    # -- Auto-learn (F-007) ------------------------------------------------------
    auto_learn_enabled: bool = True
    auto_learn_delay_minutes: int = 10
    # Per extraction window (one conversation up to ~12k chars; longer ones are
    # read in several windows). Was 5: a long talk about the user's past
    # extracted 32 facts and kept the first 5.
    auto_learn_max_facts: int = 20
    auto_learn_dedup_threshold: float = 0.85
    auto_learn_markdown: bool = False
    auto_learn_encrypt: bool = True
    auto_learn_encryption_key: str = ""
    # Comma-separated categories auto-learn must never store — these are owned by
    # a structured YAML source of truth (medications.yaml, etc.), so a
    # conversation-extracted claim in these domains must NOT become a shadow
    # "fact" the model reads back. Exposed parsed as shared.AUTO_LEARN_BLOCKED_CATEGORIES.
    auto_learn_blocked_categories: str = "health,medication,medications,meds,schedule,routine"

    # -- Routines (F-006) --------------------------------------------------------
    # NOTE: /app/data is a named Docker volume (finance-data); config files ship
    # from the repo and get bind-mounted into /app/config/ instead.
    routines_yaml_path: str = "/app/config/routines.yaml"
    # Writable shadow that the settings page writes to. Loader prefers this
    # when present; falls back to `routines_yaml_path` (read-only ship copy).
    routines_overrides_path: str = "/app/data/routines.yaml"
    routine_enabled: bool = True
    routine_nudge_max: int = 3
    routine_auto_skip: bool = False

    # -- Progress tracking (F-005) -----------------------------------------------
    progress_enabled: bool = True
    progress_db_path: str = "/app/data/progress.db"
    daily_summary_time: str = "18:00"
    weekly_summary_day: str = "sunday"
    weekly_summary_time: str = "19:00"

    # -- Interruption recovery (F-007) -------------------------------------------
    interrupt_checkin_delay: int = 5
    context_stack_size: int = 10

    # -- Self-care nudges (F-008) ------------------------------------------------
    selfcare_enabled: bool = True
    meal_nudge_hours: int = 4
    hydration_interval: int = 90
    movement_interval: int = 90
    # Movement seen by the phone resets the sitting clock (selfcare_manager.
    # _refresh_movement_from_health). Entity ids of Home Assistant iPhone-app
    # sensors: a "steps since midnight" sensor (Apple Health steps include the
    # Watch) and an optional Apple Watch stand-hours sensor. Empty = off.
    movement_steps_entity: str = ""
    movement_stand_entity: str = ""
    # Steps gained between two 15-min checks that count as "got up and moved".
    movement_steps_threshold: int = 150
    quiet_hours_start: str = "22:00"
    quiet_hours_end: str = "07:00"

    # -- Ambient awareness (F-010) -----------------------------------------------
    ambient_enabled: bool = True
    ambient_summary_times: str = "10:00,12:00,14:00,16:00"
    ambient_led_entity: str = ""
    ambient_speaker: str = ""

    # -- Presence awareness ------------------------------------------------------
    presence_enabled: bool = False
    presence_entity: str = ""
    presence_motion_sensors: str = "{}"
    presence_poll_interval: int = 60
    presence_targeted_tts: bool = True
    presence_welcome_home: bool = True
    presence_welcome_cooldown: int = 30

    # -- Vision (empty URL = disabled) -------------------------------------------
    vision_enabled: bool = False
    vision_model_url: str = ""
    vision_model_name: str = ""
    vision_max_image_size: int = 10 * 1024 * 1024
    vision_timeout: int = 120  # single llama slot: a photo can queue behind chat

    # -- MemPalace ---------------------------------------------------------------
    palace_enabled: bool = True
    palace_collection: str = "mempalace"
    palace_yaml_path: str = "/app/config/palace.yaml"
    palace_wakeup_enabled: bool = True
    palace_wakeup_max_tokens: int = 170
    palace_dedup_threshold: float = 0.85
    palace_session_mine_path: str = ""

    # -- Expert Model (Qwen3-32B Thinking on Saturn 3090) ------------------------
    # Hard-reasoning delegate. Primary model calls this via the `ask_expert`
    # tool for multi-step math, complex planning, deep analysis. Stateless,
    # blocking, text-only. NOT in voice path (latency incompatible).
    # Per Phase A bench: p50 ~40s, p95 ~120s, p99/timeout 180s on a 3090.
    # Phase A found llama.cpp separates `message.content` from
    # `message.reasoning_content` automatically with `--jinja`, so we do NOT
    # strip <think> tags in the handler — we just consume `content`.
    # There is intentionally no THINKING_BUDGET_TOKENS: it's a non-lever in
    # llama-server for Qwen3 (scout misreported). Setting max_tokens below
    # the reasoning length truncates mid-thought and yields empty content.
    expert_enabled: bool = False
    expert_model_url: str = ""  # e.g. http://expert.example.tld:8084/v1
    expert_model_name: str = "default"
    expert_timeout_seconds: int = 180
    expert_max_tokens: int = 8000
    expert_circuit_breaker_failures: int = 3
    expert_circuit_breaker_cooldown_seconds: int = 120

    # -- Do Not Disturb ----------------------------------------------------------
    # (runtime state, not env var — but included for completeness)

    # -- Notification tap deep link (e.g. the dashboard URL) ---------------------
    webui_url: str = ""

    # -- CORS --------------------------------------------------------------------
    cors_origins: str = "http://localhost:3001"

    # -- Pushover bridge (F-013) ----------------------------------------------
    # Parallel iOS push channel. Pushover's native APNs integration is more
    # reliable than ntfy-upstream on self-hosted for lockscreen banners.
    # Runs alongside ntfy when both are enabled; toggle ntfy off to go
    # pushover-only. Callbacks reuse F-011's HMAC-signed routes.
    pushover_enabled: bool = False
    pushover_user_key: str = ""  # 30-char alphanum from pushover.net home page
    pushover_app_token: str = ""  # 30-char alphanum from an application you create
    pushover_default_priority: int = 0  # -2..2
    pushover_api_url: str = "https://api.pushover.net/1/messages.json"
    pushover_upload_timeout_seconds: int = 10

    # -- Web Push (dashboard notifications) -------------------------------------
    # Self-hosted VAPID sender: the orchestrator encrypts each notification and
    # posts it straight to the browser's push service (Apple/Google/Mozilla
    # relay it, but can't read it). Devices subscribe from /settings →
    # Notifications. Key is generated on first start at webpush_key_path.
    webpush_enabled: bool = False
    webpush_subject: str = ""  # mailto:you@example.com or https://your-dashboard — push services require one
    webpush_key_path: str = "/app/data/webpush_vapid.pem"
    webpush_show_text: bool = True  # false = generic "Reminder waiting" on the lockscreen
    webpush_ttl_seconds: int = 3600  # push service keeps an undelivered notification this long

    # -- Telegram bot ------------------------------------------------------------
    # Two-way capture + reminder channel: a long-polling background task
    # relays inbound text through /v1/chat/completions (full Jess, tools
    # included) and delivers reminders with inline Done/Snooze buttons.
    # Long-polling = outbound HTTPS only; no webhook, no public ingress.
    # Setup: create a bot with @BotFather, set the token + enable, message
    # the bot once, copy your chat ID from the orchestrator log into
    # TELEGRAM_ALLOWED_CHAT_ID, restart. Updates from any other chat are
    # dropped (ID logged, content never).
    telegram_enabled: bool = False
    telegram_bot_token: str = ""  # from @BotFather
    telegram_allowed_chat_id: str = ""  # your chat ID; comma-separated for several
    telegram_api_base: str = "https://api.telegram.org"
    telegram_self_url: str = "http://127.0.0.1:8888"  # orchestrator base for the chat relay
    telegram_poll_timeout_seconds: int = 50  # getUpdates long-poll window
    telegram_snooze_minutes: int = 10  # snooze button duration
    telegram_history_turns: int = 16  # rolling RAM-only context window (messages)
    # Which F-008 selfcare nudge kinds mirror to Telegram with a one-tap
    # ✓ Done log button. Comma list of medication|meal|water|movement, or
    # "all". Default meds-only: that's the high-stakes nudge; hourly
    # movement/hydration pings would be phone spam.
    telegram_selfcare_nudges: str = "medication"
    # Inbound media. Voice notes → STT (Whisper on Helios) → full Jess; photos →
    # vision model (Saturn, always-on) → full Jess. Each gates on its backend
    # being configured too (stt_url / vision_enabled).
    telegram_voice_enabled: bool = True
    telegram_photo_enabled: bool = True
    # STT lives on Helios, which sleeps most of the time. When a voice note
    # arrives and STT is unreachable, wake Helios and wait for it to boot rather
    # than failing. Set false to fail-fast instead (no power cost).
    telegram_voice_wake_helios: bool = True
    telegram_voice_max_seconds: int = 300  # reject voice notes longer than this
    telegram_stt_ready_timeout_seconds: int = 180  # max wait for STT after a wake (box boots ~2 min)
    # Walkie-talkie: reply to a VOICE note with a spoken voice message (TTS on
    # Helios → Telegram sendVoice), alongside the text. Needs tts_url set; Helios
    # is already awake from the STT step, so no extra wake. Text replies stay text.
    telegram_voice_reply_enabled: bool = True
    telegram_voice_reply_max_chars: int = 1200  # cap the spoken portion (TTS latency/size)

    # -- Light Phone bridge (light_*.py, routes_light.py) -------------------------
    # The "Jess" tool on a Light Phone III talks to /light/v1/* only. That API is
    # the one surface meant to be published off the tailnet (Tailscale Funnel →
    # the light-edge proxy, docs/LIGHT_PHONE.md); it accepts LIGHT_TOKEN and
    # nothing else, and API_TOKEN opens nothing under /light/. Requests that come
    # through the edge proxy (light-edge-net) can reach /light/v1/* and nothing
    # else, whatever token they carry. A new phone also needs the owner's
    # approval (a pairing window opened by scripts/light_pair.py on the host).
    light_enabled: bool = False
    # What LIGHT_ENABLED said before validate_light_config could turn the
    # bridge off, and the validator's fixed reason if it did (not settings: no
    # env var reaches a private attribute). Read them as ``light_requested``
    # (bgw_light_enabled{state="configured"}) and ``light_off_reason``.
    _light_requested: bool = PrivateAttr(default=False)
    _light_off_reason: str = PrivateAttr(default="")
    light_token: str = ""  # ≥ 32 chars, never equal to another secret (secrets.token_urlsafe(32))
    light_previous_token: str = ""  # rotation grace window: old token still accepted while set
    light_edge_subnet: str = "10.213.251.0/29"  # light-edge-net (docker-compose.yml); same .env variable
    light_edge_address: str = "10.213.251.2"  # the orchestrator's fixed address on light-edge-net
    light_pairing_window_seconds: int = 600  # how long POST /api/light/pairing admits a new phone
    # Push wake-ups (UnifiedPush through LightOS). The tool registers its endpoint;
    # only https endpoints on these hosts are ever POSTed to (comma list; ".x" =
    # subdomains of x — prefer exact hosts). Empty = no push: the phone polls.
    light_push_allowed_hosts: str = ""
    light_push_min_interval_seconds: int = 20  # debounce: at most one wake per device per window
    light_push_ttl_seconds: int = 3600  # TTL header (RFC 8030) for the push service
    light_show_text: bool = True  # false = generic banner text (like WEBPUSH_SHOW_TEXT)
    # Chat relay: the phone's message goes through /v1/chat/completions (same Jess
    # as Telegram and the dashboard). Replies that take longer than the sync window
    # (Helios asleep → woken, slow tool turn) arrive later via a push wake.
    light_self_url: str = "http://127.0.0.1:8888"
    light_chat_sync_seconds: int = 20  # how long POST /light/v1/chat waits before answering 202
    light_chat_wake_wait_seconds: int = 300  # max wait for the brain after a wake, then give up
    light_chat_history_turns: int = 12  # rolling RAM-only context window (messages)
    light_chat_max_chars: int = 1000  # longest message the phone may send
    light_shortcuts_path: str = "/app/data/light_shortcuts.yaml"  # HA shortcuts the phone may run
    # Today screen (GET /light/v1/today): the merged calendar (calendar_sources).
    light_today_enabled: bool = True
    # Voice (light_voice.py): the phone uploads a WAV, Jupiter transcribes it
    # (STT on Helios, woken when HELIOS_WAKE_ENABLED), relays the words as a
    # chat turn and speaks the reply (TTS on Jupiter). RAM only, never logged.
    light_voice_enabled: bool = True
    light_voice_max_seconds: int = 30  # longest clip the phone may send (also sizes the body cap)
    light_voice_stt_wait_seconds: int = 240  # wait for STT after waking Helios (cold wake measured ~121 s)
    # What Jess made (light_media.py): the phone views finished pictures and videos
    # (COMFYUI_ENABLED) and plays songs (MUSIC_ENABLED). Files stay on Jupiter;
    # the phone downloads one while it is open and deletes it after.
    light_media_enabled: bool = True
    # Photos from the phone (light_photo.py): one JPEG from its album, held in RAM
    # until the next chat or voice turn sends it to Jess (vision; needs
    # VISION_ENABLED). The body cap is also the edge's exception for POST
    # /light/v1/photos (deploy/light-edge/Caddyfile: 1 MB).
    light_photos_enabled: bool = True
    light_photo_max_bytes: int = 600_000  # 64 KB-1 MB; the phone sends ~150-400 KB
    # Budget tool (routes_light_budget.py): this month's categories, accounts and
    # recent transactions from the Actual sync; adding a purchase also needs
    # ACTUAL_WRITE_ENABLED. Only a pairing registered as the Budget app may call it.
    light_budget_enabled: bool = False
    light_budget_max_cents: int = 500_000  # largest amount the phone may add ($5,000)

    # -- Messages on the Light Phone (Phase 2: messages_store.py, imessage_source.py,
    # jobs_messages.py, routes_light_messages.py; docs/MESSAGES.md) -------------
    # A local store of recent conversations the phone reads and answers through
    # /light/v1/messages/*. Never backed up (a cache: the history stays on the
    # iPhone / Mac); names and bodies encrypted at rest with their own key.
    messages_enabled: bool = False
    messages_db_path: str = "/app/data/messages/messages.db"  # its dir also holds messages.key
    messages_poll_seconds: int = 30  # how often each source is asked what's new
    messages_keep_days: int = 14  # message bodies older than this are deleted nightly
    messages_reply_max_chars: int = 1000  # longest reply the phone may send
    # iMessage via BlueBubbles Server on the Mac mini (Private API off). The URL
    # must be http(s) on a private address (LAN / tailnet), no userinfo: the
    # password travels as a query parameter.
    imessage_enabled: bool = False
    bluebubbles_url: str = ""  # e.g. http://10.0.0.50:1234
    bluebubbles_password: str = ""  # BlueBubbles' server password (≥ 16 of A-Z a-z 0-9 . _ ~ -, no other secret's)
    imessage_backfill_hours: int = 48  # first start reads this much history (marked read)
    # Signal via signal-cli-rest-api (compose service signal-api, profile
    # `signal`), linked to the iPhone as a secondary device (signal_source.py).
    # The API has no auth: the URL must be signal-api's fixed address on
    # signal-net (an IP in SIGNAL_NET_SUBNET, never a name DNS could answer),
    # plain http, no user / path / query. Compose passes both.
    signal_enabled: bool = False
    signal_api_url: str = "http://10.213.252.2:8080"
    signal_net_subnet: str = "10.213.252.0/29"
    signal_number: str = ""  # the linked account's number, E.164 (+15551234567). Personal: never logged
    # WhatsApp via GOWA (compose service whatsapp-api, profile `whatsapp`), linked
    # to the iPhone as a secondary device (whatsapp_source.py). Its API takes
    # basic auth (WHATSAPP_API_PASSWORD, the compose side's APP_BASIC_AUTH); it
    # pushes events to the orchestrator's own address on whatsapp-net
    # (WHATSAPP_HOOK_ADDRESS), signed with WHATSAPP_WEBHOOK_SECRET, and only from
    # its own address (whatsapp_hook.py). URL and addresses: IPs inside
    # WHATSAPP_NET_SUBNET, never names. Compose passes all three.
    whatsapp_enabled: bool = False
    whatsapp_api_url: str = "http://10.213.253.2:3000"
    whatsapp_hook_address: str = "10.213.253.3"
    whatsapp_net_subnet: str = "10.213.253.0/29"
    whatsapp_api_password: str = ""  # ≥ 24 of A-Z a-z 0-9 . _ ~ - ; no other secret's
    whatsapp_webhook_secret: str = ""  # ≥ 32 of A-Z a-z 0-9 . _ ~ - ; no other secret's
    whatsapp_device_id: str = "jess"  # GOWA's slot for the linked account (POST /devices)
    # Set by validate_messages_config: settings that asked for messages but were
    # refused (exported as bgw_messages_config_problems, alert MessagesConfigInvalid).
    messages_config_problems: int = 0

    # -- Voice satellite (ATOM Echo → Jess, no HA voice pipeline) ---------------
    # orchestrator/voice_satellite.py: a forever task connects OUT to each ESPHome
    # voice device's native API (:6053), receives its mic audio after the
    # on-device wake word ("Hey Jess" / "Okay Jess"), runs STT → one Jess voice
    # turn → plays the reply on that room's Google speaker via HA. The devices
    # must be removed from HA's ESPHome integration (one voice subscriber each).
    voice_satellite_enabled: bool = False
    # Several devices: "name@host=speaker,name@host=speaker" (ESPHome node name,
    # device IP, the room's media_player.* reply speaker; at most 8). Write it
    # without spaces: scripts source .env with bash. When set, it lists every
    # device and the single-device HOST/NAME/SPEAKER below are ignored. All
    # devices share the port and API key below.
    voice_satellite_devices: str = ""
    # One device (used when VOICE_SATELLITE_DEVICES is empty):
    voice_satellite_host: str = ""  # device IP (DHCP reservation); mDNS names don't resolve in the container
    voice_satellite_port: int = 6053
    voice_satellite_api_key: str = ""  # the devices' api: encryption: key (base64, 32 bytes) — secret
    voice_satellite_name: str = "atom-echo-jess"  # ESPHome node name; the connection refuses any other device
    # media_player.* the reply plays on — required in single-device mode (replies
    # play even in sleep mode, so they never fall back to another room's speakers)
    voice_satellite_speaker: str = ""
    voice_satellite_helios_timeout_seconds: int = 180  # Helios asleep: max wait after waking it (D5)
    # Long reply starts playing once its first ~8 s are synthesized; the rest
    # streams in while it plays (audio_stream.py). Tested on a Nest Hub Max.
    # false = synthesize the whole reply first (one clip, the old behavior).
    voice_satellite_progressive_tts: bool = True
    # Set by validate_voice_satellite_config, not a setting: skipped
    # VOICE_SATELLITE_DEVICES entries + 1 if the feature was asked for but
    # disabled — exported as bgw_satellite_config_problems (alert
    # VoiceSatelliteConfigInvalid), since a skipped device has no other signal.
    voice_satellite_config_problems: int = 0
    # Voice match (orchestrator/voice_match.py): on the devices listed here
    # (comma-separated node names from the device list, no spaces — scripts
    # source .env with bash; empty = off), a question is answered only if it
    # is in an enrolled voice — filters TV and game audio that false-wakes the
    # mic. Not a security control. Fails open (model or voiceprints missing →
    # turns go ahead unchecked, alert VoiceMatchFailing). Cosine-similarity
    # threshold, 0-1: measured owner 0.4-0.8, TV ≤ 0.3. Model + voiceprints
    # live on the data volume in a directory named voice_match (left out of
    # the nightly backup: biometric; re-enroll after a restore).
    voice_match_devices: str = ""
    voice_match_threshold: float = 0.35
    voice_match_model_path: str = "/app/data/voice_match/voxceleb_resnet34_LM.onnx"
    voice_match_voiceprints_path: str = "/app/data/voice_match/voiceprints.json"

    # -- Paperless bridge (F-012) ----------------------------------------------
    # Hands files off to Paperless-ngx for OCR + auto-tagging. Doesn't
    # mirror state — Paperless owns its files and metadata. document_vault
    # is untouched (it stays the home for typed/pasted text notes).
    paperless_enabled: bool = False
    paperless_url: str = ""  # e.g. http://paperless.example.tld:8777
    paperless_api_token: str = ""
    paperless_inbox_path: str = "/app/data/paperless_inbox"
    paperless_default_tags: str = ""  # comma-separated, optional
    paperless_upload_timeout_seconds: int = 30

    # -- Grist spreadsheet (spreadsheet tool) --------------------------------------
    # Self-hosted Grist on Jupiter (grist/docker-compose.yml). Default off.
    grist_enabled: bool = False
    grist_url: str = ""  # e.g. http://grist:8484 (container name over grist-net)
    # API key of the least-privilege "jess" Grist user (Editor on the allow-listed
    # docs only — never the owner's key). See docs/SPREADSHEETS.md.
    grist_api_key: str = ""
    # Allow-list: "nickname=docId,..." — the only docs Jess can open.
    grist_docs: str = ""

    # -- Spreadsheet files (sheet_files.py, `sheet_files` tool) --------------------
    # The folder LibreOffice saves into (libreoffice/docker-compose.yml), mounted
    # read-only. Jess only reads it. Default off. docs/LIBREOFFICE.md.
    sheet_files_enabled: bool = False
    sheet_files_dir: str = "/app/sheet_files"

    # -- Research helper (research_helper.py, `look_it_up` tool) ------------------
    # Jess asks a sandboxed helper (own tool loop, no personal context) to look
    # things up in current docs / the web. Default off.
    research_helper_enabled: bool = False
    # Optional Context7 key (ctx7sk…) for the library_docs source; works
    # without one at a low rate limit.
    research_context7_api_key: str = ""

    # -- Pictures + short videos (media_maker.py, `make_media` tool) ---------------
    # ComfyUI on another box draws them from fixed graphs; the model fills in only
    # the prompt, shape and length. Default off. docs/PICTURES_AND_VIDEOS.md.
    comfyui_enabled: bool = False
    # Server root. Live: http://10.0.0.195:8188 (Helios GPU1; its unit admits only
    # Jupiter, tts/comfyui-helios.service). Rollback / other installs:
    # https://<box>.<tailnet>.ts.net:8188 via Tailscale Serve. ComfyUI has no login.
    # On MODEL_URL's host with HELIOS_WAKE_ENABLED, make_media wakes Helios first.
    comfyui_url: str = ""
    # Optional: connect to this IP instead of resolving the URL's host name
    # (containers can't resolve Tailscale MagicDNS names). TLS still checks the
    # certificate against the URL's host name.
    comfyui_connect_ip: str = ""
    # Picture graph = Qwen-Image 2.1 family; this is the diffusion model file in
    # ComfyUI's models/diffusion_models. Empty = no pictures.
    comfyui_picture_model: str = ""
    # Optional LoRA in models/loras, applied to every picture at this strength.
    comfyui_picture_lora: str = ""
    comfyui_picture_lora_strength: float = 1.0
    # Before a picture is queued, the brain rewrites its short prompt into the long
    # paragraph Qwen-Image 2.1 draws best from (media_prompt.py; best effort, one
    # extra brain call of a few seconds). False sends the brain's prompt as is.
    comfyui_prompt_rewrite: bool = True
    # Video graph = Wan 2.2 TI2V 5B (Comfy-Org repackaged files). Empty = no videos.
    comfyui_video_model: str = "wan2.2_ti2v_5B_fp16.safetensors"
    # Jobs waiting at once; one more is refused with "wait for the others".
    comfyui_max_pending: int = 3
    # Finished files, served to the dashboard by /api/media/{id}; pruned after
    # comfyui_keep_days. The inbox card is gone after 24 h and nothing else
    # shows a file, so a week is plenty (Save keeps one on the phone).
    comfyui_media_dir: str = "/app/data/generated_media"
    comfyui_keep_days: int = 7

    # -- Songs (music_maker.py, `make_music` tool) --------------------------------
    # ACE-Step 1.5 on another box makes them through the REST API built into its
    # web UI; Jess writes the style + lyrics. Default off. docs/MUSIC.md.
    music_enabled: bool = False
    # e.g. https://<box>.<tailnet>.ts.net:7860 (tailnet only, via Tailscale Serve)
    music_url: str = ""
    # Optional: connect to this IP instead of resolving the URL's host name
    # (containers can't resolve MagicDNS). TLS still checks the URL's host name.
    music_connect_ip: str = ""
    # ACE-Step's --api-key (the box's /etc/acestep.env); sent to MUSIC_URL only.
    music_api_key: str = ""
    # Songs being made at once; one more is refused with "wait for the others".
    music_max_pending: int = 2
    # Finished songs, served to the dashboard by /api/music/{id}; pruned after
    # music_keep_days (the inbox card clears after a day; Save keeps one).
    music_dir: str = "/app/data/generated_music"
    music_keep_days: int = 7

    # -- Coder box gate (coder_gate.py, docs/internal/CODER_PLAN.md) --------------
    # Model access for sandboxed Qwen Code boxes on coder-net. Off = the gate's
    # routes answer 404; the coder-net guard in BearerAuthMiddleware stays on.
    coder_enabled: bool = False
    # coder-net layout. docker-compose.yml reads the same .env variables
    # (CODER_SUBNET, CODER_GATE_ADDRESS, CODER_BOX_RANGE), so the two can't drift.
    # Requests from the subnet or to the gate address may reach only
    # /api/coder/v1/*; the gate serves only requests that are both.
    coder_subnet: str = "10.213.250.0/24"
    coder_gate_address: str = "10.213.250.2"  # the orchestrator's fixed address on coder-net
    coder_box_range: str = "10.213.250.128/25"  # where boxes get addresses; must exclude the gate
    coder_max_tokens_per_request: int = 4096  # clamp on each request's max_tokens
    coder_session_hours: float = 4.0  # lifetime of a jess-coder session token
    coder_session_max_requests: int = 2000  # per session token
    coder_session_max_tokens: int = 30_000_000  # prompt + completion, per session token
    # A coder request starts only after chat has been quiet this long, and
    # waits at most coder_max_wait_seconds for that before answering 429.
    coder_idle_seconds: float = 20.0
    coder_max_wait_seconds: float = 90.0

    # -- ntfy feedback loop (F-011) ---------------------------------------------
    # Third delivery channel for reminders (alongside TTS + HA Companion push).
    # Includes HMAC-signed Done/Snooze action buttons that POST back to the
    # orchestrator, closing the ack loop and firing the selfcare bridge.
    ntfy_enabled: bool = False
    ntfy_url: str = ""  # e.g. http://ntfy.example.tld:8889
    ntfy_topic: str = "jess-reminders"
    ntfy_default_priority: int = 3  # 1..5
    ntfy_callback_base_url: str = ""  # e.g. https://jess.example.tld
    ntfy_hmac_secret: str = ""  # required when ntfy_enabled; signs callback URLs
    ntfy_ack_exp_seconds: int = 1800  # signature validity window
    ntfy_max_snooze_count: int = 5  # guardrail against indefinite snooze loops
    # After a successful Done/Snooze button tap, push a low-priority
    # confirmation ntfy message so the user sees visible feedback
    # ("✓ Logged" / "💤 Snoozed until 3:15 PM"). iOS `UNNotificationAction`
    # can't mutate buttons post-tap, so this side-channel is the closest
    # substitute for "button turns into a checkmark."
    ntfy_confirm_enabled: bool = False

    # -- Training corpus drain ---------------------------------------------------
    # Nightly job that appends user/assistant turns from state_store and
    # Claude Code sessions to append-only monthly JSONL files. See
    # orchestrator/jobs_training_corpus.py.
    training_corpus_dir: str = "/app/data/training_corpus"
    training_corpus_state_db: str = "/app/data/brain_state.db"
    # Empty = <CLAUDE_PROJECTS_PATH>/-home-labadmin-gateway-nerves (the Claude
    # Code slug of the live checkout). Set explicitly for other install paths.
    training_corpus_cc_dir: str = ""

    # -- Self-audit (F-014) ------------------------------------------------------
    # Daily 7am job that queries Loki for the last 24h of error/warn logs across
    # all Helios services, asks Jess to diagnose each cluster, and pushes a
    # one-line digest via Pushover. Read-only by design — Jess emits text, the
    # orchestrator never executes her suggestions. Full report saved under
    # SELF_AUDIT_OUTPUT_DIR for the user to review and discuss with Claude Code.
    self_audit_enabled: bool = False
    self_audit_hour_utc: int = 7
    self_audit_lookback_hours: int = 24
    self_audit_loki_url: str = ""  # required when self_audit_enabled; e.g. http://loki.example.tld:3100
    self_audit_prom_url: str = ""  # optional, not read yet (planned weekly review); Jupiter Prometheus is loopback-only, so a container needs a network path to it first
    self_audit_max_clusters: int = 30
    self_audit_output_dir: str = "/app/data/self_audits"
    self_audit_llm_timeout_sec: int = 120
    # Lines sampled per Loki source group (orchestrator | jupiter_other |
    # helios | ups); a group that hits it is reported as truncated.
    self_audit_loki_limit_per_group: int = 1500
    # Read-only investigator (self-monitoring step 2): the brain gets
    # list_dir/read_file/grep/loki_query tools over the read-only repo mount
    # instead of one no-tools call. Needs Helios awake; never wakes it.
    self_audit_investigate: bool = False
    self_audit_repo_path: str = "/opt/gateway_mvp"
    self_audit_investigate_max_rounds: int = 12
    self_audit_investigate_max_tool_calls: int = 30
    self_audit_investigate_max_seconds: int = 600
    # Run the investigator on Claude instead of the local brain (repo + logs
    # only, no personal content). Empty key = local brain, as before. A month
    # past SELF_AUDIT_CLAUDE_MONTHLY_USD (estimated from token usage) goes back
    # to the local brain until the 1st. Derived: self_audit_claude_enabled.
    self_audit_claude_api_key: str = ""
    self_audit_claude_model: str = "claude-opus-5-5"
    self_audit_claude_effort: str = "medium"  # low | medium | high | xhigh | max
    self_audit_claude_monthly_usd: float = 40.0  # 0 = Claude off
    self_audit_claude_enabled: bool = False  # derived; setting it in .env does nothing
    # Alertmanager -> POST /api/self_audit/alert. This token is accepted ONLY
    # on that path (Alertmanager never holds API_TOKEN). Empty = the route
    # only accepts API_TOKEN.
    self_audit_webhook_token: str = ""
    self_audit_alert_lookback_hours: int = 3

    # -- Deploy drift (jobs_deploy_drift.py) -------------------------------------
    # Which commit the CI deploy job last shipped (its .last-deployed-sha marker,
    # read through the read-only repo mount) vs. the newest commit on main whose
    # CI passed, from the GitHub REST API. Feeds the DeployDrift alert.
    # "owner/name" of the repo the CI deploys from; empty = check off.
    deploy_drift_repo: str = ""
    deploy_marker_path: str = "/opt/gateway_mvp/.last-deployed-sha"
    # Optional. Unauthenticated works for a public repo (60 requests/h per
    # public IP, shared with the LAN; the check uses ~6/h, up to ~42/h during
    # bursts of pushes). A fine-grained token with public-repo read-only access
    # and no permissions raises that to 5000/h. Only ever sent to api.github.com.
    deploy_drift_github_token: str = ""

    # ---- Computed properties ---------------------------------------------------

    @property
    def alert_tiers(self) -> List[int]:
        """Parse comma-separated alert tiers into a list of ints."""
        try:
            return [int(x) for x in self.calendar_alert_tiers.split(",")]
        except ValueError:
            return [60, 30, 15, 5]

    @property
    def light_requested(self) -> bool:
        """LIGHT_ENABLED as configured, even if validate_light_config (or the
        startup checks in light_auth.start_bridge) then turned the bridge off.
        ``light_enabled`` is whether it actually serves."""
        return self._light_requested

    @property
    def light_off_reason(self) -> str:
        """Why validate_light_config turned the bridge off: one of its fixed
        reason strings (names a setting, never a value), or "" if it didn't."""
        return self._light_off_reason

    @property
    def pihole_url_list(self) -> List[str]:
        """Parse comma-separated Pi-hole URLs into a list."""
        if not self.pihole_urls:
            return []
        return [u.strip() for u in self.pihole_urls.split(",") if u.strip()]

    @field_validator("calendar_poll_interval", "travel_time_buffer")
    @classmethod
    def validate_positive_int(cls, v: int) -> int:
        if v < 1:
            return 1
        return v

    @field_validator(
        "api_token",
        "ha_token",
        "paperless_api_token",
        "grist_api_key",
        "model_api_key",
        "fallback_model_api_key",
        "tts_api_key",
        "research_context7_api_key",
    )
    @classmethod
    def strip_header_secret(cls, v: str, info: ValidationInfo) -> str:
        # These go into a request header. A stray space, CR or newline from
        # `.env` makes httpx raise "Illegal header value b'Bearer <the whole
        # token> '", and that text can reach a log or a tool result. A control
        # character left inside the value would fail every request the same
        # way (escaped, so redaction can't match it): drop the value instead
        # and name the variable. Passwords are left alone: their whitespace
        # may be intentional.
        v = (v or "").strip()
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in v):
            import logging

            env_var = (info.field_name or "?").upper()
            logging.getLogger(__name__).error("[CONFIG] %s contains a control character; ignoring it.", env_var)
            return ""
        return v

    @field_validator("ha_intent_gate", "tool_intent_gate")
    @classmethod
    def validate_intent_gate_mode(cls, v: str) -> str:
        # Anything unrecognised enforces: a typo must not switch a safety gate off.
        v = (v or "").strip().lower()
        return v if v in ("enforce", "shadow", "off") else "enforce"

    @field_validator("ntfy_default_priority")
    @classmethod
    def validate_ntfy_priority(cls, v: int) -> int:
        if v < 1:
            return 1
        if v > 5:
            return 5
        return v

    @model_validator(mode="after")
    def validate_pushover_config(self) -> "Settings":
        """Auto-disable F-013 Pushover bridge on missing creds. Log + disable,
        never raise — optional feature must not block startup.
        """
        if self.pushover_enabled and (len(self.pushover_user_key) < 8 or len(self.pushover_app_token) < 8):
            import logging

            logging.getLogger(__name__).error(
                "[CONFIG] PUSHOVER_ENABLED=true but PUSHOVER_USER_KEY or "
                "PUSHOVER_APP_TOKEN is missing/short; disabling Pushover. "
                "Set both (30-char alphanum each) in .env to re-enable."
            )
            object.__setattr__(self, "pushover_enabled", False)
        if self.pushover_default_priority < -2:
            object.__setattr__(self, "pushover_default_priority", -2)
        elif self.pushover_default_priority > 2:
            object.__setattr__(self, "pushover_default_priority", 2)
        return self

    @model_validator(mode="after")
    def validate_webpush_config(self) -> "Settings":
        """Auto-disable Web Push without a valid VAPID subject. Log + disable,
        never raise — optional feature must not block startup."""
        subject = self.webpush_subject.strip()
        if self.webpush_enabled and not (
            (subject.startswith("mailto:") and "@" in subject) or subject.startswith("https://")
        ):
            import logging

            logging.getLogger(__name__).error(
                "[CONFIG] WEBPUSH_ENABLED=true but WEBPUSH_SUBJECT is not a mailto: or https:// "
                "URL; disabling Web Push."
            )
            object.__setattr__(self, "webpush_enabled", False)
        if self.webpush_ttl_seconds < 60:
            object.__setattr__(self, "webpush_ttl_seconds", 60)
        return self

    @model_validator(mode="after")
    def validate_telegram_config(self) -> "Settings":
        """Auto-disable the Telegram bot on a missing token. Log + disable,
        never raise — optional feature must not block startup.

        An empty TELEGRAM_ALLOWED_CHAT_ID is deliberately allowed: the setup
        flow is to start the bot without it, message the bot once, and copy
        your chat ID out of the orchestrator log. Until it's set, every
        update is dropped and reminder delivery skips the channel.
        """
        if self.telegram_enabled and len(self.telegram_bot_token) < 20:
            import logging

            logging.getLogger(__name__).error(
                "[CONFIG] TELEGRAM_ENABLED=true but TELEGRAM_BOT_TOKEN is "
                "missing/short; disabling Telegram. Get a token from "
                "@BotFather and set it in .env to re-enable."
            )
            object.__setattr__(self, "telegram_enabled", False)
        if self.telegram_snooze_minutes < 1:
            object.__setattr__(self, "telegram_snooze_minutes", 1)
        elif self.telegram_snooze_minutes > 120:
            object.__setattr__(self, "telegram_snooze_minutes", 120)
        return self

    @model_validator(mode="after")
    def validate_light_config(self) -> "Settings":
        """Auto-disable the Light Phone bridge on an unsafe config. Log + disable,
        never raise (optional-feature pattern).

        /light/v1 is meant to be reachable from the internet, so a short token,
        a token shared with another secret (one leak would then open that
        surface too) or an edge network that doesn't parse (the "edge requests
        reach /light/v1 only" guard needs it) turns the whole bridge off.
        """
        import ipaddress
        import logging
        import re
        from urllib.parse import urlsplit

        log = logging.getLogger(__name__)
        # Before any turn-off below: LightBridgeOff compares this with the
        # bridge's real state (bgw_light_enabled, set in light_auth.start_bridge).
        self._light_requested = self.light_enabled
        if self.light_enabled:
            reason = None
            tokens = [t for t in (self.light_token, self.light_previous_token) if t]
            # Every other secret-looking setting (same naming rule as redaction).
            secret_name = re.compile(r"(token|secret|password|api_key|_key)$")
            others = {
                value
                for name in type(self).model_fields
                if secret_name.search(name) and not name.startswith("light_")
                for value in [getattr(self, name, "")]
                if isinstance(value, str) and value
            }
            self_url = urlsplit(self.light_self_url)
            if len(self.light_token) < 32:
                reason = "LIGHT_TOKEN is missing or shorter than 32 characters"
            elif any(len(t) < 32 for t in tokens):
                reason = "LIGHT_PREVIOUS_TOKEN is shorter than 32 characters"
            elif others & set(tokens):
                reason = "LIGHT_TOKEN / LIGHT_PREVIOUS_TOKEN must not equal another secret (API_TOKEN, …)"
            elif self_url.scheme != "http" or self_url.hostname not in ("127.0.0.1", "localhost", "::1"):
                # The chat relay sends API_TOKEN there: loopback only.
                reason = "LIGHT_SELF_URL must be http://127.0.0.1:<port> (the relay carries API_TOKEN)"
            else:
                try:
                    net = ipaddress.IPv4Network(self.light_edge_subnet)
                    if net.prefixlen < 16:
                        reason = "LIGHT_EDGE_SUBNET is wider than /16"
                    elif ipaddress.IPv4Address(self.light_edge_address) not in net:
                        reason = "LIGHT_EDGE_ADDRESS is not inside LIGHT_EDGE_SUBNET"
                except ValueError:
                    reason = "LIGHT_EDGE_SUBNET / LIGHT_EDGE_ADDRESS is not valid IPv4"
            if reason:
                # "bridge OFF", like light_auth's two: one grep finds all three causes.
                # This runs while the settings load, before JSON logging is set up,
                # so the line reaches docker logs as bare text with no level (Loki's
                # level filters and the self-audit miss it): start_bridge logs the
                # reason again through the JSON handler.
                log.error(f"[CONFIG] LIGHT_ENABLED=true but {reason}; Light Phone bridge OFF.")
                self._light_off_reason = reason
                object.__setattr__(self, "light_enabled", False)
        clamps = {
            "light_pairing_window_seconds": (60, 3600),
            "light_push_min_interval_seconds": (5, 3600),
            "light_push_ttl_seconds": (60, 86400),
            "light_chat_sync_seconds": (1, 25),
            "light_chat_wake_wait_seconds": (30, 900),
            "light_chat_history_turns": (2, 40),
            "light_chat_max_chars": (100, 4000),
            "light_voice_max_seconds": (3, 30),
            "light_voice_stt_wait_seconds": (10, 600),
            # The edge lets at most 1 MB through for POST /light/v1/photos.
            "light_photo_max_bytes": (64 * 1024, 1_000_000),
            "light_budget_max_cents": (100, 10_000_000),
        }
        for field, (lo, hi) in clamps.items():
            value = getattr(self, field)
            if value < lo or value > hi:
                object.__setattr__(self, field, min(max(value, lo), hi))
        return self

    @model_validator(mode="after")
    def validate_messages_config(self) -> "Settings":
        """Turn iMessage (or the whole message store) off on an unsafe config.
        Log + disable, never raise (optional-feature pattern); each refusal
        counts in ``messages_config_problems``.

        BlueBubbles takes its password as a URL query parameter, so the URL must
        be http(s) on an address in ``_MESSAGES_NETWORKS`` (LAN, the tailnet,
        IPv6 ULA): a typo can't send it off the LAN, and a hostname is refused
        too (DNS could point it anywhere). The password must be long, need no
        URL encoding (so the log scrub matches it as sent), and not equal
        another secret. The store must sit in its own ``messages`` directory:
        backups skip that directory by name, and the store makes it 0700.
        """
        import ipaddress
        import logging
        import os
        import re
        from urllib.parse import urlsplit

        log = logging.getLogger(__name__)
        object.__setattr__(self, "messages_config_problems", 0)
        clamps = {
            "messages_poll_seconds": (15, 300),
            "messages_keep_days": (1, 30),
            "messages_reply_max_chars": (100, 2000),
            "imessage_backfill_hours": (0, 168),
        }
        for field, (lo, hi) in clamps.items():
            value = getattr(self, field)
            if value < lo or value > hi:
                object.__setattr__(self, field, min(max(value, lo), hi))

        def refuse(flag: str, why: str) -> None:
            log.error(f"[CONFIG] {flag.upper()}=true but {why}; {flag.split('_')[0]} OFF.")
            object.__setattr__(self, flag, False)
            if self.messages_enabled or flag == "messages_enabled":  # only a problem if messages were asked for
                object.__setattr__(self, "messages_config_problems", self.messages_config_problems + 1)

        db_path = self.messages_db_path
        if self.messages_enabled and (
            not os.path.isabs(db_path) or os.path.basename(os.path.dirname(os.path.normpath(db_path))) != "messages"
        ):
            refuse("messages_enabled", "MESSAGES_DB_PATH must be an absolute path inside a directory named messages")
        if self.signal_enabled:
            self._validate_signal_config(refuse)
        if self.whatsapp_enabled:
            self._validate_whatsapp_config(refuse)
        if not self.imessage_enabled:
            return self
        if not self.messages_enabled:
            log.warning("[CONFIG] IMESSAGE_ENABLED=true does nothing while MESSAGES_ENABLED is off.")
        reason = None
        secret_name = re.compile(r"(token|secret|password|api_key|_key)$")
        others = {
            value
            for name in type(self).model_fields
            if secret_name.search(name) and name != "bluebubbles_password"
            for value in [getattr(self, name, "")]
            if isinstance(value, str) and value
        }
        try:
            url = urlsplit(self.bluebubbles_url)
            host = url.hostname or ""
            port_ok = url.port is None or 0 < url.port < 65536
        except ValueError:
            url, host, port_ok = None, "", False
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        allowed = address is not None and any(
            address.version == net.version and address in net for net in _MESSAGES_NETWORKS
        )
        if url is None or url.scheme not in ("http", "https") or not port_ok:
            reason = "BLUEBUBBLES_URL must be http(s)://<private IP>:<port>"
        elif url.username or url.password or "@" in url.netloc:
            reason = "BLUEBUBBLES_URL must not carry a user or password"
        elif not allowed:
            reason = "BLUEBUBBLES_URL must use a LAN or tailnet IP address (10/8, 172.16/12, 192.168/16, 100.64/10, fc00::/7), not a hostname"
        elif url.query or url.fragment or url.path not in ("", "/"):
            reason = "BLUEBUBBLES_URL must be just scheme://address:port"
        elif not re.fullmatch(r"[A-Za-z0-9._~-]{16,}", self.bluebubbles_password):
            reason = "BLUEBUBBLES_PASSWORD must be at least 16 characters of A-Z a-z 0-9 . _ ~ -"
        elif self.bluebubbles_password in others:
            reason = "BLUEBUBBLES_PASSWORD must not equal another secret"
        if reason:
            refuse("imessage_enabled", reason)
        return self

    def _validate_signal_config(self, refuse: Callable[[str, str], None]) -> None:
        """Signal's half of ``validate_messages_config``. signal-cli-rest-api has
        no authentication and gets message text and the owner's number, so its
        URL must be signal-api's fixed address on signal-net: an IP inside
        ``SIGNAL_NET_SUBNET`` (a name would let any DNS answer stand in, e.g. a
        LAN device called signal-api via a search domain; a LAN IP would invite
        publishing the API), plain http, nothing but scheme, host and port. The
        number is the linked account's (E.164); it is never logged, nor echoed
        in the refusal."""
        import ipaddress
        import logging
        import re
        from urllib.parse import urlsplit

        if not self.messages_enabled:
            logging.getLogger(__name__).warning(
                "[CONFIG] SIGNAL_ENABLED=true does nothing while MESSAGES_ENABLED is off."
            )
        reason = None
        try:
            url = urlsplit(self.signal_api_url)
            host = url.hostname or ""
            port_ok = url.port is None or 0 < url.port < 65536
        except ValueError:
            url, host, port_ok = None, "", False
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        try:
            subnet = ipaddress.ip_network(self.signal_net_subnet)
        except ValueError:
            subnet = None
        ip_ok = (
            address is not None
            and subnet is not None
            and address.version == subnet.version
            and address in subnet
            and any(address in net for net in _MESSAGES_NETWORKS if net.version == address.version)
        )
        if url is None or url.scheme != "http" or not port_ok:
            reason = "SIGNAL_API_URL must be http://<signal-api's address on signal-net>:<port>"
        elif url.username or url.password or "@" in url.netloc:
            reason = "SIGNAL_API_URL must not carry a user or password"
        elif not ip_ok:
            reason = "SIGNAL_API_URL must be signal-api's IP inside SIGNAL_NET_SUBNET (a private range), not a name"
        elif url.query or url.fragment or url.path not in ("", "/"):
            reason = "SIGNAL_API_URL must be just http://host:port"
        elif not re.fullmatch(r"\+[1-9][0-9]{6,14}", self.signal_number):
            reason = "SIGNAL_NUMBER must be the linked account's number in E.164 form (+ and 7-15 digits)"
        if reason:
            refuse("signal_enabled", reason)

    def _validate_whatsapp_config(self, refuse: Callable[[str, str], None]) -> None:
        """WhatsApp's half of ``validate_messages_config``. GOWA gets message text
        and can send as the owner, so: its URL is whatsapp-api's fixed address
        on whatsapp-net (an IP inside ``WHATSAPP_NET_SUBNET``, never a name),
        plain http, nothing but scheme, host and port; the hook address (where
        its webhook arrives) is another IP in that subnet; the API password and
        the webhook secret are long, URL- and header-safe, distinct from each
        other and from every other secret. Neither secret is ever echoed."""
        import ipaddress
        import logging
        import re
        from urllib.parse import urlsplit

        if not self.messages_enabled:
            logging.getLogger(__name__).warning(
                "[CONFIG] WHATSAPP_ENABLED=true does nothing while MESSAGES_ENABLED is off."
            )
        secret_name = re.compile(r"(token|secret|password|api_key|_key)$")
        mine = ("whatsapp_api_password", "whatsapp_webhook_secret")
        others = {
            value
            for name in type(self).model_fields
            if secret_name.search(name) and name not in mine
            for value in [getattr(self, name, "")]
            if isinstance(value, str) and value
        }

        def private_ip(value: str) -> "ipaddress.IPv4Address | ipaddress.IPv6Address | None":
            try:
                address = ipaddress.ip_address(value)
            except ValueError:
                return None
            ok = address.version == 4 and any(address in net for net in _MESSAGES_NETWORKS if net.version == 4)
            return address if ok else None

        reason = None
        try:
            url = urlsplit(self.whatsapp_api_url)
            host = url.hostname or ""
            port_ok = url.port is None or 0 < url.port < 65536
        except ValueError:
            url, host, port_ok = None, "", False
        try:
            subnet = ipaddress.ip_network(self.whatsapp_net_subnet)
        except ValueError:
            subnet = None
        api_ip, hook_ip = private_ip(host), private_ip(self.whatsapp_hook_address)
        in_subnet = subnet is not None and subnet.version == 4
        if url is None or url.scheme != "http" or not port_ok:
            reason = "WHATSAPP_API_URL must be http://<whatsapp-api's address on whatsapp-net>:<port>"
        elif url.username or url.password or "@" in url.netloc:
            reason = "WHATSAPP_API_URL must not carry a user or password"
        elif url.query or url.fragment or url.path not in ("", "/"):
            reason = "WHATSAPP_API_URL must be just http://host:port"
        elif not (api_ip is not None and in_subnet and api_ip in subnet):
            reason = (
                "WHATSAPP_API_URL must be whatsapp-api's IP inside WHATSAPP_NET_SUBNET (a private range), not a name"
            )
        elif not (hook_ip is not None and in_subnet and hook_ip in subnet and hook_ip != api_ip):
            reason = "WHATSAPP_HOOK_ADDRESS must be the orchestrator's own IP inside WHATSAPP_NET_SUBNET"
        elif not re.fullmatch(r"[A-Za-z0-9._~-]{24,}", self.whatsapp_api_password):
            reason = "WHATSAPP_API_PASSWORD must be at least 24 characters of A-Z a-z 0-9 . _ ~ -"
        elif not re.fullmatch(r"[A-Za-z0-9._~-]{32,}", self.whatsapp_webhook_secret):
            reason = "WHATSAPP_WEBHOOK_SECRET must be at least 32 characters of A-Z a-z 0-9 . _ ~ -"
        elif self.whatsapp_api_password == self.whatsapp_webhook_secret:
            reason = "WHATSAPP_API_PASSWORD and WHATSAPP_WEBHOOK_SECRET must differ"
        elif self.whatsapp_api_password in others or self.whatsapp_webhook_secret in others:
            reason = "WHATSAPP_API_PASSWORD and WHATSAPP_WEBHOOK_SECRET must not equal another secret"
        elif not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", self.whatsapp_device_id):
            reason = "WHATSAPP_DEVICE_ID must be a short lowercase id"
        if reason:
            refuse("whatsapp_enabled", reason)

    @model_validator(mode="after")
    def validate_voice_satellite_config(self) -> "Settings":
        """Auto-disable the voice satellite on an incomplete or malformed config.

        Logs and never raises (optional-feature pattern). The host must be an IP
        address (a .local name would make aioesphomeapi open mDNS sockets in the
        container), the key must decode to the 32-byte noise PSK ESPHome uses
        (an empty key would mean an UNENCRYPTED connection), and the node name +
        speaker must be plain ids (the speaker is interpolated into an HA path).
        A room speaker is required: replies play even in sleep mode, so they
        must never fall back to another room's speakers.

        With VOICE_SATELLITE_DEVICES set, a malformed entry is skipped with an
        ERROR (the other rooms keep working); no valid entry at all disables
        the feature, like a bad single-device config.
        """
        import logging

        log = logging.getLogger(__name__)
        speaker = self.voice_satellite_speaker.strip()
        object.__setattr__(self, "voice_satellite_speaker", speaker)
        clamped = max(0, min(600, self.voice_satellite_helios_timeout_seconds))
        object.__setattr__(self, "voice_satellite_helios_timeout_seconds", clamped)
        object.__setattr__(self, "voice_satellite_config_problems", 0)
        # Before the enabled check: the enrollment CLI (`score`) uses the
        # threshold while the bridge is off. A problem only counts when voice
        # match is asked for.
        if not (0.0 < self.voice_match_threshold < 1.0):
            log.error("[CONFIG] VOICE_MATCH_THRESHOLD must be a number between 0 and 1; using 0.35.")
            object.__setattr__(self, "voice_match_threshold", 0.35)
            if _split_names(self.voice_match_devices):
                object.__setattr__(self, "voice_satellite_config_problems", 1)
        if not self.voice_satellite_enabled:
            return self

        problem = ""
        host = self.voice_satellite_host.strip()
        if self.voice_satellite_devices.strip():
            devices, skipped = parse_voice_satellite_devices(self.voice_satellite_devices)
            object.__setattr__(
                self, "voice_satellite_config_problems", self.voice_satellite_config_problems + len(skipped)
            )
            for entry_problem in skipped:
                log.error("[CONFIG] VOICE_SATELLITE_DEVICES %s; that device is skipped.", entry_problem)
            if not devices:
                problem = "VOICE_SATELLITE_DEVICES has no valid name@host=speaker entry"
            elif host or speaker:
                log.warning(
                    "[CONFIG] VOICE_SATELLITE_DEVICES is set, so VOICE_SATELLITE_HOST/NAME/SPEAKER are ignored."
                )
        elif _ip_or_none(host) is None:
            problem = "VOICE_SATELLITE_HOST is missing or not an IP address"
        elif not _SAT_NAME_RE.fullmatch(self.voice_satellite_name):
            problem = "VOICE_SATELLITE_NAME is not an ESPHome node name"
        elif not _SAT_SPEAKER_RE.fullmatch(speaker):
            problem = "VOICE_SATELLITE_SPEAKER is missing or not a media_player entity id"
        if not problem:  # checks shared by every device
            if not 1 <= self.voice_satellite_port <= 65535:
                problem = "VOICE_SATELLITE_PORT is out of range"
            elif not voice_satellite_key_ok(self.voice_satellite_api_key):
                problem = "VOICE_SATELLITE_API_KEY is missing or not a base64 32-byte key"
            elif not (self.stt_url and self.tts_url and self.ha_url and self.ha_token):
                problem = "STT_URL, TTS_URL, HA_URL and HA_TOKEN are not all set"
        if problem:
            log.error("[CONFIG] VOICE_SATELLITE_ENABLED=true but %s; disabling the voice satellite.", problem)
            object.__setattr__(self, "voice_satellite_enabled", False)
            object.__setattr__(self, "voice_satellite_config_problems", self.voice_satellite_config_problems + 1)
            return self
        object.__setattr__(self, "voice_satellite_host", host)
        # Voice match: a name that isn't a configured device would silently leave
        # that room unfiltered, so it counts as a config problem (alerted).
        known = {d.name for d in self.voice_satellites()}
        for i, name in enumerate(_split_names(self.voice_match_devices), start=1):
            if name not in known:
                log.error("[CONFIG] VOICE_MATCH_DEVICES entry %d is not a configured device; it is ignored.", i)
                object.__setattr__(self, "voice_satellite_config_problems", self.voice_satellite_config_problems + 1)
        # The backup leaves out directories named voice_match; voiceprints (and the
        # enrollment clips next to them) anywhere else would go off-box.
        if self.voice_match_device_set() and (
            os.path.basename(os.path.dirname(os.path.abspath(self.voice_match_voiceprints_path))) != "voice_match"
        ):
            log.error(
                "[CONFIG] VOICE_MATCH_VOICEPRINTS_PATH must be in a directory named voice_match "
                "(kept out of the backup); voice match stays off until it is."
            )
            object.__setattr__(self, "voice_match_devices", "")
            object.__setattr__(self, "voice_satellite_config_problems", self.voice_satellite_config_problems + 1)
        return self

    @field_validator("voice_match_threshold", mode="before")
    @classmethod
    def _voice_match_threshold_parse(cls, v):
        """A non-number value must not fail startup (optional-feature config
        logs, never raises): it becomes -1, which the range check in
        validate_voice_satellite_config logs, resets to 0.35 and counts (when
        voice match is on). Empty = unset = the default."""
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return v
        text = "" if v is None else str(v).strip()
        if not text:
            return 0.35
        try:
            return float(text)
        except ValueError:
            return -1.0

    @field_validator("light_media_enabled", "light_photos_enabled", mode="before")
    @classmethod
    def _light_switch_parse(cls, v, info):
        """They decide what crosses Funnel: a typo (`LIGHT_MEDIA_ENABLED=flase`)
        reads as off, with an ERROR line, and never stops the orchestrator.
        Empty = unset = on (the default)."""
        if isinstance(v, bool) or v is None:
            return True if v is None else v
        text = str(v).strip().lower()
        if text in ("", "1", "true", "yes", "on"):
            return True
        if text not in ("0", "false", "no", "off"):
            import logging

            logging.getLogger(__name__).error(
                "[CONFIG] %s is not true/false; that Light Phone feature stays off.", info.field_name.upper()
            )
        return False

    @field_validator("music_enabled", mode="before")
    @classmethod
    def _music_enabled_parse(cls, v):
        """A typo (`MUSIC_ENABLED=ture`) must not stop the orchestrator: it
        reads as off, with an ERROR line. Optional-feature config logs, never
        raises."""
        if isinstance(v, bool) or v is None:
            return bool(v)
        text = str(v).strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text not in ("", "0", "false", "no", "off"):
            import logging

            logging.getLogger(__name__).error("[CONFIG] MUSIC_ENABLED is not true/false; make_music stays off.")
        return False

    @field_validator("music_max_pending", "music_keep_days", mode="before")
    @classmethod
    def _music_int_parse(cls, v, info):
        """A non-number (`MUSIC_KEEP_DAYS=7d`) must not stop the orchestrator:
        the default, with an ERROR line. Empty = unset = the default."""
        default = cls.model_fields[info.field_name].default
        if isinstance(v, int) and not isinstance(v, bool):
            return v
        text = "" if v is None else str(v).strip()
        if not text:
            return default
        try:
            return int(text)
        except ValueError:
            import logging

            logging.getLogger(__name__).error(
                "[CONFIG] %s is not a whole number; using %d.", info.field_name.upper(), default
            )
            return default

    def voice_match_device_set(self) -> frozenset[str]:
        """Configured devices that have voice match on (empty = off everywhere)."""
        if not self.voice_satellite_enabled:
            return frozenset()
        known = {d.name for d in self.voice_satellites()}
        return frozenset(n for n in _split_names(self.voice_match_devices) if n in known)

    def voice_satellites(self) -> List[SatelliteDevice]:
        """The configured satellites: VOICE_SATELLITE_DEVICES' valid entries, or
        the single HOST/NAME/SPEAKER device. Only meaningful while
        voice_satellite_enabled (the validator has checked the config then)."""
        if self.voice_satellite_devices.strip():
            return parse_voice_satellite_devices(self.voice_satellite_devices)[0]
        return [
            SatelliteDevice(
                name=self.voice_satellite_name,
                host=self.voice_satellite_host,
                speaker=self.voice_satellite_speaker,
            )
        ]

    @model_validator(mode="after")
    def validate_caldav_config(self) -> "Settings":
        """Auto-disable the CalDAV calendar on an incomplete or malformed config.

        Logs and never raises (F-011/F-013 optional-feature pattern). Silent
        when nothing is set — that's simply "not configured". The URL must be
        http(s); it is operator-controlled and trusted like MODEL_URL.
        """
        import logging

        log = logging.getLogger(__name__)
        if self.calendar_web_url:
            from urllib.parse import urlsplit

            parts = urlsplit(self.calendar_web_url)
            if not self.calendar_web_url.startswith(("http://", "https://")):
                log.error("[CONFIG] CALENDAR_WEB_URL must start with http:// or https://; ignoring it.")
                object.__setattr__(self, "calendar_web_url", "")
            elif parts.username or parts.password:
                # It's sent to every browser that loads the dashboard.
                log.error("[CONFIG] CALENDAR_WEB_URL must not contain credentials; ignoring it.")
                object.__setattr__(self, "calendar_web_url", "")
        if self.phone_calendar_max_age_hours <= 0:
            object.__setattr__(self, "phone_calendar_max_age_hours", 26.0)
        any_set = bool(self.caldav_url or self.caldav_username or self.caldav_password)
        if not self.caldav_enabled or not any_set:
            return self
        if not (self.caldav_url and self.caldav_username and self.caldav_password):
            log.error(
                "[CONFIG] CALDAV_URL, CALDAV_USERNAME and CALDAV_PASSWORD must all be set; "
                "disabling the CalDAV calendar."
            )
            object.__setattr__(self, "caldav_enabled", False)
        elif not self.caldav_url.startswith(("http://", "https://")):
            log.error("[CONFIG] CALDAV_URL must start with http:// or https://; disabling the CalDAV calendar.")
            object.__setattr__(self, "caldav_enabled", False)
        return self

    @field_validator("event_scout_enabled", "event_scout_speak", mode="before")
    @classmethod
    def _event_scout_bool_parse(cls, v, info):
        """A typo (`EVENT_SCOUT_ENABLED=ture`) must not stop the orchestrator:
        it reads as off, with an ERROR line."""
        if isinstance(v, bool) or v is None:
            return bool(v)
        text = str(v).strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text not in ("", "0", "false", "no", "off"):
            import logging

            logging.getLogger(__name__).error(
                "[CONFIG] %s is not true/false; reading it as off.", info.field_name.upper()
            )
        return False

    @model_validator(mode="after")
    def validate_event_scout_config(self) -> "Settings":
        """Bad scout settings fall back or switch the scout off, with an ERROR
        line; never raise. The scout's calendar must never be the calendar Jess
        writes new events to (its picks would land on the real calendar)."""
        import logging
        import re

        log = logging.getLogger(__name__)
        name = (self.event_scout_calendar or "").strip().strip("/")
        object.__setattr__(self, "event_scout_calendar", name)
        day = (self.event_scout_day or "").strip().lower()[:3]
        if day not in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
            log.error("[CONFIG] EVENT_SCOUT_DAY must be mon..sun; using sun.")
            day = "sun"
        object.__setattr__(self, "event_scout_day", day)
        if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", (self.event_scout_time or "").strip()):
            log.error("[CONFIG] EVENT_SCOUT_TIME must be HH:MM; using 17:00.")
            object.__setattr__(self, "event_scout_time", "17:00")
        if not self.event_scout_enabled:
            return self
        default = (self.caldav_default_calendar or "").strip().strip("/")
        if not name:
            log.error("[CONFIG] EVENT_SCOUT_ENABLED=true but EVENT_SCOUT_CALENDAR is empty; the scout stays off.")
            object.__setattr__(self, "event_scout_enabled", False)
        elif default and name.lower() == default.lower():
            log.error(
                "[CONFIG] EVENT_SCOUT_CALENDAR is the same as CALDAV_DEFAULT_CALENDAR; the scout stays off "
                "(its picks need their own calendar)."
            )
            object.__setattr__(self, "event_scout_enabled", False)
        return self

    @model_validator(mode="after")
    def validate_helios_wake_config(self) -> "Settings":
        """Auto-disable Helios wake-on-demand if HA isn't configured.

        Wake/sleep go entirely through Home Assistant (switch.turn_on /
        switch.turn_off). Without HA_URL + HA_TOKEN there's no control path, so
        flip the feature off and log — never raise, matches the F-011/F-013
        optional-feature pattern. Also clamp the debounce floor so a misconfigured
        0/negative value can't disable debouncing entirely.
        """
        if self.helios_wake_enabled and (not self.ha_url or not self.ha_token):
            import logging

            logging.getLogger(__name__).error(
                "[CONFIG] HELIOS_WAKE_ENABLED=true but HA_URL or HA_TOKEN is "
                "missing; disabling Helios wake-on-demand. Wake/sleep are routed "
                "through Home Assistant — set both to re-enable."
            )
            object.__setattr__(self, "helios_wake_enabled", False)
        if self.helios_plug_monitor_enabled and (not self.ha_url or not self.ha_token):
            import logging

            logging.getLogger(__name__).error(
                "[CONFIG] HELIOS_PLUG_MONITOR_ENABLED=true but HA_URL or HA_TOKEN is "
                "missing; disabling Helios plug monitoring."
            )
            object.__setattr__(self, "helios_plug_monitor_enabled", False)
        # Entity ids are interpolated into HA REST URLs (GET /api/states/{id}),
        # so validate their format defensively even though they come from
        # operator config — same pattern as ha_guard.ENTITY_ID_RE (which
        # ha_integration.call_service uses; not imported: ha_guard imports this
        # module). fullmatch: match + $ would accept a trailing newline. A
        # malformed id disables the feature rather than emitting a broken
        # request at runtime.
        if self.helios_wake_enabled or self.helios_plug_monitor_enabled:
            import logging
            import re

            _ENTITY_RE = re.compile(r"[a-z_]{1,64}\.[a-z0-9_]{1,128}")
            for field_name in ("helios_plug_entity", "helios_plug_power_sensor"):
                if not _ENTITY_RE.fullmatch(getattr(self, field_name)):
                    logging.getLogger(__name__).error(
                        "[CONFIG] %s=%r is not a valid HA entity id (domain.object); "
                        "disabling Helios wake-on-demand and plug monitoring.",
                        field_name.upper(),
                        getattr(self, field_name),
                    )
                    object.__setattr__(self, "helios_wake_enabled", False)
                    object.__setattr__(self, "helios_plug_monitor_enabled", False)
                    break
        if self.helios_wake_debounce_seconds < 0:
            object.__setattr__(self, "helios_wake_debounce_seconds", 0)
        return self

    @model_validator(mode="after")
    def validate_self_audit_config(self) -> "Settings":
        """Auto-disable F-014 self-audit on bad config. Log + disable,
        never raise — optional feature must not block startup.
        """
        import logging

        log = logging.getLogger(__name__)
        # Unconditional: BearerAuthMiddleware reads this token even with the
        # audit off, so a weak one must never be accepted.
        if self.self_audit_webhook_token and len(self.self_audit_webhook_token) < 24:
            log.error("[CONFIG] SELF_AUDIT_WEBHOOK_TOKEN is shorter than 24 chars; ignoring it.")
            object.__setattr__(self, "self_audit_webhook_token", "")
        # Claude investigator: derived flag, never taken from the environment.
        # Off switches: no key, or SELF_AUDIT_CLAUDE_MONTHLY_USD=0.
        key = self.self_audit_claude_api_key.strip()
        object.__setattr__(self, "self_audit_claude_api_key", key)  # a stray CR/space breaks the auth header
        claude_on = False
        if key and (len(key) < 20 or not key.startswith("sk-ant-")):
            log.error(
                "[CONFIG] SELF_AUDIT_CLAUDE_API_KEY doesn't look like an Anthropic key; investigator stays local."
            )
            object.__setattr__(self, "self_audit_claude_api_key", "")
        elif key:
            claude_on = True
        if self.self_audit_claude_effort not in ("low", "medium", "high", "xhigh", "max"):
            log.warning("[CONFIG] SELF_AUDIT_CLAUDE_EFFORT not one of low|medium|high|xhigh|max; using medium.")
            object.__setattr__(self, "self_audit_claude_effort", "medium")
        if not re.fullmatch(r"claude-[a-z0-9-]{1,60}", self.self_audit_claude_model or ""):
            log.error("[CONFIG] SELF_AUDIT_CLAUDE_MODEL is not a claude-* model id; the investigator stays local.")
            claude_on = False
        cap = self.self_audit_claude_monthly_usd
        if not (math.isfinite(cap) and cap > 0):  # 0, negative, NaN, inf
            if claude_on:
                log.warning(
                    "[CONFIG] SELF_AUDIT_CLAUDE_MONTHLY_USD is not a positive number; investigator stays local."
                )
            object.__setattr__(self, "self_audit_claude_monthly_usd", 0.0)
            claude_on = False
        object.__setattr__(self, "self_audit_claude_enabled", claude_on)
        if not self.self_audit_enabled:
            return self
        url = self.self_audit_loki_url or ""
        if not url.startswith(("http://", "https://")):
            log.error(
                "[CONFIG] SELF_AUDIT_ENABLED=true but SELF_AUDIT_LOKI_URL is "
                "missing or not http(s); disabling self-audit."
            )
            object.__setattr__(self, "self_audit_enabled", False)
            return self
        if not 0 <= self.self_audit_hour_utc <= 23:
            log.warning(f"[CONFIG] SELF_AUDIT_HOUR_UTC={self.self_audit_hour_utc} out of range; clamping to 7.")
            object.__setattr__(self, "self_audit_hour_utc", 7)
        if self.self_audit_lookback_hours < 1:
            object.__setattr__(self, "self_audit_lookback_hours", 1)
        elif self.self_audit_lookback_hours > 168:
            object.__setattr__(self, "self_audit_lookback_hours", 168)
        if self.self_audit_max_clusters < 1:
            object.__setattr__(self, "self_audit_max_clusters", 1)
        elif self.self_audit_max_clusters > 200:
            object.__setattr__(self, "self_audit_max_clusters", 200)
        object.__setattr__(
            self, "self_audit_loki_limit_per_group", min(max(self.self_audit_loki_limit_per_group, 50), 5000)
        )
        object.__setattr__(
            self, "self_audit_alert_lookback_hours", min(max(self.self_audit_alert_lookback_hours, 1), 24)
        )
        object.__setattr__(
            self, "self_audit_investigate_max_rounds", min(max(self.self_audit_investigate_max_rounds, 2), 30)
        )
        object.__setattr__(
            self, "self_audit_investigate_max_tool_calls", min(max(self.self_audit_investigate_max_tool_calls, 1), 80)
        )
        object.__setattr__(
            self, "self_audit_investigate_max_seconds", min(max(self.self_audit_investigate_max_seconds, 60), 1800)
        )
        return self

    @model_validator(mode="after")
    def validate_deploy_drift_config(self) -> "Settings":
        """Turn the deploy drift check off on a malformed repo. The value is
        interpolated into GitHub API paths. Log + disable, never raise."""
        import logging
        import re

        repo = self.deploy_drift_repo.strip()
        if repo and (
            not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}", repo)
            or repo.split("/")[1] in (".", "..")
        ):
            logging.getLogger(__name__).error(
                "[CONFIG] DEPLOY_DRIFT_REPO must be 'owner/name'; disabling the deploy drift check."
            )
            repo = ""
        object.__setattr__(self, "deploy_drift_repo", repo)
        return self

    @model_validator(mode="after")
    def validate_actual_config(self) -> "Settings":
        """Auto-disable the Actual Budget sync if config is incomplete.

        A URL without credentials or a budget file would fail on every sync
        (every ``actual_sync_interval`` minutes) — log once here instead and
        clear the URL so ``actual_client.is_configured()`` reads False.
        Also clamps the interval / window to sane minimums.
        """
        import logging

        log = logging.getLogger(__name__)
        if self.actual_server_url:
            if not self.actual_server_url.startswith(("http://", "https://")):
                log.error("[CONFIG] ACTUAL_SERVER_URL must start with http:// or https://; disabling Actual sync.")
                object.__setattr__(self, "actual_server_url", "")
            elif not self.actual_password or not self.actual_budget_file:
                log.error(
                    "[CONFIG] ACTUAL_SERVER_URL is set but ACTUAL_PASSWORD or ACTUAL_BUDGET_FILE "
                    "is missing; disabling Actual Budget sync. Set both in .env to re-enable."
                )
                object.__setattr__(self, "actual_server_url", "")
        if self.actual_sync_interval < 5:
            object.__setattr__(self, "actual_sync_interval", 5)
        if not 1 <= self.actual_sync_months <= 24:
            object.__setattr__(self, "actual_sync_months", min(24, max(1, self.actual_sync_months)))
        if not 1 <= self.actual_history_months <= 120:
            object.__setattr__(self, "actual_history_months", min(120, max(1, self.actual_history_months)))
        return self

    @model_validator(mode="after")
    def validate_pantry_config(self) -> "Settings":
        """Clamp the pantry upload cap and disable barcode lookup on a bad URL.

        Logs, never raises — optional-feature config must not take down startup.
        """
        import logging

        log = logging.getLogger(__name__)
        if not 1 <= self.pantry_max_upload_mb <= 50:
            log.error("[CONFIG] PANTRY_MAX_UPLOAD_MB=%s out of range 1-50; using 15", self.pantry_max_upload_mb)
            object.__setattr__(self, "pantry_max_upload_mb", 15)
        if self.pantry_barcode_lookup_enabled and not self.pantry_off_url.startswith(("https://", "http://")):
            log.error("[CONFIG] PANTRY_OFF_URL must be an http(s) URL; disabling barcode lookup")
            object.__setattr__(self, "pantry_barcode_lookup_enabled", False)
        # Too low falls back to the default, not the floor: 0 may mean "keep
        # everything" and must never mean "delete almost everything".
        if self.pantry_events_retention_days < 30:
            log.error(
                "[CONFIG] PANTRY_EVENTS_RETENTION_DAYS=%s is below the 30-day floor; using 365",
                self.pantry_events_retention_days,
            )
            object.__setattr__(self, "pantry_events_retention_days", 365)
        elif self.pantry_events_retention_days > 3650:
            log.error(
                "[CONFIG] PANTRY_EVENTS_RETENTION_DAYS=%s is above 3650; using 3650", self.pantry_events_retention_days
            )
            object.__setattr__(self, "pantry_events_retention_days", 3650)
        return self

    @field_validator("pantry_events_retention_days", mode="before")
    @classmethod
    def _pantry_retention_parse(cls, v):
        """A non-integer value falls back to 365 instead of failing startup
        (optional-feature config logs, never raises)."""
        if isinstance(v, int) and not isinstance(v, bool):
            return v
        try:
            return int(str(v).strip())
        except (TypeError, ValueError):
            import logging

            logging.getLogger(__name__).error("[CONFIG] PANTRY_EVENTS_RETENTION_DAYS is not a whole number; using 365")
            return 365

    @field_validator("brain_context_window", "context_warn_pct", mode="before")
    @classmethod
    def _context_meter_parse(cls, v, info):
        """A meter must not stop the orchestrator: an unusable or out-of-range
        value is the default, with an ERROR line. Empty = unset = the default."""
        default = cls.model_fields[info.field_name].default
        text = "" if v is None else str(v).strip()
        if not text:
            return default
        low, high = (0, 10_000_000) if info.field_name == "brain_context_window" else (10, 90)
        try:
            value = int(text)
        except ValueError:
            value = low - 1
        if low <= value <= high:
            return value
        import logging

        logging.getLogger(__name__).error(
            "[CONFIG] %s must be a whole number from %d to %d; using %d.", info.field_name.upper(), low, high, default
        )
        return default

    @field_validator("movement_steps_threshold", mode="before")
    @classmethod
    def _movement_threshold_parse(cls, v):
        """An empty or non-integer value falls back to 150 instead of failing
        startup (optional-feature config logs, never raises)."""
        if isinstance(v, int) and not isinstance(v, bool):
            return v
        try:
            return int(str(v).strip())
        except (TypeError, ValueError):
            import logging

            logging.getLogger(__name__).error("[CONFIG] MOVEMENT_STEPS_THRESHOLD is not a whole number; using 150")
            return 150

    @model_validator(mode="after")
    def validate_movement_sensors(self) -> "Settings":
        """Drop a malformed movement sensor id; reset an out-of-range steps
        threshold to 150.

        The ids are interpolated into an HA REST path, so only `sensor.<slug>`
        is accepted. Logs, never raises (optional-feature config).
        """
        import logging

        log = logging.getLogger(__name__)
        for field_name in ("movement_steps_entity", "movement_stand_entity"):
            value = getattr(self, field_name).strip()
            if value and not re.fullmatch(r"sensor\.[a-z0-9_]+", value):
                log.error(
                    "[CONFIG] %s is not a sensor.<name> entity id; movement detection from it is off",
                    field_name.upper(),
                )
                value = ""
            object.__setattr__(self, field_name, value)
        if not 20 <= self.movement_steps_threshold <= 5000:
            log.error(
                "[CONFIG] MOVEMENT_STEPS_THRESHOLD=%s out of range 20-5000; using 150",
                self.movement_steps_threshold,
            )
            object.__setattr__(self, "movement_steps_threshold", 150)
        return self

    @model_validator(mode="after")
    def validate_paperless_config(self) -> "Settings":
        """Auto-disable F-012 paperless bridge if config is incomplete.

        Loud error log, not a ValueError: missing optional-feature config
        must not take down the whole orchestrator.
        """
        if self.paperless_enabled and (not self.paperless_url or len(self.paperless_api_token) < 8):
            import logging

            logging.getLogger(__name__).error(
                "[CONFIG] PAPERLESS_ENABLED=true but PAPERLESS_URL or "
                "PAPERLESS_API_TOKEN is missing; disabling Paperless bridge. "
                "Set both in .env to re-enable."
            )
            object.__setattr__(self, "paperless_enabled", False)
        return self

    @model_validator(mode="after")
    def validate_grist_config(self) -> "Settings":
        """Auto-disable the spreadsheet tool if Grist config is incomplete.
        Loud error log, never raises (same rule as the Paperless bridge)."""
        if not self.grist_enabled:
            return self
        import logging

        problem = None
        if not self.grist_url.startswith(("http://", "https://")):
            problem = "GRIST_URL is missing or not an http(s) URL"
        elif len(self.grist_api_key) < 20:
            problem = "GRIST_API_KEY is missing"
        elif not parse_grist_docs(self.grist_docs):
            problem = "GRIST_DOCS has no valid nickname=docId entries"
        if problem:
            logging.getLogger(__name__).error(
                "[CONFIG] GRIST_ENABLED=true but %s; disabling the spreadsheet tool.", problem
            )
            object.__setattr__(self, "grist_enabled", False)
        return self

    @model_validator(mode="after")
    def validate_comfyui_config(self) -> "Settings":
        """Auto-disable `make_media` on incomplete ComfyUI config and clamp its
        knobs. Loud error log, never raises (same rule as Grist / Paperless)."""
        import ipaddress
        import logging
        import math

        log = logging.getLogger(__name__)
        object.__setattr__(self, "comfyui_max_pending", min(max(self.comfyui_max_pending, 1), 10))
        object.__setattr__(self, "comfyui_keep_days", min(max(self.comfyui_keep_days, 1), 3650))
        strength = self.comfyui_picture_lora_strength
        if not math.isfinite(strength):
            log.error("[CONFIG] COMFYUI_PICTURE_LORA_STRENGTH is not a finite number; using 1.0.")
            strength = 1.0
        object.__setattr__(self, "comfyui_picture_lora_strength", min(max(strength, -5.0), 5.0))
        if not self.comfyui_enabled:
            return self

        import os.path
        from pathlib import PurePosixPath

        import httpx

        try:
            url = httpx.URL(self.comfyui_url) if self.comfyui_url else None
        except (httpx.InvalidURL, ValueError, TypeError):
            url = None
        media_raw = os.path.normpath(self.comfyui_media_dir or ".")
        if media_raw.startswith("/"):
            media_raw = "/" + media_raw.lstrip("/")  # normpath keeps a leading "//" (same folder on Linux)
        media = PurePosixPath(media_raw)
        data = PurePosixPath("/app/data")
        problem = None
        if url is None or url.scheme not in ("http", "https") or not url.host:
            problem = "COMFYUI_URL is missing or not an http(s) URL"
        elif url.path not in ("", "/") or url.query or url.fragment:
            # httpx's join() would drop a path prefix: requests must go to the root.
            problem = "COMFYUI_URL must be the server root (no path)"
        elif not (self.comfyui_picture_model.strip() or self.comfyui_video_model.strip()):
            problem = "neither COMFYUI_PICTURE_MODEL nor COMFYUI_VIDEO_MODEL is set"
        elif not media.is_absolute() or media == data or media in data.parents:
            problem = "COMFYUI_MEDIA_DIR must be an absolute folder of its own, not /app/data or above it"
        elif self.comfyui_connect_ip:
            try:
                ipaddress.ip_address(self.comfyui_connect_ip)
            except ValueError:
                problem = "COMFYUI_CONNECT_IP is not an IP address"
        if problem:
            log.error("[CONFIG] COMFYUI_ENABLED=true but %s; disabling make_media.", problem)
            object.__setattr__(self, "comfyui_enabled", False)
            return self
        if url.scheme == "http":
            # Plain http on the home LAN is the live layout (Helios, like the brain's
            # own :8080 traffic); anything farther out gets a warning.
            target = self.comfyui_connect_ip or url.host
            try:
                ip = ipaddress.ip_address(target)
                private = not ip.is_global  # loopback, the LAN, the tailnet's 100.64/10
            except ValueError:
                private = target == "localhost"
            if not private:
                log.warning(
                    "[CONFIG] COMFYUI_URL is plain http to a host off loopback, the LAN and the tailnet: "
                    "prompts and photos travel unencrypted."
                )
        return self

    @model_validator(mode="after")
    def validate_music_config(self) -> "Settings":
        """Auto-disable `make_music` on incomplete ACE-Step config and clamp its
        knobs. Loud error log, never raises (same rule as ComfyUI / Grist).
        Stricter than ComfyUI on plain http: every request carries the key."""
        import ipaddress
        import logging

        log = logging.getLogger(__name__)
        object.__setattr__(self, "music_max_pending", min(max(self.music_max_pending, 1), 5))
        object.__setattr__(self, "music_keep_days", min(max(self.music_keep_days, 1), 3650))
        if not self.music_enabled:
            return self

        import os.path
        from pathlib import PurePosixPath

        import httpx

        try:
            url = httpx.URL(self.music_url) if self.music_url else None
        except (httpx.InvalidURL, ValueError, TypeError):
            url = None
        folder_raw = os.path.normpath(self.music_dir or ".")
        if folder_raw.startswith("/"):
            folder_raw = "/" + folder_raw.lstrip("/")  # normpath keeps a leading "//"
        folder = PurePosixPath(folder_raw)
        data = PurePosixPath("/app/data")
        media = PurePosixPath(os.path.normpath(self.comfyui_media_dir or "/"))
        problem = None
        if url is None or url.scheme not in ("http", "https") or not url.host:
            problem = "MUSIC_URL is missing or not an http(s) URL"
        elif url.path not in ("", "/") or url.query or url.fragment or url.userinfo:
            problem = "MUSIC_URL must be the server root (no path, query or user)"
        elif len(key := self.music_api_key.strip()) < 32 or not (key.isascii() and key.isprintable()) or " " in key:
            problem = "MUSIC_API_KEY is missing, shorter than 32 characters, or not plain printable characters"
        elif data not in folder.parents or media in (folder, *folder.parents):
            # Under the data volume, and not make_media's folder or inside it
            # (/tmp/brain_audio is served without a token). Deletes go by row
            # (<id>.mp3 of music_jobs), so another folder's files stay safe.
            problem = "MUSIC_DIR must be a folder of its own under /app/data"
        elif self.music_connect_ip:
            try:
                ipaddress.ip_address(self.music_connect_ip)
            except ValueError:
                problem = "MUSIC_CONNECT_IP is not an IP address"
        if not problem and url.scheme == "http":
            target = self.music_connect_ip or url.host
            try:
                ip = ipaddress.ip_address(target)
                private = ip.is_loopback or ip in ipaddress.ip_network("100.64.0.0/10")
            except ValueError:
                private = target == "localhost"
            if not private:
                problem = (
                    "MUSIC_URL is plain http to a host off loopback and the tailnet (the key would travel unencrypted)"
                )
        if problem:
            log.error("[CONFIG] MUSIC_ENABLED=true but %s; disabling make_music.", problem)
            object.__setattr__(self, "music_enabled", False)
        return self

    @model_validator(mode="after")
    def validate_coder_config(self) -> "Settings":
        """Clamp the coder-gate knobs; disable the gate on a bad network layout.
        Loud error log, never raises (same rule as the other optional features)."""
        import ipaddress
        import logging
        import math

        log = logging.getLogger(__name__)
        defaults = type(self).model_fields

        def finite(field: str, lo: float, hi: float) -> None:
            value = getattr(self, field)
            if not math.isfinite(value):
                log.error("[CONFIG] %s is not a finite number; using the default.", field.upper())
                value = defaults[field].default
            object.__setattr__(self, field, type(defaults[field].default)(min(max(value, lo), hi)))

        finite("coder_max_tokens_per_request", 256, 8192)
        finite("coder_session_hours", 0.25, 12.0)
        finite("coder_session_max_requests", 1, 10**9)
        finite("coder_session_max_tokens", 10_000, 10**12)
        finite("coder_idle_seconds", 0.0, 300.0)
        finite("coder_max_wait_seconds", 5.0, 240.0)

        problem = None
        subnet = address = None
        try:
            subnet = ipaddress.IPv4Network(self.coder_subnet.strip())
            address = ipaddress.IPv4Address(self.coder_gate_address.strip())
            box_range = ipaddress.IPv4Network(self.coder_box_range.strip())
        except ValueError:
            problem = "CODER_SUBNET / CODER_GATE_ADDRESS / CODER_BOX_RANGE don't parse"
        else:
            if not subnet.is_private or subnet.is_loopback or subnet.is_link_local:
                problem = "CODER_SUBNET is not a private network"
            elif address not in subnet or address in (subnet.network_address, subnet.broadcast_address):
                problem = "CODER_GATE_ADDRESS is not a host address inside CODER_SUBNET"
            elif address.is_loopback or address.is_unspecified or address.is_link_local:
                problem = "CODER_GATE_ADDRESS is loopback/unspecified/link-local"
            elif not box_range.subnet_of(subnet) or address in box_range:
                problem = "CODER_BOX_RANGE must sit inside CODER_SUBNET and exclude CODER_GATE_ADDRESS"
        if problem:
            # Fail closed: the gate goes off, but the coder-net guard keeps
            # watching the layout compose actually built from the same
            # variables (it accepts some values we refuse, e.g. a CGNAT
            # subnet), or the default one if they don't even parse.
            log.error("[CONFIG] %s; coder gate disabled, coder-net guard stays on.", problem)
            if subnet is None or address is None:
                subnet = ipaddress.IPv4Network(defaults["coder_subnet"].default)
                address = ipaddress.IPv4Address(defaults["coder_gate_address"].default)
            object.__setattr__(self, "coder_enabled", False)
        object.__setattr__(self, "coder_gate_address", str(address))
        object.__setattr__(self, "coder_subnet", str(subnet))
        return self

    @model_validator(mode="after")
    def validate_ntfy_config(self) -> "Settings":
        """Validate F-011 ntfy settings consistency.

        Uses `model_validator(mode="after")` so we see the fully-populated
        model and don't depend on field-declaration order (the previous
        `field_validator` on ntfy_hmac_secret silently broke if ntfy_enabled
        was moved above/below in the class body).

        If the feature is enabled without a strong secret, we **auto-disable
        it and log a loud error** rather than raising ValueError. A missing
        optional-feature secret should not take down the whole orchestrator
        (chat, HA, scheduler) at startup.
        """
        if self.ntfy_enabled and len(self.ntfy_hmac_secret) < 32:
            import logging

            logging.getLogger(__name__).error(
                "[CONFIG] NTFY_ENABLED=true but NTFY_HMAC_SECRET is missing or <32 chars; "
                "disabling ntfy. Set a 32+ char secret in .env to re-enable."
            )
            # Pydantic v2: assigning in model_validator(mode=after) is fine
            # because the model is already constructed.
            object.__setattr__(self, "ntfy_enabled", False)
        return self

    model_config = {
        "env_file": "/app/.env",
        "extra": "ignore",
        "case_sensitive": False,
    }


# Apply first-boot setup-wizard overrides to os.environ BEFORE Pydantic Settings
# reads it. Pydantic Settings: process env beats env_file, so writing the
# overrides directly into os.environ here is what lets the wizard's values win
# over the compose-injected env block (e.g. HA_TOKEN=${HA_TOKEN}). Missing file
# is a no-op. Kept out of the main config module to keep cycles in the import
# graph local.
try:
    from orchestrator import setup_env as _setup_env

    _applied = _setup_env.apply_to_environ()
    if _applied:
        import logging as _logging

        _logging.getLogger(__name__).info(
            "[CONFIG] applied %d setup_overrides.env keys to os.environ: %s",
            len(_applied),
            sorted(_applied),
        )
except Exception as _e:
    import logging as _logging

    _logging.getLogger(__name__).warning("[CONFIG] could not apply setup_overrides.env (continuing): %s", _e)

# Module-level singleton — import this everywhere
try:
    settings = Settings()
except Exception as e:
    import sys

    print(f"FATAL: Failed to load configuration: {e}", file=sys.stderr)
    print("Check your .env file or run scripts/setup.sh to generate one.", file=sys.stderr)
    sys.exit(1)
