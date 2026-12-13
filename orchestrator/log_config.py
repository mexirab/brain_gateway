"""
Structured JSON logging for Brain Gateway.

Replaces plain text logging with JSON lines. Each log entry includes:
- timestamp, level, message (standard)
- request_id (correlation across a single chat request)
- component (which subsystem: tool, rag, hybrid, etc.)
- Extra fields as needed (tool_name, latency_ms, etc.)
"""

import json
import logging
import os
import re
import uuid
from contextvars import ContextVar
from types import TracebackType
from typing import Any, Dict
from urllib.parse import unquote

# Context variable for request ID tracking
request_id_var: ContextVar[str] = ContextVar("request_id", default="")


def get_request_id() -> str:
    return request_id_var.get()


def set_request_id(rid: str = "") -> str:
    if not rid:
        rid = uuid.uuid4().hex[:12]
    request_id_var.set(rid)
    return rid


class JSONFormatter(logging.Formatter):
    """Formats log records as single-line JSON."""

    EXTRA_FIELDS = (
        "component",
        "tool_name",
        "latency_ms",
        "mode",
        "intensity",
        "model",
        "entity_id",
        "error_type",
        "result_count",
        "request_id",
    )

    def format(self, record: logging.LogRecord) -> str:
        entry: Dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }

        # Add request_id if set
        rid = request_id_var.get()
        if rid:
            entry["request_id"] = rid

        # Add any extra fields passed via extra={"component": "rag", ...}
        for key in self.EXTRA_FIELDS:
            val = getattr(record, key, None)
            if val is not None:
                entry[key] = val

        # Include exception info if present. exc_text first: the
        # RedactSecretsFilter on the handler leaves the scrubbed traceback there.
        if record.exc_info and record.exc_info[0] is not None:
            entry["exception"] = record.exc_text or self.formatException(record.exc_info)
        elif record.exc_text:
            entry["exception"] = record.exc_text

        return json.dumps(entry, default=str)


# This package's directory: frames under it are our code, the rest library.
_APP_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep


def _frame_where(tb: TracebackType) -> str:
    code = tb.tb_frame.f_code
    return f"{code.co_filename.rsplit('/', 1)[-1]}:{tb.tb_lineno} in {code.co_name}"


def exc_where(exc: BaseException) -> str:
    """Where an exception was raised, never its message (exception text can
    carry user content or a secret). Safe to log in place of ``exc_info``.

    ``file.py:line in func`` of the innermost frame. When that frame is in a
    library, the innermost frame of our own code comes first:
    ``reminder_manager.py:441 in _announce_voice via default.py:118 in
    map_httpcore_exceptions`` (every httpx error is raised from that one httpx
    line, which alone names no call site)."""
    tb = exc.__traceback__
    if tb is None:
        return "?"
    app_tb = None
    while True:
        if tb.tb_frame.f_code.co_filename.startswith(_APP_DIR):
            app_tb = tb
        if tb.tb_next is None:
            break
        tb = tb.tb_next
    where = _frame_where(tb)
    if app_tb is not None and app_tb is not tb:
        return f"{_frame_where(app_tb)} via {where}"
    return where


def exc_brief(exc: BaseException) -> str:
    """The exception class, plus the HTTP status when it carries a response
    (``HTTPStatusError (HTTP 503)``): what a failure was, never its message.
    The status tells a brain 400 / 401 / 500 / 503 or a TTS key mismatch from a
    full queue apart, and carries no content. Pair with ``exc_where``."""
    name = type(exc).__name__
    try:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    except Exception:  # noqa: BLE001 — a response property may raise
        status = None
    return f"{name} (HTTP {status})" if isinstance(status, int) else name


def content_shape(text: Any) -> str:
    """Coarse, content-free description of model output for diagnostics:
    what it *looks like*, never what it says (safe to log)."""
    if not isinstance(text, str):
        return type(text).__name__
    t = text.lstrip()
    if not t:
        return "empty"
    if t.startswith("```"):
        return "code-fence"
    if t.startswith("<think>"):
        return "think-block"
    if t.startswith("<tool_call>"):
        return "tool-call-block"
    if t[0] in "{[":
        return "json-like"
    return "text"


