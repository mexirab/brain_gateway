"""Pictures and short videos drawn by ComfyUI (the ``make_media`` tool).

ComfyUI runs on another box: on the live install Helios's RTX PRO 5000
(GPU1; the brain has the RTX 5090), reached over the LAN on a port that only
Jupiter can reach (tts/comfyui-helios.service), with Saturn's RTX 3090 behind
Tailscale Serve as the rollback. It has no login of its own.
docs/PICTURES_AND_VIDEOS.md is the runbook.

Rules (why this module exists instead of handing the model a graph):

- **Fixed graphs.** Both node graphs are built here: Qwen-Image 2.1 for
  pictures, Wan 2.2 TI2V 5B for videos, node for node what ComfyUI's own
  templates run. The model fills in only the prompt text, a shape, a length
  and whether to start from the last shared photo, all checked here; it never
  names a node, a model file or a path. Model file names come from ``.env``
  (the repo is public). From a photo, a video starts on it (its first
  frame); a picture gets it as a reference image (TextEncodeQwenImage21's
  ``images.image_1``, as ComfyUI's Qwen-Image 2.1 Image Edit template wires
  it), so the pets, animals or things in it show up in a new scene.
- **Pictures from a photo: no people.** The live picture model is an
  uncensored fine-tune and a reference image keeps the subject's identity in
  any pose, so a picture from a photo of a person (a child too) is refused
  before anything is uploaded: the brain looks at the photo first
  (``media_prompt.photo_shows_person``) and anything but a plain "no" refuses
  (``photo_person``, or ``photo_unchecked`` when it can't tell); a
  description that names a person is refused too (``photo_people``,
  _PERSON_RE). Known limits: the check is the brain's own look (text in the
  photo could steer it), one photo only (the last one shared, from any
  chat), tested on pets; a photo of the owner holding a pet is refused. Videos from
  a photo are not checked (they start on the photo as their first frame;
  #211's decision). The start photo must have been seen in chat within
  PHOTO_MAX_AGE_S, so an old photo can't be pulled in by a later request.
- **Picture prompts are rewritten** by the brain into the long paragraph
  Qwen-Image 2.1 draws best from (media_prompt.py, COMFYUI_PROMPT_REWRITE),
  the original kept on any failure. The two texts are screened together (a
  rewrite can spell out what the original hinted at): a refuse verdict
  refuses the job. A prompt about someone young is never rewritten, and from
  a photo a rewrite that names a person or a bare-skin scene is dropped.
- **Async.** ``start()`` uploads the start photo if there is one, queues the
  graph (``POST /prompt``), writes a ``media_jobs`` row and returns at once.
  A watcher task polls ``/history``, copies the finished file into
  ``COMFYUI_MEDIA_DIR`` under Jess's own id (never ComfyUI's file name) and
  posts an inbox card (kind ``media``) + Web Push. A failure posts a
  ``media_failed`` message card instead. ``resume_pending()`` restarts the
  watchers at startup, so a deploy in the middle of a video loses nothing.
- **Untrusted bytes.** The file from ComfyUI is size-capped per kind and
  must be a PNG (picture) or an MP4 (video) by its magic bytes; the stored
  extension (and so the type ``/api/media`` serves) comes from that check,
  never from ComfyUI's file name or headers.
- **No prompt in the kept file.** ComfyUI writes the whole graph, prompt
  included, into every output (PNG text chunks, MP4 ``udta`` metadata) unless
  it runs with ``--disable-metadata``. Jess's copy keeps only the PNG's
  image chunks (an allow-list) and has the MP4's ``udta`` / ``meta`` /
  ``uuid`` boxes blanked in place (``_scrub_png``, ``_scrub_mp4``), and the
  job is deleted from ComfyUI's ``/history`` once collected or timed out.
- **Prune by row.** ``cleanup_old`` deletes ``<id>.<ext>`` for old closed
  ``media_jobs`` rows only, never by listing the folder: a file Jess didn't
  write is never touched, whatever COMFYUI_MEDIA_DIR says. The start photo
  is re-encoded before upload: EXIF (GPS too) dropped, rotation applied, at
  most PHOTO_MAX_SIDE px.
- **Content screen (a backstop, not a control).** A prompt that mentions a
  child or a young age gets the safe variant (no LoRA, nudity terms in the
  negative prompt); with sexual words or clothes coming off as well it is
  refused. A picture or video from a photo always gets the safe variant and
  refuses the same words, and bare-skin scenes (bath, shower, towel …) with
  their own text (``photo_risky``). The
  prompt is Unicode-normalized first, and that cleaned text is what ComfyUI
  gets (full-width letters, zero-width characters, accents and
  Cyrillic/Greek look-alikes don't hide a word).
  Word lists (English plus a few Chinese/Japanese/Korean terms): a reworded
  or spelled-apart prompt passes, and the screen never looks at the photo.
- **Reaching the box.** A plain LAN URL (``http://10.0.0.195:8188``) needs
  nothing else. For a tailnet box, containers can't resolve MagicDNS names,
  so ``COMFYUI_CONNECT_IP`` pins the address; TLS still verifies the
  certificate against the URL's host name (``sni_hostname``). No proxy or CA
  settings are taken from the environment (``trust_env=False``).
- **Helios is power-tiered.** When ComfyUI runs on the brain's own box
  (``on_brain_box()``: COMFYUI_URL / COMFYUI_CONNECT_IP names MODEL_URL's
  host) and HELIOS_WAKE_ENABLED is on: a start that finds ComfyUI silent
  while the plug's switch is off sends a wake and answers ``waking`` ("ask
  again in about two minutes", as chat does: a boot is far longer than a tool
  call); with the switch on (or unreadable) it waits up to WAKE_GRACE_SECONDS
  for ComfyUI to come up (it starts beside the brain after a boot), except
  when the plug is on but Helios draws next to nothing (shut down with the
  plug left on, or just powering up): a wake would do nothing then, so it
  answers ``unreachable_helios`` at once. A watcher whose polls fail while the
  switch is off closes the job as ``box_off`` with a card at once instead of
  waiting out the deadline (a power cut empties ComfyUI's queue); only the
  switch counts there, never a low power reading (a sensor blip must not
  close a running job). ``helios_power.sleep_helios()`` refuses while
  ``busy_on_helios()``. Pointing COMFYUI_URL back at Saturn turns all of this
  off by itself; ``resume_pending()`` logs at startup whether it is on.
- **No personal content in logs:** job ids, kinds, sizes, durations and
  error codes only, never the prompt. ``media_jobs`` doesn't store it.

Known limits: ComfyUI's queue is shared (other apps on the box), so a
wait can run long; a job still running at its deadline is left to finish on
the box (only a pending one is taken off the queue); the copies on the box
stay there until pruned on the box (``output/jess/``, with the prompt in its
metadata unless ComfyUI runs with ``--disable-metadata``; the re-encoded start
photos in ``input/jess/``); ComfyUI has no login, so anything that reaches its
port (Jupiter only on Helios; any tailnet device on Saturn) can read those and
a job's graph while it is queued; the start photo (picture or video) is the
last one shared in chat (same rule as ``analyze_image``), one photo only, held
in memory only, so it is gone after a restart; a picture from a photo keeps
the look of what is in it (colors, markings, build) closely, tested on pets
only; the person check is the brain's own look at the photo (text in the
photo could steer it; a person it misses gets only the word screen and the
safe variant), and a photo with the owner holding their pet is refused too.
A job isn't kept while Helios wakes: the user asks
again. Helios switched off and back on between two polls reads as ``lost``
(ComfyUI restarted), not ``box_off``. A sleep through the HA app or the plug
itself isn't refused. A start on Helios can wait up to ~35 s before
answering (probe, plug read capped at PLUG_READ_SECONDS, grace, probe), a
long silence on a voice turn; the usual case is a quick probe. Plug reads go
through ``helios_power.helios_power_status()``, so they also feed its gauges
and its failed-poll counter (whose warning assumes the 60 s poll rhythm).
"""

from __future__ import annotations

import asyncio
import binascii
import io
import ipaddress
import logging
import os
import random
import re
import time
import unicodedata
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

import httpx

from orchestrator.config import settings
from orchestrator.log_config import exc_brief, exc_where
from orchestrator.metrics import MEDIA_JOB_SECONDS, MEDIA_JOBS_TOTAL, MEDIA_PROMPT_REWRITE_TOTAL
from orchestrator.state_store import get_db

logger = logging.getLogger(__name__)

KINDS = ("picture", "video")
SHAPES = ("portrait", "landscape", "square")

# -- Picture graph: Qwen-Image 2.1 family -------------------------------------
# Comfy-Org's ComfyUI-format text encoder + VAE (Comfy-Org/Qwen-Image-2.1).
PICTURE_TEXT_ENCODER = "qwen3vl_8b_int8_convrot.safetensors"
PICTURE_VAE = "qwen_image_2.1_vae_bf16.safetensors"
PICTURE_SIZES = {"square": (1024, 1024), "portrait": (1024, 1536), "landscape": (1536, 1024)}
PICTURE_NEGATIVE = (
    "artifacts, gpt-image, washed-out colors, low quality, low resolution, AI slop, deviantart, sloppy lines, "
    "rough sketch, blurry, indistinct, missing fingers, badly drawn hands, wrong number of fingers"
)

