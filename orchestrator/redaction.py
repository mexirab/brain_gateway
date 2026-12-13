"""Scrub configured secrets out of error text before the model sees it.

``tool_registry.execute_tool`` returns a failed handler's exception text to the
model, which needs it to correct its call. That text can carry a secret the
handler had in hand: httpx puts the whole header into ``Illegal header value
b'Bearer <token> '`` when a token has a stray space or newline, and some
clients embed ``user:password@`` URLs in their messages. The tool result is
stored in the chat history and can be read back to the user or quoted in a
later turn.

``redact_secrets`` replaces every configured setting whose name ends in
``_token``, ``_key``, ``_password`` or ``_secret`` (read at call time, so a
rotated value is covered; also URL-encoded), ``SIGNAL_NUMBER`` (personal, and in
every Signal API path), WhatsApp JIDs (they carry phone numbers), the
``api_key`` the profile YAML gave a model or TTS
backend (``shared.init_backends``: a raw key, or a ``${ENV}`` it resolved, that
no setting holds), and drops the userinfo part of any URL. It is a backstop:
handlers should still return class-only error text, as ``helios_power`` and
``paperless_manager`` do. It never catches a secret that is neither (a Google
OAuth token read from its file, a key from an upstream response body).

``RedactSecretsFilter`` applies the same scrub to every log record a handler
writes: the formatted message, a traceback and stack info. ``log_config.
configure_logging`` puts it on the root handler (stdout -> Loki, the self-audit,
the investigator) and uvicorn's handler; ``log_buffer.LogRingBuffer`` (read back
to the model by ``check_system``) carries its own. It is a backstop too: a call
site still logs ``log_config.exc_brief(e)`` + ``log_config.exc_where(e)``,
never ``str(e)`` or ``exc_info`` (observability-rules skill). A record it
cannot render or scrub is withheld and counted in
``bgw_log_lines_withheld_total``.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import re
import sys
from typing import List, Tuple
from urllib.parse import quote

from orchestrator.config import settings as _settings
from orchestrator.metrics import LOG_LINES_WITHHELD_TOTAL

REDACTED = "<redacted>"

_SECRET_SUFFIXES = ("_token", "_key", "_password", "_secret")
# Settings whose names match but whose values are not secret (a file path).
_NOT_SECRET = frozenset({"model_ssh_key"})
# Not secrets, but personal values that sit in URLs (Signal's API paths carry the
# account's number): scrubbed too, also in their URL-encoded form.
_PERSONAL = ("signal_number",)
# Shorter values are skipped: replacing a 3-letter test value would mangle
# ordinary words, and no real token is this short.
_MIN_SECRET_LEN = 8
# shared's model / TTS backends, whose .config.api_key may come from the
# profile YAML rather than a setting.
_BACKEND_ATTRS = ("primary_backend", "fallback_backend", "tts_backend")

# scheme://userinfo@ — userinfo stops at / ? # or whitespace. `@` is allowed
# inside it and the match runs to the LAST `@` before the host, so a password
# with an unescaped `@` ("user:p@ss@host") is redacted whole. The scheme length
# is bounded: an unbounded `[a-z0-9+.-]*` backtracks quadratically on long
# dotted text ("a.a.a…"), on the event loop.
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]{0,31}://)[^/?#\s]+@")
# WhatsApp JIDs carry phone numbers (``15551234567@s.whatsapp.net``, a group's
# old-style ``<creator's number>-<time>@g.us``) or WhatsApp's per-person LID:
# personal, and GOWA's errors and payloads are full of them. The digits go; the
# server part stays (it says what kind of id it was). Bounded, no nesting.
_WHATSAPP_JID = re.compile(r"(?<![0-9])[0-9][0-9:-]{4,40}@(s\.whatsapp\.net|lid|g\.us|c\.us)\b")


@functools.lru_cache(maxsize=1)
def _secret_names() -> Tuple[str, ...]:
    # Field names are fixed per class; only the values are read per call. The
    # log filter calls this for every record, so the ~300-field scan runs once.
    return tuple(
        name for name in type(_settings).model_fields if name not in _NOT_SECRET and name.endswith(_SECRET_SUFFIXES)
    ) + tuple(name for name in _PERSONAL if name in type(_settings).model_fields)


def _backend_api_keys() -> List[object]:
    """The api_keys of shared's model / TTS backends. Read through
    ``sys.modules``: importing ``orchestrator.shared`` here would pull in most
    of the app from the logging setup. Before ``shared`` is imported, or before
    ``init_backends`` runs, there is nothing to cover."""
    shared = sys.modules.get("orchestrator.shared")
    if shared is None:
        return []
    return [getattr(getattr(getattr(shared, attr, None), "config", None), "api_key", None) for attr in _BACKEND_ATTRS]


def _secret_values() -> List[str]:
    values = set()
    for value in [getattr(_settings, name, None) for name in _secret_names()] + _backend_api_keys():
        if not isinstance(value, str):
            continue
        for candidate in (value, value.strip(), quote(value.strip(), safe="")):
            if len(candidate) >= _MIN_SECRET_LEN:
                values.add(candidate)
    # Longest first, so a secret that contains another is replaced whole.
    return sorted(values, key=len, reverse=True)


def redact_secrets(text: str) -> str:
    """Return ``text`` with configured secrets and URL credentials replaced."""
    if not text:
        return text
    for secret in _secret_values():
        if secret in text:
            text = text.replace(secret, REDACTED)
    text = _URL_USERINFO.sub(lambda m: f"{m.group(1)}{REDACTED}@", text)
    if "@" in text:
        text = _WHATSAPP_JID.sub(lambda m: f"{REDACTED}@{m.group(1)}", text)
    return text


# Formats a traceback the way logging.Formatter does, so a handler that reuses
# record.exc_text prints the scrubbed copy.
_TRACEBACK_FORMATTER = logging.Formatter()
WITHHELD = "[log line withheld: rendering or redaction failed]"


class RedactSecretsFilter(logging.Filter):
    """Handler filter: scrub configured secrets and URL credentials out of a
    record before the handler writes it.

    The message is rendered (``getMessage``) and, if scrubbing changes it,
    stored back with its args dropped. A traceback is rendered into
    ``record.exc_text`` and scrubbed there: ``logging.Formatter`` and
    ``log_config.JSONFormatter`` both print ``exc_text`` when it is set, so the
    raw traceback is never rendered again. ``exc_info`` stays: other handlers
    (pytest's caplog, a later ``logger.exception`` consumer) read it, and a
    formatter that ignores ``exc_text`` would be a new bug to fix there. The
    record object is shared by every handler, so the first filtering handler
    scrubs it for all of them.

    Fails closed: if rendering or scrubbing raises (a format-string bug like
    ``logger.error("%s %s", one)`` included), the line is replaced by
    ``WITHHELD`` plus the failure's class and the calling module and line,
    which carry no content (a filter that raised would propagate into the
    caller's ``logger.error``), and ``bgw_log_lines_withheld_total`` is bumped.
    Never drops a record.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            clean = redact_secrets(msg)
            if clean != msg:
                record.msg, record.args = clean, None
            if record.exc_info and record.exc_info[0] is not None and not record.exc_text:
                record.exc_text = _TRACEBACK_FORMATTER.formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = redact_secrets(record.exc_text)
            if record.stack_info:
                record.stack_info = redact_secrets(record.stack_info)
        except Exception as err:  # noqa: BLE001 — never let a log call raise
            record.msg = f"{WITHHELD}: {type(err).__name__} ({record.module}:{record.lineno})"
            record.args = None
            record.exc_info, record.exc_text, record.stack_info = None, None, None
            with contextlib.suppress(Exception):
                LOG_LINES_WITHHELD_TOTAL.inc()
        return True
