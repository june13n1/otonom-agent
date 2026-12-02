"""Yerel model istemcisi (OpenAI-uyumlu: vLLM / Ollama / llama.cpp server).

Öne çıkanlar
------------
* **Şema zorlamalı JSON**: ``response_format={"type": "json_schema", ...}``
  destekleniyorsa kullanılır (vLLM guided decoding). Sunucu reddederse
  ``json_object`` moduna, o da olmazsa "şemayı onar" turuna düşer.
* **Yeniden deneme**: bağlantı/timeout/5xx hatalarında üstel geri çekilme.
* **Ölçüm**: her çağrı token sayacını besler; bütçe denetimi çağıran tarafta.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    BadRequestError,
    RateLimitError,
)
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_random_exponential

from .config import Settings
from .state import estimate_tokens

log = logging.getLogger("otonom.llm")

_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)

# Token tüketimini *göreve* bağlamak için: aynı LLM nesnesi eşzamanlı görevlerde
# paylaşıldığından global bir alan yerine bağlam değişkeni kullanılır.
_usage_cb: ContextVar[Callable[[int, int], None] | None] = ContextVar("otonom_llm_usage_cb", default=None)


def set_usage_callback(cb: Callable[[int, int], None] | None) -> None:
    """Çağrıyı yapan asyncio görevi için token sayacını bağlar."""
    _usage_cb.set(cb)


class LLMError(RuntimeError):
    """Model çağrısı, yeniden denemelere rağmen başarısız oldu."""


class LLMUsage:
    """Tek bir çağrının token tüketimi."""

    __slots__ = ("prompt_tokens", "completion_tokens")

    def __init__(self, prompt_tokens: int, completion_tokens: int):
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens


def parse_json_loose(text: str) -> dict[str, Any]:
    """Modelin JSON'unu kod bloğu/ön söz gürültüsünden arındırarak ayrıştırır."""
    raw = _FENCE_RE.sub("", text.strip())
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start == -1 or end <= start:
            raise LLMError(f"yanıt JSON değil: {text[:200]!r}") from None
        try:
            value = json.loads(raw[start : end + 1])
        except json.JSONDecodeError as exc:
            raise LLMError(f"JSON ayrıştırılamadı: {exc}") from exc
    if not isinstance(value, dict):
        raise LLMError(f"beklenen JSON nesnesi, gelen {type(value).__name__}")
    return value


class LocalLLM:
    """İki rollü yerel model erişimi: ``planner`` ve ``extractor``."""

    def __init__(
        self,
        settings: Settings,
        on_usage: Callable[[int, int], None] | None = None,
        client: AsyncOpenAI | None = None,
    ):
        self.settings = settings
        self._on_usage = on_usage
        self._client = client or AsyncOpenAI(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key or "local",
            timeout=settings.llm_timeout_s,
            max_retries=0,  # yeniden deneme politikası tenacity'de
        )

    # ------------------------------------------------------------------ public
    async def text(
        self,
        *,
        system: str,
        user: str,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        resp = await self._chat(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            model=model or self.settings.planner_model,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        return (resp.choices[0].message.content or "").strip()

    async def json(
        self,
        *,
        system: str,
        user: str,
        schema: dict[str, Any],
        schema_name: str = "response",
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        repair_attempts: int = 1,
    ) -> dict[str, Any]:
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        resp = await self._chat(
            messages,
            model=model or self.settings.planner_model,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format={
                "type": "json_schema",
                "json_schema": {"name": schema_name, "schema": schema, "strict": False},
            },
        )
        content = resp.choices[0].message.content or ""
        try:
            return parse_json_loose(content)
        except LLMError as first_error:
            if repair_attempts <= 0:
                raise
            log.warning("JSON onarım turu: %s", first_error)
            messages.append({"role": "assistant", "content": content[:4000]})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Önceki yanıt geçerli JSON değildi. Yalnızca şemaya uyan JSON nesnesini "
                        "döndür; açıklama, kod bloğu veya ek metin ekleme. Hata: "
                        f"{first_error}"
                    ),
                }
            )
            resp = await self._chat(
                messages,
                model=model or self.settings.planner_model,
                temperature=0.0,
                max_tokens=max_tokens,
                response_format={"type": "json_object"},
            )
            return parse_json_loose(resp.choices[0].message.content or "")

    async def aclose(self) -> None:
        await self._client.close()

    # ----------------------------------------------------------------- internal
    async def _chat(self, messages: list[dict[str, Any]], **kwargs: Any):
        model = kwargs["model"]
        temperature = kwargs.get("temperature")
        if temperature is None:
            if model == self.settings.extractor_model:
                temperature = self.settings.extractor_temperature
            else:
                temperature = self.settings.planner_temperature
        max_tokens = kwargs.get("max_tokens") or self.settings.llm_max_output_tokens
        response_format = kwargs.get("response_format")

        async def _attempt(fmt: dict[str, Any] | None):
            return await self._client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format=fmt,
            )

        try:
            async for attempt in AsyncRetrying(
                retry=retry_if_exception_type((APIConnectionError, APITimeoutError, RateLimitError)),
                wait=wait_random_exponential(multiplier=0.8, max=12),
                stop=stop_after_attempt(self.settings.llm_max_retries),
                reraise=True,
            ):
                with attempt:
                    try:
                        resp = await _attempt(response_format)
                    except BadRequestError as exc:
                        # Sunucu json_schema (guided decoding) desteklemiyor olabilir.
                        if response_format and response_format.get("type") == "json_schema":
                            log.warning("json_schema reddedildi, json_object moduna düşülüyor: %s", exc)
                            fmt = {"type": "json_object"} if response_format else None
                            try:
                                resp = await _attempt(fmt)
                            except BadRequestError:
                                resp = await _attempt(None)
                        else:
                            raise
                    self._meter(resp)
                    return resp
        except APIStatusError as exc:
            raise LLMError(f"model sunucusu hata döndü: HTTP {exc.status_code}: {exc.message}") from exc
        except Exception as exc:  # noqa: BLE001 - bağlantı/istemci hatalarını tek tipe indir
            raise LLMError(f"model çağrısı başarısız: {type(exc).__name__}: {exc}") from exc

        raise LLMError("model çağrısı tamamlanamadı")

    def _meter(self, resp: Any) -> None:
        usage = getattr(resp, "usage", None)
        if usage is not None and getattr(usage, "prompt_tokens", None) is not None:
            p, c = int(usage.prompt_tokens), int(usage.completion_tokens or 0)
        else:
            p = estimate_tokens(json.dumps([m for m in [resp]], default=str))
            c = estimate_tokens(resp.choices[0].message.content or "")
        cb = _usage_cb.get() or self._on_usage
        if cb:
            cb(p, c)

    async def health(self) -> dict[str, Any]:
        """``/models`` uç noktasıyla sunucunun ayakta ve modelin yüklü olduğunu doğrular."""
        try:
            models = await self._client.models.list()
            names = [m.id for m in models.data]
            return {
                "ok": True,
                "models": names,
                "planner_loaded": self.settings.planner_model in names,
                "extractor_loaded": self.settings.extractor_model in names,
            }
        except Exception as exc:  # noqa: BLE001 - teşhis çıktısı
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
