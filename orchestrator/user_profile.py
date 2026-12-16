"""
User Profile — Loads user-specific configuration from YAML.

Replaces all hardcoded personal data (names, addresses, speakers, sensors, etc.)
with a configurable profile. Each deployment ships its own user_profile.yaml
(see user_profile.example.yaml for the template).

Priority: env vars > profile YAML > built-in defaults
"""

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

from orchestrator.work_hours import DEFAULT_DAYS, DEFAULT_END, DEFAULT_START, WEEKDAYS

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Default values (used when no profile YAML exists)
# ---------------------------------------------------------------------------
_DEFAULTS = {
    "user": {
        "name": "User",
        "home_address": "",
        "timezone": "America/Chicago",
    },
    "assistant": {
        "name": "Jess",
        "voice": "jessica",
        "personality": "warm, friendly, supportive ADHD coach",
    },
    "speakers": {
        "default": "media_player.office_max",
        "morning_briefing": "media_player.bedroom_pair",
        "focus_audio": "media_player.office_max",
        "aliases": {},
    },
    "notifications": {
        "mobile_service": "",
        "title": "Reminder",
    },
    "sensors": {
        "temperature": {
            "closet": "sensor.closet_temperature",
            "ambient": "sensor.kitchen_temperature",
            "warning": 80,
            "critical": 85,
        },
    },
    "coaching": {
        "default_mode": "explainer",
        "grounding_preference": "only_when_high",
        "adhd_mode": True,
        "tone_preference": "",
    },
    "finance": {
        "monthly_discretionary": 1000,
        "retirement_target_age": 62,
        "current_age": 30,
    },
    # Work hours (work_hours.py): inside this window work tasks/projects come
    # first, outside it personal ones do.
    "work": {
        "days": list(DEFAULT_DAYS),
        "start": DEFAULT_START,
        "end": DEFAULT_END,
    },
}


# Full day names a hand-edited profile may use for work.days.
_DAY_NAMES = {name: day for day, name in zip(WEEKDAYS, (
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
), strict=True)}  # fmt: skip


def _clock(value: Any, default: str) -> str:
    """A work.start / work.end value as "HH:MM". PyYAML reads an unquoted
    ``17:30`` as the base-60 integer 1050 (minutes past midnight), so a plain
    number in that range is turned back into a time; anything else is kept as
    written for work_hours to judge (it falls back to the defaults)."""
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 24 * 60:
        return f"{value // 60:02d}:{value % 60:02d}"
    if value is None or value == "":
        return default
    return str(value)


def _work_days(value: Any) -> list[str]:
    """work.days as 3-letter weekdays in calendar order. A non-list falls back
    to the default workdays; unknown names are dropped (counted in a warning,
    never echoed)."""
    if not isinstance(value, (list, tuple)):
        if value is not None:
            logger.warning("[PROFILE] work.days is not a list; using Monday to Friday")
        return list(DEFAULT_DAYS)
    wanted, unknown = set(), 0
    for raw in value:
        word = str(raw).strip().lower()
        day = word if word in WEEKDAYS else _DAY_NAMES.get(word)
        if day:
            wanted.add(day)
        else:
            unknown += 1
    if unknown:
        logger.warning("[PROFILE] work.days: %d unrecognized day name(s) ignored", unknown)
    return [d for d in WEEKDAYS if d in wanted]


# ---------------------------------------------------------------------------
# Dataclass
# ---------------------------------------------------------------------------


