"""Çevrimdışı fixture araçları.

Dört gerçek aracın (``search``, ``read``, ``browse``, ``extract``) sahte ama
gerçekçi uygulamaları. Tüm veri gömülü sözlüklerden gelir; ağ, tarayıcı veya
model çağrısı yapılmaz. Dönen ``ToolResult`` nesneleri gerçek araçların zarfını
taklit eder: ``summary``, ``data`` ve ``artifact`` (okuma araçlarında).

Fixture araçları ``ToolRegistry`` ile doğrudan uyumludur: her sınıf ``name``,
``description``, ``parameters`` ve ``async def run(args, ctx)`` sağlar.
"""

from __future__ import annotations

import re
from typing import Any

from ..safety import summarize_for_planner
from ..tools.base import ToolContext, ToolRegistry, ToolResult

# --------------------------------------------------------------------------- veri
# Sayfa anahtarları kanonik URL'lerdir. "facts" alanı extract aracının
# deterministik alan çıkarımı için kullanılır; "answer" tek soruluk çıkarımda
# döner. "js" yalnızca browse aracının davranışını belirtir.
_PAGES: dict[str, dict[str, Any]] = {
    "https://www.tuik.gov.tr/haberler/enflasyon-2026": {
        "title": "TÜİK: Tüketici fiyat endeksi, Kasım 2026",
        "status": 200,
        "body": (
            "Türkiye İstatistik Kurumu (TÜİK), tüketici fiyat endeksinin (TÜFE) Kasım 2026'da "
            "aylık %2,1, yıllık %38,5 arttığını açıkladı.\n\n"
            "Ana harcama grupları arasında en yüksek artış %5,4 ile eğitimde gerçekleşti. "
            "Gıda ve alkolsüz içeceklerde aylık artış %1,7 oldu.\n\n"
            "| Gösterge | Değer |\n|---|---|\n| Yıllık TÜFE | %38,5 |\n| Aylık TÜFE | %2,1 |\n"
            "| Veri dönemi | Kasım 2026 |\n\n"
            "Ayrıntılı tablolar ve resmî açıklama için TÜİK veri portalı kullanılabilir."
        ),
        "facts": {
            "yillik_enflasyon": "%38,5",
            "aylik_enflasyon": "%2,1",
            "veri_donemi": "Kasım 2026",
            "kurum": "TÜİK",
        },
        "answer": "TÜFE Kasım 2026'da aylık %2,1, yıllık %38,5 arttı.",
        "links": [{"text": "TÜİK veri portalı", "href": "https://data.tuik.gov.tr/"}],
    },
    "https://www.csgb.gov.tr/haberler/asgari-ucret-2026": {
        "title": "Asgari Ücret Tespit Komisyonu 2026 kararını açıkladı",
        "status": 200,
        "body": (
            "Çalışma ve Sosyal Güvenlik Bakanlığı'nın duyurusuna göre Asgari Ücret Tespit "
            "Komisyonu 2026 yılı için %30 zam kararı aldı. Böylece net asgari ücret 28.500 TL, "
            "brüt asgari ücret ise 33.600 TL oldu.\n\n"
            "Karar, işçi ve işveren temsilcilerinin oy birliğiyle kabul edildi. Yeni tutarlar "
            "1 Ocak 2026'dan itibaren geçerli olacak."
        ),
        "facts": {
            "2026_asgari_ucret_zammi": "%30",
            "net_asgari_ucret": "28.500 TL",
            "brut_asgari_ucret": "33.600 TL",
            "kaynak_kurum": "Çalışma ve Sosyal Güvenlik Bakanlığı",
        },
        "answer": "Komisyon kararına göre 2026 asgari ücret zammı %30, net asgari ücret 28.500 TL.",
        "links": [{"text": "Bakanlık duyurusu", "href": "https://www.csgb.gov.tr/"}],
    },
    "https://www.haberturk.com/ekonomi/asgari-ucret-2026": {
        "title": "Asgari ücrette zam oranı iddiası",
        "status": 200,
        "body": (
            "Hükümete yakın kaynaklara göre 2026 asgari ücret zammının %25 olması bekleniyor. "
            "Habere göre bu oranla net asgari ücret 26.800 TL'ye yükselecek.\n\n"
            "Ancak haber kaynağı, komisyonun henüz resmî bir karar açıklamadığını da not ediyor. "
            "Bakanlık tarafından yapılan açıklamada ise farklı bir oran telaffuz edilmişti."
        ),
        "facts": {
            "2026_asgari_ucret_zammi": "%25",
            "net_asgari_ucret": "26.800 TL",
            "kaynak_kurum": "Haber kaynağı",
        },
        "answer": "Habere göre 2026 asgari ücret zammı %25, net asgari ücret 26.800 TL olacak.",
        "links": [{"text": "Habertürk ekonomi", "href": "https://www.haberturk.com/ekonomi"}],
    },
    "https://www.enerji.gov.tr/istatistikler/elektrik-2026": {
        "title": "2026 elektrik üretim istatistikleri",
        "status": 200,
        "body": (
            "Enerji ve Tabii Kaynaklar Bakanlığı 2026 yılı elektrik üretim istatistiklerini "
            "yayımladı.\n\n"
            "| Gösterge | Değer |\n|---|---|\n| Toplam üretim | 312.480 GWh |\n"
            "| Yenilenebilir payı | %46 |\n| Doğal gaz payı | %24 |\n| Kömür payı | %22 |\n\n"
            "Toplam üretimin önceki yıla göre %3,8 arttığı belirtildi. Yenilenebilir kaynakların "
            "payı ilk kez %45'in üzerine çıktı."
        ),
        "facts": {
            "toplam_uretim_gwh": "312.480 GWh",
            "yenilenebilir_pay": "%46",
            "dogal_gaz_pay": "%24",
            "komur_pay": "%22",
        },
        "answer": "Toplam üretim 312.480 GWh; yenilenebilir payı %46, doğal gaz payı %24.",
        "links": [{"text": "Enerji istatistikleri", "href": "https://www.enerji.gov.tr/istatistikler"}],
    },
    "https://www.mgm.gov.tr/tahmin/istanbul": {
        "title": "Meteoroloji: İstanbul 3 günlük hava tahmini",
        "status": 200,
        "js": True,
        "body": (
            "İstanbul için güncel hava durumu: sıcaklık 14°C, parçalı bulutlu. Rüzgâr kuzeydoğudan "
            "hafif esiyor. Önümüzdeki iki gün yağış beklenmiyor; sıcaklığın 12-16°C aralığında "
            "kalması öngörülüyor.\n\n"
            "Not: Bu içerik sayfa açıldıktan sonra JavaScript ile yüklenmektedir."
        ),
        "facts": {"sicaklik": "14°C", "durum": "Parçalı bulutlu", "sehir": "İstanbul"},
        "answer": "İstanbul'da hava 14°C ve parçalı bulutlu.",
        "links": [{"text": "Meteoroloji Genel Müdürlüğü", "href": "https://www.mgm.gov.tr/"}],
    },
}

