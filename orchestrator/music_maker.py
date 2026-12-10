"""Songs made by ACE-Step 1.5 (the ``make_music`` tool).

ACE-Step runs on another box (Saturn's RTX 3090 on the live install: the XL
turbo DiT plus the 4B songwriter LM, behind the REST API built into its web
UI) and is reached over Tailscale Serve, tailnet only. docs/MUSIC.md is the
runbook.

Rules (why this module exists instead of handing the model the API):

- **Jess writes the words, ACE-Step makes the music.** The model fills in a
  style line (genre, mood, instruments, voice), the lyrics with section tags
  (``[Verse]``, ``[Chorus]`` …) or "instrumental", and a length, all checked
  here. ACE-Step's own songwriter LM then plans the song from them
  (``thinking``: tempo, key, structure, audio codes) and the DiT renders it.
  No reference audio is ever sent, so there's no voice-cloning path, and the
  model never picks an endpoint, a file or a path.
- **Async.** ``start()`` checks the request, asks the box ``/v1/models`` with
  the key (a box that's off or a wrong key answers at once), writes a
  ``music_jobs`` row and starts a task. The task holds one
  ``POST /release_task`` open while ACE-Step makes the song (that call only
  returns when the song is done), reads ``/query_result``, downloads the file
  from ``/v1/audio`` into ``MUSIC_DIR`` under Jess's own id (never the box's
  file name) and posts an inbox card (kind ``music``) + Web Push. A failure
  posts a ``music_failed`` message card instead.
- **A restart loses the job.** ACE-Step hands out the task id only once the
  song is done, so a job cut off by a restart can't be collected:
  ``resume_pending()`` closes the leftover rows at startup with an "ask me
  again" card. (The box still finishes that song; nobody collects it.) The
  running jobs are the tasks in ``_tasks`` (one uvicorn worker): a queued row
  without one (a tool call cancelled mid-start) is closed as ``lost`` by the
  next start, so it can't hold a slot.
- **Untrusted bytes.** Every answer is read raw with a size cap
  (``Accept-Encoding: identity``; a compressed answer is refused, since httpx
  would inflate it before any cap). The file must be an MP3 by its first
  bytes; leading and appended ID3v2, ID3v1, APEv2 and Lyrics3 tags are cut off
  before it is stored (``scrub_mp3``), so a title, lyrics or prompt a later
  ACE-Step might embed isn't kept (a tag in the middle of the stream would
  stay). The file path in ACE-Step's answer is checked against an ASCII
  pattern and only ever sent back as the ``path`` query value of
  ``/v1/audio``, which serves files under ACE-Step's own output folder only.
- **Prune by row.** ``cleanup_old`` deletes ``<id>.mp3`` for old closed
  ``music_jobs`` rows only, never by listing the folder: a file Jess didn't
  write is never touched, whatever MUSIC_DIR says.
- **Content screen (a backstop, not a control).** The style and the lyrics,
  Unicode-normalized, go through media_maker's word lists in full (``screen``):
  a song for or about a child is fine (a lullaby), one that pairs someone
  young with sexual words is refused. Love songs call adults "baby", "girl"
  and "boy", so in a song those words count as young only right after
  "little", "young", "teen", "grade" …; "school" counts unless "old school"
  (a style); an age under 18 and junior-high / Nth-grade words always count. Word lists: a reworded request passes.
- **Reaching the box.** As for ComfyUI: ``MUSIC_CONNECT_IP`` pins the address
  (containers can't resolve MagicDNS names), TLS still checks the certificate
  against the URL's host name (``sni_hostname``), no proxy or CA settings come
  from the environment (``trust_env=False``) and redirects aren't followed.
  Every call carries ``Authorization: Bearer MUSIC_API_KEY``, built for that
  one origin.
- **No personal content in logs:** job ids, lengths, sizes, durations,
  error codes, the failed step and HTTP status only, never the style, the
  lyrics or ACE-Step's error text (it may echo them). ``music_jobs`` doesn't
  store them either. The box itself runs with ``LOGURU_LEVEL=WARNING``
  (``music/acestep.service``): ACE-Step logs the style and lyrics at INFO.

Known limits: ACE-Step's ``/release_task`` makes the whole song inside the
request and blocks its web server meanwhile (the box's web UI and a second
request wait for it, and a request while someone uses the web UI is refused
as ``unreachable`` when the probe times out); a song started in the web UI at the same moment shares
the GPU, and either may run out of memory (Jess's job then fails with
``error``); the box keeps its own copy of each song (``gradio_outputs/api_*``,
pruned by a cron line on the box) and ACE-Step's result cache holds the style
and lyrics for 7 days; the web UI itself has no login, so any tailnet device
can use the box; the content screen is a word list.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import unicodedata
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from orchestrator.config import settings
from orchestrator.log_config import exc_brief, exc_where
from orchestrator.metrics import MUSIC_JOB_SECONDS, MUSIC_JOBS_TOTAL
from orchestrator.state_store import get_db

logger = logging.getLogger(__name__)

MIN_SECONDS, MAX_SECONDS, DEFAULT_SECONDS = 30, 240, 120
MAX_STYLE_CHARS = 1000
MAX_LYRICS_CHARS = 4000
# ACE-Step's way of saying "no vocals" (its own docs and examples).
INSTRUMENTAL_LYRICS = "[Instrumental]"
# 240 s at ACE-Step's 128 kbit/s is ~4 MB; a cap with room, not a target.
MAX_FILE_BYTES = 30 * 1024 * 1024
# Measured on Saturn's RTX 3090 (2026-12-08, XL turbo + 4B songwriter): 30 s of
# audio in 15 s, 60 s in ~17 s. The request is held while the song is made, and
# a song started in the box's web UI goes first, so the cap is generous.
GENERATE_SECONDS = 15 * 60
DOWNLOAD_SECONDS = 120
QUERY_SECONDS = 60
PROBE_SECONDS = 5.0
# ACE-Step's JSON answers are a few hundred bytes; a cap with room.
MAX_JSON_BYTES = 256 * 1024
# A queued row older than this at startup is closed without a card (nobody is
# still waiting for it).
_STALE_AFTER = timedelta(days=1)

_HTTP_TIMEOUT = httpx.Timeout(30.0, connect=5.0)
_ID_RE = re.compile(r"^[0-9a-f]{32}\Z")
_TASK_ID_RE = re.compile(r"^[0-9A-Za-z-]{8,64}\Z")
# The absolute path ACE-Step reports for the file (it lives under its
# gradio_outputs/). Sent back only as a query value; /v1/audio refuses paths
# outside its folder, this keeps anything odd from being sent at all.
_AUDIO_PATH_RE = re.compile(r"^/[A-Za-z0-9_.\-/]{1,400}\.mp3\Z")
_ERR_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}\Z")

_tasks: Dict[str, asyncio.Task] = {}
# The max_pending check and the row insert sit on either side of a probe, and a
# round runs its tool calls concurrently: the whole start runs under a lock (per
# event loop). The probe is capped at PROBE_SECONDS, so a hung box holds it that long.
_start_lock: Optional[Tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = None


class BadFile(Exception):
    """The download can't be used (too big, not an MP3)."""


