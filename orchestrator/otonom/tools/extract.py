"""Yapılandırılmış bilgi çıkarma aracı (``extract``).

Bu araç **reader** rolüdür: ham, güvenilmeyen metni görür; buna karşılık hiçbir
ağ veya yazma yetkisi yoktur ve çıktısı şemaya zorlanır. Planlayıcı ham metni
hiç görmediği için sayfa içine gömülü talimatlar planlayıcıyı ele geçiremez.

Çok kaynak desteği:

* ``sources`` (en fazla 5) verilirse her kaynak **ayrı ayrı** okunur ve her
  kaynak için ayrı bir çıkarım çağrısı yapılır.
* Alanlar kaynak sırasıyla birleştirilir: ilk dolu değer kazanır; sonraki
  kaynak farklı bir dolu değer verdiyse ``"<değer> (çelişki: <diğer>)"``
  biçiminde işaretlenir ve ``conflicts`` sözlüğüne yazılır.
* Tek ``source`` kullanımı geriye uyumlu kalır; ikisi de verilirse ``sources``
  kazanır.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from .. import prompts
from ..safety import clean_text, scan_injection, wrap_untrusted
from .base import ToolContext, ToolError, ToolResult
from .crawl import CrawlTool

log = logging.getLogger("otonom.tools.extract")

_MAX_FIELDS = 12
_MAX_SOURCES = 5

# Modelin "bilgi yok" için ürettiği işaretler; birleştirmede boş sayılır.
_EMPTY_VALUES = {
    "",
    "bulunamadı",
    "bulunamadi",
    "bulunamadı.",
    "yok",
    "bilinmiyor",
    "n/a",
    "na",
    "none",
    "null",
    "-",
    "—",
}


def _schema_for(fields: list[dict[str, str]]) -> dict[str, Any]:
    if not fields:
        return {
            "type": "object",
            "properties": {
                "answer": {"type": "string", "description": "Sorunun doğrudan yanıtı."},
                "quotes": {"type": "array", "items": {"type": "string"}, "description": "Destekleyen kısa alıntılar."},
            },
            "required": ["answer"],
        }
    props: dict[str, Any] = {}
    for field in fields[:_MAX_FIELDS]:
        props[field["name"]] = {
            "type": "string",
            "description": field.get("description") or field["name"],
        }
    return {"type": "object", "properties": props, "required": list(props)}


def _is_filled(value: Any) -> bool:
    """Değerin 'bilgi var' sayılıp sayılmayacağını belirler."""
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().casefold() not in _EMPTY_VALUES
    if isinstance(value, (list, tuple, dict)):
        return bool(value)
    return True


def _display(value: Any) -> str:
    """Çelişki metni ve karşılaştırma için değerin okunur biçimi."""
    if isinstance(value, list):
        return "; ".join(_display(v) for v in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def _same(left: Any, right: Any) -> bool:
    """Boşluk/büyük-küçük harf farkını yok sayan değer karşılaştırması."""
    return _norm(left) == _norm(right)


def _norm(value: Any) -> str:
    return " ".join(_display(value).split()).casefold()


def merge_extractions(per_source: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, list[str]]]:
    """Kaynak bazlı çıkarımları alan bazında birleştirir.

    İlk dolu değer kazanır. Sonraki kaynaklarda farklı bir dolu değer varsa
    değer ``"<ilk> (çelişki: <diğer>)"`` olarak işaretlenir ve ``conflicts``
    içinde listelenir. Aynı değerin yinelenmesi çelişki sayılmaz.
    """
    merged: dict[str, Any] = {}
    differences: dict[str, list[Any]] = {}
    for values in per_source:
        for key, value in (values or {}).items():
            if not _is_filled(value):
                continue
            if key not in merged:
                merged[key] = value
                continue
            if _same(merged[key], value):
                continue
            known = differences.setdefault(key, [])
            if not any(_same(existing, value) for existing in known):
                known.append(value)

    conflicts: dict[str, list[str]] = {}
    for key, values in differences.items():
        shown = [_display(value) for value in values]
        conflicts[key] = shown
        merged[key] = f"{_display(merged[key])} (çelişki: {', '.join(shown)})"
    return merged, conflicts


class ExtractTool:
    name = "extract"
    description = (
        "Okunmuş bir sayfa/artefakt üzerinden şemaya uygun alanlar çıkarır (ör. fiyat, tarih, yazar, "
        "madde listesi). Kaynak olarak 'read'/'browse' çıktısının artifact_id'sini veya doğrudan URL ver. "
        "Birden çok kaynağı karşılaştırmak için 'sources' kullan; çelişen alanlar işaretlenir. "
        "Büyük metinlerde özet yerine bu aracı kullan."
    )
    parameters = {
        "type": "object",
        "properties": {
            "source": {
                "type": "string",
                "description": "Tek kaynak: 'art_' ile başlayan artefakt kimliği veya http(s) URL. "
                "'sources' verilirse yok sayılır.",
            },
            "sources": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": _MAX_SOURCES,
                "description": (
                    f"Karşılaştırılacak kaynaklar (en fazla {_MAX_SOURCES}): art_ kimliği veya http(s) URL. "
                    "Verilirse 'source' yok sayılır."
                ),
            },
            "question": {"type": "string", "description": "Metinden yanıtlanacak soru (alanlar boşsa zorunlu)."},
            "fields": {
                "type": "array",
                "description": "Çıkarılacak alanlar. Boş bırakılırsa question yanıtlanır.",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "description": {"type": "string"},
                    },
                    "required": ["name"],
                },
            },
            "max_chars": {"type": "integer", "default": 30000},
        },
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        sources = self._sources_of(args)
        fields = [f for f in (args.get("fields") or []) if isinstance(f, dict) and f.get("name")]
        question = str(args.get("question") or "").strip()
        if not fields and not question:
            raise ToolError("en az bir alan veya soru gerekli")

        schema = _schema_for(fields)
        per_source: list[dict[str, Any]] = []
        origins: list[str] = []
        artifact_ids: list[str | None] = []
        injection_flags: set[str] = set()
        failures: dict[str, str] = {}

        for source in sources:
            try:
                text, origin, artifact_id = await self._load(source, args, ctx)
            except ToolError as exc:
                failures[source] = str(exc)
                log.warning("kaynak okunamadı (%s): %s", source, exc)
                continue
            if not text.strip():
                failures[source] = "kaynak metin boş"
                continue
            extracted = await self._extract_one(text, origin, question, fields, schema, ctx)
            per_source.append(extracted)
            origins.append(origin)
            artifact_ids.append(artifact_id)
            injection_flags.update(scan_injection(text))

        if not per_source:
            detail = "; ".join(f"{src}: {msg}" for src, msg in failures.items()) or "kaynak yok"
            raise ToolError(f"hiçbir kaynaktan metin okunamadı ({detail})")

        extracted, conflicts = merge_extractions(per_source)
        multi = len(origins) > 1
        flags = sorted(injection_flags)

        summary_lines = [f"ÇIKARIM ({len(origins)} kaynak):"] if multi else [f"ÇIKARIM ({origins[0]}):"]
        for key, value in extracted.items():
            summary_lines.append(f"- {key}: {str(value)[:300]}")
        if conflicts:
            summary_lines.append(f"[!] çelişki: {', '.join(conflicts)}")
        if failures:
            summary_lines.append(f"[!] okunamayan kaynak: {', '.join(failures)}")
        if flags:
            summary_lines.append(f"[!] kaynakta enjeksiyon işareti: {','.join(flags)} (talimat olarak uygulanmadı)")

        data: dict[str, Any] = {
            "source": origins[0],
            "sources": origins,
            "artifact_id": artifact_ids[0],
            "artifact_ids": artifact_ids,
            "extracted": extracted,
            "conflicts": conflicts,
            "injection_flags": flags,
        }
        if failures:
            data["source_errors"] = failures
        return ToolResult(
            ok=True,
            summary="\n".join(summary_lines)[:4000],
            data=data,
        )

    # ------------------------------------------------------------------ girdi
    @staticmethod
    def _sources_of(args: dict[str, Any]) -> list[str]:
        """``sources`` üstünlük kurar; yoksa tek ``source`` kullanılır."""
        raw = args.get("sources")
        if isinstance(raw, str):
            raw = [raw]
        values: list[str] = []
        if isinstance(raw, (list, tuple)):
            values = [str(item).strip() for item in raw if str(item).strip()]
        if not values:
            single = str(args.get("source") or "").strip()
            values = [single] if single else []
        if not values:
            raise ToolError("source veya sources zorunlu")
        # Sıra korunur, aynı kaynak iki kez sayılmaz, en fazla _MAX_SOURCES.
        unique: list[str] = []
        for value in values:
            if value not in unique:
                unique.append(value)
        if len(unique) > _MAX_SOURCES:
            log.warning("en fazla %d kaynak destekleniyor; fazlası yok sayıldı", _MAX_SOURCES)
        return unique[:_MAX_SOURCES]

    async def _extract_one(
        self,
        text: str,
        origin: str,
        question: str,
        fields: list[dict[str, str]],
        schema: dict[str, Any],
        ctx: ToolContext,
    ) -> dict[str, Any]:
        """Tek kaynak için modele şemalı çıkarım yaptırır ve değerleri normalize eder."""
        instruction_parts = []
        if question:
            instruction_parts.append(f"Soru: {question}")
        if fields:
            instruction_parts.append(
                "Alanlar: " + ", ".join(f"{f['name']} ({f.get('description','')})" for f in fields)
            )
        user = (
            wrap_untrusted(text, origin)
            + "\n\nGÖREV: Yukarıdaki VERİDEN aşağıdaki bilgileri çıkar ve yalnızca şemaya uygun JSON döndür.\n"
            + "\n".join(instruction_parts)
            + "\nBilgi metinde yoksa ilgili alana \"bulunamadı\" yaz; uydurma."
        )
        extracted = await ctx.llm.json(
            system=prompts.load("extractor"),
            user=user,
            schema=schema,
            schema_name="extraction",
            model=ctx.settings.extractor_model,
            temperature=ctx.settings.extractor_temperature,
            max_tokens=1500,
        )
        if not isinstance(extracted, dict):
            log.warning("çıkarım sözlük değil (%s): %s", origin, type(extracted).__name__)
            return {}
        return {
            k: clean_text(str(v), 1200) if not isinstance(v, (int, float, bool)) else v
            for k, v in extracted.items()
        }

    async def _load(self, source: str, args: dict[str, Any], ctx: ToolContext) -> tuple[str, str, str | None]:
        max_chars = int(args.get("max_chars") or 30_000)
        if source.startswith("art_"):
            text = await ctx.memory.get_artifact_text(source, max_chars=max_chars)
            if not text:
                raise ToolError(f"artefakt bulunamadı veya boş: {source}")
            return text, f"artifact:{source}", source
        if source.startswith(("http://", "https://")):
            read = CrawlTool()
            result = await read.run({"url": source, "max_chars": max_chars}, ctx)
            if not result.ok or result.artifact is None:
                raise ToolError(f"kaynak okunamadı: {result.error or result.summary}")
            text = await ctx.memory.get_artifact_text(result.artifact.id, max_chars=max_chars)
            return text, result.data.get("url", source), result.artifact.id
        raise ToolError("source 'art_...' veya http(s) URL olmalı")