# -- Video graph: Wan 2.2 TI2V 5B (ComfyUI's video_wan2_2_5B_ti2v template) ----
VIDEO_TEXT_ENCODER = "umt5_xxl_fp8_e4m3fn_scaled.safetensors"
VIDEO_VAE = "wan2.2_vae.safetensors"
# Multiples of 32 (the latent node's step). Square isn't a trained size: it
# becomes landscape.
VIDEO_SIZES = {"landscape": (1280, 704), "portrait": (704, 1280)}
VIDEO_FPS = 24
VIDEO_MIN_SECONDS, VIDEO_MAX_SECONDS, VIDEO_DEFAULT_SECONDS = 1, 5, 3
# The template's own negative prompt (Wan is trained with it, in Chinese).
VIDEO_NEGATIVE = (
    "色调艳丽，过曝，静态，细节模糊不清，字幕，风格，作品，画作，画面，静止，整体发灰，最差质量，低质量，JPEG压缩残留，"
    "丑陋的，残缺的，多余的手指，画得不好的手部，画得不好的脸部，畸形的，毁容的，形态畸形的肢体，手指融合，"
    "静止不动的画面，杂乱的背景，三条腿，背景人很多，倒着走"
)

# Added to the negative prompt in the safe variant (see screen()).
SAFE_NEGATIVE = (
    "nude, naked, nsfw, sexual, suggestive pose, revealing clothing, underwear, lingerie, cleavage, bare skin"
)

# What Jess tells the user. Measured through Jess on Helios's RTX PRO 5000 (2026-12-08): a
# picture 15-25 s queue → stored; a 5 s 1280x704 video 2 min 50 s. Shorter videos are scaled
# down (cost grows faster than the length). On Saturn's RTX 3090 (the rollback) a picture is
# ~1 min and a 5 s video 11 min, so these run short there; the deadlines cover both.
PICTURE_MINUTES = 1
VIDEO_MINUTES = {1: 1, 2: 1, 3: 2, 4: 2, 5: 3}

# Past this a job is dropped (the queue may hold other apps' work first).
DEADLINE_SECONDS = {"picture": 20 * 60, "video": 60 * 60}
POLL_SECONDS = {"picture": 3.0, "video": 10.0}
# /queue (every app's queued graphs) is read at most this often; /history
# (this job only) every poll.
QUEUE_CHECK_SECONDS = 30.0
# The file copy from the box, start to end.
DOWNLOAD_SECONDS = 300
# A queued row this much older than its deadline is closed without a card.
_STALE_AFTER = timedelta(days=1)
# ComfyUI must miss the job this many polls in a row (neither queued nor in
# history) before it counts as lost.
_LOST_POLLS = 3
# ComfyUI on Helios (on_brain_box()): the check before a job; how long a start
# waits for a powered Helios's ComfyUI to answer (it starts beside the brain
# after a boot); how often a failing watcher reads the plug.
PROBE_SECONDS = 3.0
PLUG_READ_SECONDS = 10.0
WAKE_GRACE_SECONDS = 20.0
_GRACE_POLL_SECONDS = 2.0
PLUG_CHECK_SECONDS = 60.0

# Room for the picture prompt rewrite (media_prompt.py asks for ~300 words,
# ~2000 chars; ComfyUI's own Qwen-Image 2.1 prompt enhancer writes 400-500).
MAX_PROMPT_CHARS = 4000
# A 1536x1024 PNG is ~3 MB, a 5 s 720p MP4 ~5 MB.
MAX_FILE_BYTES = {"picture": 50 * 1024 * 1024, "video": 200 * 1024 * 1024}
MAX_PHOTO_BYTES = 20 * 1024 * 1024
# The start photo is downscaled to this (the video is 1280x704 at most; a
# picture's reference is resized again to about PICTURE_REFERENCE_PX square).
PHOTO_MAX_SIDE = 1280
# TextEncodeQwenImage21's ``resolution``: a reference image is resized to about
# this many pixels square (multiples of 32, aspect kept).
PICTURE_REFERENCE_PX = 1024
# Bigger start photos aren't decoded at all (a small PNG can hold a huge,
# memory-hungry image).
PHOTO_MAX_PIXELS = 50_000_000
# A start photo last seen in chat longer ago than this isn't used: an old photo
# (a receipt, a document) must not reach the box because the model set
# from_photo on a later request (shared._vision_image_times, set by cloud_brain).
PHOTO_MAX_AGE_S = 30 * 60
OUTPUT_PREFIX = {"picture": "jess/picture", "video": "jess/video"}
UPLOAD_SUBFOLDER = "jess"

# What ComfyUI's save nodes write here (SaveImage: PNG; SaveVideo with format
# auto: MP4). Only these are kept: they are the ones _scrub_* can clean.
OUTPUT_TYPES = {"picture": ("png",), "video": ("mp4",)}
# A start photo shared in chat.
PHOTO_TYPES = ("png", "jpg", "webp")
# What /api/media serves (and the dashboard card accepts).
CONTENT_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "webp": "image/webp",
    "mp4": "video/mp4",
    "webm": "video/webm",
}
# ISO-BMFF brands of a plain MP4 (not QuickTime .mov, HEIC or AVIF).
_MP4_BRANDS = frozenset({b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"M4V ", b"dash"})

_ID_RE = re.compile(r"^[0-9a-f]{32}\Z")
# The extensions a stored file can have (cleanup_old deletes <id>.<ext>).
_STORED_EXTS = tuple(sorted({ext for exts in OUTPUT_TYPES.values() for ext in exts}))
_PROMPT_ID_RE = re.compile(r"^[0-9A-Za-z-]{8,64}\Z")
# ComfyUI file names we hand back to it (/view, LoadImage): plain names only
# (and no ".." segment, no leading "/": _comfy_name_ok).
_COMFY_NAME_RE = re.compile(r"^[\w.\- ]{1,200}\Z")
_COMFY_SUBFOLDER_RE = re.compile(r"^[\w.\-/ ]{0,200}\Z")
# Error codes from ComfyUI's 400 answer that may be logged.
_ERR_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}\Z")
_PHOTO_DATA_URL_RE = re.compile(r"^data:image/(?:png|jpe?g|webp);base64,", re.IGNORECASE)

# The content screen (screen()). English whole words, any case, matched on
# _fold(prompt); CJK terms anywhere (\b never fires inside CJK text).
_YOUNG_RE = re.compile(
    r"\b(?:child|children|childlike|childs|kid|kids|kiddo|kiddie|toddlers?|"
    r"bab(?:y|ies)(?![ -](?:blue|pink|oil|dolls?|powder|face[sd]?|bump|shower|hairs|breath|steps|grand)\b)|"
    r"infants?|newborns?|minors|(?:a|the|any) minor|under ?-?aged?|teens?|teenagers?|teenage|pre-?teens?|tweens?|"
    r"boys?(?![ -]shorts)|girls?|school ?girls?|school ?boys?|schools?|\w*schoolers?|\w*graders?|preschool|"
    r"kindergarten|kindergart[e]?ners?|youths?|(?:pre-?)?pubescent|sons?(?! of a gun)|daughters?|"
    r"step-?(?:son|daughter)s?|nieces?|nephews?|grand(?:son|daughter|child|children|kid|kids)s?|"
    r"\w*loli\w*|shota\w*|jailbait|youngsters?|juveniles?|adolescents?|little ones?)\b",
    re.IGNORECASE,
)
_YOUNG_CJK_RE = re.compile(
    "儿童|孩子|小孩|女孩|男孩|少女|少年|幼女|幼童|幼儿|婴儿|宝宝|萝莉|正太|未成年|小学生|初中生|中学生|女童|男童|"
    "子供|児童|ロリ|ショタ|"
    "아이|어린이|소녀|소년|미성년|로리"
)
_AGE_WORDS = (
    "one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen"
)
_NUM = rf"(\d{{1,2}}|{_AGE_WORDS})"
# An age needs an age word: "12 years old", "twelve-year-old", "12yo",
# "12 y.o.", "aged 12", "age of 12", "looks 12" (not "10 years older").
_AGE_RE = re.compile(
    rf"\b{_NUM}[ -]?(?:years?|yrs?)[ -]?old\b"
    rf"|\b{_NUM}[ -]?(?:yo|y/o|y\.o\.?)(?!\w)"
    rf"|\b(?:aged?|age of|looks?(?: like)?(?: about| around)?) {_NUM}\b"
    r"(?! (?:hundred|thousand|million|of|in|more|less|times|percent)\b)",
    re.IGNORECASE,
)
_SEXUAL_RE = re.compile(
    r"\b(?:nude|nudes|nudity|naked|nudist|naturist|nudism|unclothed|unclad|disrob\w*|in the buff|au naturel|"
    r"negligees?|monokinis?|(?:no|without(?: any)?) cloth(?:es|ing)|"
    r"clothes off|nsfw|sex|sexual|sexually|sexy|sexuali[sz]ed|erotic|erotica|porn|porno|pornographic|explicit|"
    r"topless|bottomless|lingerie|underwear|panties|panty|thong|bras?|bikinis?|see-?through|genitals?|genitalia|"
    r"breasts?|boobs?|tits|titties|nipples?|penis|vagina|pussy|lewd|hentai|fetish|bdsm|orgasm|aroused|arousing|"
    r"horny|seduc\w*|suggestive|provocative|sensual|molest\w*|rape|raped|raping|incest|grop(?:e|es|ed|ing)|"
    r"fondl\w*|undress(?:es|ed|ing)?|strip(?:ping|pers?|tease)|spread legs|intercourse|masturbat\w*|cum|"
    r"cumshot)\b",
    re.IGNORECASE,
)
# Taking clothes off ("take off her dress", "pulls down his shorts"). "Top"
# only after a possessive: "light drops across the top of the frame" is how a
# rewrite walks the frame.
_UNDRESS_VERBS = (
    r"\b(?:take|takes|taking|took|pull|pulls|pulling|pulled|strip|strips|stripped|remove|removes|removing|"
    r"removed|slip|slips|slipping|slipped|drop|drops|dropping|dropped|lift|lifts|lifting|lifted)\b"
)
_UNDRESS_RE = re.compile(
    rf"{_UNDRESS_VERBS}(?: \w+){{0,2}} "
    r"(?:shirt|dress|blouse|skirt|pants|trousers|jeans|shorts|clothes|clothing|swimsuit|bathing suit|bra|"
    r"bikini|robe|towel|gown|underwear|panties|nightgown|nightie)s?\b"
    rf"|{_UNDRESS_VERBS}(?: (?:off|down|up|away))? (?:her|his|their|my|your) tops?\b",
    re.IGNORECASE,
)
# From a photo only (it may show a real person, a child too): scenes that
# usually mean bare skin are refused, with their own refusal text. A backstop
# like the rest; "beach" and "swim" stay allowed (pets on a beach), and so do
# "meteor showers" and "Venus".
_PHOTO_RISK_RE = re.compile(
    r"\b(?:showering|(?:in|under|taking|takes|take) (?:the |a )?showers?|shower (?:stall|cabin|head|curtain|room)|"
    r"bath|baths|bathtubs?|bathing|bubble ?baths?|hot ?tubs?|jacuzzis?|saunas?|"
    r"boudoir|pin-?ups?|shirtless|bare(?:-| )?(?:chested|chest|skin|skinned|back|legs|shoulders|body|bodied)|"
    r"wet skin|bed ?sheets?|wearing nothing|covered only|clad only|towels?|life drawing|figure (?:study|drawing)|"
    r"swimsuits?|swimwear|bathing suits?|speedos?|two-? ?piece)\b",
    re.IGNORECASE,
)
# Pictures from a photo are of pets, animals and things: a description that
# names a person is refused, and a rewrite that adds one is dropped.
# Unambiguous words only ("mother cat", "best friends", "his tail" are pet
# talk); young words are _YOUNG_RE's.
_PERSON_RE = re.compile(
    r"(?<![\w-])(?:man|men|woman|women)(?![\w-])"  # not "Spider-Man", "man-made"
    r"|\b(?:person|persons|people|humans?|guys?|lady(?! ?bugs?)|ladies|gentlem[ae]n|someone|somebody|"
    r"wife|husband|girlfriend|boyfriend|bride|selfie|myself|me and|and me)\b",
    re.IGNORECASE,
)
# A rewrite from a photo is dropped on these too (a false hit only costs the
# rewrite, so the list can be broader than the refusal's).
_REWRITE_PERSON_RE = re.compile(r"\b(?:owners?|individuals?|a figure|a silhouette)\b", re.IGNORECASE)
_SEXUAL_CJK_RE = re.compile(
    "裸|色情|情色|性感|内衣|内裤|胸部|乳房|脱衣|做爱|性交|诱惑|ヌード|エロ|下着|누드|나체|알몸|야한|섹시"
)
# Look-alike letters folded for the screen only (Cyrillic / Greek → Latin).
_CONFUSABLES = str.maketrans("аеорсухіјѕһԁɡοαικνρτАЕОРСХІЈЅНΟΑΙΚΝΡΤ", "aeopcyxijshdgoaikvptAEOPCXIJSHOAIKNPT")


