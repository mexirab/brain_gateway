"""
Reminder Manager for Brain Gateway
Handles voice reminder scheduling, storage, and delivery via Home Assistant.
"""

import asyncio
import hashlib
import hmac
import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx

from orchestrator import state_store
from orchestrator.bearer_auth import is_public_segment
from orchestrator.log_config import exc_brief, exc_where
from orchestrator.user_profile import get_profile
from orchestrator.voice_style import base_announcement_type, style_for_announcement

logger = logging.getLogger(__name__)

# Home Assistant config — sourced from centralized settings
from orchestrator.config import settings as _settings

HA_URL = _settings.ha_url
HA_TOKEN = _settings.ha_token

# Orchestrator URL (for HA to call back)
ORCHESTRATOR_URL = _settings.orchestrator_url

# Delivery targets (configurable via env and profile)
_profile = get_profile()
REMINDER_SPEAKER = os.environ.get("REMINDER_SPEAKER", _profile.default_speaker)
# Support both single service (backward compat) and list of services
_NOTIFY_SERVICE_RE = re.compile(r"^[a-zA-Z0-9_]+\.[a-zA-Z0-9_]+$")
_MAX_NOTIFY_SERVICES = 10
_raw_services = _profile.mobile_notify_services or (
    [_profile.mobile_notify_service] if _profile.mobile_notify_service else []
)
MOBILE_NOTIFY_SERVICES: list[str] = [
    s for s in _raw_services[:_MAX_NOTIFY_SERVICES] if isinstance(s, str) and _NOTIFY_SERVICE_RE.match(s)
]
# HA Companion push is optional: phone delivery also runs through ntfy /
# Pushover / Telegram / the dashboard inbox. Say once at startup that this
# channel is off, instead of a WARNING on every reminder and nudge (that was
# ~21/day of self-audit noise, 2026-10-21).
if not MOBILE_NOTIFY_SERVICES:
    logger.info("HA Companion push not configured (profile notifications.mobile_services) — channel off")


# =============================================================================
# TIME PARSING
# =============================================================================


def parse_time_expression(time_str: str) -> Tuple[Optional[datetime], Optional[str]]:
    """
    Parse a time expression into a datetime.

    Supports:
    - "in X minutes" / "in X min"
    - "in X hours" / "in X hour"
    - "at 3pm" / "at 3:30pm" / "at 15:00"
    - "HH:MM" (24-hour format)

    Returns: (datetime, error_message)
    """
    time_str = time_str.strip().lower()
    now = datetime.now()

    # Handle "in X minutes"
    match = re.match(r"in\s+(\d+)\s*(?:min(?:utes?)?|m)\b", time_str)
    if match:
        minutes = int(match.group(1))
        target = now + timedelta(minutes=minutes)
        return (target, None)

    # Handle "in X hours"
    match = re.match(r"in\s+(\d+)\s*(?:hours?|h)\b", time_str)
    if match:
        hours = int(match.group(1))
        target = now + timedelta(hours=hours)
        return (target, None)

    # Handle "in X hours and Y minutes"
    match = re.match(r"in\s+(\d+)\s*(?:hours?|h)\s*(?:and\s+)?(\d+)\s*(?:min(?:utes?)?|m)", time_str)
    if match:
        hours = int(match.group(1))
        minutes = int(match.group(2))
        target = now + timedelta(hours=hours, minutes=minutes)
        return (target, None)

    # Handle "at 3pm" / "at 3:30pm" / "at 3:30 pm"
    match = re.match(r"(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)", time_str)
    if match:
        hour = int(match.group(1))
        minute = int(match.group(2)) if match.group(2) else 0
        period = match.group(3)

        if period == "pm" and hour != 12:
            hour += 12
        elif period == "am" and hour == 12:
            hour = 0

        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)

        # If the time has already passed today, schedule for tomorrow
        if target <= now:
            target += timedelta(days=1)

        return (target, None)

    # Handle 24-hour format "HH:MM" or "at HH:MM"
    match = re.match(r"(?:at\s+)?(\d{1,2}):(\d{2})(?!\s*[ap]m)", time_str)
    if match:
        hour = int(match.group(1))
        minute = int(match.group(2))

        if hour > 23 or minute > 59:
            return (None, f"Invalid time: {time_str}")

        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)

        # If the time has already passed today, schedule for tomorrow
        if target <= now:
            target += timedelta(days=1)

        return (target, None)

    return (None, f"Could not parse time: '{time_str}'. Try 'in 5 minutes', 'at 3pm', or '14:30'.")


def format_time_friendly(dt: datetime) -> str:
    """Format a datetime into a friendly spoken format."""
    now = datetime.now()

    # Calculate difference
    diff = dt - now

    if diff.total_seconds() < 60:
        return "less than a minute from now"
    elif diff.total_seconds() < 3600:
        minutes = int(diff.total_seconds() / 60)
        return f"in {minutes} minute{'s' if minutes != 1 else ''}"
    elif diff.total_seconds() < 7200:
        hours = int(diff.total_seconds() / 3600)
        minutes = int((diff.total_seconds() % 3600) / 60)
        if minutes > 0:
            return f"in {hours} hour and {minutes} minute{'s' if minutes != 1 else ''}"
        return f"in {hours} hour"
    else:
        # Format as actual time
        return f"at {dt.strftime('%-I:%M %p')}"


