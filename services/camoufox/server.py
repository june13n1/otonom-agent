"""Camoufox stealth Firefox tarayıcısını HTTP API olarak sunan mikroservis.

`POST /browse` uç noktası bir URL'yi açar, isteğe bağlı eylemleri sırayla
uygular ve sayfa içeriğini Markdown/HTML, bağlantılar, ekran görüntüsü ve
meta bilgileriyle birlikte döndürür. `GET /health` servisin ayakta olup
olmadığını bildirir.

Modül, `uvicorn server:app --host 0.0.0.0 --port $PORT` ile çalıştırılabilir.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from html.parser import HTMLParser
from importlib import metadata
from typing import Any, Literal
from urllib.parse import unquote, urljoin, urlparse

import uvicorn
from camoufox.async_api import AsyncCamoufox
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

logger = logging.getLogger("camoufox.service")

_SERVICE_NAME = "camoufox"
_MAX_MARKDOWN_CHARS = 20_000
_MAX_RAW_MARKDOWN_CHARS = 400_000
_MAX_LINKS = 200
_MAX_LINK_TEXT_CHARS = 300
_MAX_TITLE_CHARS = 1_000
_MAX_EVAL_RESULT_CHARS = 2_000
_MAX_ERROR_CHARS = 1_000
_GLOBAL_TIMEOUT_GRACE_S = 5.0

# Playwright'ın route.request.resource_type için kabul ettiği değerler.
_ROUTE_RESOURCE_TYPES = frozenset(
    {
        "document",
        "stylesheet",
        "image",
        "media",
        "font",
        "script",
        "texttrack",
        "xhr",
        "fetch",
        "eventsource",
        "websocket",
        "manifest",
        "other",
    }
)

# Camoufox'un sürümden sürüme kabul ettiği argümanlar. `_build_launch_kwargs`
# yalnızca bu listedeki anahtarları geçirir; böylece yeni/eski Camoufox
# sürümlerinde "unexpected keyword argument" hatası oluşmaz.
_CAMOUFOX_ALLOWED_KWARGS = frozenset(
    {
        "headless",
        "humanize",
        "locale",
        "geoip",
        "os",
        "proxy",
        "args",
        "env",
        "executable_path",
        "firefox_user_prefs",
        "user_data_dir",
        "debug",
        "virtual_display",
        "main_world_eval",
        "disable_coop",
        "enable_cache",
        "i_know_what_im_doing",
        "addons",
        "fonts",
        "screen",
        "window",
        "fingerprint",
        "block_images",
        "block_webgl",
    }
)

_SUPPORTED_ACTIONS = frozenset(
    {"click", "fill", "press", "wait", "scroll", "goto", "select", "eval"}
)

_REQUEST_ID: ContextVar[str] = ContextVar("camoufox_request_id", default="-")


class _RequestIdFilter(logging.Filter):
    """Her günlük kaydına geçerli istek kimliğini ekler."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = _REQUEST_ID.get()
        return True


