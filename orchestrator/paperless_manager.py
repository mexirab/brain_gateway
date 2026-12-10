"""
Paperless-ngx async upload client (F-012).

Thin bridge — hands files off to Paperless without mirroring any state
locally. `document_vault` remains the store for typed/pasted text notes;
this module is for files that belong in Paperless (scanned receipts,
PDFs, photos of documents).

Never raises: every entry point returns a dict so callers (REST route,
paperless_save tool) can handle failures uniformly. Fire-and-forget from
the caller's perspective; the response reports success + Paperless task_id.

Upload metadata: Paperless takes tag / correspondent / document-type IDs, so
`upload_file()` resolves the names it is given with GET lookups first; an
unknown name is dropped and reported (`not_applied`), never created.

Read side (paperless_search / paperless_read tools): `search_documents()`
and `get_document()` are GET-only — this module never edits or deletes in
Paperless. Document text is OCR output of the user's papers: callers must
treat it as untrusted data, and nothing here logs a query, title or content.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, Iterable, Optional

import httpx

from orchestrator.config import settings as _settings

logger = logging.getLogger(__name__)

# Per-tag length cap (bytes). Defensive against an LLM that emits a 10MB
# "tag" — keeps outbound body size sane and log lines readable.
_MAX_TAG_LEN = 256


def _default_tags_list() -> list[str]:
    """Parse PAPERLESS_DEFAULT_TAGS (comma-separated) once per call."""
    raw = _settings.paperless_default_tags or ""
    return [t.strip() for t in raw.split(",") if t.strip()]


def _sanitize_body(text: str, limit: int = 300) -> str:
    """Strip control chars (except tab/newline) and cap length.

    Reduces prompt-injection surface when the tool surfaces Paperless's
    error body verbatim into the LLM's context. Not a full defense —
    operator owns the Paperless server — but cheap hygiene.
    """
    if not text:
        return ""
    cleaned = "".join(ch for ch in text if ch in ("\t", "\n") or 0x20 <= ord(ch) < 0x7F)
    return cleaned[:limit]


# Paperless 2.x's post_document declares tags / correspondent / document_type
# as PrimaryKeyRelatedField: it takes IDs, and a name is a 400 ("Incorrect
# type. Expected pk value, received str."). Names (from the model, the upload
# form or PAPERLESS_DEFAULT_TAGS) are resolved with GET lookups on the same
# token. Unknown names are dropped and reported; this code never creates a
# tag, correspondent or type. A name is always looked up as a name, so a tag
# called "2026" never becomes tag id 2026, and a result row only counts when
# its name matches: django-filter silently ignores a filter it doesn't know,
# so a Paperless that stopped honouring name__iexact must not map every name
# to its first tag. Paperless filters these lists by object permission: a
# non-superuser only sees the ones it owns, that are shared with it, or that
# have no owner. Anything else comes back "unknown" here.
_MAX_UPLOAD_TAGS = 10
_MAX_REPORTED_OVER = 5  # over-limit tag names echoed back; the rest are only counted
_LOOKUP_PAGE = 5
# Whole lookup phase. _READ_TIMEOUT bounds each step (connect, read), not a
# request, and the upload POST only starts after this, so cancelling here
# can't leave a half-sent document.
_LOOKUP_DEADLINE_S = 12.0


def _clean_name(value: Any, limit: int = _MAX_TAG_LEN) -> Optional[str]:
    """Model / form value → stripped, capped text, or None. A non-string (a
    model that passes 3 or ["IRS"]) is looked up as its str(), never raised on
    and never sent as a raw id."""
    if value is None:
        return None
    text = (value if isinstance(value, str) else str(value)).strip()[:limit]
    return text or None


async def _lookup_id(client: httpx.AsyncClient, endpoint: str, name: str) -> tuple[Optional[int], str]:
    """Exact (case-insensitive) name → (id, outcome). outcome is "found",
    "unknown", or a content-free failure kind for the log: http_<status>
    (the exact code, so the runbook can tell a bad token, 401, from a missing
    View permission, 403) | bad_body | name_mismatch | an exception class
    name. Prefers an exact-case match when several owners have the same name.
    Never raises."""
    try:
        resp = await client.get(
            f"{_base_url()}/api/{endpoint}/", params={"name__iexact": name, "page_size": _LOOKUP_PAGE}
        )
        if resp.status_code != 200:
            return None, f"http_{int(resp.status_code)}"
        body = resp.json()
    except Exception as exc:  # noqa: BLE001 — class name only: str(exc) carries the URL, i.e. the name
        return None, type(exc).__name__
    results = body.get("results") if isinstance(body, dict) else None
    if not isinstance(results, list):
        return None, "bad_body"
    rows = [
        r
        for r in results
        if isinstance(r, dict) and _int_or_none(r.get("id")) is not None and isinstance(r.get("name"), str)
    ]
    if results and not rows:
        return None, "bad_body"
    if not rows:
        return None, "unknown"
    exact = [r for r in rows if r["name"] == name]
    folded = [r for r in rows if r["name"].casefold() == name.casefold()]
    match = (exact or folded or [None])[0]
    # Rows that don't carry the name mean the filter was ignored: a failure the
    # operator should see (WARNING), not "Paperless doesn't have it".
    return (match["id"], "found") if match else (None, "name_mismatch")


async def _resolve_upload_ids(
    tags: list[str], correspondent: Optional[str], document_type: Optional[str]
) -> tuple[list[int], Optional[int], Optional[int], list[dict[str, str]], list[str]]:
    """Names → IDs for post_document: (tag_ids, correspondent_id,
    document_type_id, not_applied, failure_kinds).

    `not_applied` lists {field, name, reason} with reason unknown |
    lookup_failed | too_many; only the first _MAX_REPORTED_OVER over-limit
    tags are named, the last of them carrying "more": "<count>".
    `failure_kinds` has one content-free kind per failed lookup, for the log.
    Never raises: anything unexpected marks every lookup failed."""
    wanted, over = tags[:_MAX_UPLOAD_TAGS], tags[_MAX_UPLOAD_TAGS:]
    lookups = [("tag", "tags", n) for n in wanted] + [
        (field, endpoint, name)
        for field, endpoint, name in (
            ("correspondent", "correspondents", correspondent),
            ("document_type", "document_types", document_type),
        )
        if name
    ]
    outcomes: list[tuple[Optional[int], str]] = []
    if lookups:
        try:
            async with _read_client() as client:
                outcomes = list(
                    await asyncio.wait_for(
                        asyncio.gather(*(_lookup_id(client, e, n) for _, e, n in lookups)),
                        timeout=_LOOKUP_DEADLINE_S,
                    )
                )
        except Exception as exc:  # noqa: BLE001 — TimeoutError included: upload without the fields
            outcomes = [(None, type(exc).__name__)] * len(lookups)

    from orchestrator.metrics import PAPERLESS_UPLOAD_NAMES_TOTAL, PAPERLESS_UPLOADS_WITH_NAMES_TOTAL

    not_applied: list[dict[str, str]] = []
    failures: list[str] = []
    tag_ids: list[int] = []
    single_ids: dict[str, int] = {}
    counts = {"applied": 0, "unknown": 0, "lookup_failed": 0}
    for (field, _, name), (obj_id, outcome) in zip(lookups, outcomes, strict=True):
        if obj_id is None:
            result = "unknown" if outcome == "unknown" else "lookup_failed"
            not_applied.append({"field": field, "name": name, "reason": result})
            if result == "lookup_failed":
                failures.append(outcome)
        else:
            result = "applied"
            if field != "tag":
                single_ids[field] = obj_id
            elif obj_id not in tag_ids:
                tag_ids.append(obj_id)
        counts[result] += 1
        PAPERLESS_UPLOAD_NAMES_TOTAL.labels(field=field, result=result).inc()
    if lookups:
        # Once per upload, so one upload of guessed names can't fire
        # PaperlessNamesNeverResolve on its own.
        if counts["applied"]:
            upload_result = "applied"
        elif counts["unknown"]:
            upload_result = "none_known"
        else:
            upload_result = "lookup_failed"
        PAPERLESS_UPLOADS_WITH_NAMES_TOTAL.labels(result=upload_result).inc()

    too_many = [{"field": "tag", "name": n, "reason": "too_many"} for n in over[:_MAX_REPORTED_OVER]]
    if len(over) > _MAX_REPORTED_OVER:
        too_many[-1]["more"] = str(len(over) - _MAX_REPORTED_OVER)
    not_applied.extend(too_many)
    if over:
        PAPERLESS_UPLOAD_NAMES_TOTAL.labels(field="tag", result="too_many").inc(len(over))
    return tag_ids, single_ids.get("correspondent"), single_ids.get("document_type"), not_applied, failures


async def upload_file(
    content: bytes,
    filename: str,
    title: Optional[str] = None,
    correspondent: Optional[str] = None,
    document_type: Optional[str] = None,
    tags: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Push a file to Paperless-ngx for ingestion.

    Paperless's POST /api/documents/post_document/ accepts multipart
    form-data with the file plus optional title and correspondent /
    document_type / repeated `tags` given as IDs. This function takes NAMES
    and resolves them first (`_resolve_upload_ids`): at most
    _MAX_UPLOAD_TAGS tags, unknown names dropped. A successful result adds
    `not_applied` ({field, name, reason} dicts) when any name was dropped.

    Returns one of:
      {"success": True, "task_id": "...", "latency_ms": ...}
      {"success": False, "skipped": True, "reason": "disabled|missing_*"}
      {"success": False, "status_code": int, "body": "..."}
      {"success": False, "error": "TypeName"}  (class only, never the message)

    Never raises. Every exit path increments PAPERLESS_UPLOAD_TOTAL exactly
    once — the invariant that makes Grafana honest. The `reason` label
    distinguishes failure modes (see metrics docstring).
    """
    from orchestrator.metrics import (
        PAPERLESS_UPLOAD_LATENCY,
        PAPERLESS_UPLOAD_TOTAL,
    )

    if not _settings.paperless_enabled:
        PAPERLESS_UPLOAD_TOTAL.labels(result="skipped", reason="disabled").inc()
        return {"success": False, "skipped": True, "reason": "disabled"}

    if not _settings.paperless_url:
        PAPERLESS_UPLOAD_TOTAL.labels(result="skipped", reason="missing_url").inc()
        return {"success": False, "skipped": True, "reason": "missing_url"}
    if not _settings.paperless_api_token:
        PAPERLESS_UPLOAD_TOTAL.labels(result="skipped", reason="missing_token").inc()
        return {"success": False, "skipped": True, "reason": "missing_token"}

    # Env-configured defaults first (operator policy: the model's tags must
    # not push them past the cap), then tool-supplied tags. Dedup is
    # case-insensitive like the lookup; each tag is capped so a rogue 10MB
    # "tag" string can't bloat the lookups or blow out logs.
    merged_tags: list[str] = []
    seen: set[str] = set()
    raw_tags = [] if tags is None else list(tags) if isinstance(tags, (list, tuple, set)) else [tags]
    for t in _default_tags_list() + raw_tags:
        capped = _clean_name(t)
        if not capped or capped.casefold() in seen:
            continue
        merged_tags.append(capped)
        seen.add(capped.casefold())

    tag_ids, correspondent_id, document_type_id, not_applied, failures = await _resolve_upload_ids(
        merged_tags, _clean_name(correspondent), _clean_name(document_type)
    )
    if not_applied:
        reasons = [n["reason"] for n in not_applied]
        over = sum(1 + int(n.get("more", 0)) for n in not_applied if n["reason"] == "too_many")
        kinds = ", ".join(f"{k}={failures.count(k)}" for k in sorted(set(failures)))
        # Counts and failure kinds only: the names are the user's words (log-safe rule).
        logger.log(
            logging.WARNING if failures else logging.INFO,
            "[PAPERLESS] tag/correspondent/type names not applied: %d unknown, %d lookup failed%s, %d over limit",
            reasons.count("unknown"),
            len(failures),
            f" ({kinds})" if kinds else "",
            over,
        )

    # Paperless accepts the file under the field name `document`.
    files = {"document": (filename, content, "application/octet-stream")}
    # Use dict[str, str | list[str]] (not list[tuple]) — on httpx 0.28+ the
    # list-of-tuples form produces an IteratorByteStream which AsyncClient
    # refuses at send time ("Attempted to send an sync request with an
    # AsyncClient instance"). Dict with list values for repeated keys
    # produces the correct MultipartStream.
    data: dict[str, str | list[str]] = {}
    title_text = _clean_name(title)
    if title_text:
        data["title"] = title_text
    if correspondent_id is not None:
        data["correspondent"] = str(correspondent_id)
    if document_type_id is not None:
        data["document_type"] = str(document_type_id)
    if tag_ids:
        data["tags"] = [str(t) for t in tag_ids]

    url = f"{_settings.paperless_url.rstrip('/')}/api/documents/post_document/"
    headers = {"Authorization": f"Token {_settings.paperless_api_token}"}
    timeout = _settings.paperless_upload_timeout_seconds

    t0 = time.time()
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, headers=headers, files=files, data=data)
        latency = time.time() - t0
        PAPERLESS_UPLOAD_LATENCY.observe(latency)

        if 200 <= resp.status_code < 300:
            # Paperless returns a task id string (UUID) that the user can
            # poll at /api/tasks/{id}/ for status; we don't block on it.
            # Older versions return `"uuid-string"`; some return
            # `{"id": "uuid-string"}`. Handle both.
            try:
                body_json = resp.json()
            except Exception:
                body_json = resp.text
            if isinstance(body_json, str):
                task_id = body_json
            elif isinstance(body_json, dict):
                task_id = body_json.get("task_id") or body_json.get("id") or resp.text[:60]
            else:
                task_id = resp.text[:60]
            logger.info(f"[PAPERLESS] Uploaded ({len(content)} bytes) task={task_id}")
            PAPERLESS_UPLOAD_TOTAL.labels(result="ok", reason="ok").inc()
            ok: Dict[str, Any] = {
                "success": True,
                "task_id": str(task_id),
                "latency_ms": int(latency * 1000),
            }
            if not_applied:
                ok["not_applied"] = not_applied
            return ok

        # Non-2xx: log sanitized body (no token, no file content)
        body_snippet = _sanitize_body(resp.text)
        reason = "http_4xx" if 400 <= resp.status_code < 500 else "http_5xx"
        logger.warning(f"[PAPERLESS] Upload returned {resp.status_code}: {body_snippet}")
        PAPERLESS_UPLOAD_TOTAL.labels(result="fail", reason=reason).inc()
        return {
            "success": False,
            "status_code": resp.status_code,
            "body": body_snippet,
        }
    # Class names only, never str(e): a malformed PAPERLESS_API_TOKEN (stray
    # space or newline) makes httpx raise "Illegal header value b'Token <the
    # whole token> '", and this text reaches Loki, check_system and the model.
    except httpx.TimeoutException as e:
        PAPERLESS_UPLOAD_TOTAL.labels(result="fail", reason="timeout").inc()
        logger.error("[PAPERLESS] Upload timed out: %s", type(e).__name__)
        return {"success": False, "error": type(e).__name__}
    except httpx.ConnectError as e:
        PAPERLESS_UPLOAD_TOTAL.labels(result="fail", reason="connect_error").inc()
        logger.error("[PAPERLESS] Upload connect failed: %s", type(e).__name__)
        return {"success": False, "error": type(e).__name__}
    except Exception as e:
        PAPERLESS_UPLOAD_TOTAL.labels(result="fail", reason="other").inc()
        logger.error("[PAPERLESS] Upload failed: %s", type(e).__name__)
        return {"success": False, "error": type(e).__name__}


