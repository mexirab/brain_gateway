"""json_depth: the nesting check that runs before json.loads.

The property that matters: for any text the check accepts, the parser never
nests deeper than the limit. It is tested against the stdlib's own
pure-Python decoder (same grammar as the C one), instrumented to count depth.
"""

from __future__ import annotations

import contextlib
import json
import json.decoder
import json.scanner
import random

import pytest

from orchestrator.json_depth import json_nesting_ok, loads_bounded
from orchestrator.tests._helpers import spy_json_loads

LIMIT = 32


@pytest.mark.parametrize(
    ("text", "ok"),
    [
        pytest.param('{"a": [1, {"b": null}], "c": "x"}', True, id="ordinary"),
        pytest.param("[" * LIMIT + "]" * LIMIT, True, id="at-limit"),
        pytest.param("[" * (LIMIT + 1) + "]" * (LIMIT + 1), False, id="over-limit"),
        pytest.param('{"a":' * (LIMIT + 1) + "1" + "}" * (LIMIT + 1), False, id="objects-over-limit"),
        pytest.param("[{" * 17 + "}]" * 17, False, id="mixed-over-limit"),
        pytest.param("[" * 100_000, False, id="bracket-bomb"),
        pytest.param('{"a": "' + "[" * 100 + '"}', True, id="brackets-in-string"),
        pytest.param('{"' + "{" * 100 + '": 1}', True, id="brackets-in-key"),
        pytest.param('["\\"' + "{" * 100 + '"]', True, id="escaped-quote-stays-in-string"),
        pytest.param('["\\\\",' + "[" * 40 + "]" * 41, False, id="escaped-backslash-ends-string"),
        pytest.param('["\\n",' + "[" * 33 + "]" * 34, False, id="plain-escape-then-close"),
        pytest.param('["\\u2241 ≁",' + "[" * 33 + "]" * 34, False, id="unicode-then-deep"),
        pytest.param("null", True, id="scalar"),
        pytest.param("", True, id="empty"),
        pytest.param("]" * 2000 + "[" * 2000, False, id="stray-closers"),
    ],
)
def test_nesting_limit(text, ok):
    assert json_nesting_ok(text, LIMIT) is ok
    if ok and text:
        json.loads(text)  # every accepted case here is valid JSON the parser takes


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("[]" * 100_000, id="pairs-after-value"),
        pytest.param('{"a": 1}' + "[" * 100_000, id="deep-after-object"),
        pytest.param('"x"' + "[" * 100_000, id="deep-after-string"),
    ],
)
def test_stops_where_the_top_level_value_ends(text):
    # The parser stops there too ("Extra data"), so nothing after it is parsed.
    # Keeps junk bodies cheap: `[][]…` used to cost a loop turn per bracket.
    assert json_nesting_ok(text, LIMIT)
    with pytest.raises(ValueError, match="Extra data"):
        json.loads(text)


def test_limit_zero_takes_scalars_only():
    assert json_nesting_ok('"[x]"', 0) and json_nesting_ok("1", 0)
    assert not json_nesting_ok("[]", 0)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param('["' + "[" * 1000, id="unterminated-string"),
        pytest.param('["\\x",' + "[" * 1000, id="bad-escape"),
        pytest.param('["\\u12",' + "[" * 1000, id="short-unicode-escape"),
    ],
)
def test_unreadable_string_ends_the_check_where_the_parser_fails(text):
    # Accepted, because the parser fails at that string before any of the
    # brackets after it: a ValueError, never a deep parse.
    assert json_nesting_ok(text, LIMIT)
    with pytest.raises(ValueError):
        json.loads(text)


def test_control_characters_do_not_end_the_scan_early():
    # json.loads(strict=False) accepts a raw newline in a string, so the check
    # must keep counting the brackets after it.
    text = '["a\nb", ' + "[" * (LIMIT + 1) + "]" * (LIMIT + 2)
    assert not json_nesting_ok(text, LIMIT)


def test_loads_bounded_parses_shallow_text():
    assert loads_bounded('{"a": [1, 2]}', LIMIT) == {"a": [1, 2]}


def test_loads_bounded_refuses_deep_text_without_parsing(monkeypatch):
    spy = spy_json_loads(monkeypatch)
    with pytest.raises(ValueError, match="nested deeper than 32"):
        loads_bounded("[" * 60_000, LIMIT)
    assert spy.inputs == []


def test_loads_bounded_takes_text_not_bytes():
    # Bytes could be UTF-16/32 that json.loads decodes but the check misreads.
    with pytest.raises(TypeError):
        loads_bounded(b"[1]", LIMIT)


# ---------------------------------------------------------------- property


class _DepthTrackingDecoder(json.JSONDecoder):
    """The stdlib's pure-Python decoder, recording how deep it nests."""

    def __init__(self) -> None:
        super().__init__()
        self.depth = self.deepest = 0

        def tracked(parse):
            def inner(*args, **kwargs):
                self.depth += 1
                self.deepest = max(self.deepest, self.depth)
                try:
                    return parse(*args, **kwargs)
                finally:
                    self.depth -= 1

            return inner

        self.parse_object = tracked(json.decoder.JSONObject)
        self.parse_array = tracked(json.decoder.JSONArray)
        self.scan_once = json.scanner.py_make_scanner(self)


def _deepest_parse(text: str) -> int:
    decoder = _DepthTrackingDecoder()
    with contextlib.suppress(ValueError):
        decoder.decode(text)
    return decoder.deepest


def test_tracking_decoder_counts_depth():
    assert _deepest_parse('[{"a": [1]}, []]') == 3
    assert _deepest_parse("[[[") == 3  # counts until the parser fails


def test_parser_never_nests_past_an_accepted_limit():
    rng = random.Random(7)
    pieces = ["[", "]", "{", "}", '"', "\\", '\\"', "\\\\", "a", ",", ":", "1", " ", "\n", "\\u00", '"a":']
    accepted = 0
    for _ in range(4000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 40)))
        limit = rng.randint(0, 5)
        if json_nesting_ok(text, limit):
            accepted += 1
            assert _deepest_parse(text) <= limit, (text, limit)
    assert accepted > 1000  # the generator really exercises the accepting path


def _random_value(rng: random.Random, depth: int):
    roll = rng.random()
    if depth > 6 or roll < 0.3:
        return rng.choice([1, 'a"[{\\', None, "]]", "\\", "\n\t", "≁", '\\"[['])
    if roll < 0.65:
        return [_random_value(rng, depth + 1) for _ in range(rng.randint(0, 3))]
    return {f'k{i}[\\"': _random_value(rng, depth + 1) for i in range(rng.randint(0, 3))}


def _nesting(value) -> int:
    if isinstance(value, list):
        return 1 + max((_nesting(v) for v in value), default=0)
    if isinstance(value, dict):
        return 1 + max((_nesting(v) for v in value.values()), default=0)
    return 0


def test_exact_on_valid_documents():
    rng = random.Random(11)
    for _ in range(1500):
        value = _random_value(rng, 0)
        depth = _nesting(value)
        for text in (json.dumps(value), json.dumps(value, ensure_ascii=False, indent=1)):
            assert json_nesting_ok(text, depth), text
            if depth:
                assert not json_nesting_ok(text, depth - 1), text
