"""Tests for orchestrator/redaction.py and its use in tool_registry.execute_tool.

redact_secrets scrubs configured secrets and URL credentials out of the error
text execute_tool returns to the model. Also pins which Settings count as
secrets, since the module finds them by name suffix.
"""

from __future__ import annotations

import re
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from orchestrator import redaction, shared, tool_registry
from orchestrator.config import settings
from orchestrator.metrics import LOG_LINES_WITHHELD_TOTAL
from orchestrator.tests._helpers import metric_value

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


def _backend(api_key):
    return SimpleNamespace(config=SimpleNamespace(api_key=api_key))


def test_redact_secrets_covers_profile_backend_api_keys(monkeypatch):
    # init_backends takes these from the profile YAML (raw, or a ${ENV} that is
    # not a setting): no setting holds them.
    monkeypatch.setattr(shared, "primary_backend", _backend("yaml-model-key-0123456789"))
    monkeypatch.setattr(shared, "fallback_backend", None)  # no fallback configured
    monkeypatch.setattr(shared, "tts_backend", _backend(" yaml-tts-key-abcdef\n"))
    text = "Bearer yaml-model-key-0123456789 / xi-api-key yaml-tts-key-abcdef"
    assert redaction.redact_secrets(text) == "Bearer <redacted> / xi-api-key <redacted>"


def test_redact_secrets_skips_empty_backend_keys(monkeypatch):
    monkeypatch.setattr(shared, "primary_backend", _backend(""))  # local backend: no key
    monkeypatch.setattr(shared, "fallback_backend", SimpleNamespace())  # no .config
    monkeypatch.setattr(shared, "tts_backend", _backend(None))
    assert redaction.redact_secrets("model answered 200") == "model answered 200"


def test_redact_secrets_without_shared_loaded(monkeypatch):
    # The log filter runs from the first log line, before shared is imported.
    monkeypatch.delitem(sys.modules, "orchestrator.shared")
    assert redaction._backend_api_keys() == []
    monkeypatch.setattr(settings, "ha_token", SECRET, raising=False)
    assert redaction.redact_secrets(f"token {SECRET}") == "token <redacted>"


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


# ---------------------------------------------------------------------------
# RedactSecretsFilter: the log-handler backstop
# ---------------------------------------------------------------------------


@pytest.fixture
def filtered_logger():
    """A private logger whose only handler carries the filter: (logger, capture)."""
    import logging

    from orchestrator.tests._helpers import LogCapture

    log = logging.getLogger("orchestrator.tests.redaction_probe")
    capture = LogCapture()
    capture.addFilter(redaction.RedactSecretsFilter())
    log.addHandler(capture)
    old_level, old_propagate = log.level, log.propagate
    log.setLevel(logging.DEBUG)
    log.propagate = False
    try:
        yield log, capture
    finally:
        log.removeHandler(capture)
        log.setLevel(old_level)
        log.propagate = old_propagate


def test_filter_scrubs_message_args(configured_secrets, filtered_logger):
    log, capture = filtered_logger
    log.error("[PROBE] call failed: %s", f"Illegal header value b'Bearer {SECRET} '")
    assert SECRET not in capture.text
    assert "[PROBE] call failed: Illegal header value b'Bearer <redacted> '" in capture.text


def test_filter_leaves_a_clean_record_alone(configured_secrets, filtered_logger):
    log, capture = filtered_logger
    before = metric_value(LOG_LINES_WITHHELD_TOTAL)
    log.info("[PROBE] %d rows", 3)
    record = capture.records[-1]
    assert (record.msg, record.args) == ("[PROBE] %d rows", (3,))
    assert metric_value(LOG_LINES_WITHHELD_TOTAL) == before


def test_filter_scrubs_traceback(configured_secrets, filtered_logger):
    log, capture = filtered_logger
    try:
        raise RuntimeError(f"Illegal header value b'Bearer {SECRET} '")
    except RuntimeError:
        log.exception("[PROBE] boom")
    assert SECRET not in capture.text
    assert "[PROBE] boom" in capture.text
    assert "RuntimeError: Illegal header value b'Bearer <redacted> '" in capture.text


def test_json_formatter_prints_the_scrubbed_traceback(configured_secrets, filtered_logger):
    import json

    from orchestrator.log_config import JSONFormatter

    log, capture = filtered_logger
    try:
        raise RuntimeError(f"token {SECRET}")
    except RuntimeError:
        log.exception("[PROBE] boom")
    entry = json.loads(JSONFormatter().format(capture.records[-1]))
    assert SECRET not in json.dumps(entry)
    assert "RuntimeError: token <redacted>" in entry["exception"]


def test_filter_fails_closed(configured_secrets, filtered_logger, monkeypatch):
    def broken(text):
        raise ValueError("boom")

    monkeypatch.setattr(redaction, "redact_secrets", broken)
    log, capture = filtered_logger
    before = metric_value(LOG_LINES_WITHHELD_TOTAL)
    log.error("[PROBE] call failed: %s", SECRET)  # must not raise into the caller
    assert SECRET not in capture.text
    message = capture.records[-1].getMessage()
    assert message.startswith(redaction.WITHHELD) and "(test_redaction:" in message
    assert metric_value(LOG_LINES_WITHHELD_TOTAL) == before + 1


