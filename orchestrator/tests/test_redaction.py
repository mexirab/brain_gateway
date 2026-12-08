"""Tests for orchestrator/redaction.py and its use in tool_registry.execute_tool.

redact_secrets scrubs configured secrets and URL credentials out of the error
text execute_tool returns to the model. Also pins which Settings count as
secrets, since the module finds them by name suffix.
"""

from __future__ import annotations

import re
import time
from unittest.mock import patch

import pytest

from orchestrator import redaction, tool_registry
from orchestrator.config import settings

SECRET = "s3cr3t-T0KEN-abcdef0123456789"


@pytest.fixture
def configured_secrets(monkeypatch):
    monkeypatch.setattr(settings, "ha_token", SECRET, raising=False)
    monkeypatch.setattr(settings, "caldav_password", "pa55word-xyz", raising=False)
    monkeypatch.setattr(settings, "ntfy_hmac_secret", "hmac-secret-value-1", raising=False)
    monkeypatch.setattr(settings, "grist_api_key", "short", raising=False)  # below the length floor
    return settings


@pytest.mark.parametrize(
    "text, expected",
    [
        pytest.param(
            f"Illegal header value b'Bearer {SECRET} '", "Illegal header value b'Bearer <redacted> '", id="token"
        ),
        pytest.param("auth failed: pa55word-xyz", "auth failed: <redacted>", id="password"),
        pytest.param("sig hmac-secret-value-1 bad", "sig <redacted> bad", id="secret-suffix"),
        pytest.param(
            "GET https://bob:hunter2@cal.example/dav failed",
            "GET https://<redacted>@cal.example/dav failed",
            id="url-userinfo",
        ),
        pytest.param("http://only-user@host/x", "http://<redacted>@host/x", id="url-user-only"),
        pytest.param("https://user:p@ss@host/x", "https://<redacted>@host/x", id="url-at-in-password"),
        pytest.param("https://host/users/a@b.example", "https://host/users/a@b.example", id="at-sign-in-path-kept"),
        pytest.param(
            "http://host/p?email=a@b.example ok", "http://host/p?email=a@b.example ok", id="at-sign-in-query-kept"
        ),
        pytest.param("a short value stays", "a short value stays", id="below-length-floor"),
        pytest.param("", "", id="empty"),
    ],
)
def test_redact_secrets(configured_secrets, text, expected):
    assert redaction.redact_secrets(text) == expected


def test_redact_secrets_url_regex_stays_linear():
    t0 = time.perf_counter()
    redaction.redact_secrets("a." * 50_000)
    assert time.perf_counter() - t0 < 1.0


# Settings whose names look secret but hold no secret: paths and token limits.
# A new field matching _SECRETISH lands here or ends in a redacted suffix.
_KNOWN_NOT_SECRET = frozenset(
    {
        "model_ssh_key",
        "google_credentials_path",
        "google_token_path",
        "webpush_key_path",
        "palace_wakeup_max_tokens",
        "expert_max_tokens",
        "coder_max_tokens_per_request",
        "coder_session_max_tokens",
    }
)
_SECRETISH = re.compile(r"token|key|secret|password|passphrase|credential")


def test_every_secret_looking_setting_is_classified():
    """redact_secrets finds secrets by name suffix: pin that list, both ways.

    A new secret named ``*_passphrase`` would be missed, and a non-secret
    ``*_key`` with a default would be redacted from every error text.
    """
    from orchestrator.config import Settings

    unclassified, secret_with_default = [], []
    for name, field in Settings.model_fields.items():
        if not _SECRETISH.search(name) or name in _KNOWN_NOT_SECRET:
            continue
        if not name.endswith(redaction._SECRET_SUFFIXES) or name in redaction._NOT_SECRET:
            unclassified.append(name)
        elif field.default != "":
            secret_with_default.append(name)
    assert unclassified == [], "rename to a _token/_key/_password/_secret suffix, or add to _KNOWN_NOT_SECRET"
    assert secret_with_default == [], "a secret setting never ships a default value"


def test_redact_secrets_skips_non_secret_paths(monkeypatch):
    monkeypatch.setattr(settings, "model_ssh_key", "/home/jess/.ssh/id_ed25519", raising=False)
    assert redaction.redact_secrets("key at /home/jess/.ssh/id_ed25519") == "key at /home/jess/.ssh/id_ed25519"


def test_redact_secrets_catches_a_value_with_stray_whitespace(monkeypatch):
    # Set on the live object (bypassing the validator), as a test or an
    # older code path might: both the raw and the stripped value are caught.
    monkeypatch.setattr(settings, "deploy_drift_github_token", f"{SECRET}\n", raising=False)
    assert SECRET not in redaction.redact_secrets(f"header b'token {SECRET}'")


@pytest.mark.parametrize(
    "exc, prefix",
    [
        (RuntimeError(f"Illegal header value b'Bearer {SECRET} '"), "Error executing"),
        (None, "Service temporarily unavailable"),
    ],
    ids=["generic", "transient"],
)
async def test_execute_tool_error_text_is_redacted(configured_secrets, exc, prefix):
    from orchestrator.exceptions import TransientError

    raised = exc if exc is not None else TransientError(f"retry later {SECRET}")

    def handler(arguments):
        raise raised

    with patch.dict(tool_registry._registry, {"zz_redact_probe": handler}):
        out = await tool_registry.execute_tool("zz_redact_probe", {})

    assert out.startswith(prefix)
    assert SECRET not in out
    assert "<redacted>" in out
