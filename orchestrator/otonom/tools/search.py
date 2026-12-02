"""SearXNG arama aracı (JSON API).

Gereksinim: SearXNG ``settings.yml`` içinde ``search.formats`` listesinde
``json`` bulunmalı, aksi halde API 403 döner.

Dayanıklılık notları:

* 429 ve 5xx yanıtlarında iki kez (0,8 sn ve 2 sn bekleyerek) tekrar denenir.
* ``engines`` parametresi SearXNG'de yaygın ama belgelenmemiş bir parametredir;
  400 dönerse parametre atılıp istek yinelenir.
* Sonuç boşsa dil filtresi kaldırılarak bir kez daha denenir (dil yanlış
  algılandığında sonuç kaybını önler).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from ..config import Settings
from ..safety import clean_text, summarize_for_planner
from .base import ToolContext, ToolError, ToolResult

log = logging.getLogger("otonom.tools.search")

_TRACKING_PREFIXES = ("utm_", "ref_", "fbclid", "gclid", "mc_cid", "mc_eid", "yclid")

# Yeniden deneme takvimi: 429/5xx için en fazla iki tekrar (toplam üç istek).
_RETRY_DELAYS: tuple[float, ...] = (0.8, 2.0)


def canonical_url(url: str) -> str:
    """İzleme parametrelerini ve fragmentı atar; tekilleştirme için kullanılır."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.strip()
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith(_TRACKING_PREFIXES)
    ]
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, urlencode(query), ""))


def _unresponsive_note(unresponsive: Any) -> str:
    """Yanıt vermeyen motorları özetin sonuna eklenecek tek satıra çevirir."""
    if not unresponsive:
        return ""
    items: list[str] = []
    for entry in unresponsive[:5]:
        if isinstance(entry, (list, tuple)):
            parts = [str(p) for p in entry[:2] if p is not None]
            items.append(parts[0] + (f" ({parts[1]})" if len(parts) > 1 else ""))
        else:
            items.append(str(entry))
    return "\nNot: yanıt vermeyen motorlar: " + ", ".join(items) if items else ""