def test_filter_withholds_a_format_bug_with_its_location(filtered_logger):
    log, capture = filtered_logger
    before = metric_value(LOG_LINES_WITHHELD_TOTAL)
    log.error("[PROBE] two %s %s", "one")  # wrong arg count: getMessage raises
    message = capture.records[-1].getMessage()
    assert message.startswith(redaction.WITHHELD) and "(test_redaction:" in message
    assert metric_value(LOG_LINES_WITHHELD_TOTAL) == before + 1


def test_filter_scrubs_dict_args(configured_secrets, filtered_logger):
    log, capture = filtered_logger
    log.error("[PROBE] auth %(header)s", {"header": f"Bearer {SECRET}"})
    assert SECRET not in capture.text
    assert "[PROBE] auth Bearer <redacted>" in capture.text


def test_filter_scrubs_stack_info(configured_secrets):
    import logging

    stack = f"Stack (most recent call last):\n  probe(token={SECRET!r})"
    record = logging.LogRecord("probe", logging.WARNING, __file__, 1, "[PROBE] here", None, None, sinfo=stack)
    assert redaction.RedactSecretsFilter().filter(record) is True
    assert SECRET not in record.stack_info
    assert "probe(token='<redacted>')" in record.stack_info


def test_filter_handles_exc_info_without_an_exception(configured_secrets, filtered_logger):
    log, capture = filtered_logger
    log.error("[PROBE] no exception: %s", SECRET, exc_info=True)  # outside an except
    assert SECRET not in capture.text
    assert "[PROBE] no exception: <redacted>" in capture.text


def test_configure_logging_installs_the_filter():
    import logging

    from orchestrator.log_config import configure_logging

    root, uv = logging.getLogger(), logging.getLogger("uvicorn")
    saved_root, saved_level, saved_uv = list(root.handlers), root.level, list(uv.handlers)
    uv_handler = logging.StreamHandler()
    uv.addHandler(uv_handler)
    try:
        configure_logging("INFO")
        configure_logging("INFO")  # idempotent: one filter per handler
        for handler in (root.handlers[0], uv_handler):
            assert sum(isinstance(f, redaction.RedactSecretsFilter) for f in handler.filters) == 1
        # Payload libraries' args are dropped first, the rest is scrubbed after.
        kinds = [type(f).__name__ for f in root.handlers[0].filters]
        assert kinds.index("DropPayloadArgsFilter") < kinds.index("RedactSecretsFilter")
    finally:
        root.handlers[:] = saved_root
        root.setLevel(saved_level)
        uv.handlers[:] = saved_uv


def test_log_ring_stores_scrubbed_lines(configured_secrets):
    import logging

    from orchestrator.log_buffer import LogRingBuffer

    ring = LogRingBuffer(capacity=10)
    log = logging.getLogger("orchestrator.tests.ring_probe")
    log.addHandler(ring)
    try:
        try:
            raise RuntimeError(f"token {SECRET}")
        except RuntimeError:
            log.exception("[PROBE] failed with %s", SECRET)
    finally:
        log.removeHandler(ring)
    (entry,) = ring.errors()
    assert SECRET not in entry["message"]
    assert "[PROBE] failed with <redacted>" in entry["message"]
    assert "RuntimeError: token <redacted>" in entry["message"]


def test_redact_secrets_scrubs_the_signal_number(monkeypatch):
    """Not a secret, but personal and in every Signal API path (also URL-encoded there)."""
    monkeypatch.setattr(settings, "signal_number", "+15550001111", raising=False)
    out = redaction.redact_secrets("GET /v1/receive/%2B15550001111 for +15550001111")
    assert "15550001111" not in out and out.count(redaction.REDACTED) == 2


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("chat 15551234567@s.whatsapp.net gone", id="person"),
        pytest.param("from 123456789012345@lid", id="lid"),
        pytest.param("group 15551234567-1600000000@g.us", id="old-group"),
        pytest.param("user_15551234567@s.whatsapp.net", id="glued-to-a-word"),
        pytest.param("x15551234567@lid", id="glued-to-a-letter"),
        pytest.param("device 15551234567:12@s.whatsapp.net", id="device-suffix"),
    ],
)
def test_redact_secrets_scrubs_whatsapp_jids(text):
    """WhatsApp JIDs carry phone numbers (or the per-person LID): the digits go, the server stays."""
    out = redaction.redact_secrets(text)
    assert not re.search(r"[0-9]{5}", out) and redaction.REDACTED in out


def test_whatsapp_jid_scrub_stays_linear():
    text = "1" * 200_000 + "@" + "x" * 10
    started = time.perf_counter()
    redaction.redact_secrets(text)
    assert time.perf_counter() - started < 1.0