# -- Read side (paperless_search / paperless_read) ---------------------------

# Max OCR characters returned per paperless_read call. The unified loop caps a
# tool result at 8000 chars; leave room for the header + framing lines.
READ_CHUNK_CHARS = 6000
_MAX_SEARCH_RESULTS = 10
_MAX_QUERY_LEN = 300
_MAX_TAGS = 8
_LIST_FIELDS = "id,title,created,correspondent,document_type,tags"
# Interactive chat waits on these: fail fast when Paperless is down rather
# than reuse the 30 s upload timeout (up to 4 calls per tool call).
_READ_TIMEOUT = httpx.Timeout(10.0, connect=3.0)


def _read_skip_reason() -> Optional[str]:
    if not _settings.paperless_enabled:
        return "disabled"
    if not _settings.paperless_url:
        return "missing_url"
    if not _settings.paperless_api_token:
        return "missing_token"
    return None


def _base_url() -> str:
    return _settings.paperless_url.rstrip("/")


def _auth_headers() -> dict[str, str]:
    return {"Authorization": f"Token {_settings.paperless_api_token}", "Accept": "application/json"}


def _read_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=_READ_TIMEOUT, headers=_auth_headers())


def _status_reason(code: int) -> str:
    if 400 <= code < 500:
        return "http_4xx"
    if code >= 500:
        return "http_5xx"
    return "http_other"  # e.g. a 3xx redirect to a login page — httpx doesn't follow it


