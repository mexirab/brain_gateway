"""
Paperless upload sends tag / correspondent / document-type IDs, not names.

Paperless 2.x's post_document declares all three as PrimaryKeyRelatedField:
a name is a 400 ("Incorrect type. Expected pk value, received str."), so
before this fix every paperless_save with a tag failed. upload_file now
resolves each name with a read-only lookup (name__iexact), drops unknown
names (never creates them) and reports what it couldn't apply.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from httpx import Response
from prometheus_client import Counter

from orchestrator.metrics import (
    PAPERLESS_UPLOAD_NAMES_TOTAL,
    PAPERLESS_UPLOAD_TOTAL,
    PAPERLESS_UPLOADS_WITH_NAMES_TOTAL,
)
from orchestrator.paperless_manager import _MAX_UPLOAD_TAGS, upload_file
from orchestrator.tests._helpers import metric_value
from orchestrator.tests.fixtures_memory import PAPERLESS_BASE
from orchestrator.tool_handlers import _reg_paperless_save

UPLOAD_PATH = "/api/documents/post_document/"

# Fixture data: invented names only (public repo).
TAG_IDS = {"insurance": 7, "car": 9, "2026": 12}
CORR_IDS = {"acme mutual": 3}
TYPE_IDS = {"policy": 5}


def _lookup(ids: dict[str, int]):
    """respx side effect: answer GET /api/<x>/?name__iexact=<n> from `ids` (case-insensitive)."""

    def handler(request: httpx.Request) -> Response:
        name = request.url.params.get("name__iexact", "")
        hit = ids.get(name.lower())
        results = [{"id": hit, "name": name}] if hit is not None else []
        return Response(200, json={"count": len(results), "results": results})

    return handler


def _mock_lookups(mock, tags=TAG_IDS, corrs=CORR_IDS, types=TYPE_IDS):
    return (
        mock.get("/api/tags/").mock(side_effect=_lookup(tags)),
        mock.get("/api/correspondents/").mock(side_effect=_lookup(corrs)),
        mock.get("/api/document_types/").mock(side_effect=_lookup(types)),
    )


def _field_values(request: httpx.Request, field: str) -> list[str]:
    """Values of a multipart form field in the upload body."""
    body = request.content.decode("utf-8", errors="replace")
    marker = f'name="{field}"\r\n\r\n'
    out = []
    for part in body.split(marker)[1:]:
        out.append(part.split("\r\n", 1)[0])
    return out


def _looked_up(route) -> list[str]:
    return [c.request.url.params.get("name__iexact") for c in route.calls]


class TestNamesBecomeIds:
    async def test_tags_correspondent_and_type_sent_as_ids(self, memory_paperless_on):
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            _mock_lookups(mock)
            post = mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="task-1"))
            result = await upload_file(
                b"x",
                "a.pdf",
                title="Renewal",
                correspondent="Acme Mutual",
                document_type="Policy",
                tags=["insurance", "car"],
            )
        req = post.calls[0].request
        assert _field_values(req, "tags") == ["7", "9"]
        assert _field_values(req, "correspondent") == ["3"]
        assert _field_values(req, "document_type") == ["5"]
        assert _field_values(req, "title") == ["Renewal"]  # title stays text
        body = req.content.decode("utf-8", errors="replace")
        assert "insurance" not in body and "Acme Mutual" not in body and "Policy" not in body
        assert result["success"] is True and "not_applied" not in result

    async def test_lookup_uses_exact_name_filter_and_token(self, memory_paperless_on):
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            tags, _, _ = _mock_lookups(mock)
            mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            await upload_file(b"x", "a.pdf", tags=["  insurance "])
        req = tags.calls[0].request
        assert req.method == "GET"
        assert req.url.params["name__iexact"] == "insurance"  # stripped
        assert req.headers["Authorization"].startswith("Token ")

    async def test_numeric_looking_name_is_looked_up_never_sent_raw(self, memory_paperless_on):
        """A tag called "2026" must not be taken as tag id 2026."""
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            tags, _, _ = _mock_lookups(mock)
            post = mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            await upload_file(b"x", "a.pdf", tags=["2026"])
        assert _looked_up(tags) == ["2026"]
        assert _field_values(post.calls[0].request, "tags") == ["12"]

    async def test_names_resolving_to_the_same_id_are_sent_once(self, memory_paperless_on):
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            _mock_lookups(mock)
            post = mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            await upload_file(b"x", "a.pdf", tags=["Insurance", "insurance"])
        assert _field_values(post.calls[0].request, "tags") == ["7"]

    async def test_env_default_tags_are_resolved_too(self, memory_paperless_on, monkeypatch):
        monkeypatch.setattr(memory_paperless_on, "paperless_default_tags", "car", raising=False)
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            tags, _, _ = _mock_lookups(mock)
            post = mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            await upload_file(b"x", "a.pdf", tags=["insurance"])
        assert _looked_up(tags) == ["car", "insurance"]  # defaults first
        assert _field_values(post.calls[0].request, "tags") == ["9", "7"]

    async def test_defaults_survive_the_cap(self, memory_paperless_on, monkeypatch):
        """Ten model tags must not push the operator's default tag out."""
        monkeypatch.setattr(memory_paperless_on, "paperless_default_tags", "car", raising=False)
        names = [f"t{i}" for i in range(_MAX_UPLOAD_TAGS)]
        ids = {n: i for i, n in enumerate(names, start=100)} | {"car": 9}
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            _mock_lookups(mock, tags=ids)
            post = mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            result = await upload_file(b"x", "a.pdf", tags=names)
        assert _field_values(post.calls[0].request, "tags")[0] == "9"
        assert result["not_applied"] == [{"field": "tag", "name": names[-1], "reason": "too_many"}]

    async def test_case_variants_take_one_lookup(self, memory_paperless_on):
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            tags, _, _ = _mock_lookups(mock)
            mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            await upload_file(b"x", "a.pdf", tags=["Insurance", "insurance", "INSURANCE"])
        assert _looked_up(tags) == ["Insurance"]

    @pytest.mark.parametrize(
        "kwargs,field,looked_up_as",
        [
            pytest.param({"correspondent": 3}, "correspondent", "3", id="int-correspondent"),
            pytest.param({"document_type": ["Policy"]}, "document_type", "['Policy']", id="list-type"),
        ],
    )
    async def test_non_string_names_are_looked_up_not_raised(self, memory_paperless_on, kwargs, field, looked_up_as):
        """A model that passes a number or a list must not crash the upload (it did on this branch once)."""
        before = metric_value(PAPERLESS_UPLOAD_TOTAL, result="ok", reason="ok")
        endpoint = {"correspondent": "/api/correspondents/", "document_type": "/api/document_types/"}[field]
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            route = mock.get(endpoint).mock(side_effect=_lookup({}))
            post = mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            result = await upload_file(b"x", "a.pdf", **kwargs)
        assert route.calls[0].request.url.params["name__iexact"] == looked_up_as
        assert _field_values(post.calls[0].request, field) == []
        assert result["success"] is True
        assert metric_value(PAPERLESS_UPLOAD_TOTAL, result="ok", reason="ok") == before + 1

    async def test_non_string_title_is_sent_as_text(self, memory_paperless_on):
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            post = mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            result = await upload_file(b"x", "a.pdf", title=2026)
        assert _field_values(post.calls[0].request, "title") == ["2026"]
        assert result["success"] is True

    async def test_exact_case_match_preferred_over_another_owner(self, memory_paperless_on):
        rows = {"results": [{"id": 1, "name": "tax"}, {"id": 2, "name": "Tax"}]}
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            mock.get("/api/tags/").mock(return_value=Response(200, json=rows))
            post = mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            await upload_file(b"x", "a.pdf", tags=["Tax"])
        assert _field_values(post.calls[0].request, "tags") == ["2"]

    async def test_no_names_means_no_lookups(self, memory_paperless_on):
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            tags, corrs, types = _mock_lookups(mock)
            mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            result = await upload_file(b"x", "a.pdf", title="Only a title")
        assert not tags.called and not corrs.called and not types.called
        assert result["success"] is True


