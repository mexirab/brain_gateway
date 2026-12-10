"""Tests for orchestrator.google_auth: the saved Google token is read with no
network call, and an expired one is refreshed in a worker thread that the event
loop waits on for a bounded time.

On 2026-12-04 a blocking refresh on the loop (client construction at startup)
froze the orchestrator for 14 s during a DNS outage and failed a deploy.
"""

import asyncio
import gc
import json
import logging
import os
import stat
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import google.auth._helpers
import httpx
import pytest
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from orchestrator import calendar_sources, google_auth, google_calendar, google_gmail, shared, tool_handlers
from orchestrator.calendar_types import CalendarResponse
from orchestrator.google_auth import GoogleAuth, GoogleTokenError, load_credentials
from orchestrator.tests.calendar_fakes import fake_client, patched_calendar

SECRET = "secret-detail-from-google"


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _creds(*, expired: bool = True, refresh_token: str | None = "refresh-1") -> Credentials:
    return Credentials(
        token="old-token",
        refresh_token=refresh_token,
        client_id="cid",
        client_secret="csecret",
        token_uri="https://oauth2.googleapis.com/token",
        expiry=_utcnow() + (timedelta(hours=-1) if expired else timedelta(hours=1)),
    )


def _write_setup(tmp_path, *, expired: bool = True, refresh_token: str | None = "refresh-1") -> tuple[str, str]:
    """A credentials file + saved token like google_setup.py leaves them."""
    creds_file = tmp_path / "google_credentials.json"
    creds_file.write_text("{}")
    info = json.loads(_creds(expired=expired, refresh_token=refresh_token).to_json())
    if refresh_token is None:
        info.pop("refresh_token", None)
    token_file = tmp_path / "google_token.json"
    token_file.write_text(json.dumps(info))
    return str(token_file), str(creds_file)


class FakeRefresh:
    """Stands in for Credentials.refresh (the call that goes to Google)."""

    def __init__(self, *, block: bool = False, error: Exception | None = None, rotate: bool = False):
        self.calls: list[tuple[int, object]] = []
        self.release = threading.Event()
        self.finished = threading.Event()
        if not block:
            self.release.set()
        self.error = error
        self.rotate = rotate

    def __call__(self, creds: Credentials, request) -> None:
        self.calls.append((threading.get_ident(), request))
        try:
            self.release.wait(5)
            if self.error is not None:
                raise self.error
            creds.token = "new-token"
            creds.expiry = _utcnow() + timedelta(hours=1)
            if self.rotate:  # what google-auth does when Google returns a new refresh token
                creds._refresh_token = "refresh-2"
        finally:
            self.finished.set()


@pytest.fixture
async def fake_refresh(monkeypatch):
    """Install a FakeRefresh; ``fake_refresh(block=True)`` holds the refresh
    until ``.release`` is set. Async so the teardown release runs before the
    test's event loop waits on its worker threads."""
    made: list[FakeRefresh] = []

    def install(**kw) -> FakeRefresh:
        fake = FakeRefresh(**kw)
        made.append(fake)
        monkeypatch.setattr(Credentials, "refresh", lambda self, request: fake(self, request))
        return fake

    yield install
    for fake in made:
        fake.release.set()


@pytest.fixture
def no_refresh(monkeypatch):
    """Fail the test if anything tries to refresh the token."""

    def refresh(self, request):
        raise AssertionError("token refresh attempted")

    monkeypatch.setattr(Credentials, "refresh", refresh)


# ---------------------------------------------------------------------------
# load_credentials: disk only
# ---------------------------------------------------------------------------


def test_load_credentials_returns_expired_token_without_refreshing(tmp_path, no_refresh):
    token_path, creds_path = _write_setup(tmp_path, expired=True)
    creds = load_credentials(token_path, creds_path)
    assert creds is not None
    assert not creds.valid and creds.refresh_token == "refresh-1"


def test_load_credentials_returns_valid_token(tmp_path, no_refresh):
    token_path, creds_path = _write_setup(tmp_path, expired=False)
    creds = load_credentials(token_path, creds_path)
    assert creds is not None and creds.valid


@pytest.mark.parametrize("case", ["no_credentials_file", "no_token_file", "no_refresh_token", "corrupt_token"])
def test_load_credentials_none_when_not_set_up(tmp_path, no_refresh, case):
    token_path, creds_path = _write_setup(
        tmp_path, expired=True, refresh_token=None if case == "no_refresh_token" else "r"
    )
    if case == "no_credentials_file":
        (tmp_path / "google_credentials.json").unlink()
    elif case == "no_token_file":
        (tmp_path / "google_token.json").unlink()
    elif case == "corrupt_token":
        (tmp_path / "google_token.json").write_text("{not json")
    assert load_credentials(token_path, creds_path) is None