def _short_date(value: Any) -> str:
    # Paperless `created` is "2026-03-01" (2.x) or a full ISO datetime (1.x).
    return str(value)[:10] if value else ""


def _int_or_none(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def _resolve_names(client: httpx.AsyncClient, endpoint: str, ids: set[int]) -> dict[int, str]:
    """Map tag/correspondent/document-type ids → names. Best effort: a failed
    lookup just leaves ids unnamed rather than failing the whole read."""
    if not ids:
        return {}
    try:
        resp = await client.get(
            f"{_base_url()}/api/{endpoint}/",
            params={"id__in": ",".join(str(i) for i in sorted(ids)), "page_size": len(ids)},
        )
        body = resp.json() if resp.status_code == 200 else {}
        results = body.get("results") if isinstance(body, dict) else None
        return {
            r["id"]: str(r.get("name", ""))[:100]
            for r in results or []
            if isinstance(r, dict) and isinstance(r.get("id"), int)
        }
    except Exception:  # noqa: BLE001 — best effort by design
        return {}


async def _describe(client: httpx.AsyncClient, docs: list[dict]) -> list[dict]:
    """Replace correspondent/document_type/tag ids with their names."""
    tag_ids: set[int] = set()
    corr_ids: set[int] = set()
    type_ids: set[int] = set()
    for d in docs:
        tags = d.get("tags") if isinstance(d.get("tags"), list) else []
        tag_ids.update(t for t in tags if _int_or_none(t) is not None)
        if _int_or_none(d.get("correspondent")) is not None:
            corr_ids.add(d["correspondent"])
        if _int_or_none(d.get("document_type")) is not None:
            type_ids.add(d["document_type"])
    tags_by_id, corrs, types = await asyncio.gather(
        _resolve_names(client, "tags", tag_ids),
        _resolve_names(client, "correspondents", corr_ids),
        _resolve_names(client, "document_types", type_ids),
    )
    out = []
    for d in docs:
        doc_tags = d.get("tags") if isinstance(d.get("tags"), list) else []
        out.append(
            {
                "id": _int_or_none(d.get("id")),
                "title": str(d.get("title") or "")[:200],
                "created": _short_date(d.get("created")),
                "correspondent": corrs.get(_int_or_none(d.get("correspondent")), ""),
                "document_type": types.get(_int_or_none(d.get("document_type")), ""),
                "tags": [tags_by_id[t] for t in doc_tags if _int_or_none(t) in tags_by_id][:_MAX_TAGS],
            }
        )
    return out


def _failure(op: str, reason: str, exc: Optional[Exception] = None) -> Dict[str, Any]:
    from orchestrator.metrics import PAPERLESS_READ_TOTAL

    PAPERLESS_READ_TOTAL.labels(op=op, result=reason).inc()
    # Type name only: an httpx error string carries the request URL, and a
    # search URL carries the user's query.
    logger.warning("[PAPERLESS] %s failed: %s", op, type(exc).__name__ if exc else reason)
    return {"success": False, "error": reason}


def _exc_reason(exc: Exception) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.ConnectError):
        return "connect_error"
    return "other"


