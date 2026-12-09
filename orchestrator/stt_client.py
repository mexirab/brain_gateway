"""Speech-to-text client: the Parakeet server on Helios (``STT_URL``).

Helios is power-tiered, so "is STT up?" is a real question before every
transcription: a connect error or timeout means asleep. Shared by the Telegram
voice notes (``telegram_bot``) and the Light Phone's voice turns
(``light_voice``). Callers decide whether to wake Helios (``helios_power``).

Nothing here logs the audio or the transcript.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

import httpx

from orchestrator.config import settings

logger = logging.getLogger(__name__)

READY_POLL_SECONDS = 5.0


def _base() -> str:
    return settings.stt_url.rstrip("/")


async def reachable(client: httpx.AsyncClient) -> bool:
    """Fast probe. Any HTTP answer below 500 (404 on /v1/models included) means
    the server is up; a connect error or timeout means Helios is asleep."""
    if not settings.stt_url:
        return False
    try:
        resp = await client.get(f"{_base()}/v1/models", timeout=httpx.Timeout(3.0, connect=2.0))
        return resp.status_code < 500
    except Exception:  # noqa: BLE001 — any failure reads as "asleep"
        return False


async def wait_ready(client: httpx.AsyncClient, timeout_s: float) -> bool:
    """Poll ``reachable`` after a Helios wake, up to ``timeout_s``."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        if await reachable(client):
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(READY_POLL_SECONDS)


async def transcribe(
    client: httpx.AsyncClient,
    audio: bytes,
    filename: str,
    mime_type: str,
    timeout: float = 60.0,
) -> Optional[str]:
    """The transcript ("" when nothing was said), or None when STT failed."""
    try:
        resp = await client.post(
            f"{_base()}/v1/audio/transcriptions",
            files={"file": (filename, audio, mime_type)},
            data={"model": "whisper-1"},
            timeout=timeout,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[STT] Transcription request failed: %s", type(e).__name__)
        return None
    if resp.status_code != 200:
        logger.warning("[STT] Transcription returned %s", resp.status_code)
        return None
    try:
        data = resp.json()
    except ValueError:
        logger.warning("[STT] Transcription answer wasn't JSON")
        return None
    text = data.get("text", "") if isinstance(data, dict) else None
    return text.strip() if isinstance(text, str) else None