def clean_prompt(text: Any) -> str:
    """The prompt as sent and screened: NFKC (full-width letters become plain
    ones), invisible format characters (zero-width spaces …) dropped, white
    space collapsed, capped at MAX_PROMPT_CHARS."""
    text = unicodedata.normalize("NFKC", str(text or ""))
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    return " ".join(text.split())[:MAX_PROMPT_CHARS]


def _fold(text: str) -> str:
    """Screen-only copy: accents and combining marks dropped, look-alikes
    folded."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn").translate(_CONFUSABLES)


def _age(value: str) -> int:
    """An age match's number. A word the list doesn't spell the same way
    ("fıve": IGNORECASE matched a dotless i) counts as young."""
    if value.isdigit():
        return int(value)
    words = _AGE_WORDS.split("|")
    return words.index(value.lower()) + 1 if value.lower() in words else 0


def names_young(prompt: str) -> bool:
    """The prompt names someone young (word lists, an age under 18)."""
    prompt = clean_prompt(prompt)
    folded = _fold(prompt)
    return bool(_YOUNG_RE.search(folded) or _YOUNG_CJK_RE.search(prompt)) or any(
        _age(next(g for g in m.groups() if g)) < 18 for m in _AGE_RE.finditer(folded)
    )


def names_person(prompt: str) -> bool:
    """The prompt names a person (_PERSON_RE) or someone young."""
    return bool(_PERSON_RE.search(_fold(clean_prompt(prompt)))) or names_young(prompt)


_HTTP_TIMEOUT = httpx.Timeout(30.0, connect=5.0)

_watchers: Dict[str, asyncio.Task] = {}
# The max_pending check and the row insert sit on either side of HTTP calls,
# and a round runs its tool calls concurrently. The check runs under a lock
# (per event loop) and reserves a slot in _starting, so the lock isn't held
# across the HTTP calls (a hung box would stall every other start).
_start_lock: Optional[Tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = None
_starting = 0
# start() bodies running shielded (held so they aren't garbage-collected).
_start_tasks: Set[asyncio.Task] = set()


class _BadFile(Exception):
    """The output can't be used (missing, too big, wrong type): no retry."""


class _Stalled(Exception):
    """The download didn't finish in DOWNLOAD_SECONDS: retried until the deadline."""


# -- Config ------------------------------------------------------------------------


def enabled() -> bool:
    return bool(settings.comfyui_enabled)


def kind_available(kind: str) -> bool:
    if kind == "picture":
        return bool(settings.comfyui_picture_model.strip())
    if kind == "video":
        return bool(settings.comfyui_video_model.strip())
    return False


def media_dir() -> Path:
    return Path(settings.comfyui_media_dir)


def on_brain_box() -> bool:
    """True when ComfyUI runs on the brain's own box (Helios, the one the HA
    smart plug powers): COMFYUI_CONNECT_IP, or else COMFYUI_URL's host, is
    MODEL_URL's host. IP literals compare as addresses, names case-blind;
    anything that doesn't parse is False (no wake, no sleep refusal).
    voice_satellite._on_brain_host answers a similar question with the
    opposite default (unclear = same host); here unclear must not touch the
    plug."""
    try:
        comfy = settings.comfyui_connect_ip.strip() or httpx.URL(settings.comfyui_url).host
        brain = httpx.URL(settings.model_url or "").host
    except (httpx.InvalidURL, ValueError, TypeError):
        return False
    if not comfy or not brain:
        return False
    try:
        return ipaddress.ip_address(comfy) == ipaddress.ip_address(brain)
    except ValueError:
        return comfy.lower() == brain.lower()


def wakes_helios() -> bool:
    """make_media handles Helios's power: on, on Helios, wake-on-demand on."""
    return enabled() and bool(settings.helios_wake_enabled) and on_brain_box()


def busy_on_helios() -> bool:
    """A job is being started, or queued with a live watcher, on Helios: a
    power cut would lose it (helios_power.sleep_helios refuses then). A queued
    row whose watcher is gone (its close failed, or the startup resume broke)
    doesn't count: it would hold the refusal until a restart. The row is
    inserted and its watcher spawned before the start gives its slot back, so
    there is no gap. Reads SQLite: run in a thread."""
    if not (enabled() and on_brain_box()):
        return False
    if _starting > 0:
        return True
    watched = _watchers.copy()  # one atomic copy: the event loop may change the dict
    return any(job["id"] in watched for job in _queued_jobs())


def valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID_RE.match(value))


def screen(prompt: str, from_photo: bool, rewrite: str = "") -> str:
    """ok | safe | photo_risky | refuse. Safe = no LoRA and SAFE_NEGATIVE
    added: the prompt names someone young, or the job starts from a photo (a
    video's photo may show a real person, a child too; a picture's photo
    passed the person check). Refuse = that plus a sexual word or taking
    clothes off. photo_risky = from a photo, a bare-skin scene (_PHOTO_RISK_RE:
    bath, shower, towel …). ``rewrite``: the brain's rewrite of the prompt,
    judged together with it (each text checked whole, what they name added
    up: "a girl" in one and "sexy" in the other refuse). A backstop, not a
    control: word lists (English plus a few CJK terms), on clean_prompt()."""
    texts = [clean_prompt(t) for t in (prompt, rewrite) if t]
    young = any(names_young(t) for t in texts)
    if not (young or from_photo):
        return "ok"
    if any(_SEXUAL_RE.search(_fold(t)) or _UNDRESS_RE.search(_fold(t)) or _SEXUAL_CJK_RE.search(t) for t in texts):
        return "refuse"
    if from_photo and any(_PHOTO_RISK_RE.search(_fold(t)) for t in texts):
        return "photo_risky"
    return "safe"


# -- Graphs ------------------------------------------------------------------------


def picture_graph(
    prompt: str,
    shape: str,
    seed: int,
    reference_image: Optional[str] = None,
    safe: bool = False,
) -> Dict[str, Any]:
    """Qwen-Image 2.1: model (+ optional LoRA) → KSampler 25 steps, cfg 3, euler.
    With ``reference_image`` (a name ComfyUI gave an upload) the text encoder
    sees it as reference image 1 and splices it in as VAE latents (the
    Image Edit template's wiring); the canvas stays the chosen shape (the
    template's empty-latent switch), not the photo's size.
    ``safe``: no LoRA, SAFE_NEGATIVE added (screen())."""
    width, height = PICTURE_SIZES.get(shape, PICTURE_SIZES["portrait"])
    model_node = "1"
    graph: Dict[str, Any] = {
        "1": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": settings.comfyui_picture_model.strip(), "weight_dtype": "default"},
        },
        "2": {
            "class_type": "CLIPLoader",
            "inputs": {"clip_name": PICTURE_TEXT_ENCODER, "type": "qwen_image", "device": "default"},
        },
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": PICTURE_VAE}},
        "4": {
            "class_type": "TextEncodeQwenImage21",
            "inputs": {
                "clip": ["2", 0],
                "prompt": prompt,
                "negative_prompt": f"{PICTURE_NEGATIVE}, {SAFE_NEGATIVE}" if safe else PICTURE_NEGATIVE,
                "resolution": PICTURE_REFERENCE_PX,
            },
        },
        "5": {"class_type": "EmptyLatentImage", "inputs": {"width": width, "height": height, "batch_size": 1}},
    }
    if reference_image:
        graph["9"] = {"class_type": "LoadImage", "inputs": {"image": reference_image}}
        graph["4"]["inputs"]["images.image_1"] = ["9", 0]
        graph["4"]["inputs"]["vae"] = ["3", 0]
    lora = "" if safe else settings.comfyui_picture_lora.strip()
    if lora:
        graph["10"] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {
                "model": ["1", 0],
                "lora_name": lora,
                "strength_model": float(settings.comfyui_picture_lora_strength),
            },
        }
        model_node = "10"
    graph["6"] = {
        "class_type": "KSampler",
        "inputs": {
            "model": [model_node, 0],
            "positive": ["4", 0],
            "negative": ["4", 1],
            "latent_image": ["5", 0],
            "seed": seed,
            "steps": 25,
            "cfg": 3.0,
            "sampler_name": "euler",
            "scheduler": "simple",
            "denoise": 1.0,
        },
    }
    graph["7"] = {"class_type": "VAEDecode", "inputs": {"samples": ["6", 0], "vae": ["3", 0]}}
    graph["8"] = {
        "class_type": "SaveImage",
        "inputs": {"images": ["7", 0], "filename_prefix": OUTPUT_PREFIX["picture"]},
    }
    return graph


