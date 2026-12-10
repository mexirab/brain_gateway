"""
Google Gmail Client for Brain Gateway

Provides read-only Gmail access via Gmail API v1. The OAuth scope is
``gmail.readonly``: nothing here can send, delete, label or mark mail read.
Uses httpx for async HTTP (consistent with rest of codebase).
Gracefully disabled when OAuth2 credentials are not configured.

Usage:
    client = get_gmail_client(http_client=_http)
    # Subject/sender/date/snippet only (the check_email / search_email tools):
    response = await client.list_messages(query="is:unread", max_results=10, include_body=False)
    # One message with its full body text (the read_email tool):
    response = await client.get_message(message_id)

Every subject, sender, snippet and body is written by whoever sent the mail.
Callers frame it as untrusted data (tool_handlers: the read_email markers).
"""

import base64
import codecs
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Dict, List, Optional, Set, Tuple

import httpx

from orchestrator.google_auth import GoogleAuth, GoogleTokenError, load_credentials

logger = logging.getLogger(__name__)

GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"

# Most body text kept from one message. read_email pages through it in
# chunks; the email-to-calendar job slices its own 1500.
MAX_BODY_CHARS = 50_000

# Gmail message ids are opaque url-safe strings (hex in practice). Anything
# else is refused before it goes into the request path, so a model-supplied
# id can't walk to another Gmail API endpoint ("../settings/...").
_MESSAGE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

# MIME trees deeper than this are malformed or hostile; stop walking.
_MAX_MIME_DEPTH = 20

# Most base64 read from one MIME part (~2 MB decoded; a multiple of 4 so the
# slice stays valid base64). Only MAX_BODY_CHARS of text is kept, and every
# step after this (decode, HTML parse) runs on the event loop, so a sender's
# 30 MB inline part must not reach them whole.
_MAX_PART_B64_CHARS = 2_800_000

# Text codecs a sender may not pick through the charset header: their
# pure-Python decoders are quadratic (punycode: 400 KB ~6 s) or they reject
# ordinary bytes outright (idna, undefined). Non-text codecs (base64, zlib,
# rot13...) are refused separately via CodecInfo._is_text_encoding.
_DENIED_CHARSETS = frozenset({"punycode", "idna", "undefined", "unicode-escape", "raw-unicode-escape"})

# Headers fetched for list views (format=metadata skips the body download).
_LIST_HEADERS = ["Subject", "From", "Date"]


def is_valid_message_id(message_id: str) -> bool:
    """True for a string shaped like a Gmail message id."""
    return isinstance(message_id, str) and _MESSAGE_ID_RE.fullmatch(message_id) is not None


