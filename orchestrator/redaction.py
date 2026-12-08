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
"""

from __future__ import annotations

import re
from typing import List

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


def _secret_values() -> List[str]:
    values = set()
    for name in type(_settings).model_fields:
        if name in _NOT_SECRET or not name.endswith(_SECRET_SUFFIXES):
            continue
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
