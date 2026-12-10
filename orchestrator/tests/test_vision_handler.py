"""
Unit tests for vision_handler.py — image analysis routing to dedicated vision model.
"""

import base64
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.vision_handler import (
    _estimate_image_size,
    _parse_data_uri,
    analyze_image,
    check_vision_health,
    extract_images_from_messages,
)

SHARED_PATH = "orchestrator.vision_handler.shared"


@pytest.fixture(autouse=True)
def _mock_shared():
    """Patch shared module inside vision_handler for every test."""
    mock = MagicMock()
    mock.VISION_ENABLED = True
    mock.VISION_MODEL_URL = "http://localhost:8010/v1"
    mock.VISION_MODEL_NAME = "Qwen3-VL-8B-Instruct"
    mock.VISION_MAX_IMAGE_SIZE = 10 * 1024 * 1024
    mock.VISION_TIMEOUT = 60
    mock._http = None
    mock._vision_image_cache = {}
    with patch(SHARED_PATH, mock):
        yield mock


@pytest.mark.parametrize(
    "uri, mime, data",
    [
        pytest.param("data:image/jpeg;base64,/9j/4AAQ", "image/jpeg", "/9j/4AAQ", id="jpeg"),
        pytest.param("data:image/png;base64,iVBORw0K", "image/png", "iVBORw0K", id="png"),
        pytest.param("data:image/webp;base64,UklGR", "image/webp", "UklGR", id="webp"),
        pytest.param("/9j/4AAQSkZJRg==", "image/jpeg", "/9j/4AAQSkZJRg==", id="raw-base64-assumes-jpeg"),
    ],
)
def test_parse_data_uri(uri, mime, data):
    assert _parse_data_uri(uri) == (mime, data)


class TestEstimateImageSize:
    def test_small_image(self):
        b64 = base64.b64encode(b"x" * 100).decode()
        size = _estimate_image_size(b64)
        assert 90 <= size <= 110

    def test_empty_string(self):
        assert _estimate_image_size("") == 0


class TestExtractImages:
    def test_no_images(self):
        messages = [{"role": "user", "content": "Hello"}]
        assert extract_images_from_messages(messages) == []

    def test_single_image_with_text(self):
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "What's in my pantry?"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/jpeg;base64,/9j/test"},
                    },
                ],
            }
        ]
        images = extract_images_from_messages(messages)
        assert len(images) == 1
        assert images[0]["image_url"] == "data:image/jpeg;base64,/9j/test"
        assert images[0]["text"] == "What's in my pantry?"
        assert images[0]["msg_index"] == 0

    def test_multiple_images_in_one_message(self):
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Compare these"},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,img1"}},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,img2"}},
                ],
            }
        ]
        images = extract_images_from_messages(messages)
        assert len(images) == 2
        assert images[0]["text"] == "Compare these"
        assert images[1]["text"] == "Compare these"

    def test_image_url_as_plain_string(self):
        """Some clients send image_url as a string, not a dict."""
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Look at this"},
                    {"type": "image_url", "image_url": "data:image/jpeg;base64,raw_string"},
                ],
            }
        ]
        images = extract_images_from_messages(messages)
        assert len(images) == 1
        assert images[0]["image_url"] == "data:image/jpeg;base64,raw_string"

    def test_assistant_messages_ignored(self):
        messages = [
            {
                "role": "assistant",
                "content": [
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,fake"}},
                ],
            }
        ]
        assert extract_images_from_messages(messages) == []

    def test_image_without_text(self):
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,/9j/"}},
                ],
            }
        ]
        images = extract_images_from_messages(messages)
        assert len(images) == 1
        assert images[0]["text"] == ""


class TestAnalyzeImage:
    async def test_vision_disabled(self, _mock_shared):
        _mock_shared.VISION_ENABLED = False
        result = await analyze_image("data:image/jpeg;base64,test", "describe")
        assert "disabled" in result.lower()

    async def test_unsupported_mime_type(self):
        result = await analyze_image(
            "data:application/pdf;base64,test",
            "describe",
            http_client=AsyncMock(),
        )
        assert "Unsupported" in result

    async def test_image_too_large(self, _mock_shared):
        _mock_shared.VISION_MAX_IMAGE_SIZE = 100
        large_b64 = base64.b64encode(b"x" * 200).decode()
        result = await analyze_image(
            f"data:image/jpeg;base64,{large_b64}",
            "describe",
            http_client=AsyncMock(),
        )
        assert "too large" in result.lower()

    async def test_successful_analysis(self):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "choices": [{"message": {"content": "I see a pantry with canned goods and pasta."}}]
        }

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        result = await analyze_image(
            "data:image/jpeg;base64,/9j/4AAQ",
            "What food do you see?",
            http_client=mock_client,
        )
        assert "pantry" in result
        assert "pasta" in result

        call_args = mock_client.post.call_args
        payload = call_args.kwargs.get("json") or call_args[1].get("json")
        assert payload["model"] == "Qwen3-VL-8B-Instruct"
        assert len(payload["messages"]) == 1
        assert payload["messages"][0]["role"] == "user"
        content = payload["messages"][0]["content"]
        assert any(p["type"] == "text" for p in content)
        assert any(p["type"] == "image_url" for p in content)

    async def test_no_http_client(self, _mock_shared):
        _mock_shared._http = None
        result = await analyze_image("data:image/jpeg;base64,test", "describe")
        assert "unavailable" in result.lower()


class TestCheckVisionHealth:
    async def test_disabled(self, _mock_shared):
        _mock_shared.VISION_ENABLED = False
        assert await check_vision_health() is False

    async def test_healthy(self):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)

        assert await check_vision_health(http_client=mock_client) is True

    async def test_unhealthy(self):
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=Exception("connection refused"))

        assert await check_vision_health(http_client=mock_client) is False


def test_vision_failing_alert_statuses_are_emitted_and_precreated():
    """VisionRequestsFailing (monitoring/prometheus/alert-rules.yml) matches
    bgw_vision_requests_total by status. Each status it names must be one
    vision_handler emits, or the alert silently never fires on it, and must be
    pre-created when metrics.py is imported: a series born at 1 reads as 0 in
    increase(), so the first failure after a restart would not count."""
    import json
    import re
    import subprocess
    import sys
    from pathlib import Path

    import yaml

    from orchestrator import vision_handler
    from orchestrator.tests._helpers import REPO_ROOT

    rules = REPO_ROOT / "monitoring" / "prometheus" / "alert-rules.yml"
    if not rules.is_file():
        pytest.skip("monitoring/ not mounted")
    expr = next(
        rule["expr"]
        for group in yaml.safe_load(rules.read_text())["groups"]
        for rule in group.get("rules") or []
        if rule.get("alert") == "VisionRequestsFailing"
    )
    statuses = re.search(r'bgw_vision_requests_total\{status=~"([^"]+)"\}', expr).group(1).split("|")

    emitted = set(
        re.findall(r'VISION_REQUEST_COUNT\.labels\(status="(\w+)"\)', Path(vision_handler.__file__).read_text())
    )
    # A fresh interpreter, so series other tests created don't count as pre-created.
    fresh = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json; from orchestrator.metrics import VISION_REQUEST_COUNT as c; "
            "print(json.dumps(sorted({s.labels['status'] for m in c.collect() for s in m.samples})))",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    precreated = set(json.loads(fresh.stdout))

    assert statuses
    assert set(statuses) <= emitted, set(statuses) - emitted
    assert set(statuses) <= precreated, set(statuses) - precreated