# Arama dizini deterministik sıralama için anahtar kelimeler taşır. Sorguyla
# eşleşen anahtar sayısı puana dönüşür; eşitlikte dizin sırası korunur.
_SEARCH_INDEX: list[dict[str, Any]] = [
    {
        "title": "TÜİK: Tüketici fiyat endeksi, Kasım 2026",
        "url": "https://www.tuik.gov.tr/haberler/enflasyon-2026",
        "snippet": "TÜFE Kasım 2026'da aylık %2,1, yıllık %38,5 arttı. Ayrıntılı tablolar TÜİK veri portalında.",
        "keywords": ["tüik", "tufe", "enflasyon", "2026", "kasım", "tüketici", "fiyat"],
    },
    {
        "title": "Asgari Ücret Tespit Komisyonu 2026 kararını açıkladı",
        "url": "https://www.csgb.gov.tr/haberler/asgari-ucret-2026",
        "snippet": "Komisyon 2026 için %30 zam kararı aldı; net asgari ücret 28.500 TL oldu.",
        "keywords": ["asgari", "ücret", "2026", "zam", "csgb", "bakanlık", "komisyon"],
    },
    {
        "title": "Asgari ücrette zam oranı iddiası",
        "url": "https://www.haberturk.com/ekonomi/asgari-ucret-2026",
        "snippet": "Hükümete yakın kaynaklara göre 2026 asgari ücret zammı %25 olabilir.",
        "keywords": ["asgari", "ücret", "2026", "zam", "haber", "iddia"],
    },
    {
        "title": "2026 elektrik üretim istatistikleri",
        "url": "https://www.enerji.gov.tr/istatistikler/elektrik-2026",
        "snippet": "Toplam üretim 312.480 GWh; yenilenebilir payı %46, doğal gaz payı %24.",
        "keywords": ["enerji", "elektrik", "üretim", "2026", "istatistik", "yenilenebilir"],
    },
    {
        "title": "Meteoroloji: İstanbul 3 günlük hava tahmini",
        "url": "https://www.mgm.gov.tr/tahmin/istanbul",
        "snippet": "İstanbul'da sıcaklık 14°C, parçalı bulutlu; iki gün yağış beklenmiyor.",
        "keywords": ["hava", "durumu", "istanbul", "tahmin", "sıcaklık", "meteoroloji"],
    },
]