# Where the query text starts in an access line's path: a "?", or one the
# client percent-encoded ("%3F", "%253F"…). uvicorn up to 0.54 logs the
# re-quoted decoded path; 0.55+ logs the raw path exactly as the client sent
# it, so any encoding the client chose reaches the line, text following.
_QUERY_START_RE = re.compile(r"\?|%(?:25)*3f", re.IGNORECASE)

# Tokenless audio URLs (/api/audio/<name>): the name is the only secret, and
# the clip is a spoken reply. Logged, it would be fetchable from Loki.
_AUDIO_NAME_RE = re.compile(r"(/api/audio/)[^/?#\s]+")
# The Comms app's thread ids (/light/v1/messages/threads/<id>/…): keyed HMACs of
# a chat, so not reversible, but a stable id per correspondent. Masked so Loki
# (30 days, read by the self-audit, which can send lines to Anthropic's API)
# can't line up who was written to when. The action after it (/reply, /read,
# /mute) stays.
_THREAD_PATH_RE = re.compile(r"(/light/v1/messages/threads/)[^/?#\s]+")
# Path parts whose next segment is masked, also when the client percent-encoded
# them (_hidden_by_encoding).
_MASKED_PREFIXES = ("/api/audio/", "/light/v1/messages/threads/")

# Decoding rounds before a raw path that is still changing is treated as
# hiding something, and the length past which it is without decoding (no real
# path is that long; uvicorn accepts far longer targets). Both bound the work
# on a hostile path, which runs on the event loop for every access line.
_MAX_DECODE_ROUNDS = 16
_MAX_DECODE_CHARS = 8192


def _hidden_by_encoding(path: str) -> bool:
    """True when percent-decoding the logged path, round after round, reveals
    a "?" (e.g. "%25%33f" -> "%3f" -> "?") or a _MASKED_PREFIXES path (e.g.
    "/api/au%64io/<name>", whatever the name starts with). uvicorn 0.55+ logs
    the raw path as the client sent it, so neither need be visible in the
    line. A path still changing after _MAX_DECODE_ROUNDS, or longer than
    _MAX_DECODE_CHARS, counts too."""
    if len(path) > _MAX_DECODE_CHARS:
        return True
    for _ in range(_MAX_DECODE_ROUNDS):
        decoded = unquote(path)
        if "?" in decoded or any(prefix in decoded for prefix in _MASKED_PREFIXES):
            return True
        if decoded == path:
            return False
        path = decoded
    return True


