"""Media presets: the sounds and music Jess may play on a speaker, by name.

Why: the model has no way to find a real media id (no media-library browse,
no radio search), so left alone it makes one up and HA answers 500. On
2026-12-13 it invented three radio_browser station ids for "meditation
music at bedtime". Presets are the operator's short allow-list of real
items. The model only ever names one; it never handles an id.

Storage: ``MEDIA_PRESETS_PATH`` (``settings.media_presets_path``, default
``/app/data/media_presets.yaml``),
written by Settings → Media presets (``PUT /api/config/media_presets``).
A hand edit is picked up on the next read (mtime + size check); an entry
that doesn't validate is skipped and logged by index, never by value.

```yaml
presets:
  - name: Rain
    media_content_id: media-source://radio_browser/<station uuid>
  - name: Meditation
    media_content_id: https://stream.example/meditation.mp3
    media_content_type: music        # optional, default "music"
```

What an item may point at (``validate_media_id``):
- ``media-source://radio_browser/<station uuid>``: HA's Radio Browser
  integration resolves it. A UUID only, never a browse folder;
- ``media-source://media_source/<path>``: a file in HA's own media folder;
- an ``http(s)://`` stream URL, with no ``user:password@`` and not a
  loopback / link-local / unspecified host (HA runs on the host network).
  Checked on the literal host, not on DNS or redirects: a name that resolves
  to loopback, or a stream that redirects there, passes. It catches mistakes;
  it is not the SSRF boundary (operator-set only; no tool writes presets).
Nothing else (no ``media-source://tts`` or camera ids, no ``file:``). A radio
preset's stream URL is whatever radio-browser.info lists for that station
today, so whoever edits that public entry picks what HA fetches.

How it is used:
- ``tool_definitions.get_ha_tool_definition`` lists the names
  (``schema_listing``), sorted, in the static home_assistant schema. That
  text is part of the llama.cpp prompt-cache prefix, so it depends only on
  the saved names and changes only when the operator saves;
- the model calls ``play_media`` with ``data: {"preset": "<name>"}``;
  ``ha_guard`` resolves it here (``find_preset``) and sends the stored id.
  A raw ``media-source://`` id from chat is refused unless it is a preset's
  own id, so a made-up id never reaches HA;
- an unknown name, or no presets at all, comes back as a "Failed: …" tool
  result that tells the model to say there is nothing to play.

Trust: the operator sets these behind the dashboard login; no tool writes
them. Names still reach the system prefix, so they are limited to plain
characters (letters, digits, space, ``'&-``) and capped short, like HA
friendly names in the entity listing.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import threading
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit

import yaml

from orchestrator.config import settings

logger = logging.getLogger(__name__)

PRESETS_PATH = settings.media_presets_path

MAX_PRESETS = 24
NAME_MAX = 32
ID_MAX = 2048
# Longest text the model may name a preset with ("rain sounds please").
ASKED_MAX = 64
DEFAULT_CONTENT_TYPE = "music"

RADIO_PREFIX = "media-source://radio_browser/"
LIBRARY_PREFIX = "media-source://media_source/"

_NAME_RE = re.compile(r"[A-Za-z0-9 '&-]+")
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_CONTENT_TYPE_RE = re.compile(r"[a-z0-9][a-z0-9/._+-]{0,39}")
# Where Settings → Media presets lives, for the refusals the model relays.
SETTINGS_HINT = "Settings → Media presets"


@dataclass(frozen=True)
class MediaPreset:
    name: str
    media_content_id: str
    media_content_type: str = DEFAULT_CONTENT_TYPE


def name_key(name: str) -> str:
    """Match key: lowercase words of letters/digits ("White-noise " → "white noise")."""
    text = unicodedata.normalize("NFKC", name).lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


# Phone keyboards type curly apostrophes ("Mom’s rain"); NFKC keeps them.
_APOSTROPHES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u02bc": "'"})


def validate_name(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("name must be text")
    name = " ".join(unicodedata.normalize("NFKC", value).translate(_APOSTROPHES).split())
    if not name:
        raise ValueError("name can't be blank")
    if len(name) > NAME_MAX:
        raise ValueError(f"name must be at most {NAME_MAX} characters")
    if not _NAME_RE.fullmatch(name) or not name_key(name):
        raise ValueError("name may use only letters, digits, spaces and ' & -")
    return name


def _has_control(text: str) -> bool:
    # Any whitespace but a plain space (newline, tab, NBSP, line separators)
    # and any format/control character (zero-width, bidi overrides).
    return any((c.isspace() and c != " ") or unicodedata.category(c) in ("Cc", "Cf") for c in text)


def validate_media_id(value: Any) -> str:
    """Normalise one preset's media id, or raise ValueError (the message never
    repeats the value: it can reach logs)."""
    if not isinstance(value, str):
        raise ValueError("media id must be text")
    media_id = value.strip()
    if not media_id:
        raise ValueError("media id can't be blank")
    if len(media_id) > ID_MAX:
        raise ValueError(f"media id must be at most {ID_MAX} characters")
    if _has_control(media_id):
        raise ValueError("media id has a line break, tab or hidden character")

    if media_id.startswith(RADIO_PREFIX):
        station = media_id[len(RADIO_PREFIX) :].lower()
        if not _UUID_RE.fullmatch(station):
            raise ValueError(
                "a radio station id is media-source://radio_browser/ followed by the station's UUID "
                "(its stationuuid on radio-browser.info)"
            )
        return RADIO_PREFIX + station
    if media_id.startswith(LIBRARY_PREFIX):
        # Decoded first: "%2e%2e" is ".." to HA (which checks again anyway).
        path = unquote(media_id[len(LIBRARY_PREFIX) :])
        segments = path.split("/")
        if _has_control(path):
            raise ValueError("media id has a line break, tab or hidden character")
        if not path or path.startswith("/") or "\\" in path or any(s in ("", ".", "..") for s in segments):
            raise ValueError("a media folder id is media-source://media_source/<folder>/<file>, with no .. or //")
        return media_id
    if media_id.startswith("media-source://"):
        raise ValueError("only media-source://radio_browser/... and media-source://media_source/... ids can be presets")

    if " " in media_id or "\\" in media_id:
        raise ValueError("a stream URL can't contain spaces or backslashes (encode spaces as %20)")
    try:
        parts = urlsplit(media_id)
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise ValueError("stream URL isn't a valid URL") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("a stream URL must start with http:// or https:// and name a host")
    if "@" in parts.netloc:
        raise ValueError("a stream URL can't carry a user name or password")
    if _local_only_host(parts.hostname):
        raise ValueError("a stream URL can't point at localhost or a link-local address (a speaker can't reach it)")
    return media_id


# /etc/hosts names for this box on Debian/Ubuntu (HA shares the host network).
_LOCAL_NAMES = frozenset(
    {"localhost", "localhost.localdomain", "localhost6", "localhost6.localdomain6", "ip6-localhost", "ip6-loopback"}
)


def _local_only_host(host: str) -> bool:
    """Loopback, link-local or unspecified: never a stream a network speaker
    can play, and (HA runs on the host network) the way to make HA fetch the
    host's loopback-only services. LAN (RFC 1918) hosts stay allowed. The
    literal host only: DNS is never resolved here."""
    host = host.rstrip(".").lower()
    # Non-ASCII (an IDN-normalised "127。0。0。1" or full-width "localhost" is
    # loopback to HA's URL library), %-escapes and empty labels: refused; a real
    # international domain can be entered in its xn-- form.
    if not host.isascii() or "%" in host or "" in host.split("."):
        return True
    if host in _LOCAL_NAMES or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # A numeric host in a short / decimal / hex form ("127.1", "2130706433",
        # "0x7f.1") that players may read as an address: refuse rather than guess.
        return all(label.isdigit() or label.startswith("0x") for label in host.split("."))
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_link_local or ip.is_unspecified


def validate_content_type(value: Any) -> str:
    if value is None or value == "":
        return DEFAULT_CONTENT_TYPE
    if not isinstance(value, str) or not _CONTENT_TYPE_RE.fullmatch(value.strip().lower()):
        raise ValueError('media_content_type must be a short HA type such as "music" or "audio/mpeg"')
    return value.strip().lower()


def _validate_item(item: Any, index: int) -> MediaPreset:
    if not isinstance(item, dict):
        raise ValueError(f"presets[{index}] must be an object")
    try:
        return MediaPreset(
            name=validate_name(item.get("name")),
            media_content_id=validate_media_id(item.get("media_content_id")),
            media_content_type=validate_content_type(item.get("media_content_type")),
        )
    except ValueError as e:
        raise ValueError(f"presets[{index}]: {e}") from None


def _items(data: Any, *, strict: bool) -> List[Any]:
    """The presets list. A hand-edited file may be empty or lack the key (no
    presets); a save must send ``{"presets": [...]}`` and nothing else, so a
    malformed body can't wipe the list."""
    if data is None and not strict:
        return []
    if not isinstance(data, dict):
        raise ValueError("media presets must be an object with a presets list")
    if strict and set(data) != {"presets"}:
        raise ValueError("media presets must be exactly {presets: [...]}")
    items = data.get("presets")
    if items is None and not strict:
        return []
    if not isinstance(items, list):
        raise ValueError("presets must be a list")
    return items


