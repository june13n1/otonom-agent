"""Camoufox ile etkileşimli tarayıcı aracı (``browse``).

JS ile render edilen, giriş/ tıklama gerektiren veya bot koruması olan sayfalar
için son çare aracıdır. Varsayılan kip, tarayıcının ayrı bir konteynerde
çalıştığı ``service`` kipidir (bkz. ``services/camoufox``).

Davranış notları:

* Servis 5xx dönerse 1,5 sn beklenip **bir kez** yinelenir.
* Zaman aşımında tekrar **yoktur**: tarayıcı turu pahalıdır, aynı gecikmeyi iki
  kez ödemek bütçeyi tüketir.
* CAPTCHA / insan doğrulama sayfası bir *hata* değil, **devir sinyalidir**:
  ``ok=False`` + ``error_code="human_required"`` döner ve mesaj nazik tutulur.
"""

from __future__ import annotations

import asyncio
import binascii
import logging
from typing import Any

import httpx

from ..safety import clean_text, scan_injection, summarize_for_planner
from .base import ToolContext, ToolError, ToolResult

log = logging.getLogger("otonom.tools.browse")

# Servis 5xx için tek tekrar.
_RETRY_DELAY_S = 1.5

# Bot koruması / insan doğrulama kalıpları (küçük harfli karşılaştırılır).
_HUMAN_SIGNALS = (
    "captcha",
    "verify you are human",
    "robot değilsiniz",
    "i'm not a robot",
    "cf-challenge",
    "attention required",
)


def detect_human_required(title: str, text: str) -> str | None:
    """Başlık veya metinde bot koruması kalıbı arar; bulunan sinyali döndürür."""
    haystack = f"{title}\n{text}".casefold()
    for signal in _HUMAN_SIGNALS:
        if signal.casefold() in haystack:
            return signal
    return None