class StripQueryStringFilter(logging.Filter):
    """Uvicorn access lines: drop the query string (search endpoints carry the
    user's search text there: ?search=, ?query=), the name of a spoken
    clip/stream under /api/audio/ and the Comms app's thread id under
    /light/v1/messages/threads/. Access lines go to Loki. A WhatsApp event
    accepted by the webhook (``/whatsapp/events``, 2xx) gets no line at all:
    one per message, receipt and edit would be a minute-by-minute record of
    the owner's WhatsApp activity (``bgw_messages_webhook_total`` counts them);
    a refused one keeps its line."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        # uvicorn.access args: (client_addr, method, full_path, http_version, status_code)
        if (
            isinstance(args, tuple)
            and len(args) >= 5
            and args[2] == "/whatsapp/events"
            and isinstance(args[4], int)
            and 200 <= args[4] < 300
        ):
            return False
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            path = args[2]
            start = _QUERY_START_RE.search(path)
            cut = start.start() if start else None
            # Only the part before a visible mark: a real "?" in the whole
            # path would count as hidden and move ordinary cuts.
            head = path if cut is None else path[:cut]
            if "%" in head and _hidden_by_encoding(head):
                # Nothing before the first "%" decodes, so a hidden "?",
                # audio name or thread id sits after it, ahead of any visible
                # mark. Ones visible before it are masked below.
                cut = head.index("%")
            if cut is not None:
                path = path[:cut] + "?…"
            path = _THREAD_PATH_RE.sub(r"\1…", _AUDIO_NAME_RE.sub(r"\1…", path))
            if path != args[2]:
                record.args = args[:2] + (path,) + args[3:]
        return True


# Third-party loggers that log full request URLs at INFO ("HTTP Request: GET
# http://…/?query=<user text>"). httpx is the client for SearXNG, Paperless,
# HA, Google… — the URL routinely carries the user's search words.
_URL_LOGGING_LIBS = ("httpx", "httpcore", "websockets")  # websockets: Signal's receive URL holds the number


def quiet_url_logging_libs() -> None:
    for name in (*_URL_LOGGING_LIBS, *_PAYLOAD_LOGGING_LIBS):
        logging.getLogger(name).setLevel(logging.WARNING)


# Third-party loggers whose records can interpolate raw payloads: aioesphomeapi
# (voice satellite) logs decoded messages — mic audio included — at DEBUG and
# dumps raw bytes in some ERROR lines ("Invalid protobuf message … data=%s").
# anthropic (self-investigator on Claude) logs the whole request body — repo
# files, Loki lines, model output — as "Request options: …" at DEBUG; its
# transport httpx2/httpcore2 log request URLs at INFO like httpx does. PIL
# (Pillow) logs every EXIF/TIFF tag it reads at DEBUG — a shared photo's
# camera, time and GPS (dashboard chat photos, Light Phone photos).
_PAYLOAD_LOGGING_LIBS = ("aioesphomeapi", "zeroconf", "anthropic", "httpx2", "httpcore2", "PIL")


class DropPayloadArgsFilter(logging.Filter):
    """Handler filter: keep only the format string of records from
    _PAYLOAD_LOGGING_LIBS (and their child loggers); their arguments are
    dropped, so no payload bytes reach Loki / the self-audit / Pushover."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name.split(".", 1)[0] not in _PAYLOAD_LOGGING_LIBS:
            return True
        if record.args:
            record.msg = f"{record.msg} [args dropped]"
            record.args = None
        if record.exc_info:
            # Exception text / traceback locals can carry payload bytes too.
            exc = record.exc_info[1]
            record.msg = f"{record.msg} [exc: {type(exc).__name__ if exc else '?'}]"
            record.exc_info = None
            record.exc_text = None
        return True


def _add_redaction(handler: logging.Handler) -> None:
    from orchestrator.redaction import RedactSecretsFilter

    if not any(isinstance(f, RedactSecretsFilter) for f in handler.filters):
        handler.addFilter(RedactSecretsFilter())


def configure_logging(level: str = "INFO"):
    """Replace the root logger's handler with JSON formatter."""
    handler = logging.StreamHandler()
    handler.setFormatter(JSONFormatter())
    handler.addFilter(DropPayloadArgsFilter())
    # After DropPayloadArgsFilter: scrub configured secrets + URL credentials
    # from whatever is left (message and traceback). A backstop: call sites
    # still log the exception class, never its text.
    _add_redaction(handler)

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    quiet_url_logging_libs()

    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, StripQueryStringFilter) for f in access.filters):
        access.addFilter(StripQueryStringFilter())

    # uvicorn writes through its own handler (propagate=False): "Exception in
    # ASGI application" tracebacks land there, not on the root handler. The
    # uvicorn CLI (the Dockerfile CMD) installs that handler before importing
    # the app, so it exists here; `python -m orchestrator.orchestrator`
    # (uvicorn.run after import, dev only) installs it later, unfiltered.
    # Never add it to uvicorn.access: its AccessFormatter unpacks record.args,
    # which the filter drops when it rewrites a line.
    for h in logging.getLogger("uvicorn").handlers:
        _add_redaction(h)