@dataclass
class UserProfile:
    """All user-specific configuration in one place."""

    # User identity
    user_name: str = "User"
    home_address: str = ""
    timezone: str = "America/Chicago"

    # Assistant identity
    assistant_name: str = "Jess"
    assistant_voice: str = "jessica"
    assistant_personality: str = "warm, friendly, supportive ADHD coach"

    # Speaker entity IDs
    default_speaker: str = "media_player.office_max"
    morning_briefing_speaker: str = "media_player.bedroom_pair"
    focus_audio_player: str = "media_player.office_max"
    speaker_aliases: Dict[str, str] = field(default_factory=dict)

    # Notifications
    mobile_notify_service: str = ""  # deprecated: single service (backward compat)
    mobile_notify_services: list[str] = field(default_factory=list)  # list of notify services
    notification_title: str = "Reminder"

    # Temperature sensors
    closet_temp_sensor: str = "sensor.closet_temperature"
    ambient_temp_sensor: str = "sensor.kitchen_temperature"
    temp_warning: float = 80.0
    temp_critical: float = 85.0

    # Coaching
    default_mode: str = "explainer"
    grounding_preference: str = "only_when_high"
    adhd_mode: bool = True
    # Empty string = fall back to get_tone_constraint(user) in prompt_builder.
    # Settings page writes "warm" | "balanced" | "direct" here to override.
    tone_preference: str = ""

    # Finance defaults
    monthly_discretionary: float = 1000.0
    retirement_target_age: int = 62
    current_age: int = 30

    # Work hours (work_hours.py). Settings → Work Hours writes these.
    work_days: list[str] = field(default_factory=lambda: list(DEFAULT_DAYS))
    work_start: str = DEFAULT_START
    work_end: str = DEFAULT_END

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "UserProfile":
        """Build a UserProfile from a parsed YAML dict."""
        user = data.get("user", {})
        assistant = data.get("assistant", {})
        speakers = data.get("speakers", {})
        notifications = data.get("notifications", {})
        sensors = data.get("sensors", {})
        temp = sensors.get("temperature", {})
        coaching = data.get("coaching", {})
        finance = data.get("finance", {})
        work = data.get("work") or {}
        if not isinstance(work, dict):
            work = {}

        return cls(
            user_name=user.get("name", _DEFAULTS["user"]["name"]),
            home_address=user.get("home_address", _DEFAULTS["user"]["home_address"]),
            timezone=user.get("timezone", _DEFAULTS["user"]["timezone"]),
            assistant_name=assistant.get("name", _DEFAULTS["assistant"]["name"]),
            assistant_voice=assistant.get("voice", _DEFAULTS["assistant"]["voice"]),
            assistant_personality=assistant.get("personality", _DEFAULTS["assistant"]["personality"]),
            default_speaker=speakers.get("default", _DEFAULTS["speakers"]["default"]),
            morning_briefing_speaker=speakers.get("morning_briefing", _DEFAULTS["speakers"]["morning_briefing"]),
            focus_audio_player=speakers.get("focus_audio", _DEFAULTS["speakers"]["focus_audio"]),
            speaker_aliases=speakers.get("aliases", {}),
            mobile_notify_service=notifications.get("mobile_service", _DEFAULTS["notifications"]["mobile_service"]),
            mobile_notify_services=notifications.get("mobile_services", []),
            notification_title=notifications.get("title", _DEFAULTS["notifications"]["title"]),
            closet_temp_sensor=temp.get("closet", _DEFAULTS["sensors"]["temperature"]["closet"]),
            ambient_temp_sensor=temp.get("ambient", _DEFAULTS["sensors"]["temperature"]["ambient"]),
            temp_warning=float(temp.get("warning", _DEFAULTS["sensors"]["temperature"]["warning"])),
            temp_critical=float(temp.get("critical", _DEFAULTS["sensors"]["temperature"]["critical"])),
            default_mode=coaching.get("default_mode", _DEFAULTS["coaching"]["default_mode"]),
            grounding_preference=coaching.get("grounding_preference", _DEFAULTS["coaching"]["grounding_preference"]),
            adhd_mode=bool(coaching.get("adhd_mode", _DEFAULTS["coaching"]["adhd_mode"])),
            tone_preference=str(coaching.get("tone_preference", _DEFAULTS["coaching"]["tone_preference"]) or ""),
            monthly_discretionary=float(
                finance.get("monthly_discretionary", _DEFAULTS["finance"]["monthly_discretionary"])
            ),
            retirement_target_age=int(
                finance.get("retirement_target_age", _DEFAULTS["finance"]["retirement_target_age"])
            ),
            current_age=int(finance.get("current_age", _DEFAULTS["finance"]["current_age"])),
            work_days=_work_days(work.get("days", DEFAULT_DAYS)),
            work_start=_clock(work.get("start"), DEFAULT_START),
            work_end=_clock(work.get("end"), DEFAULT_END),
        )


# ---------------------------------------------------------------------------
# Loader — finds and loads the profile YAML
# ---------------------------------------------------------------------------


def _find_profile_path() -> Optional[Path]:
    """Search for user_profile.yaml in standard locations."""
    # Env var override
    env_path = os.environ.get("USER_PROFILE_PATH")
    if env_path:
        p = Path(env_path)
        if p.exists():
            return p

    # Check /app/ (Docker container) then working directory
    candidates = [
        Path("/app/user_profile.yaml"),
        Path("/app/user_profile.yml"),
        Path("user_profile.yaml"),
        Path("user_profile.yml"),
    ]
    for c in candidates:
        if c.exists():
            return c

    return None


_OVERRIDES_PATH = os.environ.get("USER_PROFILE_OVERRIDES_PATH", "/app/data/user_profile_overrides.yaml")


def _load_yaml_safe(path: Path) -> Dict[str, Any]:
    try:
        import yaml

        with open(path) as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}
    except Exception as e:  # noqa: BLE001
        logger.error(f"[PROFILE] Failed to load {path}: {e}")
        return {}