# =============================================================================
# PERSISTENT REMINDER STORAGE (SQLite via state_store)
# =============================================================================


def add_reminder(reminder_id: str, text: str, trigger_time: datetime, target: str = "both") -> Dict[str, Any]:
    """Add a new reminder to persistent storage."""
    state_store.save_reminder(reminder_id, text, trigger_time.isoformat(), target)
    reminder = {
        "id": reminder_id,
        "text": text,
        "time": trigger_time.strftime("%Y-%m-%d %H:%M"),
        "time_display": trigger_time.strftime("%-I:%M %p"),
        "target": target,
        "created": datetime.now().isoformat(),
        "status": "pending",
    }
    logger.info(f"Added reminder {reminder_id} ({len(text)} chars) at {trigger_time}")
    return reminder


def get_reminder(reminder_id: str) -> Optional[Dict[str, Any]]:
    """Get a single reminder by ID."""
    return state_store.get_reminder(reminder_id)


def remove_reminder(reminder_id: str) -> bool:
    """Remove a reminder by ID."""
    return state_store.delete_reminder(reminder_id)


def mark_reminder_completed(reminder_id: str) -> bool:
    """Mark a reminder as completed."""
    return state_store.complete_reminder(reminder_id)


def list_pending_reminders() -> List[Dict[str, Any]]:
    """Get all pending reminders."""
    return state_store.get_pending_reminders()


# =============================================================================
# REMINDER DELIVERY HELPERS
# =============================================================================


