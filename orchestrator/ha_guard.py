"""Shared guard for every Home Assistant service call that a user or the model
can steer: the chat ``home_assistant`` tool (``tool_handlers``), the legacy
natural-language path (``ha_integration.execute_command`` — fast path and
``POST /api/ha/command``) and the structured ``POST /api/ha/command`` body.

One policy, enforced in one place:
- only the domains listed in the tool schema (``HA_LISTED_DOMAINS``);
- never a denied entity (``HA_TOOL_DENY_ENTITIES`` globs + the Helios plug,
  which only the gated ``helios_power`` tool controls);
- never a device-setting entity from chat or the NLP path — HA
  entity_category ``config`` / ``diagnostic``, an id naming a
  camera/motion/privacy/recording/LED-style setting, or a scene/group with
  such a member (``device_setting_reason``); only the signed-in dashboard
  (``allow_device_settings=True``) may change those;
- only allow-listed services per domain (no unlock, no cover open);
- targeting keys stripped from ``data`` so a call can't re-aim at another entity;
- ``media_player.play_media`` only plays an operator-saved media preset
  (``media_presets.py``: ``data.preset`` by name, or a preset's own id) or the
  orchestrator's own audio/stream URLs (other data keys dropped). Any other
  ``media-source://`` id or URL is refused before HA: the model has no way to
  find a real one, so it would be made up. ``media_player.join`` only groups
  listed, non-denied media players. A sleep timer's ``minutes`` is taken out
  by the chat tool before this guard (``media_sleep_timer.split_minutes``);
  on any other path play_media drops it with the other unknown keys, and the
  tool's own ``sleep_timer`` service is never in ``HA_ALLOWED_SERVICES``.

Internal callers (reminder announcements, focus audio, routines) go through
``HomeAssistantClient.call_service`` directly and are not subject to this —
their targets come from operator config, not user text, except the focus
audio speaker, which ``start_focus`` lets the model pick. ``call_service``
still checks every id / service against ``ENTITY_ID_RE`` / ``SERVICE_RE``.

``shared`` is imported lazily: ``shared`` imports ``ha_integration``, which
imports this module.
"""

from __future__ import annotations

import fnmatch
import logging
import re
from typing import Any, Dict, Optional, Tuple

from orchestrator import ha_registry
from orchestrator.bearer_auth import is_public_segment
from orchestrator.config import settings

logger = logging.getLogger(__name__)

# Domains listed in the home_assistant tool schema, in listing order.
HA_LISTED_DOMAINS = ("light", "switch", "fan", "climate", "cover", "scene", "lock", "media_player")

# Keys that would re-target a service call at other entities/areas.
HA_TARGET_KEYS = (
    "entity_id",
    "area_id",
    "device_id",
    "label_id",
    "floor_id",
    "target",
    "entities",
    "snapshot_entities",
    "scene_id",
)

# Services that may be called, per domain. An allow-list, not a deny-list:
# services like scene.apply / scene.create take their own entity map and
# would bypass every check here.
HA_ALLOWED_SERVICES = {
    "light": {"turn_on", "turn_off", "toggle"},
    "switch": {"turn_on", "turn_off", "toggle"},
    "fan": {"turn_on", "turn_off", "toggle", "set_percentage", "oscillate", "set_preset_mode", "set_direction"},
    "climate": {"set_temperature", "set_hvac_mode", "set_fan_mode", "set_preset_mode", "turn_on", "turn_off"},
    "scene": {"turn_on"},
    "media_player": {
        "play_media",
        "media_play",
        "media_pause",
        "media_stop",
        "media_next_track",
        "media_previous_track",
        "volume_set",
        "volume_up",
        "volume_down",
        "volume_mute",
        "turn_on",
        "turn_off",
        "select_source",
        "shuffle_set",
        "repeat_set",
        "join",
        "unjoin",
    },
    # Closing/locking only. Opening or unlocking needs a confirmation flow chat
    # doesn't have yet (no such entities today — this guards the day one is added).
    "cover": {"close_cover", "stop_cover", "close_cover_tilt", "stop_cover_tilt"},
    "lock": {"lock"},
}