async def search_documents(query: str, limit: int = 5) -> Dict[str, Any]:
    """Full-text search of the Paperless archive (title + OCR content).

    Returns {"success": True, "count": total_matches, "results": [{id, title,
    created, correspondent, document_type, tags}]} or {"success": False,
    "skipped"|"status_code"|"error": ...}. Never raises; every exit path bumps
    PAPERLESS_READ_TOTAL{op="search"} exactly once.
    """
    from orchestrator.metrics import PAPERLESS_READ_TOTAL

    skip = _read_skip_reason()
    if skip:
        PAPERLESS_READ_TOTAL.labels(op="search", result=skip).inc()
        return {"success": False, "skipped": True, "reason": skip}

    try:
        query = str(query or "").strip()[:_MAX_QUERY_LEN]
        limit = max(1, min(int(limit or 5), _MAX_SEARCH_RESULTS))
        params = {"query": query, "page_size": limit, "fields": _LIST_FIELDS}
        async with _read_client() as client:
            resp = await client.get(f"{_base_url()}/api/documents/", params=params)
            if resp.status_code != 200:
                PAPERLESS_READ_TOTAL.labels(op="search", result=_status_reason(resp.status_code)).inc()
                logger.warning("[PAPERLESS] search returned HTTP %s", resp.status_code)
                return {"success": False, "status_code": resp.status_code}
            body = resp.json()
            if not isinstance(body, dict) or not isinstance(body.get("results", []), list):
                return _failure("search", "bad_body")
            docs = [d for d in body.get("results", []) if isinstance(d, dict)][:limit]
            results = await _describe(client, docs)
        count = body.get("count")
        count = count if _int_or_none(count) is not None else len(results)
    except Exception as exc:  # noqa: BLE001 — never raises; metric must fire once
        return _failure("search", _exc_reason(exc), exc)

    PAPERLESS_READ_TOTAL.labels(op="search", result="ok").inc()
    logger.info("[PAPERLESS] search ok (%d of %d matches)", len(results), count)
    return {"success": True, "count": count, "results": results}