async def _announce_voice(
    text: str,
    speaker: str | None = None,
    announcement_type: str = "unknown",
    min_volume: float | None = None,
    ignore_voice_session: bool = False,
    ignore_dnd: bool = False,
    style: str | None = None,
    allow_fallback: bool = True,
    record_history: bool = True,
    progressive: bool = False,
) -> Dict[str, Any]:
    """
    Announce via TTS on a speaker (defaults to REMINDER_SPEAKER).

    ignore_voice_session: bypass the mid-conversation guard (DND still
    applies) — used once a reminder has been deferred for a voice session
    as long as deliver_reminder_job allows.

    ignore_dnd: play even under Do Not Disturb. ONLY for the reply to
    something the user just asked out loud (voice satellite, decision D4 —
    you asked, so you want the answer); proactive announcements never set it.
    Vacation mode is checked first and ignores it: nothing plays.

    style: TTS style note to use instead of the announcement-type default
    (the voice satellite passes the reply style, as the dashboard does).

    allow_fallback: when every target speaker is unavailable, try the live
    reminder speakers (default). False = report the failure instead, like
    "manual" — the voice satellite must never answer in another room,
    least of all under ignore_dnd.

    record_history: write the row to announcement_history (default). False =
    metrics only. Voice-satellite replies are conversation, not announcements:
    stored, they'd crowd the dashboard history, be replayed into /chat as Jess
    bubbles, and make ha_intent treat Jess's own question as an announcement.

    progressive: synthesize the first ~8 s of audio, start the speaker on a stream
    URL, and synthesize the rest while it plays (audio_stream.py). Only for a
    WAV backend and a text of 2+ chunks; otherwise the one-clip path. The
    return comes after play_media, so the later sentences' TTS failures only
    show in bgw_tts_progressive_total, never in this result.

    Generates full audio, saves to disk, serves via HTTP, and plays on an HA media_player.

    Args:
        text: The text to announce.
        speaker: Target speaker entity or room name (defaults to REMINDER_SPEAKER).
        announcement_type: Category for tracking (calendar, reminder, focus, progress, ambient, etc.).
        min_volume: If set (0.0–1.0), bump each target speaker's volume up to this
            level before play_media when its current volume is lower. Used by
            wake-time announcements (morning briefing, morning routine) to defeat
            "speaker still at sleep-sound volume" — see the 2026-04-30 incident
            where the briefing played at volume_level=0.10 and was inaudible.
            Doesn't lower an already-loud speaker. Failures are logged and the
            announcement still plays at whatever volume the speaker has.
    """
    import time as _time

    from orchestrator import shared

    t0 = _time.time()

    # Vacation mode — the owner is away and someone else is in the house:
    # nothing reaches the speakers, not even a reply the voice satellite was
    # asked for (ignore_dnd doesn't apply). Rules: vacation_mode.py docstring.
    from orchestrator import vacation_mode

    if vacation_mode.is_on():
        logger.info(f"[VACATION] Suppressed announcement ({announcement_type}, {len(text)} chars)")
        _count_suppressed(announcement_type, "vacation_mode")
        return {"success": True, "suppressed": True, "reason": "vacation_mode"}

    # Do Not Disturb — suppress all announcements when user said goodnight
    if shared.DND_ACTIVE and not ignore_dnd:
        logger.info(f"[DND] Suppressed announcement ({announcement_type}, {len(text)} chars)")
        _count_suppressed(announcement_type, "dnd_active")
        return {"success": True, "suppressed": True, "reason": "dnd_active"}

    # Mid-conversation guard — if the user is in an active voice session with
    # Jess (dashboard call mode, STT proxy or HA Assist), suppress the announcement. Firing an
    # announcement over the house speakers while the user is talking to Jess
    # in the browser both (a) confuses the user — two Jesses, different rooms,
    # crosstalk — and (b) piles onto Qwen3-TTS, which is already handling
    # per-sentence synthesis for the live reply and will time out under
    # contention. VOICE_SESSION_WINDOW_SEC defaults to 60s.
    if not ignore_voice_session and shared.is_voice_session_active():
        logger.info(
            "[VOICE-ACTIVE] Suppressed announcement (%s, %d chars)",
            announcement_type,
            len(text),
        )
        _count_suppressed(announcement_type, "voice_session_active")
        return {"success": True, "suppressed": True, "reason": "voice_session_active"}

    try:
        backend = shared.tts_backend
        if backend is None:
            _record_announcement(
                text, announcement_type, None, False, "TTS backend not initialized", None, persist=record_history
            )
            return {"success": False, "error": "TTS backend not initialized"}

        # =====================================================================
        # Cast delivery path — generate audio, serve via HTTP, play on HA media_player
        # =====================================================================
        headers = {"Authorization": f"Bearer {HA_TOKEN}", "Content-Type": "application/json"}

        # Build speaker list.
        # The caller may pass:
        #   - a single entity_id       -> wrapped as [entity_id]
        #   - a comma-separated string -> split into a list
        #   - the literal "all"        -> alias for the configured route
        #   - None / empty             -> consult announcement_routes.route_for(announcement_type)
        # The route lookup itself falls back to the legacy REMINDER_SPEAKER
        # env var when no per-category override is configured (preserving
        # pre-Speakers-panel behavior).
        def _split_speakers(value: str) -> list[str]:
            out = []
            for s in (p.strip() for p in value.split(",")):
                if not s:
                    continue
                # Speaker strings are interpolated into an HA API path (state
                # pre-check); httpx collapses `..`, so anything but a plain
                # media_player entity id could steer the GET elsewhere.
                if not _SPEAKER_ENTITY_RE.fullmatch(s):
                    # log-safe: configured speaker entity id
                    logger.warning(f"[ANNOUNCE] Ignoring invalid speaker entity {s[:80]!r}")
                    continue
                out.append(s)
            return out

        if speaker and speaker.strip().lower() != "all":
            broadcast_speakers = _split_speakers(speaker)
        else:
            from orchestrator.announcement_routes import route_for as _route_for

            routed = _route_for(announcement_type)
            broadcast_speakers = _split_speakers(routed) if routed else _split_speakers(REMINDER_SPEAKER)

        if not broadcast_speakers:
            err = (
                f"No speakers configured for announcement_type={announcement_type!r} "
                f"(check Speakers panel or REMINDER_SPEAKER env var)"
            )
            logger.error(err)
            _record_announcement(text, announcement_type, None, False, err, None, persist=record_history)
            return {"success": False, "error": err}

        # Cast to all target speakers concurrently (don't stop at first
        # success). The serial loop added one full HA round-trip per speaker
        # to every announcement.
        async def _cast(client: httpx.AsyncClient, try_speaker: str) -> tuple[Optional[str], Optional[str]]:
            try:
                ha_response = await client.post(
                    f"{HA_URL}/api/services/media_player/play_media",
                    headers=headers,
                    json={
                        "entity_id": try_speaker,
                        "media_content_id": audio_url,
                        "media_content_type": content_type,
                    },
                    timeout=30,
                )
                if ha_response.status_code == 200:
                    logger.info(f"Played announcement on {try_speaker}")
                    return try_speaker, None
                error = f"HA returned {ha_response.status_code} for {try_speaker}"
            except Exception as speaker_err:
                # Class only: the request carried HA_TOKEN, and httpx can quote
                # it ("Illegal header value b'Bearer <token> '"). This text is
                # stored in announcement history and returned to callers.
                error = f"Connection error for {try_speaker}: {type(speaker_err).__name__}"
            logger.warning(f"play_media failed: {error}")
            return None, error

        # Prefer the shared pooled client; fall back to a temporary one
        own_client = None
        client = getattr(shared, "_http", None)
        if client is None or client.is_closed:
            own_client = httpx.AsyncClient(timeout=30)
            client = own_client
        try:
            # HA returns 200 for play_media on an `unavailable` Cast entity, so
            # without this check a dead speaker logged as a delivered
            # announcement. Skip dead targets; if ALL routed targets are dead
            # (and the caller didn't name a speaker), fall back to the live
            # reminder speakers rather than talking to nobody.
            broadcast_speakers, unavailable = await _filter_live_speakers(client, headers, broadcast_speakers)
            fell_back = False
            # "manual" = /api/announce naming a speaker on purpose: report the
            # failure rather than playing somewhere the caller didn't ask for.
            # Routine/briefing speakers come from config, so they fall back.
            if not broadcast_speakers and allow_fallback and announcement_type != "manual":
                from orchestrator.announcement_routes import route_for as _route_for

                tried = {s for s, _ in unavailable}
                candidates = [s for s in _split_speakers(_route_for("reminder") or REMINDER_SPEAKER) if s not in tried]
                broadcast_speakers, more_dead = await _filter_live_speakers(client, headers, candidates)
                unavailable.extend(more_dead)
                if broadcast_speakers:
                    fell_back = True
                    _count_fallback(announcement_type)
                    logger.warning(
                        "[ANNOUNCE] All routed speakers unavailable for %s — falling back to %s",
                        announcement_type,
                        ",".join(broadcast_speakers),
                    )
            if not broadcast_speakers:
                err = "All target speakers unavailable in HA: " + ", ".join(f"{s} ({st})" for s, st in unavailable)
                logger.error("[ANNOUNCE] %s — %s announcement not played", err, announcement_type)
                _record_announcement(
                    text,
                    announcement_type,
                    unavailable[0][0] if unavailable else None,
                    False,
                    err,
                    int((_time.time() - t0) * 1000),
                    persist=record_history,
                )
                return {"success": False, "error": err, "unavailable": [s for s, _ in unavailable]}

            # Synthesize only once we know something can play it — a dead-only
            # route used to burn a Helios TTS call on every retry/poll.
            tts_style = style if style is not None else style_for_announcement(announcement_type)
            stream = None
            if progressive:
                from orchestrator import audio_stream

                stream = await audio_stream.start(
                    backend, text, style=tts_style, speaker_key=",".join(sorted(broadcast_speakers))
                )
            try:
                if stream is not None:
                    audio_url = f"{ORCHESTRATOR_URL}/api/audio/{stream.filename}"
                    content_type = "audio/wav"
                else:
                    audio_bytes = await backend.synthesize(text, style=tts_style)

                    # Save audio (file I/O off the event loop). 144-bit name: the
                    # /api/audio/ route is tokenless (speakers can't send a bearer).
                    audio_id = secrets.token_urlsafe(18)
                    audio_dir = "/tmp/brain_audio"
                    ext = backend.file_extension
                    audio_path = f"{audio_dir}/{audio_id}.{ext}"

                    def _write_audio() -> None:
                        os.makedirs(audio_dir, exist_ok=True)
                        with open(audio_path, "wb") as f:
                            f.write(audio_bytes)

                    await asyncio.to_thread(_write_audio)

                    audio_url = f"{ORCHESTRATOR_URL}/api/audio/{audio_id}.{ext}"
                    content_type = backend.audio_format

                # Optional: bump-only volume floor for wake-time announcements.
                # Done before play_media so the speaker wakes from `off` already at
                # the right volume. Failures are logged and never block the play.
                # Kept serial (best-effort, bounded) — the parallel win is the
                # play_media cast below.
                if min_volume is not None:
                    clamped = max(0.0, min(1.0, float(min_volume)))
                    for try_speaker in broadcast_speakers:
                        try:
                            cur = await client.get(
                                f"{HA_URL}/api/states/{quote(try_speaker, safe='')}",
                                headers=headers,
                            )
                            current_vol = None
                            if cur.status_code == 200:
                                current_vol = (cur.json().get("attributes") or {}).get("volume_level")
                            if current_vol is None or float(current_vol) < clamped:
                                vol_resp = await client.post(
                                    f"{HA_URL}/api/services/media_player/volume_set",
                                    headers=headers,
                                    json={"entity_id": try_speaker, "volume_level": clamped},
                                )
                                if vol_resp.status_code == 200:
                                    logger.info(
                                        f"[VOLUME] Bumped {try_speaker}: "
                                        f"{current_vol if current_vol is not None else 'unknown'} -> {clamped} "
                                        f"({announcement_type})"
                                    )
                                else:
                                    logger.warning(
                                        f"[VOLUME] volume_set returned {vol_resp.status_code} for {try_speaker}"
                                    )
                        except Exception as vol_err:  # noqa: BLE001
                            logger.warning(
                                "[VOLUME] floor check failed for %s: %s at %s",
                                try_speaker,
                                exc_brief(vol_err),
                                exc_where(vol_err),
                            )

                cast_results = await asyncio.gather(*[_cast(client, s) for s in broadcast_speakers])
            except BaseException as exc:
                # Nobody will fetch it: stop synthesizing the rest of the reply.
                if stream is not None:
                    stream.abort("cancelled" if isinstance(exc, asyncio.CancelledError) else "not_played")
                raise
            if stream is not None:
                if any(spk for spk, _ in cast_results):
                    stream.mark_cast()
                else:
                    stream.abort("not_played")
        finally:
            if own_client is not None:
                await own_client.aclose()

        succeeded = [spk for spk, _ in cast_results if spk]
        errors = [err for _, err in cast_results if err]
        last_error = errors[-1] if errors else None

        latency_ms = int((_time.time() - t0) * 1000)
        if succeeded:
            speaker_label = ",".join(succeeded)
            _record_announcement(text, announcement_type, speaker_label, True, None, latency_ms, persist=record_history)
            out: Dict[str, Any] = {"success": True, "speaker": speaker_label}
            if unavailable:
                out["unavailable"] = [s for s, _ in unavailable]
            if fell_back:
                out["fallback"] = True
            return out

        _record_announcement(
            text,
            announcement_type,
            broadcast_speakers[0] if broadcast_speakers else "unknown",
            False,
            last_error,
            latency_ms,
            persist=record_history,
        )
        return {"success": False, "error": last_error}

    except Exception as e:
        latency_ms = int((_time.time() - t0) * 1000)
        # Class (+ HTTP status) and raise site only, never str(e) or a
        # traceback: the TTS and HA requests carry bearer keys that httpx can
        # quote in its message, and err_repr is stored in announcement history
        # and returned to callers.
        err_repr = exc_brief(e)
        logger.error("[ANNOUNCE] Voice announcement failed (%s): %s at %s", announcement_type, err_repr, exc_where(e))
        _record_announcement(text, announcement_type, None, False, err_repr, latency_ms, persist=record_history)
        return {"success": False, "error": err_repr}