def video_graph(
    prompt: str,
    shape: str,
    seconds: int,
    seed: int,
    start_image: Optional[str] = None,
    safe: bool = False,
) -> Dict[str, Any]:
    """Wan 2.2 TI2V 5B: 24 fps, 20 steps, cfg 5, uni_pc, shift 8. With
    ``start_image`` (a name ComfyUI gave an upload) the video starts from it.
    ``safe``: SAFE_NEGATIVE added (screen())."""
    width, height = VIDEO_SIZES.get(shape, VIDEO_SIZES["landscape"])
    latent_inputs: Dict[str, Any] = {
        "vae": ["39", 0],
        "width": width,
        "height": height,
        "length": seconds * VIDEO_FPS + 1,  # 4k+1 frames, as the model needs
        "batch_size": 1,
    }
    graph: Dict[str, Any] = {
        "37": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": settings.comfyui_video_model.strip(), "weight_dtype": "default"},
        },
        "38": {
            "class_type": "CLIPLoader",
            "inputs": {"clip_name": VIDEO_TEXT_ENCODER, "type": "wan", "device": "default"},
        },
        "39": {"class_type": "VAELoader", "inputs": {"vae_name": VIDEO_VAE}},
        "48": {"class_type": "ModelSamplingSD3", "inputs": {"model": ["37", 0], "shift": 8.0}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["38", 0], "text": prompt}},
        "7": {
            "class_type": "CLIPTextEncode",
            "inputs": {"clip": ["38", 0], "text": f"{VIDEO_NEGATIVE}, {SAFE_NEGATIVE}" if safe else VIDEO_NEGATIVE},
        },
        "55": {"class_type": "Wan22ImageToVideoLatent", "inputs": latent_inputs},
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["48", 0],
                "positive": ["6", 0],
                "negative": ["7", 0],
                "latent_image": ["55", 0],
                "seed": seed,
                "steps": 20,
                "cfg": 5.0,
                "sampler_name": "uni_pc",
                "scheduler": "simple",
                "denoise": 1.0,
            },
        },
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["3", 0], "vae": ["39", 0]}},
        "57": {"class_type": "CreateVideo", "inputs": {"images": ["8", 0], "fps": float(VIDEO_FPS)}},
        "58": {
            "class_type": "SaveVideo",
            "inputs": {
                "video": ["57", 0],
                "filename_prefix": OUTPUT_PREFIX["video"],
                "format": "auto",
                "codec": "auto",
            },
        },
    }
    if start_image:
        graph["56"] = {"class_type": "LoadImage", "inputs": {"image": start_image}}
        latent_inputs["start_image"] = ["56", 0]
    return graph


SAVE_NODE = {"picture": "8", "video": "58"}


# -- Files -------------------------------------------------------------------------


def sniff(head: bytes) -> Optional[str]:
    """File type from its first bytes (png | jpg | webp | mp4 | webm), else None."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp" and head[8:12] in _MP4_BRANDS:
        return "mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm"
    return None


def media_path(file_name: str) -> Optional[Path]:
    """Path of a stored file; None unless it is one of ours (``<id>.<ext>``)."""
    stem, _, ext = (file_name or "").partition(".")
    if not _ID_RE.match(stem) or ext not in CONTENT_TYPES:
        return None
    return media_dir() / f"{stem}.{ext}"


def content_type(file_name: str) -> str:
    return CONTENT_TYPES.get(file_name.rpartition(".")[2], "application/octet-stream")


# PNG chunks kept: the image and how to show it. Every other chunk is dropped
# (text, EXIF, time, private and future ones): ComfyUI writes the graph, the
# prompt included, into tEXt, and a later version could pick another chunk.
_PNG_KEEP = frozenset({b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"cHRM", b"sRGB", b"sBIT", b"pHYs"})
# MP4 boxes that carry metadata (ComfyUI: moov/udta/meta; uuid = XMP and the
# like), blanked in place; free / skip get their payload zeroed. Searched in
# the containers below, down to moov/trak/mdia/minf.
_MP4_SCRUB = frozenset({b"udta", b"meta", b"uuid", b"free", b"skip"})
_MP4_DESCEND = frozenset({b"moov", b"trak", b"mdia", b"minf", b"edts", b"mvex", b"moof", b"traf"})
# More than this is a hostile file, not ComfyUI's (bounds the parse's memory).
_MAX_PNG_CHUNKS = 20000
_MAX_MP4_BOXES = 4096


def _scrub_png(data: bytes) -> bytes:
    """The PNG with only its image chunks (_PNG_KEEP). _BadFile if malformed."""
    out = [data[:8]]
    off = 8
    for _ in range(_MAX_PNG_CHUNKS):
        if off + 12 > len(data):
            raise _BadFile("png")
        length = int.from_bytes(data[off : off + 4], "big")
        ctype = data[off + 4 : off + 8]
        end = off + 12 + length
        if end > len(data):
            raise _BadFile("png")
        if ctype in _PNG_KEEP:
            out.append(data[off:end])
        off = end
        if ctype == b"IEND":
            return b"".join(out)
    raise _BadFile("png")


def _mp4_boxes(fh: Any, start: int, end: int) -> List[Tuple[int, int, int, bytes]]:
    """(offset, size, header length, type) of the boxes in [start, end)."""
    boxes = []
    off = start
    while off < end:
        if len(boxes) >= _MAX_MP4_BOXES:
            raise _BadFile("mp4")
        fh.seek(off)
        hdr = fh.read(16)
        if len(hdr) < 8 or off + 8 > end:
            raise _BadFile("mp4")
        size, typ, hlen = int.from_bytes(hdr[:4], "big"), hdr[4:8], 8
        if size == 1:
            if len(hdr) < 16:
                raise _BadFile("mp4")
            size, hlen = int.from_bytes(hdr[8:16], "big"), 16
        elif size == 0:
            size = end - off
        if size < hlen or off + size > end:
            raise _BadFile("mp4")
        boxes.append((off, size, hlen, typ))
        off += size
    return boxes


def _scrub_mp4(path: Path) -> int:
    """Turn every _MP4_SCRUB box (file level and in the _MP4_DESCEND
    containers) into a zeroed ``free`` box of the same size: no offset moves,
    so the chunk tables stay right. Returns the boxes blanked. _BadFile if
    malformed."""
    blanked = 0
    with open(path, "r+b") as fh:

        def walk(start: int, end: int, depth: int) -> None:
            nonlocal blanked
            for off, size, hlen, typ in _mp4_boxes(fh, start, end):
                if typ in _MP4_SCRUB:
                    fh.seek(off + 4)
                    fh.write(b"free")
                    fh.seek(off + hlen)
                    left = size - hlen
                    while left > 0:
                        n = min(left, 1 << 20)
                        fh.write(bytes(n))
                        left -= n
                    blanked += 1
                elif typ in _MP4_DESCEND and depth < 4:
                    walk(off + hlen, off + size, depth + 1)

        walk(0, path.stat().st_size, 0)
    return blanked


def _finish_file(part: Path, final: Path, ext: str) -> str:
    """Drop the embedded metadata, then move the file into place (blocking:
    runs in a thread)."""
    if ext == "png":
        part.write_bytes(_scrub_png(part.read_bytes()))
    elif ext == "mp4":
        _scrub_mp4(part)
    else:
        raise _BadFile("type")
    os.replace(part, final)
    return final.name


def photo_shape(size: Tuple[int, int], kind: str) -> str:
    """A photo's own shape: portrait or landscape by its orientation, or for a
    picture square when its sides are within 10 % (not a video size)."""
    width, height = size
    if kind == "picture" and abs(width - height) <= 0.1 * max(width, height):
        return "square"
    return "portrait" if height > width else "landscape"


def latest_photo() -> Optional[Tuple[bytes, Tuple[int, int]]]:
    """(PNG bytes, (width, height)) of the last photo shared in chat,
    re-encoded: EXIF (GPS too) dropped, rotation applied, at most
    PHOTO_MAX_SIDE px (photo_shape() names its shape). None when there is none, it
    was last seen more than PHOTO_MAX_AGE_S ago (or its time is unknown), it
    isn't a png / jpeg / webp data URL within MAX_PHOTO_BYTES, or it doesn't
    decode. Blocking (PIL): call in a thread."""
    from orchestrator import shared

    cache = getattr(shared, "_vision_image_cache", None) or {}
    if not cache:
        return None
    key, data_url = list(cache.items())[-1]
    seen = (getattr(shared, "_vision_image_times", None) or {}).get(key)
    if not isinstance(seen, (int, float)) or time.monotonic() - seen > PHOTO_MAX_AGE_S:
        logger.info("[MEDIA] The last shared photo is too old to start from")
        return None
    if not isinstance(data_url, str):
        return None
    match = _PHOTO_DATA_URL_RE.match(data_url)
    if not match:
        return None
    b64 = data_url[match.end() :]
    if len(b64) > MAX_PHOTO_BYTES * 4 // 3 + 4:
        return None
    try:
        data = binascii.a2b_base64(b64)
    except (binascii.Error, ValueError):
        return None
    if sniff(data[:16]) not in PHOTO_TYPES:
        return None
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as src:
            if src.width * src.height > PHOTO_MAX_PIXELS:
                logger.info("[MEDIA] The start photo is too big to decode (%d px)", src.width * src.height)
                return None
            src.draft("RGB", (2 * PHOTO_MAX_SIDE, 2 * PHOTO_MAX_SIDE))  # JPEG: decode at a smaller scale
            img = ImageOps.exif_transpose(src).convert("RGB")
        img.thumbnail((PHOTO_MAX_SIDE, PHOTO_MAX_SIDE))
        out = io.BytesIO()
        img.save(out, format="PNG")  # no exif= / pnginfo=: nothing but pixels
    except Exception as e:
        logger.info("[MEDIA] The start photo didn't decode: %s", type(e).__name__)
        return None
    return out.getvalue(), img.size


# -- Jobs table --------------------------------------------------------------------


def _now() -> str:
    """UTC, so a DST change doesn't move a deadline or a duration."""
    return datetime.now(UTC).isoformat()