class TestNamesNotApplied:
    async def test_unknown_names_dropped_and_reported(self, memory_paperless_on):
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            _mock_lookups(mock)
            post = mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            result = await upload_file(
                b"x", "a.pdf", correspondent="Nobody", document_type="Nope", tags=["insurance", "no-such-tag"]
            )
        req = post.calls[0].request
        assert _field_values(req, "tags") == ["7"]
        assert _field_values(req, "correspondent") == [] and _field_values(req, "document_type") == []
        assert result["success"] is True
        assert result["not_applied"] == [
            {"field": "tag", "name": "no-such-tag", "reason": "unknown"},
            {"field": "correspondent", "name": "Nobody", "reason": "unknown"},
            {"field": "document_type", "name": "Nope", "reason": "unknown"},
        ]

    @pytest.mark.parametrize(
        "lookup",
        [
            pytest.param({"return_value": Response(403, json={"detail": "no"})}, id="403"),
            pytest.param({"return_value": Response(200, text="<html>login</html>")}, id="not-json"),
            pytest.param({"return_value": Response(200, json={"unexpected": True})}, id="bad-shape"),
            pytest.param({"side_effect": httpx.ConnectError("down")}, id="connect-error"),
        ],
    )
    async def test_failed_lookup_still_uploads_without_the_tag(self, memory_paperless_on, lookup):
        before = metric_value(PAPERLESS_UPLOAD_TOTAL, result="ok", reason="ok")
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            mock.get("/api/tags/").mock(**lookup)
            post = mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            result = await upload_file(b"x", "a.pdf", tags=["insurance"])
        assert _field_values(post.calls[0].request, "tags") == []
        assert result["success"] is True
        assert result["not_applied"] == [{"field": "tag", "name": "insurance", "reason": "lookup_failed"}]
        # The upload metric still counts exactly one outcome.
        assert metric_value(PAPERLESS_UPLOAD_TOTAL, result="ok", reason="ok") == before + 1

    async def test_row_with_another_name_is_not_accepted(self, memory_paperless_on):
        """A Paperless that ignores name__iexact (django-filter drops unknown
        filters) returns its first tag: that must not be applied."""
        unfiltered = {"results": [{"id": 1, "name": "medical"}]}
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            mock.get("/api/tags/").mock(return_value=Response(200, json=unfiltered))
            post = mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            result = await upload_file(b"x", "a.pdf", tags=["insurance"])
        assert _field_values(post.calls[0].request, "tags") == []
        # A broken filter is a failure the operator should see, not "unknown".
        assert result["not_applied"] == [{"field": "tag", "name": "insurance", "reason": "lookup_failed"}]

    @pytest.mark.parametrize("tags", [5, True, "insurance"], ids=["int", "bool", "bare-string"])
    async def test_non_list_tags_never_raise(self, memory_paperless_on, tags):
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            lookups = mock.get("/api/tags/").mock(side_effect=_lookup(TAG_IDS))
            mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            result = await upload_file(b"x", "a.pdf", tags=tags)
        assert result["success"] is True
        assert [c.request.url.params["name__iexact"] for c in lookups.calls] == [str(tags)]

    async def test_malformed_rows_are_a_failed_lookup_not_unknown(self, memory_paperless_on):
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            mock.get("/api/tags/").mock(
                return_value=Response(200, json={"results": [{"id": "7", "name": "insurance"}]})
            )
            mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            result = await upload_file(b"x", "a.pdf", tags=["insurance"])
        assert result["not_applied"][0]["reason"] == "lookup_failed"

    async def test_hung_lookups_hit_the_deadline_and_upload_goes_ahead(self, memory_paperless_on, monkeypatch):
        import asyncio

        from orchestrator import paperless_manager

        monkeypatch.setattr(paperless_manager, "_LOOKUP_DEADLINE_S", 0.05)

        async def hang(request):
            await asyncio.sleep(5)
            return Response(200, json={"results": []})

        before = _names("tag", "lookup_failed")
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            mock.get("/api/tags/").mock(side_effect=hang)
            post = mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            result = await upload_file(b"x", "a.pdf", tags=["insurance", "car"])
        assert post.called
        assert [n["reason"] for n in result["not_applied"]] == ["lookup_failed", "lookup_failed"]
        assert _names("tag", "lookup_failed") == before + 2

    async def test_client_setup_failure_marks_every_lookup_failed(self, memory_paperless_on, monkeypatch):
        from orchestrator import paperless_manager

        def broken():
            raise RuntimeError("no client")

        monkeypatch.setattr(paperless_manager, "_read_client", broken)
        before_tag, before_corr = _names("tag", "lookup_failed"), _names("correspondent", "lookup_failed")
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            post = mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            result = await upload_file(b"x", "a.pdf", correspondent="Acme Mutual", tags=["insurance"])
        assert post.called and result["success"] is True
        assert {n["reason"] for n in result["not_applied"]} == {"lookup_failed"}
        assert _names("tag", "lookup_failed") == before_tag + 1
        assert _names("correspondent", "lookup_failed") == before_corr + 1

    async def test_failure_kind_is_logged_without_names(self, memory_paperless_on, caplog):
        caplog.set_level(logging.INFO, logger="orchestrator.paperless_manager")
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            mock.get("/api/tags/").mock(return_value=Response(403, json={"detail": "no"}))
            mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            await upload_file(b"x", "a.pdf", tags=["insurance"])
        # The exact code: the runbook tells a bad token (401) from a missing
        # View permission (403) by it.
        assert "http_403=1" in caplog.text
        assert "insurance" not in caplog.text

    async def test_over_limit_report_is_capped(self, memory_paperless_on):
        from orchestrator.paperless_manager import _MAX_REPORTED_OVER

        names = [f"t{i}" for i in range(_MAX_UPLOAD_TAGS + _MAX_REPORTED_OVER + 7)]
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            _mock_lookups(mock, tags={n: i for i, n in enumerate(names, start=100)})
            mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            result = await upload_file(b"x", "a.pdf", tags=names)
        over = [n for n in result["not_applied"] if n["reason"] == "too_many"]
        assert len(over) == _MAX_REPORTED_OVER
        assert over[-1]["more"] == "7"

    async def test_tags_over_the_cap_are_not_looked_up(self, memory_paperless_on):
        names = [f"t{i}" for i in range(_MAX_UPLOAD_TAGS + 2)]
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            tags, _, _ = _mock_lookups(mock, tags={n: i for i, n in enumerate(names, start=100)})
            post = mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            result = await upload_file(b"x", "a.pdf", tags=names)
        assert len(tags.calls) == _MAX_UPLOAD_TAGS
        assert len(_field_values(post.calls[0].request, "tags")) == _MAX_UPLOAD_TAGS
        assert result["not_applied"] == [{"field": "tag", "name": n, "reason": "too_many"} for n in names[-2:]]

    async def test_names_never_logged(self, memory_paperless_on, caplog):
        """The lookup URL carries the name; production holds httpx at WARNING
        (log_config.quiet_url_logging_libs), so nothing may log it here either."""
        from orchestrator.log_config import quiet_url_logging_libs

        caplog.set_level(logging.DEBUG)
        quiet_url_logging_libs()
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            mock.get("/api/tags/").mock(side_effect=httpx.ConnectError("down"))
            mock.get("/api/correspondents/").mock(side_effect=_lookup({}))
            mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            await upload_file(b"x", "a.pdf", correspondent="Secret Clinic", tags=["private-tag"])
        for leak in ("Secret Clinic", "Secret%20Clinic", "Secret+Clinic", "private-tag"):
            assert leak not in caplog.text
        assert "not applied" in caplog.text  # the count line was written