_DEAD_SPEAKER_STATES = {"unavailable", "missing"}
_SPEAKER_ENTITY_RE = re.compile(r"media_player\.[a-z0-9_]+")


def _known_speakers() -> set[str]:
    """Every speaker the route config / legacy env vars can produce (metric label allow-list)."""
    try:
        from orchestrator.announcement_routes import CATEGORIES, route_for
        from orchestrator.config import settings as _cfg

        known: set[str] = set()
        for cat in (*CATEGORIES, "reminder"):
            known.update(s.strip() for s in (route_for(cat) or "").split(",") if s.strip())
        # Voice satellites name their room speakers directly (not via a route):
        # every configured room (VOICE_SATELLITE_DEVICES, else the one speaker).
        known.update(d.speaker for d in _cfg.voice_satellites() if d.speaker)
        return known
    except Exception:  # noqa: BLE001
        return set()


async def _speaker_state(client: httpx.AsyncClient, headers: Dict[str, str], entity_id: str) -> Optional[str]:
    """HA state of a media_player: its state string, "missing" on 404, None if unknowable.

    None (HA hiccup, timeout) means "don't know" — the caller treats it as
    live so a flaky state API never suppresses an announcement.
    """
    try:
        resp = await client.get(f"{HA_URL}/api/states/{quote(entity_id, safe='')}", headers=headers, timeout=10)
    except Exception as e:  # noqa: BLE001
        logger.debug("[ANNOUNCE] state check failed for %s: %s at %s", entity_id, exc_brief(e), exc_where(e))
        return None
    if resp.status_code == 404:
        return "missing"
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    state = data.get("state") if isinstance(data, dict) else None
    return str(state) if state is not None else None


