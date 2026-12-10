"""
Google OAuth2 Authentication Helper

Manages OAuth2 credentials for Google APIs (Calendar, Gmail, etc.).
Handles token loading, refresh, and graceful fallback when not configured.

Setup:
    python google_setup.py --credentials ./credentials/google_credentials.json

Refresh rule (2026-12-04): loading the saved token never touches the network.
An expired token is refreshed only by ``GoogleAuth.headers()``, in a worker
thread (``asyncio.to_thread``) that the event loop waits on for at most
REFRESH_TIMEOUT_SECONDS. Never call ``creds.refresh()`` on the event loop:
google-auth's own HTTP timeout is 120 s and doesn't cover the DNS lookup at
all. Client construction used to refresh synchronously, and on 2026-12-04 a
slow DNS answer for oauth2.googleapis.com froze orchestrator startup for 14 s
and failed a deploy.
"""

import asyncio
import contextlib
import logging
import os
import tempfile
import threading
import time
from typing import Any, Optional

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from orchestrator.exceptions import ExternalServiceError

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/gmail.readonly",
]

DEFAULT_TOKEN_PATH = "/app/credentials/google_token.json"
DEFAULT_CREDENTIALS_PATH = "/app/credentials/google_credentials.json"

# Longest the event loop waits for one token refresh, and the HTTP timeout
# handed to google-auth for each token-endpoint call. A refresh normally takes
# 0.15-0.17 s.
REFRESH_TIMEOUT_SECONDS = 15.0

# Serializes token-file writes: the calendar and Gmail clients each refresh
# their own copy of the credentials, from worker threads.
_save_lock = threading.Lock()

_AuthHeaders = dict[str, str]


class GoogleTokenError(ExternalServiceError):
    """The saved Google token couldn't be renewed. The message is fixed text
    (never Google's response body), so callers can log it and show it."""

    def __init__(self, message: str, timed_out: bool = False) -> None:
        self.timed_out = timed_out
        super().__init__("google", message)


class _BoundedRequest(Request):
    """google-auth's requests transport with each HTTP call capped at
    REFRESH_TIMEOUT_SECONDS instead of 120 s. That bounds the worker thread on
    a slow token endpoint; a slow DNS lookup is bounded only on the event-loop
    side, by the asyncio timeout in GoogleAuth.headers()."""

    def __call__(
        self,
        url: str,
        method: str = "GET",
        body: Any = None,
        headers: Optional[dict] = None,
        timeout: Optional[float] = None,
        **kwargs: Any,
    ) -> Any:
        return super().__call__(
            url, method=method, body=body, headers=headers, timeout=REFRESH_TIMEOUT_SECONDS, **kwargs
        )


def _token_path() -> str:
    return os.environ.get("GOOGLE_TOKEN_PATH", DEFAULT_TOKEN_PATH)


def load_credentials(
    token_path: Optional[str] = None,
    credentials_path: Optional[str] = None,
) -> Optional[Credentials]:
    """
    Load the saved Google OAuth2 credentials from disk. No network call.

    Returns None when Google isn't set up (no credentials file, no readable
    token, or a token that is neither valid nor refreshable). An expired token
    that carries a refresh token is returned as is: GoogleAuth.headers()
    refreshes it, off the event loop, on first use.
    """
    token_path = token_path or _token_path()
    credentials_path = credentials_path or os.environ.get("GOOGLE_CREDENTIALS_PATH", DEFAULT_CREDENTIALS_PATH)

    if not os.path.exists(credentials_path):
        logger.info("[GOOGLE_AUTH] No credentials file found — Google Calendar disabled")
        return None

    creds = None

    if os.path.exists(token_path):
        try:
            creds = Credentials.from_authorized_user_file(token_path, SCOPES)
        except Exception as e:
            logger.warning(f"[GOOGLE_AUTH] Failed to load token: {type(e).__name__}")

    if not creds or not (creds.valid or creds.refresh_token):
        logger.warning("[GOOGLE_AUTH] No valid token — run google_setup.py to authenticate")
        return None

    return creds