# Always ``fullmatch``: ``re.match`` with ``$`` also accepts a trailing newline.
# ``HomeAssistantClient.call_service`` checks every call against these too.
ENTITY_ID_RE = re.compile(r"[a-z_]{1,64}\.[a-z0-9_]{1,128}")
SERVICE_RE = re.compile(r"[a-z_]{1,64}")
_JOIN_MAX_MEMBERS = 16
# play_media / join keep only these data keys: HA's play_media also takes a
# nested `media` object (rewritten to the top level) and `extra` (Cast image
# URLs the device fetches), either of which would bypass the URL check.
# `preset` is ours: resolved to the preset's id here and never sent to HA.
_MEDIA_DATA_KEYS = {
    "play_media": {"media_content_id", "media_content_type", "announce", "enqueue", "preset"},
    "join": {"group_members"},
}


def ha_tool_denied(entity_id: str) -> bool:
    """Entities chat/NLP control must never touch (and never list):
    HA_TOOL_DENY_ENTITIES globs plus the Helios plug, which is controlled only
    through the gated helios_power tool."""
    from orchestrator import shared

    patterns = [p.strip().lower() for p in (shared.HA_TOOL_DENY_ENTITIES or "").split(",") if p.strip()]
    if shared.HELIOS_PLUG_ENTITY:
        # Any domain: a switch_as_x / group wrapper keeps the object id.
        patterns.append("*." + shared.HELIOS_PLUG_ENTITY.split(".", 1)[-1].strip().lower())
    return any(fnmatch.fnmatchcase(entity_id, p) for p in patterns)


# HA entity categories that mark a device's own settings / health, not the
# thing it controls. Chat and the NLP path never touch these.
DEVICE_SETTING_CATEGORIES = frozenset({"config", "diagnostic"})

# Applied to every entity, registry or not: many camera integrations expose
# "camera enabled" / motion / privacy switches with no entity_category, and
# YAML entities have no registry entry at all. An object-id word (trailing
# digits and a plural "s" dropped) in this set — or "camera" anywhere, or a
# word ending in "cam" (frontcam, webcam) — marks a device setting. Errs on
# refusing: a camera floodlight or a motion-named hall light is refused from
# chat too; the dashboard can still switch it.
_DEVICE_SETTING_WORDS = frozenset(
    {
        "cam",
        "motion",
        "privacy",
        "detection",
        "detect",
        "detector",
        "record",
        "recording",
        "snapshot",
        "surveillance",
        "led",
        "indicator",
        "doorbell",
        "chime",
        "siren",
        "alarm",
        "ir",
        "infrared",
        "ptz",
        "autotrack",
        "autotracking",
        "ftp",
        "notification",
        "notify",
        "email",
    }
)
_DEVICE_SETTING_SUBSTRINGS = ("camera", "status_light")
# Words that name the device itself in these domains (an LED strip light, a
# record player), so they only count elsewhere. A plug's status-LED light is
# category config and still caught by the registry.
_DOMAIN_ORDINARY_WORDS = {"light": {"led", "indicator"}, "media_player": {"record"}}
# Marker in the refusal text, for callers counting device-setting refusals.
DEVICE_SETTING_REFUSAL = "is a device setting"


def _name_is_device_setting(entity_id: str) -> bool:
    domain, _, object_id = entity_id.lower().partition(".")
    ordinary = _DOMAIN_ORDINARY_WORDS.get(domain, set())
    if any(sub in object_id for sub in _DEVICE_SETTING_SUBSTRINGS):
        return True
    for word in object_id.split("_"):
        word = word.rstrip("0123456789")
        if word.endswith("s") and len(word) > 3:
            word = word[:-1]
        if word in ordinary:
            continue
        if word in _DEVICE_SETTING_WORDS or (word.endswith("cam") and len(word) > 3):
            return True
    return False


def _direct_device_setting_reason(entity_id: str) -> Optional[str]:
    category = (ha_registry.cached_meta().get(entity_id) or {}).get("category")
    if category in DEVICE_SETTING_CATEGORIES:
        return "registry"
    if _name_is_device_setting(entity_id):
        return "name"
    return None