async def _filter_live_speakers(
    client: httpx.AsyncClient, headers: Dict[str, str], speakers: list[str]
) -> tuple[list[str], list[tuple[str, str]]]:
    """Split `speakers` into (live, [(dead_speaker, state)]) using HA entity state."""
    if not speakers:
        return [], []
    states = await asyncio.gather(*[_speaker_state(client, headers, s) for s in speakers])
    live: list[str] = []
    dead: list[tuple[str, str]] = []
    for spk, state in zip(speakers, states, strict=True):
        if state in _DEAD_SPEAKER_STATES:
            dead.append((spk, state))
            logger.warning(f"[ANNOUNCE] Skipping {spk}: HA reports it {state}")
            try:
                from orchestrator.metrics import ANNOUNCE_SPEAKER_UNAVAILABLE_TOTAL

                # Only configured speakers get their own series; an arbitrary
                # caller-supplied entity can't grow the label set.
                label = spk if spk in _known_speakers() else "other"
                ANNOUNCE_SPEAKER_UNAVAILABLE_TOTAL.labels(speaker=label[:60]).inc()
            except Exception:  # noqa: BLE001
                pass
        else:
            live.append(spk)
    return live, dead


def seed_announcement_metrics() -> None:
    """Startup: create the dead-speaker series at 0 for every configured speaker.

    increase() can't see a counter's first increment from "absent", so without
    this the first dead-speaker hit after each restart (e.g. one briefing a
    day) would never trip AnnouncementSpeakerUnavailable.
    """
    try:
        from orchestrator.metrics import ANNOUNCE_SPEAKER_UNAVAILABLE_TOTAL

        for spk in _known_speakers():
            if _SPEAKER_ENTITY_RE.fullmatch(spk):
                ANNOUNCE_SPEAKER_UNAVAILABLE_TOTAL.labels(speaker=spk[:60])
        ANNOUNCE_SPEAKER_UNAVAILABLE_TOTAL.labels(speaker="other")
    except Exception:  # noqa: BLE001
        logger.warning("[ANNOUNCE] Could not seed speaker metrics", exc_info=True)


def _count_suppressed(announcement_type: str, reason: str) -> None:
    try:
        from orchestrator.metrics import ANNOUNCE_SUPPRESSED_TOTAL

        ANNOUNCE_SUPPRESSED_TOTAL.labels(type=base_announcement_type(announcement_type), reason=reason).inc()
    except Exception:  # noqa: BLE001
        pass


def _count_fallback(announcement_type: str) -> None:
    try:
        from orchestrator.metrics import ANNOUNCE_FALLBACK_TOTAL

        ANNOUNCE_FALLBACK_TOTAL.labels(type=base_announcement_type(announcement_type)).inc()
    except Exception:  # noqa: BLE001
        pass