def validate_presets(data: Any) -> List[MediaPreset]:
    """Strict: the whole payload or a ValueError naming the first bad entry
    (Settings panel saves). ``{"presets": []}`` clears the list."""
    items = _items(data, strict=True)
    if len(items) > MAX_PRESETS:
        raise ValueError(f"at most {MAX_PRESETS} presets")
    out: List[MediaPreset] = []
    seen: set[str] = set()
    for i, item in enumerate(items):
        preset = _validate_item(item, i)
        key = name_key(preset.name)
        if key in seen:
            raise ValueError(f"presets[{i}]: another preset already has this name")
        seen.add(key)
        out.append(preset)
    return out


@dataclass(frozen=True)
class _Loaded:
    """What the file held: the good presets, how many hand-edited entries
    were left out, and whether the file couldn't be read at all."""

    presets: Tuple[MediaPreset, ...] = ()
    skipped: int = 0
    unreadable: bool = False


def _validate_lenient(data: Any) -> _Loaded:
    """Hand-edited file: keep every good entry, skip and log the bad ones
    (by index, never by value)."""
    items = _items(data, strict=False)
    out: List[MediaPreset] = []
    seen: set[str] = set()
    for i, item in enumerate(items):
        if len(out) >= MAX_PRESETS:
            logger.warning(f"[MEDIA_PRESETS] More than {MAX_PRESETS} presets; ignoring the rest")
            break
        try:
            preset = _validate_item(item, i)
        except ValueError as e:
            logger.warning(f"[MEDIA_PRESETS] Skipping an entry: {e}")
            continue
        key = name_key(preset.name)
        if key in seen:
            logger.warning(f"[MEDIA_PRESETS] Skipping presets[{i}]: duplicate name")
            continue
        seen.add(key)
        out.append(preset)
    return _Loaded(presets=tuple(out), skipped=len(items) - len(out))


