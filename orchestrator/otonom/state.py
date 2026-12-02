"""Görev durumu, bütçe ve kullanım sayaçları.

Tasarım kuralı: **planlayıcı model ham web içeriği görmez.** Araçlar ham veriyi
artefakt olarak diske yazar, planlayıcıya yalnızca ``Observation.summary``
alanındaki kısa, denetlenebilir özet döner. Bu, prompt enjeksiyonuna karşı
birincil savunma hattıdır (bkz. ``docs/mimari.md`` §7).
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


def _now() -> datetime:
    return datetime.now(UTC)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def estimate_tokens(text: str) -> int:
    """Kaba token tahmini (~3,5 karakter/token, Türkçe için temkinli)."""
    return max(1, int(len(text) / 3.5))


class TaskStatus(StrEnum):
    QUEUED = "queued"
    PLANNING = "planning"
    RUNNING = "running"
    WAITING_HUMAN = "waiting_human"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Budget(BaseModel):
    max_steps: int = 24
    max_tool_calls: int = 60
    max_tokens: int = 160_000
    max_seconds: float = 900.0
    max_download_bytes: int = 60_000_000


class Usage(BaseModel):
    steps: int = 0
    tool_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    downloaded_bytes: int = 0
    started_at: float = Field(default_factory=time.monotonic)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def elapsed_s(self) -> float:
        return time.monotonic() - self.started_at


class BudgetExceeded(RuntimeError):
    """Bütçe aşıldığında yükseltilir; döngü bunu temiz bir şekilde sonlandırır."""

    def __init__(self, limit: str, message: str):
        self.limit = limit
        super().__init__(message)


class BudgetGuard:
    """Adım / araç çağrısı / token / süre / bayt sınırlarını tek yerden denetler."""

    def __init__(self, budget: Budget, usage: Usage | None = None):
        self.budget = budget
        self.usage = usage or Usage()

    def check_time(self) -> None:
        if self.usage.elapsed_s > self.budget.max_seconds:
            raise BudgetExceeded("max_seconds", f"süre bütçesi aşıldı ({self.budget.max_seconds:.0f}s)")

    def charge_step(self) -> None:
        self.check_time()
        self.usage.steps += 1
        if self.usage.steps > self.budget.max_steps:
            raise BudgetExceeded("max_steps", f"adım bütçesi aşıldı ({self.budget.max_steps})")

    def charge_tool_call(self) -> None:
        self.usage.tool_calls += 1
        if self.usage.tool_calls > self.budget.max_tool_calls:
            raise BudgetExceeded("max_tool_calls", f"araç çağrısı bütçesi aşıldı ({self.budget.max_tool_calls})")

    def charge_tokens(self, prompt: int, completion: int) -> None:
        self.usage.prompt_tokens += prompt
        self.usage.completion_tokens += completion
        if self.usage.total_tokens > self.budget.max_tokens:
            raise BudgetExceeded("max_tokens", f"token bütçesi aşıldı ({self.budget.max_tokens})")

    def charge_bytes(self, n: int) -> None:
        self.usage.downloaded_bytes += n
        if self.usage.downloaded_bytes > self.budget.max_download_bytes:
            raise BudgetExceeded("max_download_bytes", "indirme bayt bütçesi aşıldı")

    def remaining_steps(self) -> int:
        return max(0, self.budget.max_steps - self.usage.steps)


class Observation(BaseModel):
    """Bir araç çağrısının planlayıcıya dönen *güvenli* özeti."""

    tool: str
    ok: bool
    summary: str
    args: dict[str, Any] = Field(default_factory=dict)
    artifact_id: str | None = None
    error: str | None = None
    # Makine okunur hata sınıfı (ör. ``human_required``, ``policy_denied``).
    error_code: str | None = None
    elapsed_ms: int = 0
    charges: dict[str, int] = Field(default_factory=dict)
    # Aracın planlayıcıya dönen yapılandırılmış çıktısı (ham gövde değil).
    data: dict[str, Any] = Field(default_factory=dict)


class PlanStep(BaseModel):
    id: str
    goal: str
    tool: str | None = None
    depends_on: list[str] = Field(default_factory=list)
    status: Literal["pending", "active", "done", "skipped", "failed"] = "pending"
    note: str | None = None


class Plan(BaseModel):
    objective: str
    assumptions: list[str] = Field(default_factory=list)
    steps: list[PlanStep] = Field(default_factory=list)
    success_criteria: list[str] = Field(default_factory=list)

    def pending(self) -> list[PlanStep]:
        return [s for s in self.steps if s.status in ("pending", "active")]


class Finding(BaseModel):
    """Doğrulanmış, kaynaklı bilgi parçası."""

    claim: str
    source_url: str | None = None
    confidence: float = 0.5
    evidence: str | None = None


class Artifact(BaseModel):
    id: str
    name: str
    mime: str = "text/plain"
    bytes: int = 0
    created_at: datetime = Field(default_factory=_now)
    meta: dict[str, Any] = Field(default_factory=dict)


class TaskState(BaseModel):
    id: str = Field(default_factory=lambda: new_id("task"))
    prompt: str
    status: TaskStatus = TaskStatus.QUEUED
    plan: Plan | None = None
    observations: list[Observation] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    artifacts: list[Artifact] = Field(default_factory=list)
    budget_guard: BudgetGuard | None = None
    answer: str | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)
    meta: dict[str, Any] = Field(default_factory=dict)

    model_config = {"arbitrary_types_allowed": True}

    def touch(self) -> None:
        self.updated_at = _now()

    @property
    def pending_action(self) -> dict[str, Any] | None:
        """İnsan onayı bekleyen eylem; yoksa ``None``.

        Eylem ``meta["pending_action"]`` altında saklanır; bu özellik yalnızca
        okunabilir bir görünüm sunar (serileştirmeyi değiştirmez).
        """
        value = self.meta.get("pending_action")
        return value if isinstance(value, dict) else None

    def prompt_view(self, last_n: int = 6) -> dict[str, Any]:
        """Planlayıcı modelin göreceği kompakt, ham metin içermeyen görünüm."""
        return {
            "objective": self.prompt,
            "plan": [s.model_dump(mode="json") for s in (self.plan.steps if self.plan else [])],
            "recent_observations": [
                {
                    "tool": o.tool,
                    "ok": o.ok,
                    "args": o.args,
                    "summary": o.summary,
                    "artifact_id": o.artifact_id,
                    "error": o.error,
                    "error_code": o.error_code,
                }
                for o in self.observations[-last_n:]
            ],
            "findings": [f.model_dump(mode="json") for f in self.findings[-12:]],
            "usage": {
                "steps_left": (self.budget_guard.remaining_steps() if self.budget_guard else None),
                "tool_calls": (self.budget_guard.usage.tool_calls if self.budget_guard else None),
            },
        }