def _record_announcement(
    text: str,
    announcement_type: str,
    speaker: str | None,
    success: bool,
    error: str | None,
    latency_ms: int | None,
    *,
    persist: bool = True,
) -> None:
    """Record announcement to DB (unless persist=False) and metrics (fire-and-forget).
    The DB row keeps the exact type (the write-tool gate reads it); the metric
    counts an alias type as its base ("routine_event" → "routine")."""
    try:
        if persist:
            state_store.record_announcement(
                text=text,
                announcement_type=announcement_type,
                speaker=speaker,
                success=success,
                error=error,
                latency_ms=latency_ms,
            )
    except Exception as e:
        logger.warning("[ANNOUNCE] Failed to record announcement: %s at %s", exc_brief(e), exc_where(e))

    try:
        from orchestrator.metrics import TTS_ANNOUNCEMENTS_TOTAL, TTS_ERRORS_TOTAL, TTS_LATENCY

        # Sanitize speaker label to prevent Prometheus cardinality explosion from untrusted input
        safe_speaker = re.sub(r"[^a-zA-Z0-9_:.\-]", "_", speaker or "none")[:50]
        TTS_ANNOUNCEMENTS_TOTAL.labels(
            type=base_announcement_type(announcement_type),
            speaker=safe_speaker,
            success="true" if success else "false",
        ).inc()

        if latency_ms is not None:
            TTS_LATENCY.observe(latency_ms / 1000)

        if not success and error:
            if "HA returned" in error:
                error_type = "ha_error"
            elif "Connect" in error:
                # "Connection error for <speaker>: …", or a ConnectError /
                # ConnectTimeout class name (error text is class-only). Keeps
                # them out of "tts_error", which TTSSynthesisFailing counts.
                error_type = "connection"
            else:
                error_type = "tts_error"
            TTS_ERRORS_TOTAL.labels(error_type=error_type).inc()
    except Exception:
        pass


_raw_webui_url = os.environ.get("WEBUI_URL", "")
WEBUI_URL = _raw_webui_url if re.match(r"^https?://", _raw_webui_url) else ""
if _raw_webui_url and not WEBUI_URL:
    logger.warning(f"[SECURITY] WEBUI_URL rejected (not http/https): {_raw_webui_url!r}")


async def _send_notification(text: str) -> Dict[str, Any]:
    """Send a mobile push notification to all configured phones via HA Companion App.

    Includes WEBUI_URL (if set, e.g. the dashboard) as a deep link so tapping
    the notification opens it. Works with both iOS and Android Companion Apps.
    Fans out to all services in MOBILE_NOTIFY_SERVICES concurrently.
    """
    headers = {"Authorization": f"Bearer {HA_TOKEN}", "Content-Type": "application/json"}

    if not MOBILE_NOTIFY_SERVICES:
        logger.debug("HA Companion push not configured, skipping")
        return {"success": False, "error": "No mobile notification services configured"}

    # Build notification data with deep link for both platforms
    notification_data: Dict[str, Any] = {
        # iOS (HA Companion)
        "push": {"sound": "default", "interruption-level": "time-sensitive"},
    }
    if WEBUI_URL:
        # iOS: opens URL when notification is tapped
        notification_data["url"] = WEBUI_URL
        # Android: opens URL when notification is tapped
        notification_data["clickAction"] = WEBUI_URL

    payload = {
        "message": text,
        "title": _profile.notification_title,
        "data": notification_data,
    }

    async def _post_one(client: httpx.AsyncClient, service: str) -> tuple[str, bool, str | None]:
        service_path = service.replace(".", "/", 1)
        try:
            response = await client.post(
                f"{HA_URL}/api/services/{service_path}",
                headers=headers,
                json=payload,
            )
            if response.status_code == 200:
                return service, True, None
            return service, False, f"{service}: HA returned {response.status_code}"
        except Exception as e:
            # Class only: the request carried HA_TOKEN (see _announce_voice).
            return service, False, f"{service}: {type(e).__name__}"

    successes = []
    errors = []

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            results = await asyncio.gather(*[_post_one(client, s) for s in MOBILE_NOTIFY_SERVICES])
        for svc, ok, err in results:
            if ok:
                successes.append(svc)
            else:
                errors.append(err)

    except Exception as e:
        logger.error("[NOTIFY] Mobile notification failed: %s at %s", exc_brief(e), exc_where(e))
        return {"success": False, "error": exc_brief(e)}

    if successes:
        logger.info(f"Sent notification to {len(successes)} phone(s) ({len(text)} chars)")
    if errors:
        logger.warning(f"Notification failed for: {errors}")

    return {"success": len(successes) > 0, "delivered": successes, "errors": errors}


# =============================================================================
# NTFY FEEDBACK LOOP (F-011)
# =============================================================================
# Third delivery channel. Pushes reminders to an ntfy topic with HMAC-signed
# Done/Snooze action buttons. Tapping a button on the phone POSTs back to the
# orchestrator, which closes the loop (selfcare bridge on ack, reschedule on
# snooze). Runs alongside TTS + HA Companion push — not a replacement.


def _sign_callback(reminder_id: str, action: str, exp: int, extra: str = "") -> str:
    """HMAC-SHA256 over "reminder_id|action|exp|extra", truncated to 32 hex chars.

    `extra` lets callers bind additional fields into the signature so they
    can't be tampered with in transit — e.g. snooze URLs include the
    minutes value there so an attacker who grabs a valid URL can't replay
    it with a different minutes param. `extra` is empty for ack.

    Truncation is intentional: 128 bits of keyspace is more than enough for
    a single-reminder, 30-minute-window secret, and short sigs keep the ntfy
    payload compact. Secret is `settings.ntfy_hmac_secret`.
    """
    secret = _settings.ntfy_hmac_secret.encode("utf-8")
    msg = f"{reminder_id}|{action}|{exp}|{extra}".encode()
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()[:32]