async def get_document(doc_id: int, offset: int = 0) -> Dict[str, Any]:
    """Fetch one document's metadata + a READ_CHUNK_CHARS slice of its OCR text.

    Returns {"success": True, "document": {..., "content": slice,
    "content_length": n, "offset": o, "next_offset": int|None}}, or
    {"success": False, "not_found": True} / "skipped" / "status_code" / "error".
    Never raises; bumps PAPERLESS_READ_TOTAL{op="get"} exactly once.
    """
    from orchestrator.metrics import PAPERLESS_READ_TOTAL

    skip = _read_skip_reason()
    if skip:
        PAPERLESS_READ_TOTAL.labels(op="get", result=skip).inc()
        return {"success": False, "skipped": True, "reason": skip}

    try:
        doc_id = int(doc_id)
        async with _read_client() as client:
            resp = await client.get(f"{_base_url()}/api/documents/{doc_id}/")
            if resp.status_code == 404:
                PAPERLESS_READ_TOTAL.labels(op="get", result="not_found").inc()
                return {"success": False, "not_found": True}
            if resp.status_code != 200:
                PAPERLESS_READ_TOTAL.labels(op="get", result=_status_reason(resp.status_code)).inc()
                logger.warning("[PAPERLESS] get returned HTTP %s", resp.status_code)
                return {"success": False, "status_code": resp.status_code}
            raw = resp.json()
            if not isinstance(raw, dict):
                return _failure("get", "bad_body")
            (doc,) = await _describe(client, [raw])
        content = str(raw.get("content") or "")
        offset = max(0, min(int(offset or 0), len(content)))
    except Exception as exc:  # noqa: BLE001 — never raises; metric must fire once
        return _failure("get", _exc_reason(exc), exc)

    end = offset + READ_CHUNK_CHARS
    doc.update(
        {
            "content": content[offset:end],
            "content_length": len(content),
            "offset": offset,
            "next_offset": end if end < len(content) else None,
        }
    )
    PAPERLESS_READ_TOTAL.labels(op="get", result="ok").inc()
    logger.info("[PAPERLESS] get ok (%d chars of %d)", len(doc["content"]), len(content))
    return {"success": True, "document": doc}