def _save_token(creds: Credentials, token_path: str) -> None:
    """Write the token file atomically: a 0600 temp file next to it, renamed
    over it, so a kill mid-write or a concurrent reader (the other client, the
    weekly host cron) never sees a half-written token. Skipped when the file
    is gone, so a token the operator removed isn't brought back. Best effort:
    the token in memory works either way."""
    if not os.path.exists(token_path):
        return
    try:
        with _save_lock:
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(token_path) or ".", prefix=".google_token.", suffix=".tmp")
            try:
                with os.fdopen(fd, "w") as f:
                    f.write(creds.to_json())
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, token_path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
        logger.info("[GOOGLE_AUTH] New refresh token saved")
    except OSError as e:
        logger.warning(f"[GOOGLE_AUTH] New refresh token not saved: {type(e).__name__}")


def _refresh_and_save(creds: Credentials, token_path: str) -> None:
    """Blocking token refresh. Runs in a worker thread, never on the loop.

    Logs the outcome once per refresh, however many callers wait on it (type
    name only: Google's response text never reaches the log). The file is
    rewritten only when Google hands back a different refresh token: the
    short-lived access token isn't worth a write, since every process start
    refreshes on first use anyway.
    """
    started = time.monotonic()
    previous_refresh_token = creds.refresh_token
    try:
        creds.refresh(_BoundedRequest())
    except Exception as e:
        logger.warning(
            f"[GOOGLE_AUTH] Token refresh failed after {time.monotonic() - started:.1f}s: {type(e).__name__}"
        )
        raise
    logger.info(f"[GOOGLE_AUTH] Token refreshed successfully in {time.monotonic() - started:.1f}s")
    if creds.refresh_token and creds.refresh_token != previous_refresh_token:
        _save_token(creds, token_path)


def _retrieve_outcome(task: "asyncio.Task[None]") -> None:
    """Mark a finished refresh's exception as retrieved. A refresh that fails
    after every caller stopped waiting would otherwise be logged by asyncio as
    "Task exception was never retrieved", with Google's response text in the
    traceback (shield() stops marking it once its waiter is gone)."""
    if not task.cancelled():
        task.exception()


class GoogleAuth:
    """Saved credentials plus an off-loop, time-bounded refresh. One per client.

    At most one refresh runs per instance: a caller that arrives while one is
    in flight (including one a timed-out caller left behind in its thread)
    waits on that refresh instead of starting another worker thread.
    """

    def __init__(self, creds: Optional[Credentials], token_path: Optional[str] = None) -> None:
        self.creds = creds
        self.token_path = token_path or _token_path()
        self._refreshing: Optional[asyncio.Task[None]] = None

    @property
    def is_configured(self) -> bool:
        return self.creds is not None

    async def headers(self, timeout: Optional[float] = None) -> _AuthHeaders:
        """Authorization header, refreshing an expired token first.

        Raises GoogleTokenError when the refresh fails or takes longer than
        ``timeout`` (default REFRESH_TIMEOUT_SECONDS). Each caller already
        turns a raised request into its own failure report (a failed calendar
        source, a "Gmail error" reply).
        """
        creds = self.creds
        if creds is None:
            return {}
        if not creds.valid and creds.refresh_token:
            await self._refresh(REFRESH_TIMEOUT_SECONDS if timeout is None else timeout)
        return {"Authorization": f"Bearer {creds.token}"}

    async def _refresh(self, timeout: float) -> None:
        loop = asyncio.get_running_loop()
        task = self._refreshing
        if task is None or task.done() or task.get_loop() is not loop:
            task = loop.create_task(asyncio.to_thread(_refresh_and_save, self.creds, self.token_path))
            task.add_done_callback(_retrieve_outcome)
            self._refreshing = task
        try:
            # shield: a timeout gives up waiting but leaves the refresh running
            # (a thread can't be cancelled), so the next caller joins it.
            await asyncio.wait_for(asyncio.shield(task), timeout)
        except TimeoutError:
            logger.warning(f"[GOOGLE_AUTH] Token refresh timed out after {timeout:g}s")
            raise GoogleTokenError(f"token refresh timed out after {timeout:g}s", timed_out=True) from None
        except RefreshError:
            # Google answered no (revoked or expired grant, or 5xx after
            # google-auth's retries). Already logged once, in the thread. Only
            # the type is kept: Google's response text stays out of replies.
            raise GoogleTokenError(
                "token refresh refused by Google (RefreshError); run google_setup.py if this keeps happening"
            ) from None
        except Exception as e:
            # TransportError (DNS, connect, TLS) or anything else from the thread.
            raise GoogleTokenError(f"token refresh failed ({type(e).__name__})") from None
