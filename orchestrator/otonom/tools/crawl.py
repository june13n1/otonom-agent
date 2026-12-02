"""Crawl4AI ile sayfa okuma aracı (``read``).

İki çalışma kipi:
* ``service`` — resmi Crawl4AI Docker sunucusu (``http://crawl4ai:11235``).
* ``local``   — ``crawl4ai`` paketi süreç içinde (``pip install .[local-tools]``).

Her iki kipte de tam Markdown artefakt olarak saklanır; planlayıcıya kısa özet
döner.

Dayanıklılık notları:

* 502/503/504 geçici servis hataları 1,5 sn beklenip bir kez yinelenir.
* ``timeout_ms`` verilirse ``crawl4ai_timeout_s`` üst sınırına kırpılır.
* Metin 200 karakterden kısaysa sayfa okunamamış sayılır (``crawl_empty``);
  özet, pahalı ama tam render eden ``browse`` aracını önerir.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from ..safety import clean_text, scan_injection, summarize_for_planner
from .base import ToolContext, ToolError, ToolResult

log = logging.getLogger("otonom.tools.crawl")

# Geçici servis hataları: tek tekrar yeterli, sonsuz döngüye girme.
_RETRY_STATUS = frozenset({502, 503, 504})
_RETRY_DELAY_S = 1.5

# Bu eşiğin altındaki metin "okunamadı" sayılır; JS kabuğu veya engel sayfası
# olabilir. Planlayıcıya alternatif araç önerilir.
_MIN_TEXT_CHARS = 200

_MD_KEYS = ("fit_markdown", "raw_markdown", "markdown", "md")


@dataclass(slots=True)
class _Fetched:
    """Ortak getirme sonucu; iki kip de aynı yapıyı döndürür."""

    text: str
    title: str
    status: int
    links: list[dict[str, str]] = field(default_factory=list)
    url: str = ""
    redirected_url: str | None = None


def _markdown_of(result: dict[str, Any]) -> str:
    md = result.get("markdown")
    if isinstance(md, str):
        return md
    if isinstance(md, dict):
        for key in _MD_KEYS:
            value = md.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return ""


def _meta_of(result: dict[str, Any]) -> dict[str, Any]:
    meta = result.get("metadata") or {}
    return meta if isinstance(meta, dict) else {}


def _redirect_of(result: dict[str, Any], requested: str) -> str | None:
    """Sonuçta bildirilen yönlendirme hedefini döndürür (istekle aynıysa yok)."""
    meta = _meta_of(result)
    candidate = result.get("redirected_url") or meta.get("redirected_url")
    if not candidate:
        # Bazı sürümler yönlendirmeyi yalnız metadata.url içinde verir.
        candidate = meta.get("url")
    if not candidate:
        return None
    candidate = str(candidate).strip()
    if not candidate.startswith(("http://", "https://")) or candidate == requested:
        return None
    return candidate


class CrawlTool:
    name = "read"
    description = (
        "Bir web sayfasını Crawl4AI ile indirip Markdown'a çevirir; içerik çıkarma ve özetleme için "
        "kullanılır. Statik/SSR sayfalar ve dokümantasyon için hızlıdır. JS ile yüklenen veya "
        "etkileşim gerektiren sayfalar için 'browse' aracını kullan."
    )
    parameters = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Okunacak sayfanın tam URL'si."},
            "css_selector": {"type": "string", "description": "Yalnızca bu CSS seçicisine odaklan (isteğe bağlı)."},
            "wait_for_selector": {"type": "string", "description": "Bu seçici görünene kadar bekle."},
            "js_code": {"type": "string", "description": "Yüklemeden sonra çalıştırılacak JS (kaydırma, tıklama)."},
            "max_chars": {"type": "integer", "description": "Dönen metin üst sınırı.", "default": 24000},
            "timeout_ms": {
                "type": "integer",
                "description": (
                    "Sayfa için istek zaman aşımı (ms). OTONOM_CRAWL4AI_TIMEOUT_S ile sınırlanır; "
                    "verilmezse yapılandırma değeri kullanılır."
                ),
            },
            "include_links": {
                "type": "boolean",
                "description": "Sayfadaki bağlantılar da dönsün mü (varsayılan true).",
                "default": True,
            },
        },
        "required": ["url"],
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raw_url = str(args.get("url") or "").strip()
        if not raw_url:
            raise ToolError("url zorunlu")
        url = await ctx.guard_url(raw_url)
        cfg = ctx.settings
        max_chars = int(args.get("max_chars") or cfg.crawl_max_chars)
        include_links = args.get("include_links")
        if include_links is None:
            include_links = True
        timeout_s = self._timeout_s(args, cfg)

        if cfg.crawl4ai_mode == "off":
            raise ToolError("read aracı kapalı (OTONOM_CRAWL4AI_MODE=off)")

        if cfg.crawl4ai_mode == "local":
            fetched = await self._local(url, args, include_links, timeout_s)
        else:
            fetched = await self._service(url, args, ctx, include_links, timeout_s)

        text = clean_text(fetched.text, max_chars=max_chars * 2)
        text_len = len(text.strip())
        if text_len < _MIN_TEXT_CHARS:
            return ToolResult.fail(
                f"sayfadan yeterli metin çıkarılamadı ({text_len} karakter, HTTP {fetched.status}). "
                "Dinamik/JS içerik veya engel sayfası olabilir; 'browse' aracını dene.",
                "crawl_empty",
            )

        injection = scan_injection(text)
        meta = {"url": url, "title": fetched.title, "status": fetched.status, "injection_flags": injection}
        if fetched.redirected_url:
            meta["redirected_url"] = fetched.redirected_url
        artifact = await ctx.memory.put_artifact(
            name=f"{fetched.title or url[:80]}.md",
            data=f"# {fetched.title}\n\nKaynak: {url}\n\n{text}",
            mime="text/markdown",
            task_id=ctx.task_id,
            meta=meta,
        )
        snippet = summarize_for_planner(text, 700)
        redirect_line = f"YÖNLENDİRİLDİ: {fetched.redirected_url}\n" if fetched.redirected_url else ""
        summary = (
            f"OKUNDU: {fetched.title or url}\nHTTP {fetched.status} · {text_len} karakter · "
            f"{len(fetched.links)} bağlantı\n{redirect_line}Özet: {snippet}"
        )
        if injection:
            summary = f"[!] enjeksiyon işareti: {','.join(injection)}\n{summary}"
        data: dict[str, Any] = {
            "url": url,
            "title": fetched.title,
            "status": fetched.status,
            "chars": text_len,
            "links": fetched.links[:40],
            "injection_flags": injection,
            "include_links": bool(include_links),
        }
        if fetched.redirected_url:
            data["redirected_url"] = fetched.redirected_url
        return ToolResult(
            ok=True,
            summary=summary[:4000],
            data=data,
            artifact=artifact,
            bytes=len(text.encode("utf-8")),
        )

    # ------------------------------------------------------------------ ayar
    @staticmethod
    def _timeout_s(args: dict[str, Any], cfg: Any) -> float:
        """İstenen zaman aşımını yapılandırma üst sınırına kırpar."""
        limit_s = max(1.0, float(cfg.crawl4ai_timeout_s))
        try:
            requested_ms = int(args.get("timeout_ms") or 0)
        except (TypeError, ValueError):
            requested_ms = 0
        if requested_ms <= 0:
            return limit_s
        return max(1.0, min(requested_ms / 1000.0, limit_s))

    # ------------------------------------------------------------------ service
    async def _service(
        self,
        url: str,
        args: dict[str, Any],
        ctx: ToolContext,
        include_links: bool,
        timeout_s: float,
    ) -> _Fetched:
        cfg = ctx.settings
        params: dict[str, Any] = {
            "cache_mode": "BYPASS",
            "word_count_threshold": cfg.crawl4ai_word_threshold,
            "excluded_tags": ["script", "style", "nav", "footer", "noscript"],
            "remove_forms": True,
            "verbose": False,
            "markdown_generator": {
                "type": "DefaultMarkdownGenerator",
                "params": {"content_filter": {"type": "PruningContentFilter", "params": {"threshold": 0.45}}},
            },
        }
        if args.get("css_selector"):
            params["css_selector"] = args["css_selector"]
        if args.get("wait_for_selector"):
            params["wait_for"] = f"css:{args['wait_for_selector']}"
        if args.get("js_code"):
            params["js_code"] = args["js_code"]

        body = {
            "urls": [url],
            "browser_config": {"type": "BrowserConfig", "params": {"headless": True, "verbose": False}},
            "crawler_config": {"type": "CrawlerRunConfig", "params": params},
        }
        headers = {"Content-Type": "application/json"}
        if cfg.crawl4ai_token:
            headers["Authorization"] = f"Bearer {cfg.crawl4ai_token}"

        endpoint = f"{cfg.crawl4ai_url.rstrip('/')}/crawl"
        resp = await ctx.http.post(endpoint, json=body, headers=headers, timeout=timeout_s)
        if resp.status_code in _RETRY_STATUS:
            # Geçici servis hatası: tek kez, kısa beklemeyle yinele.
            log.warning(
                "Crawl4AI HTTP %d; %.1f sn sonra tekrar denenecek", resp.status_code, _RETRY_DELAY_S
            )
            await asyncio.sleep(_RETRY_DELAY_S)
            resp = await ctx.http.post(endpoint, json=body, headers=headers, timeout=timeout_s)

        if resp.status_code == 401:
            raise ToolError("Crawl4AI kimlik doğrulaması başarısız (OTONOM_CRAWL4AI_TOKEN)")
        if resp.status_code == 404:
            # Bazı sürümlerde /crawl yok; /md uç noktasına düş.
            md_resp = await ctx.http.post(
                f"{cfg.crawl4ai_url.rstrip('/')}/md",
                json={"url": url, "f": "fit"},
                headers=headers,
                timeout=timeout_s,
            )
            if md_resp.status_code >= 400:
                raise ToolError(f"Crawl4AI HTTP {md_resp.status_code}: {md_resp.text[:200]}")
            md_payload = md_resp.json()
            text = md_payload.get("markdown") if isinstance(md_payload, dict) else str(md_payload)
            redirect = md_payload.get("redirected_url") if isinstance(md_payload, dict) else None
            return _Fetched(
                text=text or "",
                title="",
                status=200,
                links=[],
                url=url,
                redirected_url=str(redirect) if redirect else None,
            )
        if resp.status_code >= 400:
            raise ToolError(f"Crawl4AI HTTP {resp.status_code}: {resp.text[:300]}")

        payload = resp.json()
        results = payload.get("results") or []
        if not results:
            raise ToolError(f"Crawl4AI sonuç döndürmedi: {str(payload)[:200]}")
        first = results[0]
        if first.get("success") is False:
            raise ToolError(f"Crawl4AI hata: {first.get('error_message') or first.get('status_code')}")
        meta = _meta_of(first)
        return _Fetched(
            text=_markdown_of(first),
            title=str(meta.get("title") or "")[:200],
            status=int(first.get("status_code") or 200),
            links=self._links(first) if include_links else [],
            url=url,
            redirected_url=_redirect_of(first, url),
        )

    @staticmethod
    def _links(result: dict[str, Any]) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        links = result.get("links") or {}
        if isinstance(links, dict):
            for href in links.get("internal", []) or []:
                out.append({"text": "", "href": str(href)})
            for href in links.get("external", []) or []:
                out.append({"text": "", "href": str(href)})
        elif isinstance(links, list):
            for item in links:
                if isinstance(item, dict) and item.get("href"):
                    out.append({"text": str(item.get("text") or ""), "href": str(item["href"])})
        seen: set[str] = set()
        uniq = []
        for link in out:
            if link["href"] not in seen and link["href"].startswith("http"):
                seen.add(link["href"])
                uniq.append(link)
        return uniq

    # ------------------------------------------------------------------ local
    async def _local(
        self, url: str, args: dict[str, Any], include_links: bool, timeout_s: float
    ) -> _Fetched:
        try:
            from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
        except ImportError as exc:  # pragma: no cover - isteğe bağlı bağımlılık
            raise ToolError("crawl4ai kurulu değil: pip install '.[local-tools]'") from exc

        run_kwargs: dict[str, Any] = {
            "cache_mode": CacheMode.BYPASS,
            "word_count_threshold": 40,
            "page_timeout": int(timeout_s * 1000),
        }
        if args.get("css_selector"):
            run_kwargs["css_selector"] = args["css_selector"]
        if args.get("js_code"):
            run_kwargs["js_code"] = args["js_code"]
        if args.get("wait_for_selector"):
            run_kwargs["wait_for"] = f"css:{args['wait_for_selector']}"

        async with AsyncWebCrawler(config=BrowserConfig(headless=True)) as crawler:
            result = await crawler.arun(url=url, config=CrawlerRunConfig(**run_kwargs))
        if not getattr(result, "success", False):
            raise ToolError(f"Crawl4AI (local) hata: {getattr(result, 'error_message', 'bilinmiyor')}")
        md = ""
        markdown_obj = getattr(result, "markdown", None)
        if isinstance(markdown_obj, str):
            md = markdown_obj
        elif markdown_obj is not None:
            md = getattr(markdown_obj, "fit_markdown", None) or getattr(markdown_obj, "raw_markdown", None) or ""
        meta = getattr(result, "metadata", None) or {}
        title = str(meta.get("title") or "") if isinstance(meta, dict) else ""
        status = int(getattr(result, "status_code", 200) or 200)
        redirected = getattr(result, "redirected_url", None)
        if not redirected and isinstance(meta, dict):
            candidate = str(meta.get("url") or "").strip()
            if candidate.startswith(("http://", "https://")) and candidate != url:
                redirected = candidate
        if redirected and str(redirected) == url:
            redirected = None
        links: list[dict[str, str]] = []
        raw_links = getattr(result, "links", None) or {}
        if include_links and isinstance(raw_links, dict):
            for href in (raw_links.get("internal") or [])[:20]:
                links.append({"text": "", "href": str(href.get("href") if isinstance(href, dict) else href)})
            for href in (raw_links.get("external") or [])[:20]:
                links.append({"text": "", "href": str(href.get("href") if isinstance(href, dict) else href)})
        return _Fetched(
            text=md,
            title=title,
            status=status,
            links=[link for link in links if link["href"].startswith("http")],
            url=url,
            redirected_url=str(redirected) if redirected else None,
        )