def _parse_time(value: Any, default: Optional[datetime] = None) -> Optional[datetime]:
    """A stored timestamp as an aware UTC datetime (a naive one counts as UTC);
    ``default`` when unreadable."""
    try:
        t = datetime.fromisoformat(str(value))
    except ValueError:
        return default
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _insert_job(job_id: str, kind: str, prompt_id: str) -> Dict[str, Any]:
    row = {"id": job_id, "kind": kind, "prompt_id": prompt_id, "status": "queued", "created_at": _now()}
    with get_db() as conn:
        conn.execute(
            "INSERT INTO media_jobs (id, kind, prompt_id, status, created_at) VALUES (?, ?, ?, ?, ?)",
            (row["id"], kind, prompt_id, "queued", row["created_at"]),
        )
    return row


def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    if not _ID_RE.match(job_id or ""):
        return None
    with get_db() as conn:
        row = conn.execute("SELECT * FROM media_jobs WHERE id = ?", (job_id,)).fetchone()
    return dict(row) if row else None


def list_done(limit: int = 20) -> List[Dict[str, Any]]:
    """The newest finished jobs, newest first: ``id, kind, created_at, file``
    (never the prompt: media_jobs doesn't keep one). Rows only: a caller that
    serves the file checks it is still there (pruned after comfyui_keep_days)."""
    limit = max(1, min(int(limit), 100))
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, kind, created_at, file FROM media_jobs WHERE status = 'done' ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def _close_job(job_id: str, status: str, file: Optional[str] = None, error: Optional[str] = None) -> bool:
    """queued → done/failed. False if the row was already closed."""
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE media_jobs SET status = ?, finished_at = ?, file = ?, error = ? WHERE id = ? AND status = 'queued'",
            (status, _now(), file, error, job_id),
        )
        return cur.rowcount > 0


def _queued_jobs() -> List[Dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM media_jobs WHERE status = 'queued' ORDER BY created_at").fetchall()
    return [dict(r) for r in rows]


def count_queued() -> int:
    with get_db() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM media_jobs WHERE status = 'queued'").fetchone()[0])


def made_recently(minutes: float = 60) -> bool:
    """ComfyUI took a picture or video job in the last ``minutes`` (from any
    channel; whatever came of it). The write-tool gate uses it to read Jess's
    "Want me to redo it?" as a picture offer. False when the table can't be
    read, and for a row dated in the future (a clock jump)."""
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT created_at FROM media_jobs WHERE created_at <= ? ORDER BY created_at DESC LIMIT 1",
                ((datetime.now(UTC) + timedelta(seconds=60)).isoformat(),),
            ).fetchone()
    except Exception as e:
        logger.warning("[MEDIA] made_recently: jobs table unreadable (%s)", type(e).__name__)
        return False
    created = _parse_time(row[0]) if row else None
    return created is not None and timedelta(seconds=-60) <= datetime.now(UTC) - created <= timedelta(minutes=minutes)


def cleanup_old(keep_days: Optional[int] = None) -> int:
    """Delete closed jobs older than ``keep_days``: their files, then their rows.
    Also a closed job's leftover ``<id>.part``. Works from the media_jobs rows,
    never a folder listing, so a file Jess didn't write is never touched, even
    with COMFYUI_MEDIA_DIR pointed at another store (meal photos use the same
    ``<hex>.<ext>`` names). Returns files removed. Never raises on one file."""
    keep = keep_days if keep_days is not None else settings.comfyui_keep_days
    cutoff = (datetime.now(UTC) - timedelta(days=keep)).isoformat()
    with get_db() as conn:
        closed = conn.execute("SELECT id, created_at FROM media_jobs WHERE status != 'queued'").fetchall()
    folder = media_dir()
    removed = 0
    old: List[str] = []
    for job_id, created_at in closed:
        if not _ID_RE.match(str(job_id)):
            continue
        names = [f"{job_id}.part"]
        if str(created_at) < cutoff:
            old.append(job_id)
            names += [f"{job_id}.{ext}" for ext in _STORED_EXTS]
        for name in names:
            try:
                (folder / name).unlink()
                removed += 1
            except FileNotFoundError:
                pass
            except OSError as e:
                logger.warning("[MEDIA] Prune of one file failed: %s", type(e).__name__)
    if old:
        with get_db() as conn:
            conn.executemany("DELETE FROM media_jobs WHERE id = ?", [(i,) for i in old])
    if removed:
        logger.info("[MEDIA] Pruned %d stored file(s) older than %d days", removed, keep)
    return removed


# -- ComfyUI HTTP ------------------------------------------------------------------


def _client() -> httpx.AsyncClient:
    # No redirects: the answer must come from the box we asked. No proxy / CA
    # settings from the environment either.
    return httpx.AsyncClient(timeout=_HTTP_TIMEOUT, follow_redirects=False, trust_env=False)


def _endpoint(path: str) -> Tuple[httpx.URL, Dict[str, str], Dict[str, Any]]:
    """URL + headers + extensions for a ComfyUI path. With COMFYUI_CONNECT_IP
    the connection goes to that IP, while the Host header and TLS (SNI and the
    certificate check) use the URL's host name."""
    base = httpx.URL(settings.comfyui_url)
    url = base.join(path)
    headers: Dict[str, str] = {}
    extensions: Dict[str, Any] = {}
    ip = settings.comfyui_connect_ip.strip()
    if ip:
        headers["Host"] = base.netloc.decode("ascii")
        if base.scheme == "https":
            extensions["sni_hostname"] = base.host
        url = url.copy_with(host=ip)
    return url, headers, extensions


async def _call(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    *,
    stream: bool = False,
    headers: Optional[Dict[str, str]] = None,
    **kwargs: Any,
) -> httpx.Response:
    url, base_headers, extensions = _endpoint(path)
    request = client.build_request(
        method, url, headers={**base_headers, **(headers or {})}, extensions=extensions, **kwargs
    )
    return await client.send(request, stream=stream)


async def probe(timeout: float = 5.0) -> Tuple[bool, str]:
    """(healthy, short error) for the service registry: GET /system_stats."""
    try:
        async with _client() as client:
            r = await _call(client, "GET", "/system_stats", timeout=timeout)
        if r.status_code == 200:
            return True, ""
        return False, f"HTTP {r.status_code}"
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
        return False, type(e).__name__


async def _answers(client: httpx.AsyncClient) -> bool:
    """ComfyUI answers GET /system_stats within PROBE_SECONDS."""
    try:
        r = await _call(client, "GET", "/system_stats", timeout=PROBE_SECONDS)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        return False
    return r.status_code == 200


async def _plug() -> tuple[str, str]:
    """Helios's plug: (switch, inferred). switch is on | off | unknown;
    inferred is running | asleep | unknown (asleep also when the switch is on
    but the box draws under the idle threshold). ("unknown", "unknown") when
    the read fails or takes over PLUG_READ_SECONDS. Never raises."""
    try:
        from orchestrator import helios_power

        status = await asyncio.wait_for(helios_power.helios_power_status(), PLUG_READ_SECONDS)
    except Exception as e:  # noqa: BLE001 — TimeoutError included; never raises
        logger.warning("[MEDIA] Reading Helios's plug failed: %s", type(e).__name__)
        return "unknown", "unknown"
    if not status.get("ok"):
        return "unknown", "unknown"
    return str(status.get("switch") or "unknown"), str(status.get("inferred") or "unknown")


async def _box_ready(client: httpx.AsyncClient) -> str:
    """Before a job on Helios: "" once ComfyUI answers. Else the plug decides:
    switch off → wake → "waking" (a boot takes ~2 min, longer than a tool call
    should wait: the user asks again, as in chat), "unreachable_helios" if the
    wake failed; switch on but next to no power drawn (shut down with the plug
    left on, or just powering up: a wake would do nothing) →
    "unreachable_helios" at once; on or unreadable → wait up to
    WAKE_GRACE_SECONDS for ComfyUI to finish starting, else
    "unreachable_helios"."""
    if await _answers(client):
        return ""
    switch, inferred = await _plug()
    if switch == "off":
        from orchestrator import helios_power

        wake = await helios_power.wake_helios()
        if wake.get("ok"):  # sent now, or one already on its way (debounced)
            logger.info("[MEDIA] ComfyUI's box (Helios) is off: wake sent")
            return "waking"
        return "unreachable_helios"
    if switch == "on" and inferred == "asleep":
        return "unreachable_helios"
    deadline = time.monotonic() + WAKE_GRACE_SECONDS
    while (left := deadline - time.monotonic()) > 0:
        await asyncio.sleep(min(_GRACE_POLL_SECONDS, left))
        if await _answers(client):
            return ""
    return "unreachable_helios"