_lock = threading.Lock()
# (file signature, what it held) of the last read. The path is part of the
# signature, so pointing PRESETS_PATH elsewhere never serves the old list; a
# stat error is cached under its own signature so it logs once, not per call.
_cache: Optional[Tuple[Tuple[Any, ...], _Loaded]] = None


def _cached(sig: Tuple[Any, ...]) -> Optional[_Loaded]:
    with _lock:
        return _cache[1] if _cache is not None and _cache[0] == sig else None


def _store(sig: Tuple[Any, ...], loaded: _Loaded) -> _Loaded:
    global _cache
    with _lock:
        _cache = (sig, loaded)
    return loaded


def _load() -> _Loaded:
    path = Path(PRESETS_PATH)
    try:
        st = path.stat()
    except FileNotFoundError:
        return _Loaded()
    except OSError as e:
        sig: Tuple[Any, ...] = (str(path), "stat-error", type(e).__name__)
        hit = _cached(sig)
        if hit is not None:
            return hit
        logger.error(f"[MEDIA_PRESETS] Can't read the presets file ({type(e).__name__}); no presets")
        return _store(sig, _Loaded(unreadable=True))
    sig = (str(path), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    hit = _cached(sig)
    if hit is not None:
        return hit
    try:
        with open(path, encoding="utf-8") as f:
            loaded = _validate_lenient(yaml.safe_load(f))
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError) as e:
        # Type only: a YAML error's text quotes the file's lines.
        logger.error(f"[MEDIA_PRESETS] Unreadable presets file ({type(e).__name__}); no presets")
        loaded = _Loaded(unreadable=True)
    return _store(sig, loaded)


def load_presets() -> Tuple[MediaPreset, ...]:
    """The saved presets, in saved order. Missing or unreadable file → ()."""
    return _load().presets


def save_presets(data: Any) -> Tuple[MediaPreset, ...]:
    """Validate strictly, write atomically, refresh the cache and the
    home_assistant schema. Raises ValueError (bad payload) or OSError."""
    global _cache
    from orchestrator import shared
    from orchestrator.config_writer import atomic_write_yaml

    presets = validate_presets(data)
    atomic_write_yaml(PRESETS_PATH, {"presets": [asdict(p) for p in presets]})
    with _lock:
        _cache = None
    # The schema lists the names: rebuild it on the next turn, not after the TTL.
    shared._ha_tool_cache = None
    return load_presets()


