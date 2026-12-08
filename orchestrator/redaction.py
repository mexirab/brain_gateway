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
rotated value is covered) and drops the userinfo part of any URL. It is a
backstop, generalised from ``telegram_bot._redact``: handlers should still
return class-only error text, as ``helios_power`` and ``paperless_manager`` do.
It never catches a secret that is not a setting (a Google OAuth token read from
its file, a key from an upstream response body).

``RedactSecretsFilter`` applies the same scrub to every log record a handler
writes: the formatted message, a traceback and stack info. ``log_config.
configure_logging`` puts it on the root handler (stdout -> Loki, the self-audit,
the investigator) and uvicorn's handler; ``log_buffer.LogRingBuffer`` (read back
to the model by ``check_system``) carries its own. It is a backstop too: a call
site still logs ``type(e).__name__`` + ``log_config.exc_where(e)``, never
``str(e)`` or ``exc_info`` (observability-rules skill).
"""

from __future__ import annotations

import functools
import logging
import re
from typing import List, Tuple

from orchestrator.config import settings as _settings

REDACTED = "<redacted>"

_SECRET_SUFFIXES = ("_token", "_key", "_password", "_secret")
# Settings whose names match but whose values are not secret (a file path).
_NOT_SECRET = frozenset({"model_ssh_key"})
# Shorter values are skipped: replacing a 3-letter test value would mangle
# ordinary words, and no real token is this short.
_MIN_SECRET_LEN = 8

# scheme://userinfo@ — userinfo stops at / ? # or whitespace. `@` is allowed
# inside it and the match runs to the LAST `@` before the host, so a password
# with an unescaped `@` ("user:p@ss@host") is redacted whole. The scheme length
# is bounded: an unbounded `[a-z0-9+.-]*` backtracks quadratically on long
# dotted text ("a.a.a…"), on the event loop.
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]{0,31}://)[^/?#\s]+@")


@functools.lru_cache(maxsize=1)
def _secret_names() -> Tuple[str, ...]:
    # Field names are fixed per class; only the values are read per call. The
    # log filter calls this for every record, so the ~300-field scan runs once.
    return tuple(
        name for name in type(_settings).model_fields if name not in _NOT_SECRET and name.endswith(_SECRET_SUFFIXES)
    )


def _secret_values() -> List[str]:
    values = set()
    for name in _secret_names():
        value = getattr(_settings, name, None)
        if not isinstance(value, str):
            continue
        for candidate in (value, value.strip()):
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
    return _URL_USERINFO.sub(lambda m: f"{m.group(1)}{REDACTED}@", text)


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
    caller's ``logger.error``). Never drops a record.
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
        return True
