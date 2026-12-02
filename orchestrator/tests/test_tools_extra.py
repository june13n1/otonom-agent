"""Araç katmanı sertleştirme testleri (ağsız).

Tüm HTTP trafiği ``httpx.MockTransport`` ile taklit edilir; gerçek ağ, DNS veya
tarayıcı çağrısı yapılmaz. Politikadaki DNS/robots denetimleri kapatılır, alan
adı doğrulaması ise açık kalır.
"""

from __future__ import annotations

import base64
from typing import Any

import httpx
import pytest

from otonom.config import Settings
from otonom.policy import DomainPolicy, RateLimiter
from otonom.state import Artifact
from otonom.tools import browse as browse_module
from otonom.tools import crawl as crawl_module
from otonom.tools import search as search_module
from otonom.tools.base import ToolContext, ToolRegistry, ToolResult
from otonom.tools.browse import BrowseTool, detect_human_required
from otonom.tools.crawl import CrawlTool
from otonom.tools.extract import ExtractTool, merge_extractions
from otonom.tools.search import SearchTool

_LONG_MD = "# Başlık\n\n" + ("Uzun sayfa içeriği burada. " * 40)
_SHORT_MD = "kısa"


class FakeMemory:
    """Artefakt deposu yerine bellek içi sözlük; disk ve SQLite kullanmaz."""

    def __init__(self, texts: dict[str, str] | None = None):
        self.texts = texts or {}
        self.artifacts: list[Artifact] = []

    async def put_artifact(
        self, *, name: str, data: bytes | str, mime: str, task_id: str | None = None, meta: Any = None
    ):
        raw = data.encode("utf-8") if isinstance(data, str) else data
        artifact = Artifact(
            id=f"art_{len(self.artifacts) + 1:04d}",
            name=name,
            mime=mime,
            bytes=len(raw),
            meta=dict(meta or {}),
        )
        self.artifacts.append(artifact)
        return artifact

    async def get_artifact_text(self, artifact_id: str, max_chars: int = 24_000) -> str:
        return self.texts.get(artifact_id, "")[:max_chars]