# Tags whose contents are never body text (CSS, scripts, the <head>).
_HTML_SKIP_TAGS = frozenset({"script", "style", "head", "title", "noscript", "template", "svg"})
# Tags that start / end a paragraph (a blank line around them).
_HTML_PARAGRAPH_TAGS = frozenset(
    {"blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "ol", "p", "pre", "table", "ul"}
)
# Tags that start / end a line.
_HTML_LINE_TAGS = frozenset(
    {"address", "article", "aside", "br", "dd", "div", "dl", "dt", "footer", "header", "li", "section", "tr"}
)
# Break sentinels: nested blocks (<div><div><p>) emit several in a row, and
# a run collapses to ONE break — a paragraph gap if any of them was one.
_LINE_MARK = "\x00L"
_PARA_MARK = "\x00P"
# HTML whitespace is insignificant, so every run becomes one space BEFORE the
# break regex runs. Without that, _BREAK_RUN_RE rescans a long whitespace run
# from every start position: O(n^2), and a sender's 100K-newline email froze
# the event loop for ~10 s (measured 2026-12-01). With runs at most one char
# long, both passes are linear.
_WS_RUN_RE = re.compile(r"[ \t\r\n\f\v\xa0]+")
_BREAK_RUN_RE = re.compile(r"(?: ?\x00[LP])+ ?")
# Most decoded text (HTML or plain) handed to any further pass, all of which
# runs on the event loop: hostile markup costs up to ~1 s per MB in the HTML
# parser (a run of "<"), real marketing mail is 50-150 KB (Gmail itself clips
# at 102 KB), and only MAX_BODY_CHARS is kept.
_MAX_DECODED_CHARS = 500_000
# Invisible padding marketing mail puts in its preheader (soft hyphen,
# combining grapheme joiner, zero-width space/joiners, LRM/RLM, word joiner, BOM).
_INVISIBLE_RE = re.compile("[\u00ad\u034f\u200b-\u200f\u2060\ufeff]")


class _HTMLTextExtractor(HTMLParser):
    """Collect the visible text of an HTML body with line / paragraph breaks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self._skip_depth = 0

    def _break(self, tag: str) -> None:
        if tag in _HTML_PARAGRAPH_TAGS:
            self.parts.append(_PARA_MARK)
        elif tag in _HTML_LINE_TAGS:
            self.parts.append(_LINE_MARK)

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            # Browsers close <head> at <body>; HTML5 allows leaving it open, and
            # an open skip region would otherwise drop the whole body.
            self._skip_depth = 0
        elif tag in _HTML_SKIP_TAGS:
            self._skip_depth += 1
        elif tag in ("td", "th"):
            self.parts.append(" ")
        else:
            self._break(tag)

    def handle_startendtag(self, tag, attrs):
        # <br/>, <hr/>, <img/>: void, never opens a skipped region.
        self._break(tag)

    def handle_endtag(self, tag):
        if tag in _HTML_SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
        else:
            self._break(tag)

    def handle_data(self, data):
        if not self._skip_depth:
            self.parts.append(data.replace("\x00", ""))


def _collapse_breaks(text: str) -> str:
    def repl(m: re.Match) -> str:
        return "\n\n" if _PARA_MARK in m.group(0) else "\n"

    return _BREAK_RUN_RE.sub(repl, _WS_RUN_RE.sub(" ", text))


def _tidy_text(text: str) -> str:
    """Normalize line endings, drop invisible padding, collapse runs of
    spaces within a line and of blank lines between paragraphs."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    text = _INVISIBLE_RE.sub("", text)
    out: List[str] = []
    blank = False
    for raw in text.split("\n"):
        line = " ".join(raw.split())
        if line:
            out.append(line)
            blank = False
        elif out and not blank:
            out.append("")
            blank = True
    return "\n".join(out).strip()


def html_to_text(html: str) -> str:
    """Visible text of an HTML email: no CSS/scripts/comments, entities
    decoded, one line per block. Hidden elements (display:none) still come
    through — the text is untrusted either way."""
    html = html[:_MAX_DECODED_CHARS]
    parser = _HTMLTextExtractor()
    try:
        parser.feed(html)
        parser.close()
        text = _collapse_breaks("".join(parser.parts))
    except Exception as e:  # HTMLParser is lenient; this is a belt-and-braces fallback
        logger.warning(f"[GMAIL] HTML parse failed, stripping tags instead: {type(e).__name__}")
        # [^<>] keeps this linear on a run of "<" (the old [^>] was quadratic).
        text = _collapse_breaks(re.sub(r"<[^<>]*>", " ", html))
    return _tidy_text(text)


def _part_charset(part: dict) -> str:
    """Charset from a MIME part's Content-Type header when it names an
    ordinary text codec; utf-8 otherwise. The sender writes this header."""
    for h in part.get("headers") or []:
        if str(h.get("name", "")).lower() == "content-type":
            m = re.search(r'charset="?([A-Za-z0-9_.:-]+)"?', str(h.get("value", "")), re.IGNORECASE)
            if m:
                try:
                    info = codecs.lookup(m.group(1))
                except LookupError:
                    break
                if info.name == "ascii":
                    # Often mislabelled UTF-8, and utf-8 decodes real ASCII identically.
                    return "utf-8"
                if getattr(info, "_is_text_encoding", True) and info.name not in _DENIED_CHARSETS:
                    return info.name
                break
    return "utf-8"


def _decode_part(part: dict) -> str:
    data = (part.get("body") or {}).get("data") or ""
    if not data:
        return ""
    data = data[:_MAX_PART_B64_CHARS]
    try:
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except (ValueError, TypeError):
        return ""
    try:
        return raw.decode(_part_charset(part), errors="replace")
    except (LookupError, UnicodeError, ValueError, TypeError):
        # A codec that ignores errors="replace": read the bytes as utf-8.
        return raw.decode("utf-8", errors="replace")


def _gmail_error_message(response: httpx.Response) -> str:
    """Gmail's error.message from an error response, or ""."""
    try:
        err = response.json().get("error") or {}
        return str(err.get("message") or "") if isinstance(err, dict) else ""
    except Exception:
        return ""


def _is_attachment(part: dict) -> bool:
    if part.get("filename"):
        return True
    for h in part.get("headers") or []:
        if str(h.get("name", "")).lower() == "content-disposition":
            return str(h.get("value", "")).strip().lower().startswith("attachment")
    return False


@dataclass
class EmailMessage:
    """A single email message."""

    id: str
    thread_id: str
    subject: str
    sender: str
    date: datetime
    snippet: str
    labels: List[str] = field(default_factory=list)
    body_text: str = ""
    # True when the body was longer than what body_text holds (MAX_BODY_CHARS
    # or a raw / decoded size cap): the rest is only readable in Gmail.
    body_truncated: bool = False


@dataclass
class GmailResponse:
    """Response from a Gmail query."""

    success: bool
    messages: List[EmailMessage] = field(default_factory=list)
    total_estimate: int = 0
    error: Optional[str] = None
    not_found: bool = False
    # list_messages: messages Gmail listed whose details failed to load.
    failed: int = 0


class GoogleGmailClient:
    """
    Google Gmail API v1 client (read-only).

    Handles:
    - Listing and searching messages
    - Fetching message details with body text
    - Unread count
    - Graceful fallback when not configured
    """

    def __init__(self, http_client: Optional[httpx.AsyncClient] = None):
        self._http = http_client
        # Reads the saved token only: an expired one is refreshed per request,
        # off the event loop (google_auth.GoogleAuth.headers).
        self._auth = GoogleAuth(load_credentials())
        self.is_configured = self._auth.is_configured
        # Track announced email IDs to avoid duplicate TTS announcements
        self._announced_ids: Set[str] = set()
        if self.is_configured:
            logger.info("[GMAIL] Gmail client initialized")
        else:
            logger.info("[GMAIL] Gmail not configured — tools disabled")

    async def _get(self, path: str, params: dict = None) -> dict:
        """Make authenticated GET request to Gmail API."""
        url = f"{GMAIL_API}{path}"
        headers = await self._auth.headers()  # refresh: worker thread, bounded
        if self._http:
            resp = await self._http.get(url, headers=headers, params=params, timeout=15)
        else:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(url, headers=headers, params=params)
        resp.raise_for_status()
        return resp.json()

    def _extract_body(self, payload: dict) -> str:
        """Extract the readable body text from a Gmail message payload.

        Walks the MIME tree depth-first, skipping attachments, and takes the
        first text/plain part, unless it is a short stub ("view this email in
        your browser") and the text/html part says more; then the HTML part
        converted to visible text; failing both, any other inline text/* part
        (e.g. a bare text/calendar invite). Capped at MAX_BODY_CHARS.
        Parts are decoded only when needed, and decoded text is sliced to
        _MAX_DECODED_CHARS before any further pass: a sender controls every
        part, and all of this runs on the event loop.
        """
        return self._extract_body_info(payload)[0]

    def _extract_body_info(self, payload: dict) -> Tuple[str, bool]:
        """_extract_body plus whether any size cap cut the chosen text."""
        found: Dict[str, dict] = {}
        self._collect_text_parts(payload, found, depth=0)
        cut: Dict[str, bool] = {}

        def decoded(kind: str) -> str:
            if kind not in found:
                return ""
            raw_len = len((found[kind].get("body") or {}).get("data") or "")
            text = _decode_part(found[kind])
            cut[kind] = raw_len > _MAX_PART_B64_CHARS or len(text) > _MAX_DECODED_CHARS
            return text[:_MAX_DECODED_CHARS]

        def result(text: str, kind: str) -> Tuple[str, bool]:
            return text[:MAX_BODY_CHARS], cut.get(kind, False) or len(text) > MAX_BODY_CHARS

        plain = _tidy_text(decoded("plain"))
        if len(plain) >= 200:
            return result(plain, "plain")
        html = decoded("html")
        if html.strip():
            html_text = html_to_text(html)
            if len(html_text) > len(plain):
                return result(html_text, "html")
        if plain:
            # A short stub won, but a cut HTML part may have held the real body.
            text, truncated = result(plain, "plain")
            return text, truncated or cut.get("html", False)
        other = _tidy_text(decoded("other"))
        # Nothing readable survived: still say so if a cap cut any part.
        return other[:MAX_BODY_CHARS], any(cut.values()) or len(other) > MAX_BODY_CHARS

    def _collect_text_parts(self, part: dict, found: Dict[str, dict], depth: int) -> None:
        """Remember the first inline text/plain, text/html and other text/*
        part (undecoded), depth-first, skipping attachments."""
        if depth > _MAX_MIME_DEPTH or not isinstance(part, dict) or _is_attachment(part):
            return
        mime = str(part.get("mimeType") or "").lower()
        if (part.get("body") or {}).get("data"):
            if mime == "text/plain":
                key = "plain"
            elif mime == "text/html":
                key = "html"
            elif mime.startswith("text/"):
                key = "other"
            else:
                key = None
            if key and key not in found:
                found[key] = part
        for sub in part.get("parts") or []:
            self._collect_text_parts(sub, found, depth + 1)

    def _parse_message(self, data: dict) -> EmailMessage:
        """Parse a Gmail API message response into EmailMessage."""
        headers = {h["name"].lower(): h["value"] for h in data.get("payload", {}).get("headers", [])}

        # Parse date
        date_str = headers.get("date", "")
        try:
            date = parsedate_to_datetime(date_str)
        except Exception:
            date = datetime.now()

        body_text, body_truncated = self._extract_body_info(data.get("payload", {}))

        return EmailMessage(
            id=data.get("id", ""),
            thread_id=data.get("threadId", ""),
            subject=headers.get("subject", "(No subject)"),
            sender=headers.get("from", "Unknown"),
            date=date,
            snippet=data.get("snippet", ""),
            labels=data.get("labelIds", []),
            body_text=body_text,
            body_truncated=body_truncated,
        )

    async def list_messages(
        self, query: str = "", max_results: int = 10, label: str = "INBOX", include_body: bool = True
    ) -> GmailResponse:
        """
        List Gmail messages matching a query.

        Args:
            query: Gmail search query (e.g. "is:unread", "from:amazon")
            max_results: Maximum messages to return (default 10)
            label: Label filter (default "INBOX")
            include_body: Fetch each full message and fill body_text (the
                email-to-calendar job needs it). False fetches headers +
                snippet only, which is all the list tools show.

        Returns:
            GmailResponse with messages or error
        """
        if not self.is_configured:
            return GmailResponse(
                success=False,
                error="Gmail not configured. Run google_setup.py first.",
            )

        logger.info(f"[GMAIL] Listing messages: query {len(query or '')} chars, max={max_results}")

        try:
            params = {"maxResults": str(max_results)}
            if query:
                params["q"] = query
            if label:
                params["labelIds"] = label

            data = await self._get("/messages", params=params)

            message_stubs = data.get("messages", [])
            total_estimate = data.get("resultSizeEstimate", 0)

            if not message_stubs:
                return GmailResponse(success=True, total_estimate=0)

            if include_body:
                detail_params: dict = {"format": "full"}
            else:
                detail_params = {"format": "metadata", "metadataHeaders": _LIST_HEADERS}

            messages = []
            failed = 0
            token_error: Optional[GoogleTokenError] = None
            for i, stub in enumerate(message_stubs):
                try:
                    msg_data = await self._get(f"/messages/{stub['id']}", params=detail_params)
                    messages.append(self._parse_message(msg_data))
                except GoogleTokenError as e:
                    # The token expired mid-list and can't be renewed right now:
                    # every remaining fetch would wait on the same refresh again.
                    token_error = e
                    failed += len(message_stubs) - i
                    break
                except Exception as e:
                    failed += 1
                    logger.warning(f"[GMAIL] Failed to fetch message {stub['id']}: {type(e).__name__}")

            logger.info(
                f"[GMAIL] Found {len(messages)} messages, {failed} failed to load (est. {total_estimate} total)"
            )
            if failed and not messages and token_error is not None:
                return GmailResponse(success=False, error=str(token_error), failed=failed)  # fixed text
            if failed and not messages:
                # Every detail fetch failed: an error, never "your inbox is empty".
                return GmailResponse(
                    success=False, error=f"couldn't load any of the {failed} emails Gmail listed", failed=failed
                )
            return GmailResponse(success=True, messages=messages, total_estimate=total_estimate, failed=failed)

        except httpx.HTTPStatusError as e:
            logger.error(f"[GMAIL] API error: {e.response.status_code}")
            return GmailResponse(success=False, error=f"Gmail API error: {e.response.status_code}")
        except Exception as e:
            logger.error(f"[GMAIL] Error: {e}")
            return GmailResponse(success=False, error=str(e))

    async def get_message(self, message_id: str) -> GmailResponse:
        """Fetch a single message by ID, with its full body text."""
        if not self.is_configured:
            return GmailResponse(success=False, error="Gmail not configured.")
        if not is_valid_message_id(message_id):
            return GmailResponse(success=False, error="invalid message id", not_found=True)

        try:
            data = await self._get(f"/messages/{message_id}", params={"format": "full"})
            msg = self._parse_message(data)
            return GmailResponse(success=True, messages=[msg])
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            # Gmail: unknown id → 404 "Requested entity was not found.";
            # malformed id → 400 "Invalid id value" (checked 2026-12-01). Any
            # other 400 is a real error, not "it may have been deleted".
            if code == 404 or (code == 400 and _gmail_error_message(e.response) == "Invalid id value"):
                logger.info(f"[GMAIL] Message {message_id} not found (HTTP {code})")
                return GmailResponse(success=False, error=f"Gmail API error: {code}", not_found=True)
            logger.error(f"[GMAIL] Get message API error: {code}")
            return GmailResponse(success=False, error=f"Gmail API error: {code}")
        except GoogleTokenError as e:
            # Fixed text by design (google_auth), and already logged there.
            return GmailResponse(success=False, error=str(e))
        except Exception as e:
            logger.error(f"[GMAIL] Get message error: {type(e).__name__}")
            return GmailResponse(success=False, error=type(e).__name__)

    async def get_unread_count(self) -> int:
        """Get approximate count of unread messages in inbox."""
        if not self.is_configured:
            return 0
        try:
            data = await self._get(
                "/messages",
                params={"q": "is:unread", "labelIds": "INBOX", "maxResults": "1"},
            )
            return data.get("resultSizeEstimate", 0)
        except Exception:
            return 0


# Global client instance
_gmail_client: Optional[GoogleGmailClient] = None


def get_gmail_client(
    http_client: Optional[httpx.AsyncClient] = None,
) -> GoogleGmailClient:
    """Get or create the global Gmail client."""
    global _gmail_client
    if _gmail_client is None:
        _gmail_client = GoogleGmailClient(http_client=http_client)
    elif http_client and _gmail_client._http is None:
        _gmail_client._http = http_client
    return _gmail_client
