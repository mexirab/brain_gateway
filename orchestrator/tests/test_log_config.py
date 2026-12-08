"""Tests for orchestrator/log_config.py helpers that are safe to log."""

from __future__ import annotations

from orchestrator.log_config import exc_where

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