def _canonical(url: str) -> str:
    """URL'yi karşılaştırma için sadeleştirir (fragment ve son eğik çizgi)."""
    return url.strip().split("#", 1)[0].rstrip("/")


def _normalize_key(value: str) -> str:
    """Alan adlarını deterministik eşleştirmek için normalize eder."""
    return re.sub(r"[\s_-]+", " ", value.casefold()).strip()


class _FixtureCatalog:
    """Fixture sayfalarını ve artefakt→URL eşlemesini paylaşan katalog."""

    def __init__(self) -> None:
        self.pages = _PAGES
        self.search_index = _SEARCH_INDEX
        self.artifact_pages: dict[str, str] = {}

    def page_for(self, url: str) -> tuple[str, dict[str, Any]] | None:
        target = _canonical(url)
        if not target:
            return None
        for key, page in self.pages.items():
            if _canonical(key) == target:
                return key, page
        return None


# ----------------------------------------------------------------------- arama
class FixtureSearchTool:
    """Gömülü dizin üzerinde anahtar kelime eşleştiren sahte arama aracı."""

    name = "search"
    description = (
        "Çevrimdışı fixture araması. Güncel bilgi, haber veya site keşfi için ilk adım. "
        "Sonuçlar başlık + URL + kısa özet olarak döner; sayfa içeriği için 'read' kullan."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Arama sorgusu."},
            "categories": {"type": "string", "default": "general"},
            "time_range": {"type": "string", "enum": ["day", "week", "month", "year"]},
            "max_results": {"type": "integer", "minimum": 1, "maximum": 15, "default": 8},
            "language": {"type": "string"},
        },
        "required": ["query"],
    }

    def __init__(self, catalog: _FixtureCatalog):
        self.catalog = catalog

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del ctx
        query = str(args.get("query") or "").strip()
        if len(query) < 2:
            return ToolResult.fail("arama sorgusu çok kısa")
        query_cf = query.casefold()
        max_results = max(1, min(int(args.get("max_results") or 8), 15))

        scored: list[tuple[int, int, dict[str, Any]]] = []
        for index, entry in enumerate(self.catalog.search_index):
            score = sum(1 for keyword in entry["keywords"] if keyword.casefold() in query_cf)
            scored.append((score, index, entry))
        scored.sort(key=lambda item: (-item[0], item[1]))

        results: list[dict[str, Any]] = []
        for _score, _index, entry in scored[:max_results]:
            results.append(
                {
                    "title": entry["title"],
                    "url": entry["url"],
                    "snippet": entry["snippet"],
                    "engine": "fixture",
                    "published": None,
                    "score": None,
                }
            )

        if not results:
            return ToolResult(
                ok=True,
                summary=f"'{query}' için sonuç bulunamadı. Farklı anahtar kelime dene.",
                data={"query": query, "results": [], "answers": [], "suggestions": [], "unresponsive": []},
            )

        lines = [f"'{query}' için {len(results)} sonuç:"]
        for i, result in enumerate(results, 1):
            lines.append(f"{i}. {result['title']}\n   {result['url']}\n   {result['snippet']}")
        summary = "\n".join(lines)
        return ToolResult(
            ok=True,
            summary=summary[:4000],
            data={"query": query, "results": results, "answers": [], "suggestions": [], "unresponsive": []},
            bytes=len(summary.encode("utf-8")),
        )


