"""Gemini provider: request shape and error mapping, with the HTTP call mocked."""
import json

import pytest

from app import ai
from app.config import settings


class FakeResp:
    def __init__(self, status, payload):
        self.status_code, self._p = status, payload

    def json(self):
        return self._p

    @property
    def text(self):
        return json.dumps(self._p)


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setattr(settings, "ai_provider", "gemini")
    monkeypatch.setattr(settings, "gemini_key", "test-key")
    monkeypatch.setattr(settings, "ai_mode", "")
    monkeypatch.setattr(settings, "ai_retries", 0)


def test_gemini_request_and_parse(gemini, monkeypatch):
    seen = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.update(url=url, headers=headers, body=json)
        return FakeResp(200, {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": '{"mistakes": []}'}]}}]})

    import httpx
    monkeypatch.setattr(httpx, "post", fake_post)
    content = [ai._file_block("image/jpeg", b"abc"), {"type": "text", "text": "go"}]
    out = ai._run_tool("sys", content, ai.ANALYZE_TOOL, 1000)
    assert out == {"mistakes": []}
    assert seen["headers"]["x-goog-api-key"] == "test-key" and ":generateContent" in seen["url"]
    parts = seen["body"]["contents"][0]["parts"]
    assert parts[0]["inlineData"]["mimeType"] == "image/jpeg" and parts[1] == {"text": "go"}
    assert seen["body"]["generationConfig"]["responseJsonSchema"]["required"] == ["mistakes"]


@pytest.mark.parametrize("status,needle", [(429, "Lots of students"), (403, "API key rejected"), (404, "unavailable")])
def test_gemini_errors_are_specific(gemini, monkeypatch, status, needle):
    import httpx
    monkeypatch.setattr(httpx, "post", lambda *a, **k: FakeResp(status, {"error": {"message": "x"}}))
    with pytest.raises(ai.AIError) as e:
        ai._run_tool("s", [{"type": "text", "text": "t"}], ai.ANALYZE_TOOL, 100)
    assert needle in str(e.value) and f"Gemini {status}" in str(e.value)


def test_gemini_truncated_output(gemini, monkeypatch):
    import httpx
    monkeypatch.setattr(httpx, "post", lambda *a, **k: FakeResp(200, {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": []}}]}))
    with pytest.raises(ai.AIError):
        ai._run_tool("s", [{"type": "text", "text": "t"}], ai.ANALYZE_TOOL, 100)


def test_google_key_in_anthropic_var_routes_to_gemini(monkeypatch):
    import importlib
    from app import config
    monkeypatch.setenv("ANTHROPIC_API_KEY", "AIzaFAKEKEY")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("AI_PROVIDER", raising=False)
    try:
        s = importlib.reload(config).settings
        assert s.ai_provider == "gemini" and s.gemini_key == "AIzaFAKEKEY" and s.anthropic_key == ""
    finally:
        monkeypatch.undo()
        importlib.reload(config)


@pytest.mark.parametrize("anth,gem,expected", [
    ("junk", "AIzaGOOD", "gemini"),      # unusable Anthropic value must not override a Gemini key
    ("sk-ant-x", "AIzaGOOD", "anthropic"),
    ("", "AIzaGOOD", "gemini"),
    ("sk-ant-x", "", "anthropic"),
])
def test_provider_picked_by_key_shape(monkeypatch, anth, gem, expected):
    import importlib
    from app import config
    monkeypatch.setenv("ANTHROPIC_API_KEY", anth)
    monkeypatch.setenv("GEMINI_API_KEY", gem)
    monkeypatch.delenv("AI_PROVIDER", raising=False)
    try:
        assert importlib.reload(config).settings.ai_provider == expected
    finally:
        monkeypatch.undo()
        importlib.reload(config)


def test_retired_model_falls_back_to_next(gemini, monkeypatch):
    import httpx
    monkeypatch.setattr(settings, "gemini_model", "gemini-old")
    tried = []

    def fake_post(url, headers=None, json=None, timeout=None):
        tried.append(url.split("/models/")[1].split(":")[0])
        if tried[-1] in ("gemini-old", "gemini-3.5-flash-lite"):
            return FakeResp(404, {"error": {"message": "no longer available"}})
        return FakeResp(200, {"candidates": [{"content": {"parts": [{"text": "{}"}]}}]})

    monkeypatch.setattr(httpx, "post", fake_post)
    assert ai._run_tool("s", [{"type": "text", "text": "t"}], ai.ANALYZE_TOOL, 100) == {}
    assert tried == ["gemini-old", "gemini-3.5-flash-lite", "gemini-3.5-flash"]
    assert ai.model_name() == "gemini-3.5-flash"
