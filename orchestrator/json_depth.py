"""Nesting-depth check for JSON text, run before ``json.loads``.

``json.loads`` parses nested arrays and objects recursively in C, so a deep
document (tens of thousands of ``[``) raises RecursionError. Catching that
afterwards is not enough on Python 3.10/3.11 (the orchestrator image is 3.11):
a garbage collection that starts on an allocation deep inside the parser runs
finalizers with no recursion headroom left, and they fail as "Exception
ignored" errors. pytest turns those into test failures, so the outcome hung
on allocation counts (a CI flake).

Rule for new code: parse input from outside (a request body, an upstream
reply, the brain's tool arguments, a file on disk) with ``loads_bounded`` and
keep RecursionError in the ``except`` only as a backstop. Converted so far:
the coder gate (``coder_gate._clean_arguments``, the ``routes_coder`` chat and
session bodies), the research helper (Context7 replies, tool arguments) and
``voice_match.load_voiceprints``. Many older sites (most dashboard routes,
``unified_loop``'s tool arguments) still parse first and are not converted.

- Pass the exact ``str`` the parser will read. Neither function takes bytes:
  decode them first (``decode("utf-8-sig")``), because ``json.loads(bytes)``
  also accepts UTF-16/32, whose bytes can hide brackets from a check.
- Pick a limit well above the real payload's depth: the check is a safety
  net, not a schema. A module's own semantic depth check (e.g. coder_gate's
  ``_json_depth_ok``) still runs on the parsed value.
- Cost: one Python loop turn per bracket or string, about 0.2 µs each. A
  realistic 2 MB coder body costs what ``json.loads`` does (~5 ms), but a
  hostile one made only of tiny strings or ``{}`` takes ~0.3-0.4 s, up to 15x
  ``json.loads``. Run big untrusted bodies through ``asyncio.to_thread``: the
  loop gives up the GIL every switch interval, so the event loop keeps going.

The dead-man's switch (``monitoring/deadman/jupiter_deadman.py``) runs
stand-alone on Saturn and can't import this, so it needs its own copy of the
rule.
"""

from __future__ import annotations

import json
import re
from json.decoder import scanstring
from typing import Any

# Outside strings, the characters that change depth or open a string.
_STRUCTURAL = re.compile(r'[\[\]{}"]')


def json_nesting_ok(text: str, limit: int) -> bool:
    """True when ``text`` nests arrays and objects at most ``limit`` deep.

    Brackets inside strings don't count. Each string is skipped by the json
    module's own C string scanner, so strings end exactly where the parser's
    do. Linear in the text.

    A stray closer (depth below 0) is never valid JSON and is refused.
    Malformed JSON can pass here, but the parser stops at its first invalid
    character, before any nesting this count could have missed. So the check
    also stops where the parser must:

    - when the top-level value ends (anything after it is "Extra data"),
      which makes ``[][][]…`` cheap;
    - at a string the scanner can't read (unterminated, bad escape), where
      the parser fails too. The scan is lenient about control characters
      (``strict=False``) so it never stops before a parser that might be.
    """
    depth = 0
    pos = 0
    search = _STRUCTURAL.search
    while True:
        m = search(text, pos)
        if m is None:
            return True
        ch = m.group()
        pos = m.end()
        if ch == '"':
            try:
                pos = scanstring(text, pos, False)[1]
            except ValueError:
                return True  # the parser fails at this string
            if depth == 0:
                return True  # a top-level string: the parser stops after it
        elif ch in "[{":
            depth += 1
            if depth > limit:
                return False
        else:
            depth -= 1
            if depth <= 0:
                return depth == 0  # 0: the top-level value ended; below 0: a stray closer


def loads_bounded(text: str, limit: int) -> Any:
    """``json.loads(text)`` after the nesting check. Too deep raises
    ValueError, so callers handle it like any other bad JSON."""
    if not json_nesting_ok(text, limit):
        raise ValueError(f"JSON nested deeper than {limit}")
    return json.loads(text)