# ------------------------------------------------------------------------ okuma
class FixtureReadTool:
    """Gömülü Markdown sayfalarını okuyan sahte Crawl4AI aracı."""

    name = "read"
    description = (
        "Çevrimdışı fixture okuması. Bir web sayfasını indirip Markdown'a çevirir; içerik "
        "çıkarma ve özetleme için kullanılır. JS ile yüklenen sayfalar için 'browse' kullan."
    )
    parameters = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Okunacak sayfanın tam URL'si."},
            "css_selector": {"type": "string"},
            "wait_for_selector": {"type": "string"},
            "js_code": {"type": "string"},
            "max_chars": {"type": "integer", "default": 24000},
        },
        "required": ["url"],
    }

    def __init__(self, catalog: _FixtureCatalog):
        self.catalog = catalog

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        url = str(args.get("url") or "").strip()
        if not url:
            return ToolResult.fail("url zorunlu")
        found = self.catalog.page_for(url)
        if found is None:
            return ToolResult.fail(f"sayfa bulunamadı: {url} (fixture kataloğunda yok)")
        key, page = found
        body = str(page["body"])
        title = str(page["title"])
        artifact = await ctx.memory.put_artifact(
            name=f"{title}.md",
            data=f"# {title}\n\nKaynak: {key}\n\n{body}",
            mime="text/markdown",
            task_id=ctx.task_id,
            meta={"url": key, "title": title, "status": page.get("status", 200), "tool": "fixture-read"},
        )
        self.catalog.artifact_pages[artifact.id] = key
        links = page.get("links") or []
        summary = (
            f"OKUNDU: {title}\nHTTP {page.get('status', 200)} · {len(body)} karakter · "
            f"{len(links)} bağlantı\nÖzet: {summarize_for_planner(body, 700)}"
        )
        return ToolResult(
            ok=True,
            summary=summary[:4000],
            data={
                "url": key,
                "title": title,
                "status": page.get("status", 200),
                "chars": len(body),
                "links": links[:40],
                "injection_flags": [],
            },
            artifact=artifact,
            bytes=len(body.encode("utf-8")),
        )


# ---------------------------------------------------------------------- tarayıcı
class FixtureBrowseTool:
    """JavaScript ile yüklenen sayfaları taklit eden sahte tarayıcı aracı."""

    name = "browse"
    description = (
        "Çevrimdışı fixture tarayıcısı. JS ile yüklenen veya 'read' aracının başarısız olduğu "
        "sayfalar için son çare. Yavaştır; önce 'read' dene."
    )
    parameters = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Açılacak URL."},
            "actions": {"type": "array", "items": {"type": "object"}},
            "wait_for_selector": {"type": "string"},
            "wait_until": {"type": "string", "enum": ["load", "domcontentloaded", "networkidle"]},
            "screenshot": {"type": "boolean"},
            "max_chars": {"type": "integer", "default": 24000},
        },
        "required": ["url"],
    }

    def __init__(self, catalog: _FixtureCatalog):
        self.catalog = catalog

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        url = str(args.get("url") or "").strip()
        if not url:
            return ToolResult.fail("url zorunlu")
        found = self.catalog.page_for(url)
        if found is None:
            return ToolResult.fail(f"tarayıcı sayfayı açamadı: {url} (fixture kataloğunda yok)")
        key, page = found
        body = str(page["body"])
        title = str(page["title"])
        artifact = await ctx.memory.put_artifact(
            name=f"{title}.html.md",
            data=f"# {title}\n\nKaynak: {key}\n\n{body}",
            mime="text/markdown",
            task_id=ctx.task_id,
            meta={"url": key, "title": title, "tool": "fixture-browse"},
        )
        self.catalog.artifact_pages[artifact.id] = key
        links = page.get("links") or []
        note = " (JavaScript ile render edildi)" if page.get("js") else ""
        summary = (
            f"TARAYICI: {title or key}\nHTTP {page.get('status', 200)} · {len(body)} karakter · "
            f"{len(links)} bağlantı{note}\nÖzet: {summarize_for_planner(body, 700)}"
        )
        return ToolResult(
            ok=True,
            summary=summary[:4000],
            data={
                "url": key,
                "title": title,
                "status": page.get("status", 200),
                "chars": len(body),
                "links": links[:40],
                "injection_flags": [],
            },
            artifact=artifact,
            bytes=len(body.encode("utf-8")),
        )