def _deep_merge(base: Dict[str, Any], overlay: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge overlay into base. Overlay scalars overwrite base."""
    out = dict(base)
    for k, v in overlay.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_profile() -> UserProfile:
    """Load user profile from YAML files, falling back to defaults.

    Priority: env vars > overrides YAML > base profile YAML > built-in defaults.

    The overrides file (`/app/data/user_profile_overrides.yaml` by default)
    holds settings-page edits — the base profile is mounted read-only in
    most deployments so saving in-place is not possible.
    """
    profile_path = _find_profile_path()

    base: Dict[str, Any] = {}
    if profile_path:
        base = _load_yaml_safe(profile_path)
        if base:
            logger.info(f"[PROFILE] Loaded base from {profile_path}")
    else:
        logger.info("[PROFILE] No user_profile.yaml found, using defaults")

    overrides = _load_yaml_safe(Path(_OVERRIDES_PATH))
    if overrides:
        logger.info(f"[PROFILE] Applying overrides from {_OVERRIDES_PATH}")

    merged = _deep_merge(base, overrides)
    profile = UserProfile.from_dict(merged) if merged else UserProfile()

    # Env var overrides (highest priority)
    _apply_env_overrides(profile)

    logger.info("[PROFILE] Loaded (user name set: %s)", bool(profile.user_name))
    return profile


def _apply_env_overrides(profile: UserProfile) -> None:
    """Override profile values with env vars where set."""
    mapping = {
        "USER_NAME": "user_name",
        "ASSISTANT_NAME": "assistant_name",
        "TTS_VOICE": "assistant_voice",
        "HOME_ADDRESS": "home_address",
        "TZ": "timezone",
        "REMINDER_SPEAKER": "default_speaker",
        "MORNING_BRIEFING_SPEAKER": "morning_briefing_speaker",
        "FOCUS_AUDIO_PLAYER": "focus_audio_player",
        "MOBILE_NOTIFY": "mobile_notify_service",
        "NOTIFICATION_TITLE": "notification_title",
        "CLOSET_TEMP_SENSOR": "closet_temp_sensor",
        "AMBIENT_TEMP_SENSOR": "ambient_temp_sensor",
        "CLOSET_TEMP_WARNING": "temp_warning",
        "CLOSET_TEMP_CRITICAL": "temp_critical",
    }
    for env_key, attr in mapping.items():
        val = os.environ.get(env_key)
        if val is not None:
            current = getattr(profile, attr)
            if isinstance(current, float):
                setattr(profile, attr, float(val))
            elif isinstance(current, int):
                setattr(profile, attr, int(val))
            else:
                setattr(profile, attr, val)


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_profile: Optional[UserProfile] = None


def get_profile() -> UserProfile:
    """Get or create the singleton UserProfile."""
    global _profile
    if _profile is None:
        _profile = load_profile()
    return _profile


def reload_profile() -> UserProfile:
    """Force reload the profile from disk.

    Mutates the existing singleton in place so callers that captured
    `shared.profile` at import time (orchestrator/shared.py:32, plus a
    dozen other modules) see the new values without a restart.
    """
    global _profile
    fresh = load_profile()
    if _profile is None:
        _profile = fresh
    else:
        for f in fresh.__dataclass_fields__:
            setattr(_profile, f, getattr(fresh, f))
    return _profile


def save_profile_partial(updates: Dict[str, Any]) -> UserProfile:
    """Merge partial updates into the writable overrides YAML + reload.

    Used by `/api/config/identity` and `/api/config/work_hours` PUT. Writes to
    `/app/data/user_profile_overrides.yaml` (writable mount), not the
    read-only base `user_profile.yaml`. `load_profile()` merges the
    overrides on top of the base. Unknown keys are silently ignored
    (rejected upstream by Pydantic schema).
    """
    from orchestrator.config_writer import atomic_write_yaml

    overrides_path = Path(_OVERRIDES_PATH)

    raw = _load_yaml_safe(overrides_path)

    section_map = {
        "user_name": ("user", "name"),
        "home_address": ("user", "home_address"),
        "timezone": ("user", "timezone"),
        "assistant_name": ("assistant", "name"),
        "assistant_voice": ("assistant", "voice"),
        "assistant_personality": ("assistant", "personality"),
        "default_mode": ("coaching", "default_mode"),
        "grounding_preference": ("coaching", "grounding_preference"),
        "adhd_mode": ("coaching", "adhd_mode"),
        "tone_preference": ("coaching", "tone_preference"),
        "work_days": ("work", "days"),
        "work_start": ("work", "start"),
        "work_end": ("work", "end"),
    }
    for key, value in updates.items():
        target = section_map.get(key)
        if target is None:
            continue
        section, field_name = target
        raw.setdefault(section, {})[field_name] = value

    atomic_write_yaml(overrides_path, raw)
    return reload_profile()
