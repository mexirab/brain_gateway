"""Tests for orchestrator/log_config.py helpers that are safe to log."""

from __future__ import annotations

from orchestrator.log_config import exc_brief, exc_where

SECRET = "s3cr3t-T0KEN-abcdef0123456789"


def test_exc_where_names_the_innermost_frame_not_the_message():
    def boom():
        raise ValueError(SECRET)

    try:
        boom()
    except ValueError as e:
        where = exc_where(e)
    assert where.startswith("test_log_config.py:") and where.endswith(" in boom")
    assert SECRET not in where
    assert exc_where(ValueError("never raised")) == "?"


def test_exc_where_names_our_frame_when_a_library_raised():
    import json

    def parse():
        return json.loads("{" + SECRET)

    try:
        parse()
    except json.JSONDecodeError as e:
        where = exc_where(e)
    ours, _, theirs = where.partition(" via ")
    assert ours.startswith("test_log_config.py:") and ours.endswith(" in parse")
    assert theirs.startswith("decoder.py:")
    assert SECRET not in where


def test_exc_brief_is_the_class_plus_any_http_status():
    import httpx

    request = httpx.Request("GET", f"http://user:{SECRET}@host/x")
    status_error = httpx.HTTPStatusError(SECRET, request=request, response=httpx.Response(401, request=request))
    assert exc_brief(status_error) == "HTTPStatusError (HTTP 401)"
    assert exc_brief(httpx.ConnectError(SECRET, request=request)) == "ConnectError"
    assert exc_brief(ValueError(SECRET)) == "ValueError"


def test_exc_brief_survives_a_response_property_that_raises():
    class Odd(Exception):
        @property
        def response(self):
            raise RuntimeError("no response")

    assert exc_brief(Odd(SECRET)) == "Odd"