def verify_callback_signature(reminder_id: str, action: str, exp: int, sig: str, extra: str = "") -> Optional[str]:
    """Validate an ntfy callback URL. Returns None on success, error string otherwise.

    Separate function so tests can exercise it without a live request.
    Constant-time compare to avoid timing oracle on the truncated HMAC.
    Callers that signed with an `extra` field MUST pass the same value here.
    """
    if not _settings.ntfy_hmac_secret:
        return "signing_disabled"
    if exp < int(time.time()):
        return "expired"
    expected = _sign_callback(reminder_id, action, exp, extra)
    if not hmac.compare_digest(expected, sig):
        return "bad_signature"
    return None


def _build_callback_url(
    reminder_id: str,
    action: str,
    extra_params: Optional[Dict[str, str]] = None,
    signed_extra: str = "",
) -> str:
    """Build a signed callback URL for an ntfy action button.

    `signed_extra` is bound into the HMAC so its corresponding query param
    is tamper-evident (used for snooze's `minutes`).
    """
    if not is_public_segment(reminder_id):
        # The URL is tokenless; BearerAuthMiddleware only exempts ids in its
        # one-segment charset, so this tap would 401 instead of acking.
        # log-safe: code-minted reminder id, never user text
        logger.warning(f"[NTFY] Reminder id {reminder_id[:40]!r} is outside the public-path charset; its taps will 401")
    exp = int(time.time()) + _settings.ntfy_ack_exp_seconds
    sig = _sign_callback(reminder_id, action, exp, signed_extra)
    base = _settings.ntfy_callback_base_url.rstrip("/")
    # Path-segment-encode reminder_id so ids with weird chars don't break the URL.
    rid = quote(reminder_id, safe="")
    url = f"{base}/api/reminder/{action}/{rid}?sig={sig}&exp={exp}"
    if extra_params:
        for key, val in extra_params.items():
            url += f"&{quote(key, safe='')}={quote(str(val), safe='')}"
    return url


async def deliver_via_ntfy(reminder_id: str, text: str, priority: Optional[int] = None) -> Dict[str, Any]:
    """Push a reminder to the ntfy topic with Done/Snooze action buttons.

    Fire-and-forget semantics: always returns a dict, never raises. Failures
    log and increment the fail metric but don't block the main reminder
    delivery path. No-op (returns `skipped=True`) when `NTFY_ENABLED=false`
    or required config is missing.
    """
    # Import here to avoid circular import at module load (metrics imports shared)
    from orchestrator.metrics import NTFY_PUSH_LATENCY, NTFY_PUSH_TOTAL

    if not _settings.ntfy_enabled:
        return {"success": False, "skipped": True, "reason": "disabled"}

    missing = [
        name
        for name, val in (
            ("NTFY_URL", _settings.ntfy_url),
            ("NTFY_CALLBACK_BASE_URL", _settings.ntfy_callback_base_url),
            ("NTFY_HMAC_SECRET", _settings.ntfy_hmac_secret),
        )
        if not val
    ]
    if missing:
        logger.warning(f"[NTFY] Enabled but missing config: {missing}; skipping push")
        NTFY_PUSH_TOTAL.labels(result="skipped", kind="reminder").inc()
        return {"success": False, "skipped": True, "reason": f"missing:{','.join(missing)}"}

    done_url = _build_callback_url(reminder_id, "ack")
    # Bind minutes into the HMAC so an eavesdropper on the open-tailnet ntfy
    # topic can't replay with a modified minutes value to burn the snooze
    # budget.
    snooze_url = _build_callback_url(reminder_id, "snooze", {"minutes": "10"}, signed_extra="10")

    # ntfy action-button format: semicolon-separated, comma-separated fields within
    # See https://docs.ntfy.sh/publish/#action-buttons
    actions_header = f"http, Done, {done_url}, clear=true; http, Snooze 10m, {snooze_url}, clear=true"

    push_prio = priority if priority is not None else _settings.ntfy_default_priority
    push_prio = max(1, min(5, push_prio))

    url = f"{_settings.ntfy_url.rstrip('/')}/{_settings.ntfy_topic}"
    headers = {
        "Title": "Jess reminder",
        "Priority": str(push_prio),
        "Tags": "bell",
        "Actions": actions_header,
    }

    t0 = time.time()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, content=text.encode("utf-8"), headers=headers)
        latency = time.time() - t0
        NTFY_PUSH_LATENCY.labels(kind="reminder").observe(latency)
        if resp.status_code in (200, 201, 202):
            logger.info(f"[NTFY] Pushed reminder {reminder_id} ({len(text)} chars, prio={push_prio})")
            NTFY_PUSH_TOTAL.labels(result="ok", kind="reminder").inc()
            return {"success": True, "latency_ms": int(latency * 1000)}
        # log-safe: ntfy server's own error body
        logger.warning(f"[NTFY] Push returned {resp.status_code}: {resp.text[:200]}")
        NTFY_PUSH_TOTAL.labels(result="fail", kind="reminder").inc()
        return {"success": False, "status_code": resp.status_code, "body": resp.text[:200]}
    except Exception as e:
        NTFY_PUSH_TOTAL.labels(result="fail", kind="reminder").inc()
        # Class only: the request headers carry the ntfy token and the signed
        # Done/Snooze URLs, which httpx can quote in its message.
        logger.error("[NTFY] Push failed: %s at %s", exc_brief(e), exc_where(e))
        return {"success": False, "error": exc_brief(e)}