def device_setting_reason(entity_id: str) -> Optional[str]:
    """Why ``entity_id`` counts as a device setting — ``"registry"`` (HA
    entity_category config / diagnostic, from the cached registry), ``"name"``
    (object id names a camera/motion/privacy/LED-style setting) or
    ``"member"`` (a scene or group whose members include one) — or None."""
    reason = _direct_device_setting_reason(entity_id)
    if reason:
        return reason
    # Scenes and groups list their members in the state's entity_id
    # attribute; turning one on would reach the members unguarded.
    from orchestrator import shared

    client = getattr(shared, "ha_client", None)
    entity = client.get_entity(entity_id) if client is not None else None
    members = (entity.attributes or {}).get("entity_id") if entity is not None else None
    if isinstance(members, list) and any(isinstance(m, str) and _direct_device_setting_reason(m) for m in members):
        return "member"
    return None


def ha_device_setting(entity_id: str) -> bool:
    """True for an entity chat must not change: one that configures or
    reports on a device rather than being the device (see
    ``device_setting_reason``)."""
    return device_setting_reason(entity_id) is not None


def ha_entity_allowed(entity_id: str) -> bool:
    """Listed domain and not denied — what may be shown or targeted at all."""
    return (
        isinstance(entity_id, str) and entity_id.split(".", 1)[0] in HA_LISTED_DOMAINS and not ha_tool_denied(entity_id)
    )


def _allowed_jess_audio(media_id: str) -> bool:
    """What the orchestrator itself plays: the configured focus streams
    (exact, operator-set) and its /api/audio/ clips. Media presets are
    checked before this (``_check_play_media``). Anything else would turn a
    speaker into a fetcher of an arbitrary URL (HA does the GET, on the LAN),
    or, for a media-source:// id, a made-up station or file (or tts, which
    speaks arbitrary text past the announcement DND gate, or a camera feed)."""
    from orchestrator import shared

    streams = {getattr(shared, "FOCUS_AUDIO_LOFI_URL", ""), getattr(shared, "FOCUS_AUDIO_COFFEE_URL", "")}
    if media_id in {s for s in streams if s}:
        return True
    if any(c.isspace() for c in media_id) or ".." in media_id or media_id.startswith("media-source://"):
        return False
    base = (settings.orchestrator_url or "").rstrip("/")
    prefix = f"{base}/api/audio/"
    # One clip filename, the same rule the tokenless /api/audio/ route gets:
    # "%2e%2e%2f..." or a second segment would make HA fetch another path.
    if not (bool(base) and media_id.startswith(prefix) and is_public_segment(media_id[len(prefix) :])):
        return False
    # Never a live voice-satellite reply stream (audio_stream.py): the model has
    # no reason to replay one, and a leaked name must not become "play my
    # private answer in another room".
    from orchestrator.audio_stream import is_stream_name

    return not is_stream_name(media_id[len(prefix) :])


def _check_play_media(data: Dict[str, Any]) -> Optional[str]:
    """Resolve ``data.preset`` (or a preset name sent as the media id) to the
    saved preset's id and type; otherwise allow only a preset's own id or
    Jess's own audio. Mutates ``data``; ``preset`` never reaches HA."""
    from orchestrator import media_presets
    from orchestrator.metrics import HA_PLAY_MEDIA_TOTAL

    presets = media_presets.load_presets()

    def count(result: str, preset: Optional[media_presets.MediaPreset] = None) -> None:
        HA_PLAY_MEDIA_TOTAL.labels(result=result).inc()
        # Position in saved order, never the name: ties an HA 500 for a station
        # that has gone to its preset (Settings → Media presets, row index+1).
        index = presets.index(preset) if preset is not None else "-"
        logger.info(f"[HA] play_media: result={result} preset_index={index} presets={len(presets)}")

    def refuse(asked: Any) -> str:
        if not presets:
            count("none_configured")
        else:
            count("raw_refused" if asked is None else "unknown")
        return media_presets.no_match_refusal(asked, presets)

    def play(preset: media_presets.MediaPreset) -> None:
        data["media_content_id"] = preset.media_content_id
        data["media_content_type"] = preset.media_content_type
        count("preset", preset)

    asked = data.pop("preset", None)
    media_id = data.get("media_content_id")
    if asked is not None:
        # An id or URL in the preset slot is a made-up id, not a name: never
        # match it by its words ("https://x/rain.mp3" is not "Rain").
        if not (isinstance(asked, str) and media_presets.looks_like_name(asked)):
            return refuse(None)
        preset = media_presets.find_preset(asked, presets)
        if preset is None:
            return refuse(asked)
        play(preset)
        return None
    if not isinstance(media_id, str) or not media_id:
        count("missing")
        return 'Failed: play_media needs data {"preset": "<name>"}. Nothing was changed.'
    if len(media_id) > media_presets.ID_MAX:
        return refuse(None)
    # A preset name sent as the media id. Only text worded like a name (no
    # "/", ".", ":", "_") gets here, so an id or path ("radio_browser/abc",
    # "/api/audio/x.mp3") never matches a preset by its words.
    if media_presets.looks_like_name(media_id):
        preset = media_presets.find_preset(media_id, presets)
        if preset is None:
            return refuse(media_id)
        play(preset)
        return None
    preset = media_presets.preset_for_id(media_id, presets)
    if preset is not None:
        play(preset)
        return None
    if _allowed_jess_audio(media_id):
        count("jess_audio")
        return None
    return refuse(None)