class TestCallersReportNotApplied:
    async def test_tool_reply_names_what_was_not_applied(self, memory_paperless_on, tmp_path, monkeypatch):
        monkeypatch.setattr(memory_paperless_on, "paperless_inbox_path", str(tmp_path), raising=False)
        (tmp_path / "scan.pdf").write_bytes(b"%PDF")
        result = {
            "success": True,
            "task_id": "t-1",
            "latency_ms": 5,
            "not_applied": [
                {"field": "tag", "name": "no-such-tag", "reason": "unknown"},
                {"field": "correspondent", "name": "Acme", "reason": "lookup_failed"},
            ],
        }
        with patch("orchestrator.paperless_manager.upload_file", new=AsyncMock(return_value=result)):
            reply = await _reg_paperless_save({"filename": "scan.pdf", "tags": ["no-such-tag"]})
        assert "Queued 'scan.pdf'" in reply
        assert "no-such-tag" in reply and "Acme" in reply
        assert "doesn't have" in reply and "couldn't check" in reply

    def test_tool_note_counts_the_rest_of_the_over_limit_tags(self):
        from orchestrator.tool_handlers import _paperless_not_applied_note

        note = _paperless_not_applied_note(
            [{"field": "tag", "name": "t14", "reason": "too_many", "more": "7"}, {"field": "x", "reason": "bogus"}]
        )
        assert note == " Not applied (over the tag limit): tag 't14' and 7 more."

    def test_schema_states_the_real_tag_cap(self):
        from orchestrator.tool_definitions import STATIC_TOOLS

        schema = next(t for t in STATIC_TOOLS if t["function"]["name"] == "paperless_save")
        desc = schema["function"]["parameters"]["properties"]["tags"]["description"]
        assert f"up to {_MAX_UPLOAD_TAGS}" in desc

    async def test_tool_reply_unchanged_when_everything_applied(self, memory_paperless_on, tmp_path, monkeypatch):
        monkeypatch.setattr(memory_paperless_on, "paperless_inbox_path", str(tmp_path), raising=False)
        (tmp_path / "scan.pdf").write_bytes(b"%PDF")
        result = {"success": True, "task_id": "t-1", "latency_ms": 5}
        with patch("orchestrator.paperless_manager.upload_file", new=AsyncMock(return_value=result)):
            reply = await _reg_paperless_save({"filename": "scan.pdf"})
        assert "Not applied" not in reply

    def test_route_returns_not_applied(self, memory_paperless_on):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from orchestrator import routes_paperless

        app = FastAPI()
        app.include_router(routes_paperless.router)
        not_applied = [{"field": "tag", "name": "x", "reason": "unknown"}]
        result = {"success": True, "task_id": "t", "latency_ms": 1, "not_applied": not_applied}
        with patch.object(routes_paperless, "_upload_to_paperless", new=AsyncMock(return_value=result)):
            resp = TestClient(app).post("/api/paperless/upload", files={"file": ("a.pdf", b"x")}, data={"tags": ["x"]})
        assert resp.status_code == 200
        assert resp.json()["not_applied"] == not_applied