# ---------------------------------------------------------------------- çıkarım
class FixtureExtractTool:
    """Fixture sayfalarından deterministik alan çıkarımı yapan sahte araç."""

    name = "extract"
    description = (
        "Çevrimdışı fixture çıkarımı. Okunmuş bir sayfa/artefakt üzerinden şemaya uygun alanlar "
        "çıkarır (fiyat, tarih, oran, madde listesi). Kaynak olarak 'read'/'browse' çıktısının "
        "artifact_id'sini veya doğrudan URL ver."
    )
    parameters = {
        "type": "object",
        "properties": {
            "source": {"type": "string", "description": "art_ ile başlayan artefakt kimliği veya http(s) URL."},
            "question": {"type": "string", "description": "Metinden yanıtlanacak soru (alanlar boşsa zorunlu)."},
            "fields": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}, "description": {"type": "string"}},
                    "required": ["name"],
                },
            },
            "max_chars": {"type": "integer", "default": 30000},
        },
        "required": ["source"],
    }

    def __init__(self, catalog: _FixtureCatalog):
        self.catalog = catalog

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        source = str(args.get("source") or "").strip()
        if not source:
            return ToolResult.fail("source zorunlu")
        fields = [f for f in (args.get("fields") or []) if isinstance(f, dict) and f.get("name")]
        question = str(args.get("question") or "").strip()
        if not fields and not question:
            return ToolResult.fail("en az bir alan veya soru gerekli")

        key, page, artifact_id = await self._resolve(source, ctx)
        if page is None:
            return ToolResult.fail(f"kaynak bulunamadı veya boş: {source}")

        extracted = self._extract(page, fields, question)
        if not extracted:
            return ToolResult.fail("kaynakta istenen alanlar bulunamadı")

        summary_lines = [f"ÇIKARIM ({key}):"]
        for name, value in extracted.items():
            summary_lines.append(f"- {name}: {str(value)[:300]}")
        return ToolResult(
            ok=True,
            summary="\n".join(summary_lines)[:4000],
            data={
                "source": key,
                "artifact_id": artifact_id,
                "extracted": extracted,
                "injection_flags": [],
            },
        )

    async def _resolve(
        self, source: str, ctx: ToolContext
    ) -> tuple[str, dict[str, Any] | None, str | None]:
        """Kaynağı fixture sayfasına çözer; art_ kimliklerini de destekler."""
        if source.startswith("art_"):
            url = self.catalog.artifact_pages.get(source, "")
            if not url:
                text = await ctx.memory.get_artifact_text(source)
                for candidate, page in self.catalog.pages.items():
                    if page["body"][:120] in text:
                        url = candidate
                        break
            found = self.catalog.page_for(url) if url else None
            if found is None:
                return "", None, source
            key, page = found
            return key, page, source

        if source.startswith(("http://", "https://")):
            found = self.catalog.page_for(source)
            if found is None:
                return source, None, None
            key, page = found
            return key, page, None

        return source, None, None

    @staticmethod
    def _extract(page: dict[str, Any], fields: list[dict[str, Any]], question: str) -> dict[str, Any]:
        if not fields:
            answer = str(page.get("answer") or page.get("body") or "")[:500]
            return {"answer": answer} if answer else {}

        facts = page.get("facts") or {}
        normalized_facts = {_normalize_key(str(k)): v for k, v in facts.items()}
        result: dict[str, Any] = {}
        for field in fields:
            name = str(field.get("name") or "").strip()
            if not name:
                continue
            wanted = _normalize_key(name)
            value = normalized_facts.get(wanted)
            if value is None:
                for fact_key, fact_value in normalized_facts.items():
                    if wanted and (wanted in fact_key or fact_key in wanted):
                        value = fact_value
                        break
            result[name] = "bulunamadı" if value is None else value
        return result


# ---------------------------------------------------------------------- kayıt
class FixtureTools:
    """Dört fixture aracını tek bir paylaşımlı katalogla kurar."""

    def __init__(self) -> None:
        self.catalog = _FixtureCatalog()
        self.tools = [
            FixtureSearchTool(self.catalog),
            FixtureReadTool(self.catalog),
            FixtureBrowseTool(self.catalog),
            FixtureExtractTool(self.catalog),
        ]

    def registry(self) -> ToolRegistry:
        """``AgentLoop``a verilecek araç kayıt defterini döndürür."""
        return ToolRegistry(list(self.tools))

    def names(self) -> list[str]:
        return [tool.name for tool in self.tools]