# ---------------------------------------------------------------------------
# GoogleAuth.headers: refresh off the loop, bounded
# ---------------------------------------------------------------------------


async def test_unconfigured_auth_sends_no_header():
    auth = GoogleAuth(None)
    assert not auth.is_configured
    assert await auth.headers() == {}


async def test_valid_token_is_used_without_refresh(no_refresh, tmp_path):
    auth = GoogleAuth(_creds(expired=False), token_path=str(tmp_path / "t.json"))
    assert await auth.headers() == {"Authorization": "Bearer old-token"}


async def test_expired_token_refreshes_in_a_worker_thread(fake_refresh, tmp_path):
    fake = fake_refresh()
    token_path, _ = _write_setup(tmp_path)
    saved = Path(token_path).read_text()
    auth = GoogleAuth(_creds(expired=True), token_path=token_path)

    assert await auth.headers() == {"Authorization": "Bearer new-token"}

    [(thread_id, request)] = fake.calls
    assert thread_id != threading.get_ident()  # not the event loop's thread
    assert isinstance(request, google_auth._BoundedRequest)
    assert Path(token_path).read_text() == saved  # same refresh token: the file isn't rewritten


async def test_rotated_refresh_token_is_saved_atomically_and_private(fake_refresh, tmp_path):
    fake_refresh(rotate=True)
    token_path, _ = _write_setup(tmp_path)
    os.chmod(token_path, 0o600)
    auth = GoogleAuth(_creds(expired=True), token_path=token_path)

    await auth.headers()

    assert json.loads(Path(token_path).read_text())["refresh_token"] == "refresh-2"
    assert stat.S_IMODE(os.stat(token_path).st_mode) == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == ["google_credentials.json", "google_token.json"]


async def test_removed_token_file_is_not_recreated(fake_refresh, tmp_path):
    fake_refresh(rotate=True)
    token_path, _ = _write_setup(tmp_path)
    os.unlink(token_path)
    auth = GoogleAuth(_creds(expired=True), token_path=token_path)
    assert await auth.headers() == {"Authorization": "Bearer new-token"}
    assert not os.path.exists(token_path)


async def test_refresh_timeout_frees_the_loop_and_the_next_caller_joins_the_same_refresh(fake_refresh, tmp_path):
    fake = fake_refresh(block=True)
    auth = GoogleAuth(_creds(expired=True), token_path=str(tmp_path / "t.json"))
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.01)

    tick_task = asyncio.create_task(ticker())
    try:
        with pytest.raises(GoogleTokenError) as err:
            await auth.headers(timeout=0.1)
    finally:
        tick_task.cancel()
    assert err.value.timed_out
    assert "timed out" in str(err.value)
    assert ticks > 1  # the loop kept running while the refresh hung

    # Still hung: a second caller times out too, without a second refresh.
    with pytest.raises(GoogleTokenError):
        await auth.headers(timeout=0.05)
    assert len(fake.calls) == 1

    fake.release.set()
    assert await auth.headers() == {"Authorization": "Bearer new-token"}
    assert len(fake.calls) == 1


async def test_default_timeout_is_refresh_timeout_seconds(fake_refresh, tmp_path, monkeypatch):
    fake_refresh(block=True)
    monkeypatch.setattr(google_auth, "REFRESH_TIMEOUT_SECONDS", 0.05)
    auth = GoogleAuth(_creds(expired=True), token_path=str(tmp_path / "t.json"))
    with pytest.raises(GoogleTokenError) as err:
        await auth.headers()
    assert err.value.timed_out


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(RefreshError(f"invalid_grant: {SECRET}", {"error_description": SECRET}), id="refresh_error"),
        pytest.param(TransportError(f"dns failure {SECRET}"), id="transport_error"),
    ],
)
async def test_refresh_failure_raises_fixed_text_and_retries_next_time(fake_refresh, tmp_path, caplog, error):
    fake = fake_refresh(error=error)
    auth = GoogleAuth(_creds(expired=True), token_path=str(tmp_path / "t.json"))
    caplog.set_level(logging.DEBUG)

    with pytest.raises(GoogleTokenError) as err:
        await auth.headers()
    assert not err.value.timed_out
    assert type(error).__name__ in str(err.value)
    assert SECRET not in str(err.value) and SECRET not in caplog.text

    with pytest.raises(GoogleTokenError):
        await auth.headers()
    assert len(fake.calls) == 2  # a failed refresh isn't cached: the next request tries again


async def test_unexpected_refresh_exception_gets_fixed_text_too(fake_refresh, tmp_path):
    fake_refresh(error=TypeError(f"bad token response {SECRET}"))
    auth = GoogleAuth(_creds(expired=True), token_path=str(tmp_path / "t.json"))
    with pytest.raises(GoogleTokenError) as err:
        await auth.headers()
    assert "TypeError" in str(err.value) and SECRET not in str(err.value)