def _check_media_data(service: str, data: Dict[str, Any]) -> Optional[str]:
    if service == "play_media":
        return _check_play_media(data)
    if service == "join":
        members = data.get("group_members")
        if isinstance(members, str):
            members = [members]
        if not isinstance(members, list) or not members or len(members) > _JOIN_MAX_MEMBERS:
            return "Failed: join needs a group_members list of media players. Nothing was changed."
        for m in members:
            if (
                not isinstance(m, str)
                or not ENTITY_ID_RE.fullmatch(m)
                or not m.startswith("media_player.")
                or ha_tool_denied(m)
            ):
                return "Failed: join can only group media players that chat may control. Nothing was changed."
        data["group_members"] = members
    return None


def check_ha_call(
    entity_id: Any, service: Any, data: Any = None, *, allow_device_settings: bool = False
) -> Tuple[Optional[str], Dict[str, Any]]:
    """Validate one steerable HA service call.

    ``allow_device_settings`` is True only for the structured dashboard call
    (``POST /api/ha/command`` body — the signed-in owner's /home "Device
    settings" card). Chat and the NLP path leave it False, so a prompt-injected
    email or page can't make the model switch off a camera or its motion
    detection. Callers should ``await ha_registry.ensure_fresh`` first so the
    category check sees a warm cache.

    Returns ``(refusal, data)``: ``refusal`` is a user-facing "Failed: …
    Nothing was changed." string, or None when the call may proceed with the
    returned, sanitised ``data`` (targeting keys removed). Never logs the data
    values (they can be user text).
    """
    if not entity_id or not service:
        return "Missing entity_id or service", {}
    if not isinstance(entity_id, str) or not isinstance(service, str):
        return "Failed: entity_id and service must be strings. Nothing was changed.", {}
    if data is not None and not isinstance(data, dict):
        return 'Failed: data must be an object, e.g. {"brightness": 128}. Nothing was changed.', {}
    if not ENTITY_ID_RE.fullmatch(entity_id) or not SERVICE_RE.fullmatch(service):
        return "Failed: entity_id must look like 'light.kitchen' and service like 'turn_on'. Nothing was changed.", {}

    domain = entity_id.split(".", 1)[0]
    if domain not in HA_LISTED_DOMAINS:
        return f"Failed: the {domain} domain can't be controlled from chat. Nothing was changed.", {}
    if ha_tool_denied(entity_id):
        return f"Failed: {entity_id} can't be controlled from chat. Nothing was changed.", {}
    if not allow_device_settings and ha_device_setting(entity_id):
        return (
            f"Failed: {entity_id} {DEVICE_SETTING_REFUSAL} and can't be changed from chat. Nothing was changed.",
            {},
        )
    if service not in HA_ALLOWED_SERVICES.get(domain, set()):
        if domain in ("cover", "lock"):
            return (
                f"Failed: {domain}.{service} needs a confirmation step chat doesn't have yet. Nothing was changed.",
                {},
            )
        return f"Failed: {domain}.{service} isn't available from chat. Nothing was changed.", {}

    clean = {k: v for k, v in (data or {}).items() if k not in HA_TARGET_KEYS}
    if domain == "media_player":
        if service in _MEDIA_DATA_KEYS:
            clean = {k: v for k, v in clean.items() if k in _MEDIA_DATA_KEYS[service]}
        refusal = _check_media_data(service, clean)
        if refusal:
            return refusal, {}
    return None, clean