def _configure_logging() -> None:
    """Servis günlükleyicisini istek kimliği içeren biçimle yapılandırır."""
    if logger.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s [%(request_id)s] %(name)s: %(message)s"
        )
    )
    handler.addFilter(_RequestIdFilter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


_configure_logging()


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    """Ortam değişkenini güvenli biçimde tam sayıya çevirir."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("%s geçersiz (%r); varsayılan %s kullanılıyor", name, raw, default)
        return default
    if value < minimum:
        logger.warning("%s en az %s olmalı; %s kullanılıyor", name, minimum, minimum)
        return minimum
    return value


def _env_bool(name: str, default: bool) -> bool:
    """Ortam değişkenini yaygın doğru/yanlış yazımlarıyla bool'a çevirir."""
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on", "evet"}:
        return True
    if raw in {"0", "false", "no", "off", "hayir", "hayır"}:
        return False
    logger.warning("%s geçersiz (%r); varsayılan %s kullanılıyor", name, raw, default)
    return default


def _package_version(package: str) -> str:
    """Kurulu bir paketin sürümünü döndürür; bulunamazsa 'unknown'."""
    try:
        return metadata.version(package)
    except metadata.PackageNotFoundError:
        return "unknown"
    except Exception:  # metadata arka uçları beklenmedik hata verebilir
        return "unknown"


_PORT = _env_int("PORT", 8088)
_HEADLESS = _env_bool("CAMOUFOX_HEADLESS", True)
_MAX_CONCURRENCY = _env_int("CAMOUFOX_MAX_CONCURRENCY", 2)
_SEMAPHORE = asyncio.Semaphore(_MAX_CONCURRENCY)
_CAMOUFOX_VERSION = _package_version("camoufox")


class BrowseRequest(BaseModel):
    """`POST /browse` isteğinin doğrulanmış gövdesi."""

    model_config = ConfigDict(extra="ignore")

    url: str
    actions: list[dict[str, Any]] = Field(default_factory=list)
    wait_until: Literal["load", "domcontentloaded", "networkidle"] = "domcontentloaded"
    wait_for_selector: str | None = None
    timeout_ms: int = 30_000
    screenshot: bool = False
    include_html: bool = False
    include_markdown: bool = True
    locale: str = "tr-TR"
    proxy: str | None = None
    humanize: bool = True
    block_resources: list[str] = Field(
        default_factory=lambda: ["image", "media", "font"]
    )

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        """Yalnızca http/https URL'lerine izin verir (file:// ve SSRF yüzeyini kapatır)."""
        candidate = value.strip()
        parsed = urlparse(candidate)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(
                "url http:// veya https:// şeması ve geçerli bir host içermelidir"
            )
        return candidate


class LinkItem(BaseModel):
    """Sayfadan çıkarılan tek bir bağlantı."""

    text: str
    href: str


class BrowseResponse(BaseModel):
    """`POST /browse` yanıtı; hata durumlarında da aynı şema kullanılır."""

    ok: bool
    url: str
    status: int
    title: str
    markdown: str
    html: str | None
    links: list[LinkItem]
    screenshot_b64: str | None
    error: str | None
    meta: dict[str, Any]


def _now_ms(started: float) -> int:
    """`time.perf_counter()` başlangıcından bu yana geçen milisaniyeyi döndürür."""
    return max(0, int(round((time.perf_counter() - started) * 1000)))


def _truncate(value: str, limit: int) -> str:
    """Metni sınırı aşmayacak biçimde kısaltır."""
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)].rstrip() + "…"


def _optional_str(value: Any) -> str | None:
    """Eylem alanlarını toleranslı biçimde metne çevirir."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return str(value)


def _normalize_proxy(proxy: str | dict[str, Any] | None) -> dict[str, Any] | None:
    """Proxy değerini Camoufox/Playwright'ın beklediği sözlüğe dönüştürür.

    Metin biçimindeki kullanıcı adı/parola ayrıştırılıp ayrı alanlara taşınır;
    böylece Firefox proxy kimlik doğrulaması güvenilir çalışır.
    """
    if not proxy:
        return None

    if isinstance(proxy, dict):
        result = {str(key): value for key, value in proxy.items() if value is not None}
        server = str(result.get("server", "")).strip()
        if not server:
            logger.warning("Proxy sözlüğünde 'server' alanı yok; proxy yok sayılıyor")
            return None
        if "://" not in server:
            server = f"http://{server}"
        result["server"] = server
        return result

    if not isinstance(proxy, str):
        logger.warning("Desteklenmeyen proxy tipi: %s", type(proxy).__name__)
        return None

    raw = proxy.strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"http://{raw}"

    try:
        parsed = urlparse(raw)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        logger.warning("Proxy adresi ayrıştırılamadı; proxy yok sayılıyor")
        return None

    if not host:
        logger.warning("Proxy adresinde host bulunamadı; proxy yok sayılıyor")
        return None

    host_part = f"[{host}]" if ":" in host and not host.startswith("[") else host
    server = f"{parsed.scheme or 'http'}://{host_part}"
    if port is not None:
        server = f"{server}:{port}"

    result: dict[str, Any] = {"server": server}
    if parsed.username:
        result["username"] = unquote(parsed.username)
    if parsed.password:
        result["password"] = unquote(parsed.password)
    return result


def _filter_camoufox_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Camoufox argümanlarını bilinen anahtar listesine göre süzer."""
    filtered: dict[str, Any] = {}
    dropped: list[str] = []
    for key, value in kwargs.items():
        if key not in _CAMOUFOX_ALLOWED_KWARGS:
            dropped.append(key)
            continue
        if value is None:
            continue
        filtered[key] = value
    if dropped:
        logger.warning(
            "Desteklenmeyen Camoufox argümanları yok sayıldı: %s",
            ", ".join(sorted(dropped)),
        )
    return filtered