async def test_one_failed_refresh_logs_once_for_all_its_waiters(fake_refresh, tmp_path, caplog):
    fake = fake_refresh(block=True, error=RefreshError(SECRET))
    auth = GoogleAuth(_creds(expired=True), token_path=str(tmp_path / "t.json"))
    caplog.set_level(logging.DEBUG)

    waiters = [asyncio.create_task(auth.headers()) for _ in range(3)]
    await asyncio.sleep(0)
    fake.release.set()
    results = await asyncio.gather(*waiters, return_exceptions=True)

    assert all(isinstance(r, GoogleTokenError) for r in results)
    assert len(fake.calls) == 1
    assert caplog.text.count("Token refresh failed") == 1


async def test_refresh_failing_after_every_caller_gave_up_logs_no_google_text(fake_refresh, tmp_path, caplog):
    """shield() stops tracking a refresh once its waiter times out: without a
    done callback asyncio would log "Task exception was never retrieved" with
    Google's response text in the traceback."""
    fake = fake_refresh(block=True, error=RefreshError(f"invalid_grant: {SECRET}"))
    auth = GoogleAuth(_creds(expired=True), token_path=str(tmp_path / "t.json"))
    caplog.set_level(logging.DEBUG)

    with pytest.raises(GoogleTokenError):
        await auth.headers(timeout=0.05)
    fake.release.set()
    await asyncio.to_thread(fake.finished.wait, 5)
    for _ in range(100):  # let the to_thread result reach the loop
        if auth._refreshing.done():
            break
        await asyncio.sleep(0.01)
    del auth
    gc.collect()

    assert "never retrieved" not in caplog.text
    assert SECRET not in caplog.text