def panel_view() -> Dict[str, Any]:
    """The Settings panel's view. ``skipped`` / ``unreadable`` (counts only)
    warn that a hand-edited file holds more than the list shows, since a
    save replaces the whole file."""
    loaded = _load()
    return {
        "presets": [asdict(p) for p in loaded.presets],
        "max": MAX_PRESETS,
        "skipped": loaded.skipped,
        "unreadable": loaded.unreadable,
    }


def audit_view(view: Dict[str, Any]) -> Dict[str, Any]:
    """``panel_view`` for the config_changes audit table: stream URLs without
    their query / fragment, where paid streams keep their tokens
    (``config_writer._redact`` only masks by key name)."""
    out = dict(view)
    out["presets"] = []
    for p in view.get("presets", []):
        media_id = p.get("media_content_id", "")
        if not media_id.startswith("media-source://"):
            parts = urlsplit(media_id)
            media_id = parts._replace(query="", fragment="").geturl()
        out["presets"].append({**p, "media_content_id": media_id})
    return out


# ---------------------------------------------------------------------------
# Lookup (ha_guard) and the schema listing (tool_definitions)
# ---------------------------------------------------------------------------


def looks_like_name(value: str) -> bool:
    """A play_media media_content_id that is worded like a preset name (only
    the characters a name may have), not an id, path or URL."""
    text = " ".join(unicodedata.normalize("NFKC", value).translate(_APOSTROPHES).split())
    return len(text) <= ASKED_MAX and bool(_NAME_RE.fullmatch(text)) and bool(name_key(text))


def find_preset(asked: Any, presets: Optional[Tuple[MediaPreset, ...]] = None) -> Optional[MediaPreset]:
    """The preset the model named. Exact name first (ignoring case and
    punctuation); then the one preset whose name and the asked text contain
    each other as whole words ("rain sounds" → "Rain", "ocean" → "Ocean
    waves"). Two such presets → None."""
    if not isinstance(asked, str) or len(asked) > ASKED_MAX:
        return None
    key = name_key(asked)
    if not key:
        return None
    if presets is None:
        presets = load_presets()
    for p in presets:
        if name_key(p.name) == key:
            return p
    padded = f" {key} "
    hits = [p for p in presets if f" {name_key(p.name)} " in padded or padded in f" {name_key(p.name)} "]
    return hits[0] if len(hits) == 1 else None


def preset_for_id(media_id: str, presets: Optional[Tuple[MediaPreset, ...]] = None) -> Optional[MediaPreset]:
    """The saved preset whose stored id is exactly ``media_id``."""
    if presets is None:
        presets = load_presets()
    return next((p for p in presets if p.media_content_id == media_id), None)


def preset_names(presets: Optional[Tuple[MediaPreset, ...]] = None) -> List[str]:
    if presets is None:
        presets = load_presets()
    return sorted((p.name for p in presets), key=name_key)


def schema_listing() -> str:
    """The play_media part of the home_assistant schema. Sorted, quoted names;
    depends only on the saved names (prompt-cache prefix)."""
    names = preset_names()
    if not names:
        return (
            "play_media plays a saved sound or music preset, and none are set up yet: if asked to play "
            f"something, say there is nothing to play yet (presets are added in {SETTINGS_HINT})"
        )
    listed = ", ".join(f'"{n}"' for n in names)
    return f'play_media (data: {{"preset": "<name>"}}) plays a saved sound or music preset: {listed}'


def no_match_refusal(asked: Any = None, presets: Optional[Tuple[MediaPreset, ...]] = None) -> str:
    """Tool result for a preset that doesn't exist, or a raw id that isn't one."""
    names = preset_names(presets)
    if not names:
        return (
            "Failed: no sound or music presets are set up, so there is nothing to play. Tell the user that "
            f"(they can add presets in {SETTINGS_HINT}); don't make up a media id or URL. Nothing was changed."
        )
    listed = ", ".join(f'"{n}"' for n in names)
    what = "That preset doesn't exist" if isinstance(asked, str) and looks_like_name(asked) else "That isn't a preset"
    return (
        f'Failed: {what}. play_media plays a saved preset by name, data {{"preset": "<name>"}}. '
        f"Presets: {listed}. Use one if it fits what the user asked for; otherwise tell the user there's "
        "no preset for it. Don't make up a media id or URL. Nothing was changed."
    )
