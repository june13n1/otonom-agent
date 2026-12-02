"""Araç sözleşmesi ve kayıt defteri.

Her araç üç şey sağlar: JSON şeması (modele tanıtım), ``run`` metodu ve
planlayıcıya dönen **kısa özet**. Ham çıktı artefakt olarak saklanır.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

import httpx

from ..config import Settings
from ..llm import LocalLLM
from ..memory import MemoryStore
from ..policy import DomainPolicy, PolicyViolation, RateLimiter
from ..state import Artifact

log = logging.getLogger("otonom.tools")


class ToolError(RuntimeError):
    """Araç çalışırken oluşan, kullanıcıya anlamlı hata.

    ``code`` verilirse kayıt defteri bunu ``ToolResult.error_code`` alanına
    taşır (ör. ``search_json_disabled``); verilmezse ``tool_error`` kullanılır.
    Böylece araçlar kendi hata sözlüklerini tanımlarken eski çağrılar
    (yalnızca mesaj) bozulmadan çalışmaya devam eder.
    """

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code


@dataclass(slots=True)
class ToolResult:
    ok: bool
    summary: str
    data: dict[str, Any] = field(default_factory=dict)
    artifact: Artifact | None = None
    error: str | None = None
    bytes: int = 0
    # Makine okunur hata sınıfı (politika reddi, ağ hatası, CAPTCHA...).
    # Varsayılanı ``None`` olduğundan eski çağrılar ve kayıtlar uyumlu kalır.
    error_code: str | None = None

    @classmethod
    def fail(cls, message: str, code: str | None = None) -> ToolResult:
        """Başarısız sonuç üretir; ``code`` verilirse hata sınıfını işaretler."""
        return cls(ok=False, summary=f"HATA: {message}", error=message, error_code=code)


@dataclass(slots=True)
class ToolContext:
    settings: Settings
    policy: DomainPolicy
    limiter: RateLimiter
    memory: MemoryStore
    llm: LocalLLM
    http: httpx.AsyncClient
    task_id: str

    async def guard_url(self, url: str) -> str:
        """URL'yi politikadan geçirir ve alan adı hız sınırını uygular."""
        from urllib.parse import urlsplit

        normalized = await self.policy.check(url)
        await self.limiter.acquire(urlsplit(normalized).hostname or "")
        return normalized


@runtime_checkable
class Tool(Protocol):
    name: str
    description: str
    parameters: dict[str, Any]

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult: ...


class ToolRegistry:
    def __init__(self, tools: list[Tool]):
        self._tools: dict[str, Tool] = {t.name: t for t in tools}

    def names(self) -> list[str]:
        return sorted(self._tools)

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def specs(self) -> list[dict[str, Any]]:
        """OpenAI ``tools`` dizisi biçiminde tanıtım."""
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in self._tools.values()
        ]

    def catalog(self) -> str:
        """Sistem istemine gömülecek kısa araç kataloğu."""
        lines = []
        for t in self._tools.values():
            lines.append(f"- {t.name}: {t.description}")
        return "\n".join(lines)

    async def run(self, name: str, args: dict[str, Any], ctx: ToolContext) -> tuple[ToolResult, int]:
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult.fail(
                f"bilinmeyen araç: {name} (geçerli: {', '.join(self.names())})", "unknown_tool"
            ), 0
        started = time.monotonic()
        try:
            result = await tool.run(args or {}, ctx)
        except PolicyViolation as exc:
            result = ToolResult.fail(f"politika reddi: {exc}", "policy_denied")
        except ToolError as exc:
            # Araç kendi hata sınıfını bildirdiyse onu koru, yoksa genel kod.
            result = ToolResult.fail(str(exc), getattr(exc, "code", None) or "tool_error")
        except (httpx.HTTPError, TimeoutError) as exc:
            result = ToolResult.fail(f"ağ hatası: {type(exc).__name__}: {exc}", "network_error")
        except Exception as exc:  # noqa: BLE001 - araç hatası görevi düşürmesin
            log.exception("araç çöktü: %s", name)
            result = ToolResult.fail(f"iç hata: {type(exc).__name__}: {exc}", "internal_error")
        elapsed_ms = int((time.monotonic() - started) * 1000)
        log.info("araç=%s ok=%s %dms", name, result.ok, elapsed_ms)
        return result, elapsed_ms