async def test_save_failure_keeps_the_refreshed_token(fake_refresh, tmp_path, caplog, monkeypatch):
    fake_refresh(rotate=True)
    token_path, _ = _write_setup(tmp_path)
    saved = Path(token_path).read_text()

    def no_space(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(google_auth.tempfile, "mkstemp", no_space)
    auth = GoogleAuth(_creds(expired=True), token_path=token_path)
    caplog.set_level(logging.WARNING)
    assert await auth.headers() == {"Authorization": "Bearer new-token"}
    assert "not saved" in caplog.text
    assert Path(token_path).read_text() == saved  # the old file is untouched, never half-written


def test_bounded_request_caps_every_http_call(monkeypatch):
    seen = {}

    def fake_call(self, url, method="GET", body=None, headers=None, timeout=None, **kwargs):
        seen.update(url=url, method=method, timeout=timeout)

    monkeypatch.setattr(Request, "__call__", fake_call)
    google_auth._BoundedRequest()("https://oauth2.googleapis.com/token", method="POST", timeout=120)
    assert seen == {
        "url": "https://oauth2.googleapis.com/token",
        "method": "POST",
        "timeout": google_auth.REFRESH_TIMEOUT_SECONDS,
    }


# ---------------------------------------------------------------------------
# The clients: construction reads the disk only; a hung refresh is reported
# the way each caller reports any other failure
# ---------------------------------------------------------------------------


@pytest.fixture
def saved_expired_token(tmp_path, monkeypatch):
    token_path, creds_path = _write_setup(tmp_path, expired=True)
    monkeypatch.setenv("GOOGLE_TOKEN_PATH", token_path)
    monkeypatch.setenv("GOOGLE_CREDENTIALS_PATH", creds_path)
    return token_path


@pytest.mark.parametrize("client_cls", [google_calendar.GoogleCalendarClient, google_gmail.GoogleGmailClient])
def test_client_construction_never_refreshes(saved_expired_token, no_refresh, client_cls):
    assert client_cls().is_configured


def _unreachable_http() -> httpx.AsyncClient:
    def handler(request):
        raise AssertionError("Google API called without a fresh token")

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_gmail_refresh_timeout_is_a_gmail_error(saved_expired_token, fake_refresh, monkeypatch):
    fake_refresh(block=True)
    monkeypatch.setattr(google_auth, "REFRESH_TIMEOUT_SECONDS", 0.05)
    async with _unreachable_http() as http:
        client = google_gmail.GoogleGmailClient(http_client=http)
        listed = await client.list_messages(query="is:unread", include_body=False)
        read = await client.get_message("abc123")
    assert not listed.success and "timed out" in listed.error
    assert not read.success and not read.not_found and "timed out" in read.error


async def test_read_email_reply_names_the_token_problem(saved_expired_token, fake_refresh, monkeypatch):
    fake_refresh(block=True)
    monkeypatch.setattr(google_auth, "REFRESH_TIMEOUT_SECONDS", 0.05)
    async with _unreachable_http() as http:
        client = google_gmail.GoogleGmailClient(http_client=http)
        monkeypatch.setattr(tool_handlers, "get_gmail_client", lambda *a, **k: client)
        reply = await tool_handlers.tool_read_email("abc123")
    assert reply.startswith("Gmail error:") and "token refresh timed out" in reply


async def test_gmail_list_stops_fetching_when_the_token_cant_be_renewed(tmp_path, fake_refresh, monkeypatch, caplog):
    """The token expires mid-list and its refresh hangs: the remaining messages
    are counted as failed instead of each waiting up to 15 s on the refresh."""
    caplog.set_level(logging.WARNING)
    token_path, creds_path = _write_setup(tmp_path, expired=False)
    monkeypatch.setenv("GOOGLE_TOKEN_PATH", token_path)
    monkeypatch.setenv("GOOGLE_CREDENTIALS_PATH", creds_path)
    fake = fake_refresh(block=True)
    monkeypatch.setattr(google_auth, "REFRESH_TIMEOUT_SECONDS", 0.05)
    clock = {"now": _utcnow()}
    monkeypatch.setattr(google.auth._helpers, "utcnow", lambda: clock["now"])
    hits = []

    def handler(request):
        hits.append(request.url.path)
        clock["now"] += timedelta(hours=2)  # the token expires while the list call is out
        return httpx.Response(200, json={"messages": [{"id": f"m{i}"} for i in range(5)], "resultSizeEstimate": 5})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        resp = await google_gmail.GoogleGmailClient(http_client=http).list_messages(include_body=False)

    assert len(hits) == 1  # only the list call reached Gmail
    assert len(fake.calls) == 1
    assert caplog.text.count("Token refresh timed out") == 1  # one wait, not one per message
    assert not resp.success and resp.failed == 5
    assert "token refresh timed out" in resp.error  # the cause, not just "couldn't load any"


async def test_gmail_request_uses_the_token_refreshed_off_the_loop(saved_expired_token, fake_refresh):
    fake = fake_refresh()
    seen = []

    def handler(request):
        seen.append(request.headers["Authorization"])
        return httpx.Response(200, json={"messages": [], "resultSizeEstimate": 0})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        resp = await google_gmail.GoogleGmailClient(http_client=http).list_messages(include_body=False)
    assert resp.success
    assert seen == ["Bearer new-token"]
    assert fake.calls[0][0] != threading.get_ident()


async def test_calendar_refresh_timeout_marks_google_failed_and_keeps_caldav(
    saved_expired_token, fake_refresh, delivery_phone_cache, monkeypatch
):
    fake_refresh(block=True)
    monkeypatch.setattr(google_auth, "REFRESH_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(shared, "TIMEZONE", "America/Chicago", raising=False)
    async with _unreachable_http() as http:
        google = google_calendar.GoogleCalendarClient(http_client=http)
        with patched_calendar(google=google, caldav=fake_client(configured=True)):
            now = datetime.now(UTC)
            resp = await calendar_sources.get_events(now, now + timedelta(days=1))
    assert resp.success
    assert resp.failed_sources == ["google"]


async def test_calendar_read_budget_cancels_the_wait_not_the_refresh(
    saved_expired_token, fake_refresh, delivery_phone_cache, monkeypatch
):
    """calendar_sources' own per-source budget fires before the 15 s refresh
    timeout: Google is reported failed, and the next read joins the refresh
    the first one left running instead of starting another."""
    fake = fake_refresh(block=True)
    monkeypatch.setattr(shared, "TIMEZONE", "America/Chicago", raising=False)
    async with _unreachable_http() as http:
        google = google_calendar.GoogleCalendarClient(http_client=http)
        with patched_calendar(google=google, caldav=fake_client(configured=True)):
            now = datetime.now(UTC)
            first = await calendar_sources.get_events(now, now + timedelta(days=1), timeout=0.05)
            second = await calendar_sources.get_events(now, now + timedelta(days=1), timeout=0.05)
    assert first.failed_sources == ["google"] and second.failed_sources == ["google"]
    assert len(fake.calls) == 1


async def test_calendar_create_with_hung_refresh_fails_cleanly(saved_expired_token, fake_refresh, monkeypatch):
    fake_refresh(block=True)
    monkeypatch.setattr(google_auth, "REFRESH_TIMEOUT_SECONDS", 0.05)
    async with _unreachable_http() as http:
        resp = await google_calendar.GoogleCalendarClient(http_client=http).create_event(
            "Dentist", "2026-12-10T09:00:00"
        )
    assert isinstance(resp, CalendarResponse)
    assert not resp.success and "timed out" in resp.error