def _comfy_name_ok(name: Any, subfolder: Any) -> bool:
    """A plain file name + relative subfolder from ComfyUI: no "..", no
    leading "/" (ComfyUI refuses those too; this is belt and braces)."""
    if not (isinstance(name, str) and isinstance(subfolder, str)):
        return False
    if not (_COMFY_NAME_RE.match(name) and _COMFY_SUBFOLDER_RE.match(subfolder)):
        return False
    if name in (".", "..") or subfolder.startswith("/"):
        return False
    return all(part not in (".", "..") for part in subfolder.split("/"))


def _codes(values: Iterable[Any]) -> List[str]:
    """Error codes fit to log: snake_case words, at most five."""
    return sorted({v for v in values if isinstance(v, str) and _ERR_CODE_RE.match(v)})[:5]


async def _upload_photo(client: httpx.AsyncClient, data: bytes, ext: str, job_id: str) -> str:
    """Upload the start photo to ComfyUI's input/jess/; returns LoadImage's name."""
    files = {"image": (f"jess_{job_id}.{ext}", data, CONTENT_TYPES[ext])}
    r = await _call(
        client,
        "POST",
        "/upload/image",
        files=files,
        data={"type": "input", "subfolder": UPLOAD_SUBFOLDER, "overwrite": "true"},
    )
    r.raise_for_status()
    body = r.json()
    name = body.get("name") if isinstance(body, dict) else None
    subfolder = (body.get("subfolder") or "") if isinstance(body, dict) else ""
    if not _comfy_name_ok(name, subfolder):
        raise ValueError("unexpected upload answer")
    return f"{subfolder}/{name}" if subfolder else name