class SearchTool:
    name = "search"
    description = (
        "SearXNG üzerinden web araması yapar. Güncel bilgi, haber, doküman veya site keşfi için ilk adım. "
        "Sonuçlar başlık + URL + kısa özet olarak döner; sayfa içeriği için 'read' aracını kullan."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Arama sorgusu; doğal dil veya anahtar kelime."},
            "categories": {
                "type": "string",
                "description": "SearXNG kategorisi: general, news, science, it, images.",
                "default": "general",
            },
            "time_range": {
                "type": "string",
                "enum": ["day", "week", "month", "year"],
                "description": "Zaman filtresi; güncel olaylar için kullan.",
            },
            "max_results": {"type": "integer", "minimum": 1, "maximum": 15, "default": 8},
            "language": {
                "type": "string",
                "description": "Dil kodu (tr, en, de...). Varsayılan yapılandırmadan gelir.",
            },
            "engines": {
                "type": "string",
                "description": "Virgüllü motor listesi (ör. 'google,bing'). Desteklenmezse yok sayılır.",
            },
        },
        "required": ["query"],
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        query = str(args.get("query", "")).strip()
        if len(query) < 2:
            raise ToolError("arama sorgusu çok kısa")
        cfg = ctx.settings
        max_results = int(args.get("max_results") or cfg.search_max_results)
        max_results = max(1, min(max_results, 15))
        params: dict[str, Any] = {
            "q": query,
            "format": "json",
            "language": args.get("language") or cfg.searxng_language,
            "categories": args.get("categories") or cfg.searxng_categories,
            "safesearch": cfg.searxng_safesearch,
            "pageno": int(args.get("pageno") or 1),
        }
        if args.get("time_range"):
            params["time_range"] = args["time_range"]
        if not params.get("language"):
            # Boş dil parametresi SearXNG'yi bazı sürümlerde bozar; hiç gönderme.
            params.pop("language", None)

        engines = str(args.get("engines") or "").strip()
        if engines:
            params["engines"] = engines

        resp, payload = await self._request(params, ctx)
        results, artifacts = self._parse(payload, max_results, cfg)

        language_fallback = False
        if not results and params.get("language"):
            # Dil filtresi sonucu boşaltmış olabilir: parametresiz bir kez dene.
            log.info("sonuç boş; dil parametresi olmadan tekrar deneniyor (dil=%s)", params["language"])
            params.pop("language", None)
            language_fallback = True
            resp, payload = await self._request(params, ctx)
            results, artifacts = self._parse(payload, max_results, cfg)

        note = _unresponsive_note(artifacts["unresponsive"])
        extra = {"language_fallback": True} if language_fallback else {}
        if not results:
            return ToolResult(
                ok=True,
                summary=(
                    f"'{query}' için sonuç bulunamadı. Farklı anahtar kelime veya kategori dene." + note
                )[:4000],
                data={"query": query, "results": [], **artifacts, **extra},
                bytes=len(resp.content),
            )

        lines = [f"'{query}' için {len(results)} sonuç:"]
        for i, r in enumerate(results, 1):
            published = f" [{r['published']}]" if r.get("published") else ""
            lines.append(f"{i}. {r['title']}{published}\n   {r['url']}\n   {summarize_for_planner(r['snippet'], 220)}")
        summary = "\n".join(lines) + note
        return ToolResult(
            ok=True,
            summary=summary[:4000],
            data={"query": query, "results": results, **artifacts, **extra},
            bytes=len(resp.content),
        )

    # ------------------------------------------------------------------ HTTP
    async def _request(self, params: dict[str, Any], ctx: ToolContext) -> tuple[httpx.Response, dict[str, Any]]:
        """Tek mantıksal arama isteği: tekrarlar, 400/engines düşüşü ve JSON ayrıştırma."""
        resp = await self._get(params, ctx)
        if resp.status_code == 400 and "engines" in params:
            # Belgelenmemiş parametre bazı sürümlerde reddedilir; onsuz dene.
            log.warning("SearXNG 'engines' parametresini reddetti (HTTP 400); parametresiz deneniyor")
            params.pop("engines", None)
            resp = await self._get(params, ctx)
        if resp.status_code == 403:
            raise ToolError(
                "SearXNG JSON API kapalı görünüyor (HTTP 403). settings.yml içinde search.formats: [html, json] "
                "tanımlayın ve limiter'ı programatik erişim için yapılandırın.",
                "search_json_disabled",
            )
        if resp.status_code == 429:
            raise ToolError(
                "SearXNG hız sınırı (HTTP 429): yeniden denemeler tükendi; daha sonra tekrar deneyin.",
                "search_rate_limited",
            )
        if resp.status_code >= 400:
            raise ToolError(f"SearXNG HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise ToolError("SearXNG JSON döndürmedi; format=json etkin mi?") from exc
        return resp, payload if isinstance(payload, dict) else {}

    async def _get(self, params: dict[str, Any], ctx: ToolContext) -> httpx.Response:
        """429/5xx için geri çekilmeli istek; zaman aşımını kendi koduna çevirir."""
        cfg = ctx.settings
        url = f"{cfg.searxng_url.rstrip('/')}/search"
        attempts = len(_RETRY_DELAYS) + 1
        resp: httpx.Response | None = None
        for attempt in range(attempts):
            log.info(
                "search isteği %d/%d (q=%r, dil=%s, motorlar=%s)",
                attempt + 1,
                attempts,
                params.get("q"),
                params.get("language", "-"),
                params.get("engines", "-"),
            )
            try:
                resp = await ctx.http.get(
                    url,
                    params=params,
                    headers={"Accept": "application/json"},
                    timeout=cfg.searxng_timeout_s,
                )
            except httpx.TimeoutException as exc:
                # Zaman aşımı tekrar denenmez: aynı gecikmeyi ikinci kez ödemek pahalı.
                raise ToolError(
                    f"ağ hatası: SearXNG isteği zaman aşımına uğradı ({cfg.searxng_timeout_s:.0f}s)",
                    "search_timeout",
                ) from exc
            retryable = resp.status_code == 429 or resp.status_code >= 500
            if not retryable or attempt >= len(_RETRY_DELAYS):
                break
            delay = _RETRY_DELAYS[attempt]
            log.warning(
                "SearXNG HTTP %d; %.1f sn sonra tekrar denenecek (%d/%d)",
                resp.status_code,
                delay,
                attempt + 1,
                len(_RETRY_DELAYS),
            )
            await asyncio.sleep(delay)
        assert resp is not None  # döngü en az bir kez çalışır
        return resp

    # ------------------------------------------------------------------ parse
    @staticmethod
    def _parse(
        payload: dict[str, Any], max_results: int, cfg: Settings
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """SearXNG yanıtını planlayıcıya uygun, tekilleştirilmiş listeye çevirir."""
        seen: set[str] = set()
        results: list[dict[str, Any]] = []
        for item in payload.get("results") or []:
            url = canonical_url(str(item.get("url") or ""))
            if not url or url in seen:
                continue
            seen.add(url)
            results.append(
                {
                    "title": clean_text(str(item.get("title") or url), 200),
                    "url": url,
                    "snippet": clean_text(str(item.get("content") or ""), cfg.search_result_snippet_chars),
                    "engine": item.get("engine"),
                    "published": item.get("publishedDate") or item.get("published_date"),
                    "score": item.get("score"),
                }
            )
            if len(results) >= max_results:
                break
        artifacts = {
            "answers": payload.get("answers") or [],
            "suggestions": payload.get("suggestions") or [],
            "unresponsive": payload.get("unresponsive_engines") or [],
        }
        return results, artifacts