class FakeLLM:
    """Kullanıcı metnindeki işarete göre sabit JSON döndüren sahte model."""

    def __init__(self, responses: dict[str, dict[str, Any]] | None = None):
        self.responses = responses or {}
        self.calls: list[dict[str, Any]] = []

    async def json(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        user = str(kwargs.get("user") or "")
        for marker, payload in self.responses.items():
            if marker in user:
                return payload
        return {}


def _offline_settings(settings: Settings) -> Settings:
    """Ağsız test için DNS ve robots denetimini kapatır; alan adı kuralı kalır."""
    return settings.model_copy(update={"block_private_networks": False, "respect_robots_txt": False})


def _ctx(
    settings: Settings,
    client: httpx.AsyncClient,
    memory: FakeMemory | None = None,
    llm: FakeLLM | None = None,
) -> ToolContext:
    return ToolContext(
        settings=settings,
        policy=DomainPolicy(settings),
        limiter=RateLimiter(100, 2),
        memory=memory or FakeMemory(),
        llm=llm or FakeLLM(),
        http=client,
        task_id="task_test",
    )


def _crawl_payload(
    markdown: str, *, title: str = "Başlık", links: dict[str, list[str]] | None = None
) -> dict[str, Any]:
    return {
        "results": [
            {
                "success": True,
                "markdown": {"fit_markdown": markdown},
                "metadata": {"title": title, "redirected_url": "https://hedef.example/son"},
                "status_code": 200,
                "links": links or {},
            }
        ]
    }


# --------------------------------------------------------------------- search
async def test_search_retries_429_then_succeeds(settings, monkeypatch):
    monkeypatch.setattr(search_module, "_RETRY_DELAYS", (0.0, 0.0))
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, text="yavaşla")
        return httpx.Response(
            200,
            json={
                "results": [{"title": "Bir", "url": "https://a.example/1", "content": "özet"}],
                "unresponsive_engines": [["brave", "timeout"]],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result, _ = await ToolRegistry([SearchTool()]).run(
            "search", {"query": "deneme"}, _ctx(_offline_settings(settings), client)
        )

    assert result.ok
    assert len(calls) == 2
    # unresponsive bilgisi özetin sonunda olmalı.
    assert "brave (timeout)" in result.summary
    assert result.summary.rstrip().endswith("brave (timeout)")


async def test_search_429_exhausted_marks_rate_limited(settings, monkeypatch):
    monkeypatch.setattr(search_module, "_RETRY_DELAYS", (0.0, 0.0))
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429, text="yavaşla")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result, _ = await ToolRegistry([SearchTool()]).run(
            "search", {"query": "deneme"}, _ctx(_offline_settings(settings), client)
        )

    assert not result.ok
    assert result.error_code == "search_rate_limited"
    # İlk istek + iki tekrar.
    assert len(calls) == 3


async def test_search_empty_results_retries_without_language(settings):
    languages: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        language = request.url.params.get("language")
        languages.append(language)
        if language:
            return httpx.Response(200, json={"results": []})
        return httpx.Response(
            200,
            json={"results": [{"title": "Bulundu", "url": "https://b.example/2", "content": "özet"}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await SearchTool().run({"query": "deneme"}, _ctx(_offline_settings(settings), client))

    assert result.ok
    assert len(result.data["results"]) == 1
    assert languages == ["tr", None]
    assert result.data.get("language_fallback") is True


async def test_search_timeout_has_specific_code(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("zaman aşımı", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result, _ = await ToolRegistry([SearchTool()]).run(
            "search", {"query": "deneme"}, _ctx(_offline_settings(settings), client)
        )

    assert not result.ok
    assert result.error_code == "search_timeout"
    # Eski davranışla uyum: özet hâlâ "ağ hatası" içerir.
    assert "ağ hatası" in result.summary


async def test_search_engines_400_falls_back_without_param(settings):
    seen_engines: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        engines = request.url.params.get("engines")
        seen_engines.append(engines)
        if engines:
            return httpx.Response(400, text="unknown parameter")
        return httpx.Response(
            200, json={"results": [{"title": "Bir", "url": "https://a.example/1", "content": "özet"}]}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await SearchTool().run(
            {"query": "deneme", "engines": "google,bing"},
            _ctx(_offline_settings(settings), client),
        )

    assert result.ok
    assert seen_engines == ["google,bing", None]


# ---------------------------------------------------------------------- crawl
async def test_crawl_retries_503_once(settings, monkeypatch):
    monkeypatch.setattr(crawl_module, "_RETRY_DELAY_S", 0.0)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, text="meşgul")
        return httpx.Response(200, json=_crawl_payload(_LONG_MD))

    memory = FakeMemory()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await CrawlTool().run(
            {"url": "https://example.com/a"}, _ctx(_offline_settings(settings), client, memory)
        )

    assert result.ok
    assert len(calls) == 2
    assert result.data["redirected_url"] == "https://hedef.example/son"
    assert "YÖNLENDİRİLDİ" in result.summary
    assert result.artifact is not None


async def test_crawl_empty_text_marks_crawl_empty(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_crawl_payload(_SHORT_MD))

    memory = FakeMemory()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await CrawlTool().run(
            {"url": "https://example.com/bos"}, _ctx(_offline_settings(settings), client, memory)
        )

    assert not result.ok
    assert result.error_code == "crawl_empty"
    assert "browse" in result.summary
    assert memory.artifacts == []


async def test_crawl_include_links_false(settings):
    links = {"internal": ["https://example.com/ic"], "external": ["https://baska.example/dis"]}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_crawl_payload(_LONG_MD, links=links))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await CrawlTool().run(
            {"url": "https://example.com/a", "include_links": False},
            _ctx(_offline_settings(settings), client),
        )

    assert result.ok
    assert result.data["links"] == []


async def test_crawl_timeout_ms_is_sent_within_clamp(settings):
    seen_timeout: list[float | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        timeout = request.extensions.get("timeout")
        seen_timeout.append(timeout.get("read") if isinstance(timeout, dict) else None)
        return httpx.Response(200, json=_crawl_payload(_LONG_MD))

    bounded = settings.model_copy(update={"crawl4ai_timeout_s": 5.0})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await CrawlTool().run(
            {"url": "https://example.com/a", "timeout_ms": 60_000},
            _ctx(_offline_settings(bounded), client),
        )

    assert result.ok
    # 60 sn istek, 5 sn yapılandırma sınırına kırpılır.
    assert seen_timeout and seen_timeout[0] == 5.0


# --------------------------------------------------------------------- browse
async def test_browse_captcha_is_human_required_not_error(settings):
    png = b"\x89PNG\r\n\x1a\nfake"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": True,
                "url": "https://example.com/koruma",
                "status": 403,
                "title": "Just a moment...",
                "markdown": "Please verify you are human",
                "links": [],
                "screenshot_b64": base64.b64encode(png).decode(),
                "error": None,
                "meta": {"elapsed_ms": 42},
            },
        )

    memory = FakeMemory()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await BrowseTool().run(
            {"url": "https://example.com/koruma", "screenshot": True},
            _ctx(_offline_settings(settings), client, memory),
        )

    assert not result.ok
    assert result.error_code == "human_required"
    assert result.summary.startswith("İnsan devri gerekli:")
    assert "verify you are human" in result.summary
    assert result.data["human_required"] is True
    assert result.data["screenshot_artifact_id"] == memory.artifacts[0].id
    assert memory.artifacts[0].mime == "image/png"


def test_detect_human_required_turkish_signal():
    assert detect_human_required("Kontrol", "Lütfen robot değilsiniz doğrulamasını tamamlayın") == "robot değilsiniz"
    assert detect_human_required("Normal sayfa", "sıradan içerik") is None


async def test_browse_retries_5xx_once(settings, monkeypatch):
    monkeypatch.setattr(browse_module, "_RETRY_DELAY_S", 0.0)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(502, text="geçici")
        return httpx.Response(
            200,
            json={
                "ok": True,
                "url": "https://example.com/a",
                "status": 200,
                "title": "Başlık",
                "markdown": _LONG_MD,
                "links": [],
                "error": None,
                "meta": {},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await BrowseTool().run(
            {"url": "https://example.com/a"}, _ctx(_offline_settings(settings), client)
        )

    assert result.ok
    assert len(calls) == 2


async def test_browse_timeout_is_not_retried(settings):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise httpx.ReadTimeout("çok yavaş", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result, _ = await ToolRegistry([BrowseTool()]).run(
            "browse", {"url": "https://example.com/a"}, _ctx(_offline_settings(settings), client)
        )

    assert not result.ok
    assert result.error_code == "browse_timeout"
    assert len(calls) == 1
    assert "tekrar denenmedi" in (result.error or "")


# -------------------------------------------------------------------- extract
async def test_extract_multi_source_merges_and_marks_conflicts(settings):
    memory = FakeMemory({"art_1": "KAYNAK-A fiyat 100 TL", "art_2": "KAYNAK-B fiyat 120 TL"})
    llm = FakeLLM(
        {
            "KAYNAK-A": {"fiyat": "100 TL", "tarih": "2026-01-01"},
            "KAYNAK-B": {"fiyat": "120 TL", "tarih": "2026-01-01", "yazar": "Ali"},
        }
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
        result = await ExtractTool().run(
            {
                "sources": ["art_1", "art_2"],
                "fields": [{"name": "fiyat"}, {"name": "tarih"}, {"name": "yazar"}],
            },
            _ctx(_offline_settings(settings), client, memory, llm),
        )

    assert result.ok
    assert len(llm.calls) == 2
    assert result.data["sources"] == ["artifact:art_1", "artifact:art_2"]
    assert result.data["conflicts"] == {"fiyat": ["120 TL"]}
    assert result.data["extracted"]["fiyat"] == "100 TL (çelişki: 120 TL)"
    assert result.data["extracted"]["tarih"] == "2026-01-01"
    assert result.data["extracted"]["yazar"] == "Ali"
    assert "çelişki: fiyat" in result.summary


async def test_extract_sources_override_single_source(settings):
    memory = FakeMemory({"art_1": "KAYNAK-A", "art_2": "KAYNAK-B"})
    llm = FakeLLM({"KAYNAK-A": {"fiyat": "100 TL"}, "KAYNAK-B": {"fiyat": "120 TL"}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
        result = await ExtractTool().run(
            {"source": "art_2", "sources": ["art_1"], "fields": [{"name": "fiyat"}]},
            _ctx(_offline_settings(settings), client, memory, llm),
        )

    assert result.ok
    assert len(llm.calls) == 1
    assert result.data["sources"] == ["artifact:art_1"]
    assert result.data["extracted"]["fiyat"] == "100 TL"


async def test_extract_single_source_backward_compatible(settings):
    memory = FakeMemory({"art_1": "KAYNAK-A fiyat 100 TL"})
    llm = FakeLLM({"KAYNAK-A": {"fiyat": "100 TL", "stok": "bulunamadı"}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
        result = await ExtractTool().run(
            {"source": "art_1", "fields": [{"name": "fiyat"}, {"name": "stok"}]},
            _ctx(_offline_settings(settings), client, memory, llm),
        )

    assert result.ok
    assert result.data["source"] == "artifact:art_1"
    assert result.data["sources"] == ["artifact:art_1"]
    assert result.data["conflicts"] == {}
    assert "bulunamadı" not in result.data["extracted"]
    assert result.summary.startswith("ÇIKARIM (artifact:art_1):")


def test_merge_extractions_first_filled_wins():
    merged, conflicts = merge_extractions(
        [
            {"fiyat": "100 TL", "tarih": "bulunamadı", "yazar": ""},
            {"fiyat": "100 TL", "tarih": "2026-01-01", "yazar": "Ali"},
        ]
    )
    assert merged == {"fiyat": "100 TL", "tarih": "2026-01-01", "yazar": "Ali"}
    assert conflicts == {}


# ------------------------------------------------------------------ base/run
async def test_registry_marks_policy_violation(settings):
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - çağrılmamalı
        raise AssertionError("politika reddinden sonra ağa çıkılmamalı")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result, _ = await ToolRegistry([CrawlTool()]).run(
            "read", {"url": "http://localhost/gizli"}, _ctx(_offline_settings(settings), client)
        )

    assert not result.ok
    assert result.error_code == "policy_denied"


async def test_registry_marks_network_error(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("bağlantı kurulamadı")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result, _ = await ToolRegistry([CrawlTool()]).run(
            "read", {"url": "https://example.com/a"}, _ctx(_offline_settings(settings), client)
        )

    assert not result.ok
    assert result.error_code == "network_error"


def test_toolresult_fail_error_code_defaults_to_none():
    legacy = ToolResult.fail("bozuk")
    assert legacy.ok is False
    assert legacy.error_code is None
    assert legacy.summary == "HATA: bozuk"
    assert ToolResult.fail("bozuk", "crawl_empty").error_code == "crawl_empty"


@pytest.mark.parametrize("tool_cls", [SearchTool, CrawlTool, BrowseTool, ExtractTool])
def test_parameters_are_json_serializable(tool_cls):
    import json

    spec = tool_cls().parameters
    assert json.dumps(spec)
    assert spec["type"] == "object"
    assert "properties" in spec