def _names(field: str, result: str) -> float:
    return metric_value(PAPERLESS_UPLOAD_NAMES_TOTAL, field=field, result=result)


def _uploads(result: str) -> float:
    return metric_value(PAPERLESS_UPLOADS_WITH_NAMES_TOTAL, result=result)


def _series(metric: Counter) -> set[tuple[str, ...]]:
    return {
        tuple(s.labels.values()) for family in metric.collect() for s in family.samples if s.name.endswith("_total")
    }


class TestNameMetrics:
    """bgw_paperless_upload_names_total feeds PaperlessNameLookupFailing and
    PaperlessNamesNeverResolve: one count per name, by field and result."""

    async def test_each_name_counted_by_field_and_result(self, memory_paperless_on):
        keys = [(f, r) for f in ("tag", "correspondent", "document_type") for r in ("applied", "unknown")]
        before = {k: _names(*k) for k in keys}
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            _mock_lookups(mock)
            mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            await upload_file(
                b"x", "a.pdf", correspondent="Acme Mutual", document_type="Nope", tags=["insurance", "car", "no-such"]
            )
        moved = {k: _names(*k) - before[k] for k in keys}
        assert moved == {
            ("tag", "applied"): 2,
            ("tag", "unknown"): 1,
            ("correspondent", "applied"): 1,
            ("correspondent", "unknown"): 0,
            ("document_type", "applied"): 0,
            ("document_type", "unknown"): 1,
        }

    async def test_failed_lookups_counted_as_lookup_failed(self, memory_paperless_on):
        before_tag, before_corr = _names("tag", "lookup_failed"), _names("correspondent", "lookup_failed")
        before_unknown = _names("tag", "unknown")
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            mock.get("/api/tags/").mock(return_value=Response(403, json={"detail": "no"}))
            mock.get("/api/correspondents/").mock(side_effect=httpx.ConnectError("down"))
            mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            await upload_file(b"x", "a.pdf", correspondent="Acme Mutual", tags=["insurance", "car"])
        assert _names("tag", "lookup_failed") == before_tag + 2
        assert _names("correspondent", "lookup_failed") == before_corr + 1
        assert _names("tag", "unknown") == before_unknown

    async def test_tags_over_the_cap_counted_as_too_many(self, memory_paperless_on):
        names = [f"t{i}" for i in range(_MAX_UPLOAD_TAGS + 3)]
        before_over, before_applied = _names("tag", "too_many"), _names("tag", "applied")
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            _mock_lookups(mock, tags={n: i for i, n in enumerate(names, start=100)})
            mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            await upload_file(b"x", "a.pdf", tags=names)
        assert _names("tag", "too_many") == before_over + 3
        assert _names("tag", "applied") == before_applied + _MAX_UPLOAD_TAGS

    async def test_no_names_counts_nothing(self, memory_paperless_on):
        before = metric_value(PAPERLESS_UPLOAD_NAMES_TOTAL)
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            await upload_file(b"x", "a.pdf")
        assert metric_value(PAPERLESS_UPLOAD_NAMES_TOTAL) == before

    @pytest.mark.parametrize(
        ("tags", "lookup", "expected"),
        [
            pytest.param(["insurance", "no-such"], None, "applied", id="one-applied"),
            pytest.param(["no-such", "nor-this"], None, "none_known", id="none-known"),
            pytest.param(["insurance"], Response(403, json={"detail": "no"}), "lookup_failed", id="all-failed"),
        ],
    )
    async def test_counted_once_per_upload(self, memory_paperless_on, tags, lookup, expected):
        """PaperlessNamesNeverResolve counts uploads, not names: one upload of
        three guessed names must not fire it on its own."""
        before = {r: _uploads(r) for r in ("applied", "none_known", "lookup_failed")}
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            if lookup is None:
                _mock_lookups(mock)
            else:
                mock.get("/api/tags/").mock(return_value=lookup)
            mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            await upload_file(b"x", "a.pdf", tags=tags)
        assert {r: _uploads(r) - before[r] for r in before} == {r: (1 if r == expected else 0) for r in before}

    async def test_unknown_plus_failed_with_none_applied_is_none_known(self, memory_paperless_on):
        before = {r: _uploads(r) for r in ("applied", "none_known", "lookup_failed")}
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            mock.get("/api/tags/").mock(side_effect=_lookup(TAG_IDS))
            mock.get("/api/correspondents/").mock(return_value=Response(403, json={"detail": "no"}))
            mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            await upload_file(b"x", "a.pdf", correspondent="Acme Mutual", tags=["no-such"])
        assert {r: _uploads(r) - before[r] for r in before} == {"applied": 0, "none_known": 1, "lookup_failed": 0}

    async def test_upload_without_names_not_counted_per_upload(self, memory_paperless_on):
        before = metric_value(PAPERLESS_UPLOADS_WITH_NAMES_TOTAL)
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            await upload_file(b"x", "a.pdf")
        assert metric_value(PAPERLESS_UPLOADS_WITH_NAMES_TOTAL) == before

    async def test_alert_series_are_pre_seeded_and_closed(self, memory_paperless_on):
        """increase() misses the first failure after a restart unless the
        series already exists at 0 (every deploy restarts the counters). The
        sets are also closed: a label built from a name (user content) would
        add a series. Run an upload with fresh names first so that holds when
        this test runs alone."""
        with respx.mock(base_url=PAPERLESS_BASE, assert_all_called=False) as mock:
            _mock_lookups(mock, tags={"canary-tag-a": 1})
            mock.post(UPLOAD_PATH).mock(return_value=Response(200, json="t"))
            await upload_file(
                b"x",
                "a.pdf",
                correspondent="Canary Corr",
                document_type="Canary Type",
                tags=["canary-tag-a", "canary-b"],
            )
        expected = {
            (field, result)
            for field in ("tag", "correspondent", "document_type")
            for result in ("applied", "unknown", "lookup_failed")
        } | {("tag", "too_many")}
        assert _series(PAPERLESS_UPLOAD_NAMES_TOTAL) == expected
        assert _series(PAPERLESS_UPLOADS_WITH_NAMES_TOTAL) == {("applied",), ("none_known",), ("lookup_failed",)}
        uploads = _series(PAPERLESS_UPLOAD_TOTAL)
        for reason in ("http_4xx", "http_5xx", "timeout", "connect_error", "other"):
            assert ("fail", reason) in uploads