def selfcare_action_for_reminder(reminder: Optional[Dict[str, Any]]) -> Optional[str]:
    """Selfcare action implied by tapping Done on a reminder, or None.

    Meal-plan cooking reminders (ids prefixed ``mp-``, see meal_planner) never
    count: their text is a model-written recipe name, and "Done" on a prep
    reminder doesn't mean anything was eaten — or that meds were taken.
    """
    if not reminder:
        return None
    if str(reminder.get("id", "")).startswith(("mp-", "pc-")):
        return None  # meal-plan cooking / weekly fridge-check reminders
    return infer_selfcare_action_from_text(reminder.get("text", "") or "")


def infer_selfcare_action_from_text(text: str) -> Optional[str]:
    """Return the selfcare action a reminder body corresponds to, or None.

    Case-insensitive word-boundary match against the canonical
    selfcare_manager.ACTION_KEYWORDS map (shared with the routine-step
    matcher). First hit wins; iteration order is medication > meal > water
    > movement, reflecting how painful a missed one is (loosely). Used by
    the ack route to fire the selfcare bridge.
    """
    if not text:
        return None
    # Import here so this module has no hard dependency on selfcare_manager
    # at load time (both modules import state_store; selfcare_manager also
    # imports routine_manager — lazy import prevents cycles).
    from orchestrator.selfcare_manager import ACTION_KEYWORDS

    haystack = text.lower()
    for action, keywords in ACTION_KEYWORDS.items():
        for kw in keywords:
            if re.search(rf"\b{re.escape(kw)}\b", haystack):
                return action
    return None


async def deliver_ack_confirm(title: str, message: str, reminder_id: Optional[str] = None) -> Dict[str, Any]:
    """Push a low-priority confirmation notification (F-011 ack/snooze feedback).

    Fire-and-forget: called from the ack/snooze routes via
    `asyncio.create_task` after the state mutation succeeds. Never
    raises. Gated by both `ntfy_enabled` (top-level kill-switch) AND
    `ntfy_confirm_enabled` (opt-in for this side-channel specifically,
    since some users will find the follow-up notification noisy).

    Uses priority=1 (iOS delivers quietly / auto-summarizes) and no
    action buttons. Separate from `deliver_via_ntfy` because the
    shape is intentionally different — we don't want a Done button
    on the confirmation itself.

    **Privacy note (security review finding):** the title stays
    generic (never contains action category like "Medication logged")
    because the ntfy topic is open-tailnet and titles are visible on
    lockscreens/notification lists without the body. Action-specific
    detail belongs in the body only. Callers already constrain the
    title on their side; we also enforce a 120-char cap here.
    """
    from orchestrator.metrics import NTFY_PUSH_TOTAL

    if not _settings.ntfy_enabled or not _settings.ntfy_confirm_enabled:
        return {"success": False, "skipped": True, "reason": "disabled"}

    if not _settings.ntfy_url:
        NTFY_PUSH_TOTAL.labels(result="skipped", kind="confirm").inc()
        return {"success": False, "skipped": True, "reason": "missing_url"}

    url = f"{_settings.ntfy_url.rstrip('/')}/{_settings.ntfy_topic}"
    # httpx defaults to ASCII-encoded headers; non-ASCII chars (emoji U+2713,
    # U+1F4A4, etc.) would crash the POST before it ever hits the wire. ntfy
    # server decodes Title as UTF-8, so we build the headers as a list of
    # (name, utf-8 bytes) tuples — httpx will accept raw bytes unchanged.
    # The 120-char cap is on the pre-encoded string so the UTF-8 byte length
    # can be larger (but still reasonable).
    title_bytes = title[:120].encode("utf-8")
    headers = [
        ("Title", title_bytes),  # cap so a huge title can't bloat the push
        ("Priority", b"1"),
        ("Tags", b"white_check_mark"),
    ]

    # Include reminder_id in failure logs for Loki correlation with the
    # original push line (`[NTFY] Pushed reminder <id>`). Success stays
    # silent to avoid log noise on frequent ack taps.
    rid_hint = f" rid={reminder_id}" if reminder_id else ""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, content=message.encode("utf-8"), headers=headers)
        if resp.status_code in (200, 201, 202):
            NTFY_PUSH_TOTAL.labels(result="ok", kind="confirm").inc()
            return {"success": True}
        logger.warning(f"[NTFY-CONFIRM] Push returned {resp.status_code}{rid_hint}")
        NTFY_PUSH_TOTAL.labels(result="fail", kind="confirm").inc()
        return {"success": False, "status_code": resp.status_code}
    except Exception as e:
        NTFY_PUSH_TOTAL.labels(result="fail", kind="confirm").inc()
        logger.error("[NTFY-CONFIRM] Push failed%s: %s at %s", rid_hint, exc_brief(e), exc_where(e))
        return {"success": False, "error": exc_brief(e)}
