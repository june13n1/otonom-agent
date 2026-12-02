from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from otonom.config import Settings
from otonom.policy import DomainPolicy, RateLimiter
from otonom.tools.base import ToolContext, ToolRegistry
from otonom.tools.search import SearchTool, canonical_url


class FakeMemory:
    def __init__(self) -> None:
        self.artifacts: list[Any] = []

    async def put_artifact(self, **kwargs):
        self.artifacts.append(kwargs)
        return type("A", (), {"id": "art_test"})()

    async def get_artifact_text(self, *_args, **_kwargs) -> str:
        return ""


class FakeLLM:
    async def json(self, **_kwargs):
        return {}

    async def text(self, **_kwargs):
        return ""


def _ctx(settings: Settings, client: httpx.AsyncClient) -> ToolContext:
    return ToolContext(
        settings=settings,
        policy=DomainPolicy(settings),
        limiter=RateLimiter(100, 2),
        memory=FakeMemory(),
        llm=FakeLLM(),
        http=client,
        task_id="task_test",
    )


def test_canonical_url_strips_tracking():
    a = canonical_url("https://Example.com/x?utm_source=a&id=3#frag")
    b = canonical_url("https://example.com/x?id=3")
    assert a == b == "https://example.com/x?id=3"


@pytest.mark.asyncio
async def test_search_normalises_and_dedupes(settings):
    payload = {
        "results": [
            {"title": "Bir", "url": "https://a.example/1?utm_source=x", "content": "özet 1", "engine": "google"},
            {"title": "Bir tekrar", "url": "https://a.example/1", "content": "aynı", "engine": "bing"},
            {"title": "İki", "url": "https://b.example/2", "content": "özet 2", "engine": "duckduckgo"},
        ],
        "answers": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["format"] == "json"
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await SearchTool().run({"query": "deneme"}, _ctx(settings, client))

    assert result.ok
    assert len(result.data["results"]) == 2
    assert "Bir" in result.summary and "https://b.example/2" in result.summary


@pytest.mark.asyncio
async def test_search_403_explains_json_api(settings):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403))) as client:
        result, _ = await ToolRegistry([SearchTool()]).run("search", {"query": "deneme"}, _ctx(settings, client))
    assert not result.ok
    assert "JSON API" in (result.error or "") or "403" in (result.error or "")


@pytest.mark.asyncio
async def test_search_timeout_is_reported(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("zaman aşımı", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        registry = ToolRegistry([SearchTool()])
        result, _ = await registry.run("search", {"query": "deneme"}, _ctx(settings, client))
    assert not result.ok
    assert "ağ hatası" in result.summary


def test_tool_specs_are_valid_json_schema():
    spec = SearchTool().parameters
    assert json.dumps(spec)  # serileştirilebilir
    assert spec["required"] == ["query"]