def _build_launch_kwargs(payload: BrowseRequest) -> dict[str, Any]:
    """İstek ve ortam değişkenlerinden Camoufox başlatma argümanlarını üretir."""
    locale = (payload.locale or "").strip() or "tr-TR"
    return _filter_camoufox_kwargs(
        {
            "headless": _HEADLESS,
            "humanize": payload.humanize,
            "locale": locale,
            "geoip": True,
            "os": ["windows", "macos", "linux"],
            "proxy": _normalize_proxy(payload.proxy),
        }
    )


class _HtmlToMarkdown(HTMLParser):
    """Standart kütüphane ile hafif HTML→Markdown/metin dönüştürücüsü.

    Başlıkları, liste öğelerini ve bağlantıları korur; script/style gibi
    içerikleri atlar. Çıktı daha sonra boşluklar açısından normalize edilir.
    """

    _SKIP_TAGS = frozenset(
        {
            "script",
            "style",
            "noscript",
            "template",
            "svg",
            "canvas",
            "iframe",
            "object",
            "embed",
            "head",
        }
    )
    _HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
    _BLOCK_TAGS = frozenset(
        {
            "p",
            "div",
            "section",
            "article",
            "header",
            "footer",
            "main",
            "aside",
            "figure",
            "figcaption",
            "form",
            "fieldset",
            "table",
            "thead",
            "tbody",
            "tfoot",
            "dl",
            "dt",
            "dd",
        }
    )

    def __init__(self, base_url: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = base_url
        self._parts: list[str] = []
        self._length = 0
        self._full = False
        self._skip_depth = 0
        self._anchor_stack: list[tuple[str, int]] = []

    def _append(self, text: str) -> None:
        """Ham çıktıya metin ekler ve bellek sınırını uygular."""
        if not text or self._full:
            return
        remaining = _MAX_RAW_MARKDOWN_CHARS - self._length
        if remaining <= 0:
            self._full = True
            return
        if len(text) > remaining:
            self._parts.append(text[:remaining])
            self._length = _MAX_RAW_MARKDOWN_CHARS
            self._full = True
            return
        self._parts.append(text)
        self._length += len(text)

    def _at_line_start(self) -> bool:
        """Çıktının satır başında olup olmadığını bildirir."""
        return not self._parts or self._parts[-1].endswith("\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """HTML başlangıç etiketlerini Markdown işaretlerine çevirir."""
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return

        attributes = dict(attrs)
        if tag in self._HEADINGS:
            self._append("\n\n" + ("#" * self._HEADINGS[tag]) + " ")
            return
        if tag in self._BLOCK_TAGS:
            self._append("\n\n")
            return
        if tag == "br":
            self._append("\n")
            return
        if tag in {"ul", "ol"}:
            if not self._at_line_start():
                self._append("\n")
            return
        if tag == "li":
            self._append("- " if self._at_line_start() else "\n- ")
            return
        if tag == "blockquote":
            self._append("\n> ")
            return
        if tag == "pre":
            self._append("\n\n")
            return
        if tag == "hr":
            self._append("\n\n---\n\n")
            return
        if tag == "tr":
            if not self._at_line_start():
                self._append("\n")
            return
        if tag in {"td", "th"}:
            self._append("| ")
            return
        if tag == "img":
            alt = (attributes.get("alt") or "").strip()
            if alt:
                self._append(alt)
            return
        if tag == "a":
            href = (attributes.get("href") or "").strip()
            if href:
                self._anchor_stack.append((href, self._length))
                self._append("[")

    def handle_endtag(self, tag: str) -> None:
        """HTML bitiş etiketlerinde blok ayırıcılarını ve bağlantıları yazar."""
        if tag in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return

        if tag in self._HEADINGS or tag in self._BLOCK_TAGS:
            self._append("\n\n")
        elif tag in {"ul", "ol"}:
            if not self._at_line_start():
                self._append("\n")
        elif tag == "li":
            if not self._at_line_start():
                self._append("\n")
        elif tag == "blockquote":
            self._append("\n")
        elif tag == "pre":
            self._append("\n\n")
        elif tag == "tr":
            self._append("|\n")
        elif tag in {"td", "th"}:
            self._append(" ")
        elif tag == "a" and self._anchor_stack:
            href, start_length = self._anchor_stack.pop()
            target = urljoin(self._base_url, href) if self._base_url else href
            target = target.strip()
            if self._length <= start_length + 1:
                self._append(_truncate(target, _MAX_LINK_TEXT_CHARS))
            self._append(f"]({_escape_markdown_url(target)})")

    def handle_data(self, data: str) -> None:
        """Görünür metin düğümlerini biriktirir."""
        if self._skip_depth:
            return
        self._append(data)

    def get_markdown(self) -> str:
        """Biriken ham metni normalize edilmiş Markdown olarak döndürür."""
        text = "".join(self._parts).replace("\xa0", " ")
        text = re.sub(r"[ \t\f\v]+", " ", text)
        text = re.sub(r" *\n *", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        text = text.strip()
        if len(text) > _MAX_MARKDOWN_CHARS:
            text = text[:_MAX_MARKDOWN_CHARS].rstrip()
        return text


def _escape_markdown_url(url: str) -> str:
    """Markdown bağlantı hedefindeki boşluk ve parantezleri kaçırır."""
    return (
        url.replace("\n", "")
        .replace(" ", "%20")
        .replace("(", "%28")
        .replace(")", "%29")
    )


def html_to_markdown(html: str, base_url: str = "") -> str:
    """HTML'i ek bağımlılık olmadan hafif Markdown metnine çevirir.

    Çıktı en fazla 20000 karakterdir; bağlantılar `[metin](hedef)` biçiminde
    ve göreli hedefler `base_url` ile mutlaklaştırılmış olarak korunur.
    """
    if not html:
        return ""
    parser = _HtmlToMarkdown(base_url=base_url)
    try:
        parser.feed(html)
        parser.close()
    except Exception as exc:  # bozuk HTML için kısmi çıktı yeterlidir
        logger.warning("HTML ayrıştırma hatası: %s", exc)
    return parser.get_markdown()


def _meta(
    elapsed_ms: int, state: dict[str, Any], warnings: list[str]
) -> dict[str, Any]:
    """Yanıtın `meta` sözlüğünü zorunlu alanlarla üretir."""
    return {
        "elapsed_ms": elapsed_ms,
        "engine": _SERVICE_NAME,
        "blocked_requests": int(state.get("blocked", 0)),
        "actions_done": int(state.get("actions_done", 0)),
        "warnings": list(warnings),
        "eval_results": list(state.get("eval_results", [])),
    }


def _error_response(
    url: str,
    message: str,
    started: float,
    *,
    state: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
    status: int = 0,
) -> BrowseResponse:
    """Traceback yerine şemaya uygun, `ok=false` içeren hata gövdesi üretir."""
    return BrowseResponse(
        ok=False,
        url=url,
        status=status,
        title="",
        markdown="",
        html=None,
        links=[],
        screenshot_b64=None,
        error=_truncate(message, _MAX_ERROR_CHARS),
        meta=_meta(_now_ms(started), state or {}, warnings or []),
    )


def _action_timeout(action: dict[str, Any], default_ms: int) -> int:
    """Eylem için milisaniye cinsinden zaman aşımını güvenli biçimde hesaplar."""
    raw = action.get("timeout_ms")
    try:
        value = int(raw) if raw is not None else default_ms
    except (TypeError, ValueError):
        value = default_ms
    return max(100, min(value, default_ms))


def _parse_wait_ms(value: str | None, maximum_ms: int) -> int:
    """`wait` eyleminin değerini milisaniyeye çevirir ve üst sınırı uygular."""
    if not value:
        return min(1_000, maximum_ms)
    try:
        delay = int(float(value.strip()))
    except (TypeError, ValueError):
        delay = 1_000
    return max(0, min(delay, maximum_ms))


def _select_option(value: str) -> dict[str, Any]:
    """`select` eylemi için label=/index= öneklerini Playwright seçeneklerine çevirir."""
    text = value.strip()
    if text.startswith("label="):
        return {"label": text[len("label=") :]}
    if text.startswith("index="):
        try:
            return {"index": int(text[len("index=") :])}
        except ValueError:
            pass
    return {"value": value}


def _stringify_eval(value: Any) -> str:
    """`eval` sonucunu 2000 karakterle sınırlı bir metne çevirir."""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(value)
    return _truncate(text, _MAX_EVAL_RESULT_CHARS)


async def _scroll(
    page: Any, selector: str | None, value: str | None, timeout_ms: int
) -> None:
    """Sayfayı seçiciye, en üste, en alta veya piksel cinsinden kaydırır."""
    if selector:
        await page.locator(selector).first.scroll_into_view_if_needed(timeout=timeout_ms)
        return
    mode = (value or "").strip().lower()
    if mode in {"top", "bas", "baş"}:
        await page.evaluate("() => window.scrollTo(0, 0)")
    elif mode in {"bottom", "alt", "son"}:
        await page.evaluate(
            "() => window.scrollTo(0, document.body ? document.body.scrollHeight : 0)"
        )
    else:
        try:
            pixels = int(float(mode)) if mode else 2_500
        except ValueError:
            pixels = 2_500
        await page.evaluate("(px) => window.scrollBy(0, px)", pixels)
    # Tembel yüklenen içeriğin tetiklenmesi için kısa bir bekleme.
    await asyncio.sleep(0.5)


async def _execute_action(
    page: Any,
    action: dict[str, Any],
    kind: str,
    default_timeout_ms: int,
    wait_until: str,
    state: dict[str, Any],
) -> None:
    """Tek bir eylemi uygular; hata yönetimi çağıran katmana bırakılır."""
    selector = _optional_str(action.get("selector"))
    value = _optional_str(action.get("value"))
    timeout_ms = _action_timeout(action, default_timeout_ms)

    if kind == "click":
        if not selector:
            raise ValueError("click için selector zorunlu")
        await page.click(selector, timeout=timeout_ms)
    elif kind == "fill":
        if not selector:
            raise ValueError("fill için selector zorunlu")
        await page.fill(selector, value or "", timeout=timeout_ms)
    elif kind == "press":
        if not value:
            raise ValueError("press için value (tuş adı) zorunlu")
        if selector:
            await page.press(selector, value, timeout=timeout_ms)
        else:
            await page.keyboard.press(value)
    elif kind == "wait":
        if selector:
            await page.wait_for_selector(selector, timeout=timeout_ms)
        else:
            if value:
                delay_ms = _parse_wait_ms(value, timeout_ms)
            elif action.get("timeout_ms") is not None:
                delay_ms = timeout_ms
            else:
                delay_ms = min(1_000, timeout_ms)
            await asyncio.sleep(delay_ms / 1000.0)
    elif kind == "scroll":
        await _scroll(page, selector, value, timeout_ms)
    elif kind == "goto":
        target = (value or selector or "").strip()
        if not target:
            raise ValueError("goto için value (URL) zorunlu")
        parsed = urlparse(target)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("goto yalnızca http/https URL kabul eder")
        response = await page.goto(target, wait_until=wait_until, timeout=timeout_ms)
        if response is not None:
            state["status"] = int(response.status)
    elif kind == "select":
        if not selector:
            raise ValueError("select için selector zorunlu")
        if value is None:
            raise ValueError("select için value zorunlu")
        await page.select_option(selector, timeout=timeout_ms, **_select_option(value))
    elif kind == "eval":
        if not value:
            raise ValueError("eval için value (JavaScript) zorunlu")
        result = await page.evaluate(value)
        state["eval_results"].append(_stringify_eval(result))


async def _run_actions(
    page: Any,
    actions: list[dict[str, Any]],
    default_timeout_ms: int,
    wait_until: str,
    state: dict[str, Any],
    warnings: list[str],
) -> None:
    """Eylemleri sırayla uygular; tek tek hataları uyarıya dönüştürür."""
    for index, action in enumerate(actions):
        if not isinstance(action, dict):
            warnings.append(f"action[{index}]: eylem bir nesne değil")
            logger.warning("action[%s] bir nesne değil; atlandı", index)
            continue
        kind = str(action.get("type") or "").strip().lower()
        if kind not in _SUPPORTED_ACTIONS:
            unknown = kind or "<boş>"
            warnings.append(f"action[{index}]: bilinmeyen tür {unknown!r}")
            logger.warning("action[%s] bilinmeyen tür: %r; atlandı", index, unknown)
            continue
        try:
            await _execute_action(
                page, action, kind, default_timeout_ms, wait_until, state
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            warnings.append(
                f"action[{index}] ({kind}): {_truncate(str(exc), 300)}"
            )
            logger.warning("action[%s] (%s) başarısız: %s", index, kind, exc)
        else:
            state["actions_done"] += 1


async def _extract_links(
    page: Any, base_url: str, warnings: list[str]
) -> list[LinkItem]:
    """DOM'daki `a[href]` bağlantılarını tekilleştirip mutlak adrese çevirir."""
    try:
        raw = await page.eval_on_selector_all(
            "a[href]",
            """
            (anchors) => anchors.map((anchor) => ({
                text: (anchor.innerText || anchor.textContent || '').trim(),
                href: anchor.getAttribute('href') || ''
            }))
            """,
        )
    except Exception as exc:
        warnings.append(f"Bağlantılar çıkarılamadı: {_truncate(str(exc), 300)}")
        logger.warning("Bağlantı çıkarma hatası: %s", exc)
        return []

    if not isinstance(raw, list):
        warnings.append("Bağlantı çıkarma beklenmeyen bir sonuç döndürdü")
        return []

    links: list[LinkItem] = []
    seen: set[str] = set()
    for item in raw:
        if len(links) >= _MAX_LINKS:
            break
        if not isinstance(item, dict):
            continue
        href = item.get("href")
        if not isinstance(href, str):
            continue
        href = href.strip()
        if not href:
            continue
        lowered = href.lower()
        if lowered.startswith(
            ("javascript:", "data:", "mailto:", "tel:", "blob:", "about:")
        ):
            continue
        try:
            resolved = urljoin(base_url, href)
        except ValueError:
            continue
        parsed = urlparse(resolved)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        text = " ".join(str(item.get("text") or "").split())
        text = _truncate(text, _MAX_LINK_TEXT_CHARS) or _truncate(
            resolved, _MAX_LINK_TEXT_CHARS
        )
        links.append(LinkItem(text=text, href=resolved))
    return links


async def _browse(payload: BrowseRequest) -> BrowseResponse:
    """Tek tarayıcı oturumunda URL'yi açar, eylemleri uygular ve sonucu toplar."""
    started = time.perf_counter()
    warnings: list[str] = []
    state: dict[str, Any] = {
        "blocked": 0,
        "actions_done": 0,
        "eval_results": [],
        "status": 0,
    }

    try:
        launch_kwargs = _build_launch_kwargs(payload)
        logger.info(
            "Camoufox başlatılıyor: headless=%s locale=%s proxy=%s",
            launch_kwargs.get("headless"),
            launch_kwargs.get("locale"),
            bool(launch_kwargs.get("proxy")),
        )
        async with AsyncCamoufox(**launch_kwargs) as browser:
            page = await browser.new_page()
            page.set_default_timeout(payload.timeout_ms)
            page.set_default_navigation_timeout(payload.timeout_ms)

            requested_resource_types = {
                str(item).strip().lower()
                for item in payload.block_resources
                if str(item).strip()
            }
            blocked_types = requested_resource_types & _ROUTE_RESOURCE_TYPES
            unknown_types = requested_resource_types - _ROUTE_RESOURCE_TYPES
            if unknown_types:
                warnings.append(
                    "Bilinmeyen block_resources türleri yok sayıldı: "
                    + ", ".join(sorted(unknown_types))
                )

            if blocked_types:
                async def _route_handler(route: Any) -> None:
                    """Eşleşen kaynak türlerini iptal eder, diğerlerini geçirir."""
                    try:
                        if route.request.resource_type in blocked_types:
                            state["blocked"] += 1
                            await route.abort()
                        else:
                            await route.continue_()
                    except Exception as exc:
                        logger.debug("route işleyici hatası: %s", exc)

                await page.route("**/*", _route_handler)

            logger.info("Sayfaya gidiliyor: %s", payload.url)
            response = await page.goto(
                payload.url,
                wait_until=payload.wait_until,
                timeout=payload.timeout_ms,
            )
            if response is not None:
                state["status"] = int(response.status)

            if payload.actions:
                await _run_actions(
                    page,
                    payload.actions,
                    payload.timeout_ms,
                    payload.wait_until,
                    state,
                    warnings,
                )

            # Eylemlerden sonra bekle: örn. form gönderildikten sonra sonuç
            # tablosunun görünmesini beklemek için kullanılır.
            if payload.wait_for_selector:
                try:
                    await page.wait_for_selector(
                        payload.wait_for_selector, timeout=payload.timeout_ms
                    )
                except Exception as exc:
                    warnings.append(
                        "wait_for_selector başarısız: "
                        + _truncate(str(exc), 300)
                    )
                    logger.warning("wait_for_selector başarısız: %s", exc)

            final_url = page.url or payload.url
            title = ""
            try:
                title = _truncate(await page.title(), _MAX_TITLE_CHARS)
            except Exception as exc:
                warnings.append(f"Başlık alınamadı: {_truncate(str(exc), 300)}")
                logger.warning("Sayfa başlığı alınamadı: %s", exc)

            links = await _extract_links(page, final_url, warnings)

            html_text: str | None = None
            markdown = ""
            if payload.include_markdown or payload.include_html:
                raw_html = await page.content()
                if payload.include_html:
                    html_text = raw_html
                if payload.include_markdown:
                    markdown = html_to_markdown(raw_html, base_url=final_url)

            screenshot_b64: str | None = None
            if payload.screenshot:
                try:
                    png_bytes = await page.screenshot(type="png", full_page=True)
                    screenshot_b64 = base64.b64encode(png_bytes).decode("ascii")
                except Exception as exc:
                    warnings.append(
                        f"Ekran görüntüsü alınamadı: {_truncate(str(exc), 300)}"
                    )
                    logger.warning("Ekran görüntüsü alınamadı: %s", exc)

            elapsed_ms = _now_ms(started)
            logger.info(
                "Browse tamamlandı: url=%s status=%s süre=%sms link=%s uyarı=%s",
                final_url,
                state["status"],
                elapsed_ms,
                len(links),
                len(warnings),
            )
            return BrowseResponse(
                ok=True,
                url=final_url,
                status=int(state["status"]),
                title=title,
                markdown=markdown,
                html=html_text,
                links=links,
                screenshot_b64=screenshot_b64,
                error=None,
                meta=_meta(elapsed_ms, state, warnings),
            )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception("Browse başarısız: %s", exc)
        return _error_response(
            payload.url,
            f"{type(exc).__name__}: {exc}",
            started,
            state=state,
            warnings=warnings,
        )


async def _browse_guarded(payload: BrowseRequest) -> BrowseResponse:
    """Eşzamanlılık sınırını uygulayarak taramayı çalıştırır."""
    async with _SEMAPHORE:
        logger.info("Tarayıcı yuvası alındı (max_concurrency=%s)", _MAX_CONCURRENCY)
        return await _browse(payload)


@asynccontextmanager
async def _lifespan(_: FastAPI):
    """Uygulama yaşam döngüsünde yapılandırmayı günlüğe yazar."""
    logger.info(
        "Camoufox servisi hazır: headless=%s max_concurrency=%s port=%s sürüm=%s",
        _HEADLESS,
        _MAX_CONCURRENCY,
        _PORT,
        _CAMOUFOX_VERSION,
    )
    yield
    logger.info("Camoufox servisi kapatılıyor")


app = FastAPI(
    title="Camoufox Browse Service",
    description="Camoufox stealth Firefox tarayıcısı için küçük HTTP mikroservisi.",
    version=_CAMOUFOX_VERSION,
    lifespan=_lifespan,
)

# Tarayıcı servisi iç ağda çalıştığı için CORS kasıtlı olarak esnektir.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID"],
)


@app.middleware("http")
async def _request_id_middleware(request: Request, call_next: Any):
    """Her isteğe kimlik atar, günlüklere ekler ve yanıt başlığına yazar."""
    raw = request.headers.get("x-request-id", "")
    request_id = re.sub(r"[^A-Za-z0-9._-]", "", raw)[:64] or uuid.uuid4().hex[:12]
    token = _REQUEST_ID.set(request_id)
    request.state.request_id = request_id
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("İstek işlenemedi: %s %s", request.method, request.url.path)
        raise
    else:
        response.headers["X-Request-ID"] = request_id
        logger.info(
            "%s %s -> %s (%.0f ms)",
            request.method,
            request.url.path,
            response.status_code,
            (time.perf_counter() - started) * 1000,
        )
        return response
    finally:
        _REQUEST_ID.reset(token)


@app.get("/health")
async def health() -> dict[str, Any]:
    """Servisin ayakta olduğunu ve Camoufox sürümünü bildirir."""
    return {"ok": True, "engine": _SERVICE_NAME, "version": _CAMOUFOX_VERSION}


@app.post("/browse", response_model=BrowseResponse)
async def browse(payload: BrowseRequest, request: Request) -> BrowseResponse:
    """URL'yi açar, eylemleri uygular ve sayfa içeriğini döndürür.

    Tarama hatalarında HTTP yanıtı yine JSON'dur ve `ok=false` ile `error`
    alanı doldurulur; istemciye traceback sızdırılmaz. Tüm tarama, istekteki
    `timeout_ms` değerine küçük bir pay eklenerek `asyncio.wait_for` ile
    sınırlandırılır.
    """
    started = time.perf_counter()
    request_id = getattr(request.state, "request_id", _REQUEST_ID.get())
    logger.info(
        "Browse isteği alındı: url=%s actions=%s request_id=%s",
        payload.url,
        len(payload.actions),
        request_id,
    )
    global_timeout_s = max(1.0, payload.timeout_ms / 1000.0) + _GLOBAL_TIMEOUT_GRACE_S
    try:
        return await asyncio.wait_for(
            _browse_guarded(payload), timeout=global_timeout_s
        )
    except asyncio.TimeoutError:
        logger.warning("Browse global zaman aşımına uğradı (%.1f sn)", global_timeout_s)
        return _error_response(
            payload.url,
            f"Tarama {global_timeout_s:.1f} saniye içinde tamamlanmadı",
            started,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error("Browse beklenmeyen hata: %s", exc, exc_info=exc)
        return _error_response(payload.url, f"{type(exc).__name__}: {exc}", started)


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Doğrulama hatalarını da standart yanıt şemasıyla döndürür."""
    message = _truncate(f"Geçersiz istek: {exc}", _MAX_ERROR_CHARS)
    logger.warning("Doğrulama hatası: %s", message)
    body = _error_response(str(request.url), message, time.perf_counter()).model_dump()
    return JSONResponse(status_code=422, content=body)


@app.exception_handler(Exception)
async def _unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Beklenmeyen hatalarda traceback yerine şemalı JSON gövdesi döndürür."""
    logger.error("İşlenmeyen hata: %s", exc, exc_info=exc)
    body = _error_response(
        str(request.url), f"{type(exc).__name__}: {exc}", time.perf_counter()
    ).model_dump()
    return JSONResponse(status_code=500, content=body)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=_PORT, log_level="info")