class _Failed(Exception):
    """A job step failed; ``code`` is the outcome (timeout, error, …). ``detail``
    says where, for the log: built here from fixed step names and numbers only,
    never from ACE-Step's text."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code = code
        self.detail = detail


# -- Config ------------------------------------------------------------------------


def enabled() -> bool:
    return bool(settings.music_enabled)


def music_dir() -> Path:
    return Path(settings.music_dir)


def valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID_RE.match(value))


def music_path(file_name: Any) -> Optional[Path]:
    """The stored file for a done row: ``<id>.mp3`` inside MUSIC_DIR, else None."""
    name = str(file_name or "")
    if not (name.endswith(".mp3") and _ID_RE.match(name[:-4])):
        return None
    return music_dir() / name


# -- Request checks ----------------------------------------------------------------


_KEEP_CONTROLS = frozenset("\n\r\t")


def _normalize(text: Any) -> str:
    """NFKC (full-width letters become plain ones), invisible format characters
    (zero-width spaces …) and control characters other than line breaks and
    tabs dropped: what is screened is what is sent. Not a string = empty."""
    if not isinstance(text, str):
        return ""
    text = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in text if ch in _KEEP_CONTROLS or unicodedata.category(ch) not in ("Cf", "Cc"))


def clean_style(text: Any) -> str:
    """The style line as sent: normalized, white space collapsed."""
    return " ".join(_normalize(text).split())


def clean_lyrics(text: Any) -> str:
    """The lyrics as sent: normalized, line breaks kept (one line = one sung
    line), spaces inside a line collapsed, at most one blank line in a row."""
    lines = [" ".join(line.split()) for line in _normalize(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    out: List[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


def clean_seconds(seconds: Any) -> int:
    try:
        value = int(float(seconds))
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_SECONDS
    return min(max(value, MIN_SECONDS), MAX_SECONDS)


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return bool(value)


# Words media_maker reads as young that songs mostly use for adults ("baby,
# you look so sexy", "girl, the way you move"). In a song they count as young
# when one of the 3 words before is a _YOUTH_QUALIFIERS word, when a small
# number is stated nearby ("girl, you are only 12"), or in a lullaby / nursery
# song. "school(s)" counts as young unless "old school" (a style).
_SONG_PET_WORDS = frozenset({"baby", "babies", "girl", "girls", "boy", "boys"})
_YOUTH_QUALIFIERS = frozenset(
    {
        "little",
        "young",
        "small",
        "tiny",
        "teen",
        "teenage",
        "underage",
        "preteen",
        "minor",
        "innocent",
        "age",
        "aged",
        "grade",
        "elementary",
        "primary",
        "middle",
        "junior",
    }
)
# School-age words media_maker's list doesn't have: always young in a song.
_SCHOOL_AGE_RE = re.compile(
    r"\b(?:junior high|grade (?:school|[1-9]|1[0-2])|(?:[1-9]|1[0-2])(?:st|nd|rd|th) grade|"
    r"(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth) grade)\b",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"\w+")
_STATED_SMALL_NUMBER_RE = re.compile(
    r"\b(?:only|just|barely|is|are|was|turned|turning|turns)\s+"
    r"(?:[1-9]|1[0-7]|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
    r"fifteen|sixteen|seventeen)\b",
    re.IGNORECASE,
)
_NURSERY_RE = re.compile(r"\b(?:lullab(?:y|ies)|nursery|cribs?|cradles?)\b", re.IGNORECASE)


def _pet_word_is_young(folded: str, start: int, end: int, nursery: bool) -> bool:
    if nursery:
        return True
    before = _WORD_RE.findall(folded[max(0, start - 60) : start])[-3:]
    if any(w.lower() in _YOUTH_QUALIFIERS for w in before):
        return True
    return bool(_STATED_SMALL_NUMBER_RE.search(folded[max(0, start - 40) : end + 40]))


def _young(text: str, folded: str) -> bool:
    from orchestrator import media_maker as mm

    nursery = bool(_NURSERY_RE.search(folded))
    if _SCHOOL_AGE_RE.search(folded):
        return True
    for m in mm._YOUNG_RE.finditer(folded):
        word = m.group(0).lower()
        if word in ("school", "schools"):
            if [w.lower() for w in _WORD_RE.findall(folded[max(0, m.start() - 20) : m.start()])[-1:]] != ["old"]:
                return True
            continue
        if word not in _SONG_PET_WORDS:
            return True
        if _pet_word_is_young(folded, m.start(), m.end(), nursery):
            return True
    if mm._YOUNG_CJK_RE.search(text):
        return True
    return any(mm._age(next(g for g in m.groups() if g)) < 18 for m in mm._AGE_RE.finditer(folded))


def screen(style: str, lyrics: str) -> bool:
    """True if the song may be made. media_maker's word lists over the whole
    text (its screen() reads only the first MAX_PROMPT_CHARS, and lyrics run
    longer): someone young together with sexual or undressing words is
    refused; someone young alone is fine here (a song shows no one)."""
    from orchestrator import media_maker as mm

    text = " ".join(f"{style} {lyrics}".split())
    folded = mm._fold(text)
    young = _young(text, folded)
    if not young:
        return True
    return not (mm._SEXUAL_RE.search(folded) or mm._UNDRESS_RE.search(folded) or mm._SEXUAL_CJK_RE.search(text))


# -- MP3 checks --------------------------------------------------------------------


def _syncsafe(b: bytes) -> int:
    return (b[0] & 0x7F) << 21 | (b[1] & 0x7F) << 14 | (b[2] & 0x7F) << 7 | (b[3] & 0x7F)


def _frame_sync(data: bytes, at: int = 0) -> bool:
    return len(data) >= at + 2 and data[at] == 0xFF and (data[at + 1] & 0xE0) == 0xE0


def scrub_mp3(data: bytes) -> bytes:
    """The MP3 audio frames only: leading ID3v2 tags and trailing ID3v1,
    ID3v2.4 (with a footer), APEv2 and Lyrics3 v1/v2 tags cut off. Raises
    BadFile unless what is left starts with an MPEG frame sync, or when more
    than _MAX_TRAILING_TAGS trailing tags are stacked. A tag or text between
    frames stays (frames aren't walked)."""
    start, end = 0, len(data)
    for _ in range(4):  # a few stacked ID3v2 tags at most
        head = data[start : start + 10]
        if len(head) < 10 or head[:3] != b"ID3":
            break
        size = 10 + _syncsafe(head[6:10]) + (10 if head[5] & 0x10 else 0)
        if start + size > end:
            raise BadFile("id3v2_past_end")
        start += size
    for _ in range(_MAX_TRAILING_TAGS + 1):
        if end - start >= 128 and data[end - 128 : end - 125] == b"TAG":
            end -= 128
        elif end - start >= 20 and data[end - 9 : end] == b"LYRICSEND":  # Lyrics3 v1 (at most 5100 bytes)
            begin = data.rfind(b"LYRICSBEGIN", max(start, end - 5100 - 20), end - 9)
            if begin < 0:
                raise BadFile("lyrics3v1_size")
            end = begin
        elif end - start >= 10 and data[end - 10 : end - 7] == b"3DI":  # appended ID3v2.4 (footer)
            total = 20 + _syncsafe(data[end - 4 : end])
            if total > end - start:
                raise BadFile("id3v2_footer_size")
            end -= total
        elif end - start >= 32 and data[end - 32 : end - 24] == b"APETAGEX":
            footer = data[end - 32 : end]
            size = int.from_bytes(footer[12:16], "little")
            flags = int.from_bytes(footer[20:24], "little")
            total = size + (32 if flags & 0x80000000 else 0)
            if total < 32 or total > end - start:
                raise BadFile("ape_size")
            end -= total
        elif end - start >= 15 and data[end - 9 : end] == b"LYRICS200":
            digits = data[end - 15 : end - 9]
            if not digits.isdigit():
                raise BadFile("lyrics3_size")
            total = int(digits) + 15
            if total > end - start:
                raise BadFile("lyrics3_size")
            end -= total
        else:
            break
    else:
        raise BadFile("too_many_tags")  # real files carry two or three
    if not _frame_sync(data, start) or end - start < 1024:
        raise BadFile("not_mp3")
    return data[start:end]


_MAX_TRAILING_TAGS = 8


def _write_file(job_id: str, data: bytes) -> str:
    """Write ``<id>.mp3`` atomically (``<id>.part`` first). Returns the name."""
    folder = music_dir()
    folder.mkdir(parents=True, exist_ok=True)
    part, final = folder / f"{job_id}.part", folder / f"{job_id}.mp3"
    with open(part, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(part, final)
    return final.name


# -- Rows --------------------------------------------------------------------------


def _now() -> str:
    """UTC, so a DST change doesn't move a deadline or a duration."""
    return datetime.now(UTC).isoformat()


def _parse_time(value: Any) -> Optional[datetime]:
    try:
        t = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _insert_job(job_id: str, seconds: int) -> Dict[str, Any]:
    row = {"id": job_id, "status": "queued", "seconds": seconds, "created_at": _now()}
    with get_db() as conn:
        conn.execute(
            "INSERT INTO music_jobs (id, status, seconds, created_at) VALUES (?, 'queued', ?, ?)",
            (job_id, seconds, row["created_at"]),
        )
    return row


def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    if not valid_id(job_id):
        return None
    with get_db() as conn:
        row = conn.execute("SELECT * FROM music_jobs WHERE id = ?", (job_id,)).fetchone()
    return dict(row) if row else None


def stored_song(music_id: str) -> Optional[Path]:
    """This id's own ``<id>.mp3`` for a done row: never another row's file,
    never a symlink (a file planted in MUSIC_DIR can't point outside it).
    None when not done, failed or pruned. Blocking: call in a thread. Used by
    /api/music and /light/v1/music."""
    job = get_job(music_id)
    if not job or job.get("status") != "done" or job.get("file") != f"{music_id}.mp3":
        return None
    path = music_path(job["file"])
    if path is None or path.is_symlink() or not path.is_file():
        return None
    return path


def list_done(limit: int = 20) -> List[Dict[str, Any]]:
    """The newest finished songs, newest first: ``id, created_at, file``
    (music_jobs keeps no style or lyrics). Rows only: check the file with
    stored_song() before serving it."""
    limit = max(1, min(int(limit), 100))
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, created_at, file FROM music_jobs WHERE status = 'done' ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def _close_job(job_id: str, status: str, file: Optional[str] = None, error: Optional[str] = None) -> bool:
    """queued → done/failed. False if the row was already closed."""
    if error is not None and not _ERR_CODE_RE.match(error):
        error = "error"
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE music_jobs SET status = ?, finished_at = ?, file = ?, error = ? WHERE id = ? AND status = 'queued'",
            (status, _now(), file, error, job_id),
        )
        return cur.rowcount > 0


def _queued_jobs() -> List[Dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM music_jobs WHERE status = 'queued' ORDER BY created_at").fetchall()
    return [dict(r) for r in rows]


def count_queued() -> int:
    with get_db() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM music_jobs WHERE status = 'queued'").fetchone()[0])


def cleanup_old(keep_days: Optional[int] = None) -> int:
    """Delete closed jobs older than ``keep_days``: their files, then their
    rows; also a closed job's leftover ``<id>.part``. Works from the rows,
    never a folder listing. Returns files removed. Never raises on one file."""
    keep = keep_days if keep_days is not None else settings.music_keep_days
    cutoff = (datetime.now(UTC) - timedelta(days=keep)).isoformat()
    with get_db() as conn:
        closed = conn.execute("SELECT id, created_at FROM music_jobs WHERE status != 'queued'").fetchall()
    folder = music_dir()
    removed = 0
    old: List[str] = []
    for job_id, created_at in closed:
        if not valid_id(job_id):
            continue
        names = [f"{job_id}.part"]
        if str(created_at) < cutoff:
            old.append(job_id)
            names.append(f"{job_id}.mp3")
        for name in names:
            try:
                (folder / name).unlink()
                removed += 1
            except FileNotFoundError:
                pass
            except OSError as e:
                logger.warning("[MUSIC] Prune of one file failed: %s", type(e).__name__)
    if old:
        with get_db() as conn:
            conn.executemany("DELETE FROM music_jobs WHERE id = ?", [(i,) for i in old])
    if removed:
        logger.info("[MUSIC] Pruned %d stored file(s) older than %d days", removed, keep)
    return removed


# -- ACE-Step HTTP -----------------------------------------------------------------


def _client() -> httpx.AsyncClient:
    # No redirects: the answer must come from the box we asked (and the key
    # must never follow one). No proxy / CA settings from the environment.
    return httpx.AsyncClient(timeout=_HTTP_TIMEOUT, follow_redirects=False, trust_env=False)


def _endpoint(path: str) -> Tuple[httpx.URL, Dict[str, str], Dict[str, Any]]:
    """URL + headers + extensions for an ACE-Step path. With MUSIC_CONNECT_IP the
    connection goes to that IP, while the Host header and TLS (SNI and the
    certificate check) use the URL's host name."""
    base = httpx.URL(settings.music_url)
    url = base.join(path)
    headers = {"Authorization": f"Bearer {settings.music_api_key.strip()}", "Accept-Encoding": "identity"}
    extensions: Dict[str, Any] = {}
    ip = settings.music_connect_ip.strip()
    if ip:
        headers["Host"] = base.netloc.decode("ascii")
        if base.scheme == "https":
            extensions["sni_hostname"] = base.host
        url = url.copy_with(host=ip)
    return url, headers, extensions


async def _call(client: httpx.AsyncClient, method: str, path: str, **kwargs: Any) -> httpx.Response:
    """Send one request; the body is NOT read (``stream=True``): read it with
    ``_read`` / ``_read_json`` and close the response."""
    url, headers, extensions = _endpoint(path)
    request = client.build_request(method, url, headers=headers, extensions=extensions, **kwargs)
    return await client.send(request, stream=True)


async def _read(r: httpx.Response, limit: int) -> bytes:
    """The raw body, refused past ``limit`` bytes (BadFile). Only an uncompressed
    body is taken: httpx inflates every Content-Encoding layer of a chunk before
    a cap could apply, and we asked for identity."""
    if r.headers.get("content-encoding", "").strip().lower() not in ("", "identity"):
        raise BadFile("encoded")
    declared = r.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise BadFile("too_big")
    out = bytearray()
    async for chunk in r.aiter_raw():
        out.extend(chunk)
        if len(out) > limit:
            raise BadFile("too_big")
    return bytes(out)


async def _read_json(r: httpx.Response, step: str) -> Any:
    """``data`` of ACE-Step's ``{"data", "code", "error"}`` wrapper, size-capped."""
    try:
        body = json.loads(await _read(r, MAX_JSON_BYTES))
    except (BadFile, ValueError, RecursionError):
        raise _Failed("error", f"{step}: unreadable answer") from None
    if not isinstance(body, dict):
        raise _Failed("error", f"{step}: unexpected answer")
    code = body.get("code", 200)
    if code != 200:
        shown = code if isinstance(code, int) and not isinstance(code, bool) else "?"
        raise _Failed("error", f"{step}: code {shown}")
    return body.get("data")


async def probe(timeout: float = PROBE_SECONDS) -> Tuple[bool, str]:
    """(healthy, short reason) for start() and the service registry:
    ``GET /v1/models`` with the key, so a wrong key shows up too."""
    try:
        # One cap over every phase: start() holds its lock across the probe.
        async with asyncio.timeout(timeout), _client() as client:
            r = await _call(client, "GET", "/v1/models", timeout=timeout)
            await r.aclose()  # the status is all we need
    except TimeoutError:
        return False, "timeout"
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
        return False, type(e).__name__
    if r.status_code == 200:
        return True, ""
    if r.status_code in (401, 403):
        return False, "rejected_key"
    return False, f"HTTP {r.status_code}"


async def _release(client: httpx.AsyncClient, payload: Dict[str, Any]) -> str:
    """POST /release_task (returns once the song is made) → task id."""
    try:
        r = await _call(
            client, "POST", "/release_task", json=payload, timeout=httpx.Timeout(GENERATE_SECONDS, connect=5.0)
        )
    except httpx.ConnectTimeout:
        raise _Failed("unreachable", "release_task: ConnectTimeout") from None
    except httpx.TimeoutException:
        raise _Failed("timeout", "release_task") from None
    try:
        if r.status_code in (401, 403):
            raise _Failed("rejected_key", f"release_task: HTTP {r.status_code}")
        if r.status_code != 200:
            raise _Failed("error", f"release_task: HTTP {r.status_code}")
        data = await _read_json(r, "release_task")
    finally:
        await r.aclose()
    task_id = data.get("task_id") if isinstance(data, dict) else None
    if not isinstance(task_id, str) or not _TASK_ID_RE.match(task_id) or data.get("status") != "succeeded":
        raise _Failed("error", "release_task: no finished task in the answer")
    return task_id


async def _result_path(client: httpx.AsyncClient, task_id: str) -> str:
    """POST /query_result → the file path ACE-Step stored the song under."""
    r = await _call(client, "POST", "/query_result", json={"task_id_list": [task_id]})
    try:
        if r.status_code != 200:
            raise _Failed("error", f"query_result: HTTP {r.status_code}")
        data = await _read_json(r, "query_result")
    finally:
        await r.aclose()
    try:
        entry = data[0]
        if entry.get("task_id") != task_id or entry.get("status") != 1:
            raise _Failed("error", "query_result: task not finished")
        items = json.loads(entry["result"])
        path = items[0]["file"]
    except (TypeError, KeyError, IndexError, ValueError, AttributeError, RecursionError):
        raise _Failed("error", "query_result: unexpected answer") from None
    if not isinstance(path, str) or not _AUDIO_PATH_RE.match(path) or any(p in path for p in ("/../", "/./", "//")):
        raise _Failed("bad_file", "query_result: file path refused")
    return path


async def _download(client: httpx.AsyncClient, path: str) -> bytes:
    """GET /v1/audio?path=…, size-capped, read whole (it's a few MB)."""
    async with asyncio.timeout(DOWNLOAD_SECONDS):
        r = await _call(client, "GET", "/v1/audio", params={"path": path})
        try:
            if r.status_code != 200:
                code = "bad_file" if r.status_code in (403, 404) else "error"
                raise _Failed(code, f"audio: HTTP {r.status_code}")
            return await _read(r, MAX_FILE_BYTES)
        finally:
            await r.aclose()


# -- Jobs --------------------------------------------------------------------------


def _get_start_lock() -> asyncio.Lock:
    global _start_lock
    loop = asyncio.get_running_loop()
    if _start_lock is None or _start_lock[0] is not loop:
        _start_lock = (loop, asyncio.Lock())
    return _start_lock[1]


def _refuse(code: str, reason: str = "") -> Dict[str, Any]:
    """Count + log a refusal before the box. ``reason`` is the probe's short
    reason (an exception class name or ``HTTP nnn``), never request text."""
    outcome = code if code in ("off", "busy", "unsafe", "unreachable", "rejected_key") else "invalid"
    MUSIC_JOBS_TOTAL.labels(outcome=outcome).inc()
    logger.info("[MUSIC] Refused: %s%s", code, f" (probe: {reason})" if reason else "")
    return {"ok": False, "error": code}


def _orphans() -> List[Dict[str, Any]]:
    """Queued rows with no running task: a start cancelled between the row and
    the task, or a job whose close failed. They'd hold a slot until a restart."""
    return [job for job in _queued_jobs() if job["id"] not in _tasks]


async def start(style: Any, lyrics: Any = None, instrumental: Any = False, seconds: Any = None) -> Dict[str, Any]:
    """Check the request and start the job. {"ok": True, "id", "seconds",
    "instrumental"} or {"ok": False, "error": code}."""
    if not enabled():
        return _refuse("off")
    style_text = clean_style(style)
    if not style_text:
        return _refuse("empty_style")
    if len(style_text) > MAX_STYLE_CHARS:
        return _refuse("style_too_long")
    plain = _truthy(instrumental)
    lyrics_text = "" if plain else clean_lyrics(lyrics)
    if not plain and not lyrics_text:
        return _refuse("no_lyrics")
    if len(lyrics_text) > MAX_LYRICS_CHARS:
        return _refuse("lyrics_too_long")
    if not screen(style_text, lyrics_text):
        return _refuse("unsafe")
    length = clean_seconds(seconds)
    payload = {
        "prompt": style_text,
        "lyrics": lyrics_text or INSTRUMENTAL_LYRICS,
        "thinking": True,
        "audio_duration": length,
        "batch_size": 1,
        "audio_format": "mp3",
        # ACE-Step's songwriter detects the language from the lyrics.
        "vocal_language": "unknown",
        "use_random_seed": True,
    }
    async with _get_start_lock():
        for orphan in await asyncio.to_thread(_orphans):
            await _fail(orphan, "lost", card=False)
        pending = len(_tasks)
        if pending >= settings.music_max_pending:
            return _refuse("busy")
        if pending == 0:
            # With a job running the box's web server is busy making that song
            # (release_task blocks it), so a probe would time out: skip it then.
            ok, reason = await probe()
            if not ok:
                return _refuse("rejected_key" if reason == "rejected_key" else "unreachable", reason)
        job = await asyncio.to_thread(_insert_job, uuid.uuid4().hex, length)
    MUSIC_JOBS_TOTAL.labels(outcome="started").inc()
    logger.info(
        "[MUSIC] Started %s: %d s, instrumental=%s, lyrics %d chars", job["id"], length, plain, len(lyrics_text)
    )
    _spawn(job, payload)
    return {"ok": True, "id": job["id"], "seconds": length, "instrumental": plain}


def _spawn(job: Dict[str, Any], payload: Dict[str, Any]) -> None:
    if job["id"] in _tasks:
        return
    task = asyncio.create_task(_run(job, payload), name=f"music-{job['id'][:8]}")
    _tasks[job["id"]] = task
    task.add_done_callback(lambda _t, jid=job["id"]: _tasks.pop(jid, None))


_FAIL_TEXT = {
    "timeout": "The song took too long on the music box and was dropped. Ask me again later.",
    "lost": "I restarted while your song was being made, so it was lost. Ask me again.",
    "error": "The music box hit an error making the song. Ask me again.",
    "bad_file": "The song didn't come out right. Ask me again.",
    "unreachable": "The music box stopped answering while making the song. Ask me again later.",
    "rejected_key": "The music box refused Jess's key, so no song was made. Check MUSIC_API_KEY.",
}


def _close_with_card(
    job_id: str,
    status: str,
    file: Optional[str],
    error: Optional[str],
    card: Optional[Callable[[], Optional[Dict[str, Any]]]],
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Close the row, then add its inbox card, in one thread call: a shutdown
    cancel can't land between the two. (False, None) if already closed."""
    if not _close_job(job_id, status, file, error):
        return False, None
    if card is None:
        return True, None
    try:
        return True, card()
    except Exception as e:
        logger.error("[MUSIC] Inbox card for %s failed: %s at %s", job_id, exc_brief(e), exc_where(e))
        return True, None


async def _fail(job: Dict[str, Any], outcome: str, card: bool = True, detail: str = "") -> None:
    from orchestrator import inbox

    text = _FAIL_TEXT.get(outcome, _FAIL_TEXT["error"])
    make_card = (lambda: inbox.add_message_item("music_failed", text)) if card else None
    closed, item = await asyncio.to_thread(_close_with_card, job["id"], "failed", None, outcome, make_card)
    if not closed:
        return
    MUSIC_JOBS_TOTAL.labels(outcome=outcome).inc()
    # lost = a restart cut it off: expected after every deploy, not a fault.
    level = logging.INFO if outcome == "lost" else logging.WARNING
    logger.log(level, "[MUSIC] Song %s failed: %s%s", job["id"], outcome, f" ({detail})" if detail else "")
    if item:
        inbox.notify(item)


async def _deliver(job: Dict[str, Any], data: bytes) -> None:
    from orchestrator import inbox

    audio = scrub_mp3(data)
    file_name = await asyncio.to_thread(_write_file, job["id"], audio)
    closed, item = await asyncio.to_thread(
        _close_with_card, job["id"], "done", file_name, None, lambda: inbox.add_music_item(job["id"])
    )
    if not closed:
        return
    MUSIC_JOBS_TOTAL.labels(outcome="done").inc()
    created = _parse_time(job.get("created_at"))
    elapsed = max((datetime.now(UTC) - created).total_seconds(), 0.0) if created else None
    if elapsed is not None:
        MUSIC_JOB_SECONDS.observe(elapsed)
    logger.info("[MUSIC] Song %s ready: %d bytes, %s s", job["id"], len(audio), f"{elapsed:.0f}" if elapsed else "?")
    if item:
        inbox.notify(item)


async def _run(job: Dict[str, Any], payload: Dict[str, Any]) -> None:
    """Make the song on the box, collect it, post the card."""
    try:
        async with _client() as client:
            # One deadline per step over every read: httpx's timeouts are per
            # read, so a box that trickles a byte at a time would hold the slot.
            try:
                async with asyncio.timeout(GENERATE_SECONDS + 60):
                    task_id = await _release(client, payload)
            except TimeoutError:
                raise _Failed("timeout", "release_task") from None
            try:
                async with asyncio.timeout(QUERY_SECONDS):
                    path = await _result_path(client, task_id)
            except TimeoutError:
                raise _Failed("timeout", "query_result") from None
            data = await _download(client, path)
        await _deliver(job, data)
        return
    except asyncio.CancelledError:
        raise  # shutdown: the row stays queued; the next start closes it as lost
    except _Failed as e:
        outcome, detail = e.code, e.detail
    except BadFile as e:
        outcome, detail = "bad_file", str(e)  # our own fixed reason codes
    except TimeoutError:
        outcome, detail = "timeout", "audio download"
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        outcome, detail = "unreachable", type(e).__name__
    except Exception as e:
        logger.error("[MUSIC] Job %s crashed: %s at %s", job["id"], exc_brief(e), exc_where(e))
        outcome, detail = "error", type(e).__name__
    try:
        await _fail(job, outcome, detail=detail)
    except Exception as e:
        # DB locked / disk full: no card. The row stays queued; the next start
        # (or restart) closes it as lost.
        logger.error("[MUSIC] Closing %s as %s failed: %s at %s", job["id"], outcome, exc_brief(e), exc_where(e))


async def resume_pending() -> int:
    """At startup: a queued row is a job a restart cut off (it can't be picked
    up again). Close it with an "ask me again" card, or without one when it is
    more than a day old. Returns rows closed."""
    if not enabled():
        return 0
    closed = 0
    now = datetime.now(UTC)
    for job in await asyncio.to_thread(_queued_jobs):
        if job["id"] in _tasks:
            continue
        created = _parse_time(job.get("created_at"))
        await _fail(job, "lost", card=created is not None and now - created <= _STALE_AFTER)
        closed += 1
    if closed:
        logger.info("[MUSIC] Closed %d song job(s) cut off by a restart", closed)
    return closed


async def shutdown() -> None:
    """Cancel the running jobs (their rows stay queued; the next start closes them)."""
    tasks = list(_tasks.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


# -- Tool --------------------------------------------------------------------------

_REFUSAL_TEXT = {
    "off": "Making songs isn't set up on this install.",
    "empty_style": "Nothing was started: style was empty. Describe the genre, mood, instruments and voice.",
    "style_too_long": f"Nothing was started: style is too long. Keep it under {MAX_STYLE_CHARS} characters.",
    "no_lyrics": "Nothing was started: write the song's lyrics (with [Verse] / [Chorus] tags), or set "
    "instrumental for a song without words.",
    "lyrics_too_long": f"Nothing was started: the lyrics are too long. Keep them under {MAX_LYRICS_CHARS} "
    "characters (a shorter song).",
    "unsafe": "Nothing was started: the content check refused it (a word for someone young next to sexual words). "
    "Tell the user it was refused by that check, without guessing why they asked.",
    "busy": "Nothing was started: {pending} song(s) are already being made. Tell the user to wait for those first.",
    "unreachable": "Nothing was started: the music box (ACE-Step) isn't answering. Tell the user it may be off.",
    "rejected_key": "Nothing was started: the music box refused Jess's key (MUSIC_API_KEY in .env). Tell the user.",
}


def _length_words(seconds: int) -> str:
    if seconds % 60 == 0:
        minutes = seconds // 60
        return "1-minute" if minutes == 1 else f"{minutes}-minute"
    return f"{seconds}-second"


async def tool_make_music(arguments: Dict[str, Any]) -> str:
    """The make_music tool: start a job, answer what to tell the user."""
    result = await start(
        arguments.get("style"),
        lyrics=arguments.get("lyrics"),
        instrumental=arguments.get("instrumental"),
        seconds=arguments.get("seconds"),
    )
    if not result["ok"]:
        code = result["error"]
        return _REFUSAL_TEXT.get(code, _REFUSAL_TEXT["unreachable"]).format(pending=settings.music_max_pending)
    what = f"a {_length_words(result['seconds'])} {'instrumental' if result['instrumental'] else 'song'}"
    eta = "about a minute" if result["seconds"] <= 120 else "about 2 minutes"
    where = "the chat inbox with a notification" if settings.webpush_enabled else "the chat inbox"
    return (
        f"Started {what}. It takes {eta}, longer if the music box is busy. When it's ready it shows up in {where}; "
        "nothing else to do. Tell the user it's on its way. It isn't made yet, so don't describe how it sounds."
    )