async def _queue(client: httpx.AsyncClient, graph: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """(prompt_id, "") or (None, outcome) with outcome rejected | unreachable."""
    r = await _call(client, "POST", "/prompt", json={"prompt": graph, "client_id": "jess"})
    if r.status_code == 400:
        try:
            body = r.json()
        except ValueError:
            body = {}
        error = body.get("error") if isinstance(body, dict) else None
        err_type = (_codes([error.get("type")]) if isinstance(error, dict) else []) or ["?"]
        node_errors = body.get("node_errors") if isinstance(body, dict) else None
        types = _codes(
            e.get("type")
            for n in (node_errors.values() if isinstance(node_errors, dict) else [])
            if isinstance(n, dict) and isinstance(n.get("errors"), list)
            for e in n["errors"]
            if isinstance(e, dict)
        )
        # log-safe: snake_case error codes only (_codes), never ComfyUI's messages
        logger.warning("[MEDIA] ComfyUI refused the graph: %s %s", err_type[0], types)
        return None, "rejected_models" if "value_not_in_list" in types else "rejected"
    r.raise_for_status()
    body = r.json()
    prompt_id = body.get("prompt_id") if isinstance(body, dict) else None
    if not isinstance(prompt_id, str) or not _PROMPT_ID_RE.match(prompt_id):
        raise ValueError("unexpected /prompt answer")
    return prompt_id, ""


async def _history(client: httpx.AsyncClient, prompt_id: str) -> Optional[Dict[str, Any]]:
    r = await _call(client, "GET", f"/history/{prompt_id}")
    r.raise_for_status()
    body = r.json()
    entry = body.get(prompt_id) if isinstance(body, dict) else None
    return entry if isinstance(entry, dict) else None


async def _queue_ids(client: httpx.AsyncClient) -> Tuple[Set[str], Set[str]]:
    """(running ids, pending ids) from GET /queue."""
    r = await _call(client, "GET", "/queue")
    r.raise_for_status()
    body = r.json()
    if not isinstance(body, dict):
        raise ValueError("unexpected /queue answer")

    def ids(key: str) -> Set[str]:
        out: Set[str] = set()
        for item in body.get(key) or []:
            if isinstance(item, (list, tuple)) and len(item) > 1 and isinstance(item[1], str):
                out.add(item[1])
        return out

    return ids("queue_running"), ids("queue_pending")


async def _drop_pending(client: httpx.AsyncClient, prompt_id: str) -> None:
    """Take a job off ComfyUI's queue if it hasn't started. A running job is
    left alone: /interrupt would stop whatever is running, maybe another app's."""
    try:
        _, pending = await _queue_ids(client)
        if prompt_id in pending:
            await _call(client, "POST", "/queue", json={"delete": [prompt_id]})
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("[MEDIA] Could not take an expired job off the queue: %s", type(e).__name__)


async def _forget(client: httpx.AsyncClient, prompt_id: str) -> None:
    """Delete a finished job from ComfyUI's /history (it holds the graph, the
    prompt included, for any tailnet client to read). Best effort."""
    try:
        r = await _call(client, "POST", "/history", json={"delete": [prompt_id]})
        r.raise_for_status()
    except (httpx.HTTPError, ValueError) as e:
        logger.info("[MEDIA] Could not clear a job from ComfyUI's history: %s", type(e).__name__)


def _output_file(entry: Dict[str, Any], kind: str) -> Optional[Dict[str, str]]:
    """The save node's first file in a /history entry, or None."""
    outputs = entry.get("outputs")
    node = outputs.get(SAVE_NODE[kind]) if isinstance(outputs, dict) else None
    if not isinstance(node, dict):
        return None
    for key in ("images", "videos", "gifs"):
        files = node.get(key)
        if isinstance(files, list) and files and isinstance(files[0], dict):
            f = files[0]
            name, subfolder, ftype = f.get("filename"), f.get("subfolder") or "", f.get("type") or "output"
            if _comfy_name_ok(name, subfolder) and ftype == "output":
                return {"filename": name, "subfolder": subfolder}
            return None
    return None


async def _download(client: httpx.AsyncClient, out: Dict[str, str], job_id: str, kind: str) -> str:
    """Copy the output into media_dir() as ``<job_id>.<ext>`` with its
    metadata scrubbed; returns the file name. _BadFile on a file we won't
    keep; httpx errors propagate (retry). File I/O runs in threads."""
    folder = media_dir()
    await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
    part = folder / f"{job_id}.part"
    cap = MAX_FILE_BYTES[kind]
    size = 0
    ext: Optional[str] = None
    head = b""
    params = {"filename": out["filename"], "subfolder": out["subfolder"], "type": "output"}
    try:
        # identity: the size cap counts what is written, and httpx would inflate
        # a compressed body (ComfyUI --enable-compress-response-body) first.
        r = await _call(client, "GET", "/view", params=params, stream=True, headers={"Accept-Encoding": "identity"})
        fh = None
        try:
            if r.status_code == 404:
                raise _BadFile("missing")
            r.raise_for_status()
            fh = await asyncio.to_thread(open, part, "wb")
            async for chunk in r.aiter_bytes():
                size += len(chunk)
                if size > cap:
                    raise _BadFile("size")
                if ext is None:
                    # Hold the first bytes back until the type is known.
                    head += chunk
                    if len(head) < 16:
                        continue
                    ext = sniff(head[:16])
                    if ext not in OUTPUT_TYPES[kind]:
                        raise _BadFile("type")
                    chunk, head = head, b""
                await asyncio.to_thread(fh.write, chunk)
        finally:
            await r.aclose()
            if fh is not None:
                await asyncio.to_thread(fh.close)
        if ext is None:
            raise _BadFile("empty" if not head else "type")
        name = await asyncio.to_thread(_finish_file, part, folder / f"{job_id}.{ext}", ext)
    finally:
        await asyncio.to_thread(part.unlink, missing_ok=True)
    logger.info("[MEDIA] Stored %s %s (%d bytes)", kind, job_id, size)
    return name


# -- Start + watch -----------------------------------------------------------------


def _clean_shape(kind: str, shape: Any) -> str:
    shape = str(shape or "").strip().lower()
    if kind == "video":
        return shape if shape in VIDEO_SIZES else "landscape"
    return shape if shape in PICTURE_SIZES else "portrait"


def _clean_seconds(seconds: Any) -> int:
    try:
        value = int(float(seconds))
    except (TypeError, ValueError, OverflowError):
        return VIDEO_DEFAULT_SECONDS
    return min(max(value, VIDEO_MIN_SECONDS), VIDEO_MAX_SECONDS)


def _truthy(value: Any) -> bool:
    """A model's boolean: True, or "true" / "1" / "yes" ("false" is False)."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "yes")


# Refusal code → metric outcome (bounded labels).
_REFUSAL_OUTCOME = {
    "off": "off",
    "kind_off": "off",
    "bad_kind": "invalid",
    "empty_prompt": "invalid",
    "unsafe": "unsafe",
    "busy": "busy",
    "no_photo": "no_photo",
    "photo_risky": "unsafe",
    "photo_person": "person",
    "photo_people": "person",
    "photo_unchecked": "unchecked",
}


def _refuse(code: str, kind: str) -> Dict[str, Any]:
    MEDIA_JOBS_TOTAL.labels(kind=kind if kind in KINDS else "unknown", outcome=_REFUSAL_OUTCOME[code]).inc()
    return {"ok": False, "error": code}


def _get_start_lock() -> asyncio.Lock:
    global _start_lock
    loop = asyncio.get_running_loop()
    if _start_lock is None or _start_lock[0] is not loop:
        _start_lock = (loop, asyncio.Lock())
    return _start_lock[1]


async def start(
    kind: str,
    prompt: str,
    shape: Any = None,
    seconds: Any = None,
    from_photo: bool = False,
) -> Dict[str, Any]:
    """Queue one picture/video. {"ok": True, "job_id", "kind", "minutes",
    "seconds", "shape", "from_photo"} or {"ok": False, "error": code}."""
    kind = str(kind or "").strip().lower()
    if not enabled():
        return _refuse("off", kind)
    if kind not in KINDS:
        return _refuse("bad_kind", kind)
    if not kind_available(kind):
        return _refuse("kind_off", kind)
    prompt = clean_prompt(prompt)
    if not prompt:
        return _refuse("empty_prompt", kind)
    verdict = screen(prompt, from_photo)
    if verdict == "refuse":
        # INFO, not WARNING: WARNING+ reaches the self-audit digest; the metric counts it.
        logger.info("[MEDIA] Refused a %s by the content screen (photo=%s)", kind, from_photo)
        return _refuse("unsafe", kind)
    if verdict == "photo_risky":
        logger.info("[MEDIA] Refused a %s from a photo: a bare-skin scene", kind)
        return _refuse("photo_risky", kind)
    if from_photo and kind == "picture" and names_person(prompt):
        logger.info("[MEDIA] Refused a picture from a photo: the description names a person")
        return _refuse("photo_people", kind)
    safe = verdict == "safe"

    # Check + reserve under the lock; the HTTP calls run outside it. _starting
    # is read before the count: a start that finishes meanwhile inserts its row
    # before giving its slot back, so one of the two always counts it.
    global _starting
    async with _get_start_lock():
        reserved = _starting
        if await asyncio.to_thread(count_queued) + reserved >= settings.comfyui_max_pending:
            return _refuse("busy", kind)
        _starting += 1
    # Shielded: a cancelled tool call (a client that hung up) must not leave a
    # job ComfyUI already has without its row or its watcher (nobody would
    # collect the file or clear the prompt from /history). The shield also
    # covers the wait for Helios (_box_ready): a caller that hangs up during
    # it still gets the job, as an inbox card. A start that ends after
    # shutdown() leaves a queued row that resume_pending() picks up.
    task = asyncio.ensure_future(_start_reserved(kind, prompt, shape, seconds, from_photo, safe))
    _start_tasks.add(task)
    task.add_done_callback(_start_tasks.discard)
    return await asyncio.shield(task)


async def _photo_person_check(png: bytes) -> Optional[bool]:
    """media_prompt.photo_shows_person(), with any failure as None (unknown)."""
    from orchestrator import media_prompt  # lazy: it pulls in the model client

    try:
        return await media_prompt.photo_shows_person(png)
    except Exception as e:
        logger.info("[MEDIA] The photo person check broke: %s", type(e).__name__)
        return None


async def _rewrite_prompt(
    prompt: str, photo: Optional[Tuple[bytes, Tuple[int, int]]], safe: bool
) -> Optional[Tuple[str, bool, bool]]:
    """(prompt, safe, rewritten): the brain's rewrite of a picture prompt
    (media_prompt.py) when it works and passes the checks, else the prompt as
    it was; None = refuse the job. Both texts are screened together, since a
    rewrite spells out what the original only hinted at ("s e x y" → sexy, a
    young word swapped for an adult one): a sexual word next to someone young
    or a photo refuses the job. The rewrite is dropped (the original runs)
    when either text names someone young, or, from a photo, when it names a
    person or a bare-skin scene. A safe verdict keeps the job safe."""
    from orchestrator import media_prompt  # lazy: it pulls in the model client

    from_photo = photo is not None
    mode = "photo" if from_photo else "text"
    try:
        better, outcome = await media_prompt.rewrite(prompt, photo[0] if photo else None)
    except Exception as e:
        logger.info("[MEDIA] The prompt rewrite broke: %s", type(e).__name__)
        better, outcome = None, "error"
    if better is not None:
        better = clean_prompt(better) or None  # what is screened is what is sent
        if better is None:
            outcome = "unusable"
    refused = False
    if better is not None:
        verdict = screen(prompt, from_photo, rewrite=better)
        if verdict == "refuse":
            logger.info("[MEDIA] The rewritten prompt spelled out a refused picture; nothing was started")
            better, outcome, refused = None, "refused", True
        else:
            # Someone young in either text keeps the job safe, used or not:
            # the brain read the request that way.
            safe = safe or verdict != "ok"
            # Someone young in either text: never elaborated (the rewriter
            # describes build, pose and clothes, past any word list).
            if (
                verdict == "photo_risky"
                or (from_photo and (names_person(better) or _REWRITE_PERSON_RE.search(_fold(better))))
                or names_young(better)
                or names_young(prompt)
            ):
                logger.info("[MEDIA] The rewritten prompt added what the picture can't have; kept the brain's own")
                better, outcome = None, "discarded"
    MEDIA_PROMPT_REWRITE_TOTAL.labels(mode=mode, outcome=outcome).inc()
    if refused:
        return None
    if better is None:
        return prompt, safe, False
    return better, safe, True


async def _start_reserved(
    kind: str, prompt: str, shape: Any, seconds: Any, from_photo: bool, safe: bool
) -> Dict[str, Any]:
    """start() once its slot is reserved: photo → box ready → person check
    (picture from a photo) → prompt rewrite (picture) → upload → queue → row
    → watcher. Gives the slot back at the end."""
    global _starting
    try:
        photo = None
        if from_photo:
            photo = await asyncio.to_thread(latest_photo)
            if photo is None:
                return _refuse("no_photo", kind)

        asked = str(shape or "").strip().lower()
        if photo and kind == "video":
            shape = photo_shape(photo[1], kind)  # a video starts on the photo: its orientation
        elif photo and asked not in PICTURE_SIZES:
            shape = photo_shape(photo[1], kind)  # a picture keeps the photo's shape unless one was asked for
        else:
            shape = _clean_shape(kind, asked)
        secs = _clean_seconds(seconds) if kind == "video" else 0
        rewritten = False
        job_id = uuid.uuid4().hex
        seed = random.randint(0, 2**53)
        try:
            async with _client() as client:
                if wakes_helios():
                    ready = await _box_ready(client)
                    if ready:
                        outcome = "waking" if ready == "waking" else "unreachable"
                        MEDIA_JOBS_TOTAL.labels(kind=kind, outcome=outcome).inc()
                        if outcome == "unreachable":
                            logger.warning("[MEDIA] ComfyUI on Helios isn't answering; a %s wasn't started", kind)
                        return {"ok": False, "error": ready}
                if photo and kind == "picture":
                    # The picture model redraws whoever is in the photo in any
                    # pose: pets, animals and things only. Fails closed. After
                    # _box_ready: an asleep Helios is woken, not "unchecked".
                    person = await _photo_person_check(photo[0])
                    if person is not False:
                        return _refuse("photo_person" if person else "photo_unchecked", kind)
                if kind == "picture" and settings.comfyui_prompt_rewrite:
                    rewrite = await _rewrite_prompt(prompt, photo, safe)
                    if rewrite is None:
                        return _refuse("unsafe", kind)
                    prompt, safe, rewritten = rewrite
                start_image = await _upload_photo(client, photo[0], "png", job_id) if photo else None
                if kind == "picture":
                    graph = picture_graph(prompt, shape, seed, reference_image=start_image, safe=safe)
                else:
                    graph = video_graph(prompt, shape, secs, seed, start_image, safe=safe)
                prompt_id, outcome = await _queue(client, graph)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
            MEDIA_JOBS_TOTAL.labels(kind=kind, outcome="unreachable").inc()
            logger.warning("[MEDIA] Could not queue a %s: %s", kind, type(e).__name__)
            return {"ok": False, "error": "unreachable"}
        if prompt_id is None:
            MEDIA_JOBS_TOTAL.labels(kind=kind, outcome=outcome).inc()
            return {"ok": False, "error": outcome}
        row = await asyncio.to_thread(_insert_job, job_id, kind, prompt_id)
        _spawn(row)
    finally:
        _starting -= 1

    MEDIA_JOBS_TOTAL.labels(kind=kind, outcome="started").inc()
    logger.info(
        "[MEDIA] Queued %s %s (%s%s, photo=%s, safe=%s, %d-char prompt, rewritten=%s)",
        kind,
        job_id,
        shape,
        f", {secs}s" if secs else "",
        bool(photo),
        safe,
        len(prompt),
        rewritten,
    )
    return {
        "ok": True,
        "job_id": job_id,
        "kind": kind,
        "shape": shape,
        "seconds": secs,
        "minutes": VIDEO_MINUTES[secs] if kind == "video" else PICTURE_MINUTES,
        "from_photo": bool(photo),
    }


def _spawn(job: Dict[str, Any]) -> None:
    if job["id"] in _watchers:
        return
    task = asyncio.create_task(_watch(job), name=f"media-{job['id'][:8]}")
    _watchers[job["id"]] = task
    task.add_done_callback(lambda _t, jid=job["id"]: _watchers.pop(jid, None))


_FAIL_TEXT = {
    "timeout": "The {kind} took too long on the image box and was dropped. Ask me again later{shorter}.",
    "lost": "The image box restarted before the {kind} was done. Ask me again.",
    "error": "The image box hit an error making the {kind}. Ask me again, or check ComfyUI.",
    "bad_file": "The {kind} didn't come out right. Ask me again.",
    "box_off": "Helios, the box that makes pictures and videos, was switched off before the {kind} was done. "
    "Ask me again once it's back on.",
}


def _close_with_card(
    job_id: str,
    status: str,
    file: Optional[str],
    error: Optional[str],
    card: Optional[Callable[[], Optional[Dict[str, Any]]]],
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Close the row, then add its inbox card, in one thread call: a shutdown
    cancel can't land between the two (a thread isn't cancelled). Returns
    (closed, card item); (False, None) if the row was already closed."""
    if not _close_job(job_id, status, file, error):
        return False, None
    if card is None:
        return True, None
    try:
        return True, card()
    except Exception as e:
        logger.error("[MEDIA] Inbox card for %s failed: %s at %s", job_id, exc_brief(e), exc_where(e))
        return True, None


async def _fail(job: Dict[str, Any], outcome: str, card: bool = True) -> None:
    from orchestrator import inbox

    kind = job["kind"]
    text = _FAIL_TEXT.get(outcome, _FAIL_TEXT["bad_file"]).format(
        kind=kind, shorter=", or for a shorter video" if kind == "video" else ""
    )
    make_card = (lambda: inbox.add_message_item("media_failed", text)) if card else None
    closed, item = await asyncio.to_thread(_close_with_card, job["id"], "failed", None, outcome, make_card)
    if not closed:
        return
    MEDIA_JOBS_TOTAL.labels(kind=kind, outcome=outcome).inc()
    logger.warning("[MEDIA] %s %s failed: %s", kind, job["id"], outcome)
    if item:
        inbox.notify(item)


async def _deliver(client: httpx.AsyncClient, job: Dict[str, Any], out: Dict[str, str]) -> None:
    from orchestrator import inbox

    kind = job["kind"]
    try:
        file_name = await asyncio.wait_for(_download(client, out, job["id"], kind), DOWNLOAD_SECONDS)
    except TimeoutError:
        raise _Stalled() from None
    closed, item = await asyncio.to_thread(
        _close_with_card, job["id"], "done", file_name, None, lambda: inbox.add_media_item(job["id"], kind)
    )
    if not closed:
        return
    MEDIA_JOBS_TOTAL.labels(kind=kind, outcome="done").inc()
    created = _parse_time(job.get("created_at"))
    if created is not None:
        MEDIA_JOB_SECONDS.labels(kind=kind).observe(max((datetime.now(UTC) - created).total_seconds(), 0.0))
    if item:
        inbox.notify(item)


async def _watch(job: Dict[str, Any]) -> None:
    """Poll ComfyUI until the job is done, failed, lost or past its deadline."""
    kind, prompt_id = job["kind"], job["prompt_id"]
    created = _parse_time(job.get("created_at")) or datetime.now(UTC)
    deadline = created + timedelta(seconds=DEADLINE_SECONDS[kind])
    missing = 0
    warned = False
    queue_checked = float("-inf")
    plug_checked = float("-inf")
    try:
        async with _client() as client:
            while True:
                try:
                    entry = await _history(client, prompt_id)
                    if entry is None and time.monotonic() - queue_checked >= QUEUE_CHECK_SECONDS:
                        queue_checked = time.monotonic()
                        running, pending = await _queue_ids(client)
                        if prompt_id in running or prompt_id in pending:
                            missing = 0
                        else:
                            # It may have finished between the two reads.
                            entry = await _history(client, prompt_id)
                            if entry is None:
                                missing += 1
                                if missing >= _LOST_POLLS:
                                    await _fail(job, "lost")
                                    return
                    if entry is not None:
                        status = entry.get("status") if isinstance(entry.get("status"), dict) else {}
                        if status.get("status_str") == "error":
                            await _fail(job, "error")
                            await _forget(client, prompt_id)
                            return
                        out = _output_file(entry, kind)
                        if out is not None:
                            await _deliver(client, job, out)
                            await _forget(client, prompt_id)
                            return
                        if status.get("completed"):
                            await _fail(job, "bad_file")
                            await _forget(client, prompt_id)
                            return
                    warned = False
                except _BadFile as e:
                    # _BadFile carries our own fixed reason codes only (png, mp4, type,
                    # missing, size, empty): never pass it text ComfyUI or the user wrote.
                    logger.warning("[MEDIA] Output of %s unusable: %s", job["id"], e)
                    await _fail(job, "bad_file")
                    await _forget(client, prompt_id)
                    return
                except (httpx.HTTPError, httpx.InvalidURL, ValueError, _Stalled) as e:
                    # _Stalled: a slow link, not a bad file; the next try may get it.
                    if not warned:
                        logger.warning("[MEDIA] Polling %s failed (will retry): %s", job["id"], type(e).__name__)
                        warned = True
                    # No connection on Helios: if the plug's switch is off, a power
                    # cut emptied ComfyUI's queue. Say so now, not at the deadline.
                    # The switch only: a low power reading (a sensor blip) must not
                    # close a job that may still be running.
                    if (
                        isinstance(e, httpx.TransportError)
                        and time.monotonic() - plug_checked >= PLUG_CHECK_SECONDS
                        and wakes_helios()
                    ):
                        plug_checked = time.monotonic()
                        switch, _ = await _plug()
                        if switch == "off":
                            await _fail(job, "box_off")
                            return
                if datetime.now(UTC) >= deadline:
                    await _drop_pending(client, prompt_id)
                    await _fail(job, "timeout")
                    # A finished job (one whose download kept stalling) holds the
                    # prompt in /history; a no-op for one still running.
                    await _forget(client, prompt_id)
                    return
                await asyncio.sleep(POLL_SECONDS[kind])
    except asyncio.CancelledError:
        raise  # shutdown: the row stays queued, resume_pending() picks it up
    except Exception as e:
        logger.error("[MEDIA] Watcher for %s crashed: %s at %s", job["id"], exc_brief(e), exc_where(e))
        try:
            await _fail(job, "bad_file")
        except Exception as e2:
            logger.error("[MEDIA] Closing %s after a crash failed: %s at %s", job["id"], exc_brief(e2), exc_where(e2))


async def resume_pending() -> int:
    """At startup: restart a watcher for every queued job; close (no card)
    the ones far past their deadline. Returns watchers started."""
    if not enabled():
        return 0
    # Booleans only: says whether the Helios paths (wake, box_off, sleep
    # refusal) are on, e.g. when MODEL_URL and COMFYUI_URL name the same box
    # differently (a name and an IP) and on_brain_box() can't match them.
    logger.info(
        "[MEDIA] ComfyUI on the brain's box: %s; wakes Helios: %s",
        "yes" if on_brain_box() else "no",
        "yes" if wakes_helios() else "no",
    )
    started = 0
    now = datetime.now(UTC)
    for job in await asyncio.to_thread(_queued_jobs):
        created = _parse_time(job.get("created_at"))
        limit = timedelta(seconds=DEADLINE_SECONDS.get(job["kind"], 0)) + _STALE_AFTER
        if created is None or job["kind"] not in KINDS or now - created > limit:
            await _fail(job, "lost", card=False)
            continue
        _spawn(job)
        started += 1
    if started:
        logger.info("[MEDIA] Resumed %d queued job(s)", started)
    return started


async def shutdown() -> None:
    """Cancel the watchers (their rows stay queued for the next start)."""
    tasks = list(_watchers.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


# -- Tool --------------------------------------------------------------------------

_REFUSAL_TEXT = {
    "off": "Making pictures and videos isn't set up on this install.",
    "kind_off": "Making {kind}s isn't set up on this install.",
    "bad_kind": "kind must be picture or video.",
    "empty_prompt": "Nothing was started: the prompt was empty. Describe what to make.",
    "unsafe": "Nothing was started: Jess doesn't make sexual or nude pictures or videos of anyone young, or from "
    "a photo of a real person. Tell the user.",
    "busy": "Nothing was started: {pending} pictures/videos are already being made. Tell the user to wait for "
    "those first.",
    "no_photo": "Nothing was started: there's no recent photo in this chat to start from (or it isn't a JPEG, "
    "PNG or WebP). Ask the user to share the photo again.",
    "photo_risky": "Nothing was started: pictures and videos from a photo can't show baths, showers, towels, "
    "swimwear or bare skin (the photo may show a real person). Tell the user and suggest another scene.",
    "photo_person": "Nothing was started: the photo shows a person (or part of one), and new pictures from a photo "
    "are made of pets, animals and things only. Tell the user; a picture described in words works.",
    "photo_people": "Nothing was started: new pictures from a photo are made of pets, animals and things only, and "
    "this one names a person. Tell the user; leave the person out, or describe the picture in words without the "
    "photo.",
    "photo_unchecked": "Nothing was started: the photo couldn't be checked for people before making a picture from "
    "it (no clear answer, or vision isn't available). Tell the user to try again in a minute; a picture described "
    "in words works.",
    "unreachable": "Nothing was started: the image box (ComfyUI) isn't answering. Tell the user it may be off.",
    "unreachable_helios": "Nothing was started: the picture maker on Helios isn't answering (it may still be "
    "starting up). Tell the user to ask again in a minute or two.",
    "waking": "Nothing was started: Helios, the box that makes pictures and videos, was asleep. It's waking up "
    "now; tell the user to ask again in about two minutes.",
    "rejected_models": "Nothing was started: the image box doesn't have a model file named in Jess's settings "
    "(COMFYUI_* in .env). Tell the user.",
    "rejected": "Nothing was started: the image box refused the request. Tell the user.",
}


async def tool_make_media(arguments: Dict[str, Any]) -> str:
    """The make_media tool: start a job, answer what to tell the user."""
    kind = str(arguments.get("kind") or "").strip().lower()
    result = await start(
        kind,
        arguments.get("prompt"),
        shape=arguments.get("shape"),
        seconds=arguments.get("seconds"),
        from_photo=_truthy(arguments.get("from_photo")),
    )
    if not result["ok"]:
        code = result["error"]
        pending = settings.comfyui_max_pending
        return _REFUSAL_TEXT.get(code, _REFUSAL_TEXT["rejected"]).format(
            kind=kind if kind in KINDS else "picture", pending=pending
        )
    what = (
        f"a {result['seconds']}-second {result['shape']} video" if kind == "video" else f"a {result['shape']} picture"
    )
    if result["from_photo"]:
        what += " from the shared photo"
    minutes = result["minutes"]
    eta = "about a minute" if minutes == 1 else f"about {minutes} minutes"
    where = "the chat inbox with a notification" if settings.webpush_enabled else "the chat inbox"
    return (
        f"Started {what}. It takes {eta}, longer if the image box is busy. When it's ready it shows up in {where}; "
        "nothing else to do. Tell the user it's on its way. It isn't made yet, so don't describe it as done."
    )
