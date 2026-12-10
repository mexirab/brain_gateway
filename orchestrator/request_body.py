"""Reading request bodies with a hard cap.

``RequestSizeLimitMiddleware`` refuses an oversized Content-Length up front, but
a chunked body has none: these routes read the stream themselves and stop as
soon as it passes the limit, so nothing larger than ``limit`` is ever buffered.
"""

from __future__ import annotations

from typing import Optional

from fastapi import Request


async def read_capped(request: Request, limit: int) -> Optional[bytes]:
    """The body, or None once it passes ``limit`` (chunked bodies included).

    A client that hangs up mid-upload raises ``starlette.requests.ClientDisconnect``;
    callers that expect flaky uplinks catch it.
    """
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > limit:
            return None
    return bytes(buf)