class BrowseTool:
    name = "browse"
    description = (
        "Camoufox (stealth Firefox) ile sayfayı gerçek tarayıcıda açar. JS ile yüklenen içerik, "
        "çerez/oturum gerektiren sayfalar, tıklama-form doldurma gibi etkileşimler ve 'read' "
        "aracının başarısız olduğu durumlar içindir. Yavaştır; önce 'read' dene."
    )
    parameters = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Açılacak URL."},
            "actions": {
                "type": "array",
                "description": "Sırayla uygulanacak eylemler.",
                "items": {
                    "type": "object",
                    "properties": {
                        "type": {
                            "type": "string",
                            "enum": ["click", "fill", "press", "wait", "scroll", "select", "eval"],
                        },
                        "selector": {"type": "string"},
                        "value": {"type": "string"},
                        "timeout_ms": {"type": "integer"},
                    },
                    "required": ["type"],
                },
            },
            "wait_for_selector": {"type": "string", "description": "Bu seçici görünene kadar bekle."},
            "wait_until": {"type": "string", "enum": ["load", "domcontentloaded", "networkidle"]},
            "screenshot": {"type": "boolean", "description": "Ekran görüntüsü artefakt olarak saklanır."},
            "max_chars": {"type": "integer", "default": 24000},
        },
        "required": ["url"],
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raw_url = str(args.get("url") or "").strip()
        if not raw_url:
            raise ToolError("url zorunlu")
        url = await ctx.guard_url(raw_url)
        cfg = ctx.settings
        max_chars = int(args.get("max_chars") or cfg.browse_max_chars)
        body = {
            "url": url,
            "actions": args.get("actions") or [],
            "wait_for_selector": args.get("wait_for_selector"),
            "wait_until": args.get("wait_until") or "domcontentloaded",
            "timeout_ms": int(cfg.browse_timeout_s * 1000),
            "screenshot": bool(args.get("screenshot")),
            "include_html": bool(args.get("screenshot")),
            "include_markdown": True,
            "locale": "tr-TR",
            "humanize": True,
            "block_resources": ["image", "media", "font"] if not args.get("screenshot") else [],
        }

        if cfg.browse_mode == "local":
            payload = await self._local(body)
        elif cfg.browse_mode == "service":
            try:
                payload = await self._service(body, cfg, ctx)
            except httpx.TimeoutException as exc:
                # Pahalı işlem: zaman aşımında tekrar denenmez.
                log.warning("tarayıcı servisi zaman aşımı; tekrar denenmiyor")
                raise ToolError(
                    "tarayıcı servisi zaman aşımına uğradı; pahalı olduğu için tekrar denenmedi. "
                    "Daha küçük bir sayfa dene veya 'read' aracına dön.",
                    "browse_timeout",
                ) from exc
        else:
            raise ToolError("browse aracı kapalı (OTONOM_BROWSE_MODE=off)")

        if not payload.get("ok", False):
            raise ToolError(f"tarayıcı hatası: {payload.get('error') or 'bilinmiyor'}")

        title = str(payload.get("title") or "")
        final_url = str(payload.get("url") or url)
        text = clean_text(str(payload.get("markdown") or payload.get("html") or ""), max_chars=max_chars * 2)

        # CAPTCHA / insan doğrulama: hata değil, devir sinyali. Metin boş olsa
        # bile başlıkta yakalanabildiği için bu denetim metin kontrolünden önce.
        signal = detect_human_required(title, text)
        if signal:
            log.info("insan doğrulama sinyali: %s (%s)", signal, final_url)
            shot_art = await self._save_screenshot(payload, ctx, title, final_url)
            data: dict[str, Any] = {
                "url": final_url,
                "title": title,
                "status": payload.get("status"),
                "signal": signal,
                "human_required": True,
                "chars": len(text),
            }
            if shot_art is not None:
                data["screenshot_artifact_id"] = shot_art.id
            return ToolResult(
                ok=False,
                summary=f"İnsan devri gerekli: {signal}",
                data=data,
                artifact=shot_art,
                error=(
                    "sayfa bot koruması gösteriyor; otomatik tekrar denemek sonuç vermez. "
                    "İnsan devri (CAPTCHA çözümü veya oturum) gerekli."
                ),
                error_code="human_required",
            )

        if not text.strip():
            raise ToolError("sayfada okunabilir metin bulunamadı")
        injection = scan_injection(text)
        meta = {
            "url": final_url,
            "title": title,
            "status": payload.get("status"),
            "injection_flags": injection,
            "tool": "camoufox",
        }
        artifact = await ctx.memory.put_artifact(
            name=f"{title or final_url[:80]}.html.md",
            data=f"# {title}\n\nKaynak: {final_url}\n\n{text}",
            mime="text/markdown",
            task_id=ctx.task_id,
            meta=meta,
        )
        shot_art = await self._save_screenshot(payload, ctx, title, final_url)
        shot_note = f"\nEkran görüntüsü: {shot_art.id}" if shot_art is not None else ""

        links = payload.get("links") or []
        summary = (
            f"TARAYICI: {title or final_url}\nHTTP {payload.get('status')} · {len(text)} karakter · "
            f"{len(links)} bağlantı · {payload.get('meta', {}).get('elapsed_ms', '?')}ms\n"
            f"Özet: {summarize_for_planner(text, 700)}{shot_note}"
        )
        if injection:
            summary = f"[!] enjeksiyon işareti: {','.join(injection)}\n{summary}"
        data = {
            "url": final_url,
            "title": title,
            "status": payload.get("status"),
            "chars": len(text),
            "links": links[:40],
            "injection_flags": injection,
        }
        if shot_art is not None:
            # Artefakt kimliği veriye de yazılır; planlayıcı özetten de görebilir.
            data["screenshot_artifact_id"] = shot_art.id
        return ToolResult(
            ok=True,
            summary=summary[:4000],
            data=data,
            artifact=artifact,
            bytes=len(text.encode("utf-8")),
        )

    # ------------------------------------------------------------------ servis
    async def _service(self, body: dict[str, Any], cfg: Any, ctx: ToolContext) -> dict[str, Any]:
        """Tarayıcı servisine istek atar; 5xx'te bir kez yineler (timeout hariç)."""
        endpoint = f"{cfg.browse_url.rstrip('/')}/browse"
        timeout = cfg.browse_timeout_s + 15
        resp = await ctx.http.post(endpoint, json=body, timeout=timeout)
        if resp.status_code >= 500:
            log.warning(
                "tarayıcı servisi HTTP %d; %.1f sn sonra tekrar denenecek", resp.status_code, _RETRY_DELAY_S
            )
            await asyncio.sleep(_RETRY_DELAY_S)
            resp = await ctx.http.post(endpoint, json=body, timeout=timeout)
        if resp.status_code >= 400:
            raise ToolError(f"tarayıcı servisi HTTP {resp.status_code}: {resp.text[:300]}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise ToolError("tarayıcı servisi JSON döndürmedi") from exc
        if not isinstance(payload, dict):
            raise ToolError("tarayıcı servisi beklenmeyen yanıt döndürdü")
        return payload

    @staticmethod
    async def _save_screenshot(
        payload: dict[str, Any], ctx: ToolContext, title: str, final_url: str
    ) -> Any | None:
        """``screenshot_b64`` varsa PNG artefakt üretir; yoksa ``None`` döner."""
        shot = payload.get("screenshot_b64")
        if not shot:
            return None
        import base64

        try:
            raw = base64.b64decode(shot)
        except (ValueError, TypeError, binascii.Error) as exc:  # bozuk base64 aracı düşürmesin
            log.warning("ekran görüntüsü çözülemedi: %s", exc)
            return None
        return await ctx.memory.put_artifact(
            name=f"{title or 'ekran'}.png",
            data=raw,
            mime="image/png",
            task_id=ctx.task_id,
            meta={"url": final_url},
        )

    async def _local(self, body: dict[str, Any]) -> dict[str, Any]:
        """Süreç içi Camoufox (yalnız geliştirme/tek makine için)."""
        try:
            from camoufox.async_api import AsyncCamoufox
        except ImportError as exc:  # pragma: no cover
            raise ToolError("camoufox kurulu değil: pip install '.[local-tools]'") from exc

        from .markdown_from_html import html_to_markdown

        url = body["url"]
        try:
            async with AsyncCamoufox(
                headless=True, humanize=True, locale=body.get("locale", "tr-TR"), geoip=True
            ) as browser:
                page = await browser.new_page()
                resp = await page.goto(
                    url, wait_until=body.get("wait_until", "domcontentloaded"), timeout=body["timeout_ms"]
                )
                for action in body.get("actions") or []:
                    kind = action.get("type")
                    selector = action.get("selector") or ""
                    value = action.get("value") or ""
                    if kind == "click":
                        await page.click(selector)
                    elif kind == "fill":
                        await page.fill(selector, value)
                    elif kind == "press":
                        await page.press(selector or "body", value or "Enter")
                    elif kind == "wait":
                        await page.wait_for_timeout(int(action.get("timeout_ms") or 1000))
                    elif kind == "scroll":
                        await page.mouse.wheel(0, 2500)
                        await page.wait_for_timeout(800)
                    elif kind == "select":
                        await page.select_option(selector, value)
                    elif kind == "eval":
                        await page.evaluate(value)
                if body.get("wait_for_selector"):
                    await page.wait_for_selector(body["wait_for_selector"], timeout=body["timeout_ms"])
                title = await page.title()
                html = await page.content()
                links = await page.eval_on_selector_all(
                    "a[href]",
                    "els => els.slice(0,200).map(e => ({text: (e.innerText||'').trim().slice(0,120),"
                    " href: e.href}))",
                )
                shot_b64 = None
                if body.get("screenshot"):
                    import base64

                    shot_b64 = base64.b64encode(await page.screenshot(type="png", full_page=True)).decode()
                return {
                    "ok": True,
                    "url": page.url,
                    "status": resp.status if resp else 0,
                    "title": title,
                    "markdown": html_to_markdown(html),
                    "html": html if body.get("include_html") else None,
                    "links": links or [],
                    "screenshot_b64": shot_b64,
                    "error": None,
                    "meta": {"engine": "camoufox-local"},
                }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "meta": {"engine": "camoufox-local"}}
