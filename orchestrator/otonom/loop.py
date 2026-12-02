"""Ajan döngüsü: planla → eyle → gözle → (gerekirse yeniden planla) → sentezle.

Döngü *tek* bir görev durumu (``TaskState``) üzerinde çalışır, her adımda
kontrol noktası yazar ve olay yayınlar. Bütçe aşımı, model hatası veya iptal
durumlarında bile elindeki kanıtla anlamlı bir yanıt üretmeye çalışır.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from fnmatch import fnmatch
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import Settings
from .llm import LLMError, LocalLLM, set_usage_callback
from .memory import MemoryStore
from .planner import Planner
from .policy import DomainPolicy, RateLimiter
from .state import (
    Budget,
    BudgetExceeded,
    BudgetGuard,
    Finding,
    Observation,
    TaskState,
    TaskStatus,
    Usage,
)
from .tools import ToolContext, ToolRegistry

log = logging.getLogger("otonom.loop")

EventEmitter = Callable[[str, dict[str, Any]], Awaitable[None]]

# Aynı AgentLoop örneği eşzamanlı görevlerde paylaşıldığı için olayların hangi
# göreve ait olduğu bağlam değişkeniyle taşınır (her asyncio görevi kendi kopyasına sahiptir).
_current_task_id: ContextVar[str] = ContextVar("otonom_task_id", default="")


def current_task_id() -> str:
    """Etkin asyncio görevinin kimliği (günlük ve olay kayıtlarında kullanılır)."""
    return _current_task_id.get()


def _host_matches(host: str, patterns: list[str]) -> bool:
    """Alan adını joker desenleriyle karşılaştırır (``*.ornek.test`` destekli).

    ``policy.py`` ile aynı semantik: ``*.`` öneki alt alan adlarını da kapsar,
    diğer desenler ``fnmatch`` ile eşleştirilir. Yalnızca onay listesi için
    kullanılır; erişim politikası ayrı bir katmandır.
    """
    host = host.lower().rstrip(".")
    for pattern in patterns:
        candidate = pattern.lower().strip()
        if not candidate:
            continue
        if candidate.startswith("*."):
            if host == candidate[2:] or host.endswith(candidate[1:]):
                return True
        elif fnmatch(host, candidate):
            return True
    return False


class AgentLoop:
    def __init__(
        self,
        *,
        settings: Settings,
        llm: LocalLLM,
        memory: MemoryStore,
        registry: ToolRegistry,
        http: httpx.AsyncClient | None = None,
        emit: EventEmitter | None = None,
    ):
        self.settings = settings
        self.llm = llm
        self.memory = memory
        self.registry = registry
        self.planner = Planner(llm, settings)
        self.policy = DomainPolicy(settings)
        self.limiter = RateLimiter(settings.per_domain_rps, settings.per_domain_burst)
        self._emit_hook = emit
        self._owns_http = http is None
        self.http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(settings.crawl4ai_timeout_s),
            follow_redirects=True,
            headers={"User-Agent": "OtonomAgent/0.1 (+https://example.invalid/bot)"},
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )

    # ------------------------------------------------------------------ public
    async def run(self, state: TaskState, *, resume: bool = False) -> TaskState:
        """Görevi çalıştırır; insan onayı gerektiğinde durumu kaydedip döner.

        ``resume=True`` ise plan yeniden üretilmez; ``meta["pending_action"]``
        altındaki onay kararı işlenir. Askıya alma (``WAITING_HUMAN``) süreç içi
        bekleme yaratmaz: durum kaydedilir, ``human_required`` olayı yayınlanır ve
        çağrı döner. Sürdürme, ``AgentRuntime.resume`` üzerinden yeni bir asyncio
        göreviyle yapılır.
        """
        _current_task_id.set(state.id)
        state.budget_guard = state.budget_guard or BudgetGuard(
            Budget(
                max_steps=self.settings.max_steps,
                max_tool_calls=self.settings.max_tool_calls,
                max_tokens=self.settings.max_tokens,
                max_seconds=self.settings.max_seconds,
                max_download_bytes=self.settings.max_download_bytes,
            ),
            Usage(),
        )
        set_usage_callback(self._token_meter(state))

        ctx = ToolContext(
            settings=self.settings,
            policy=self.policy,
            limiter=self.limiter,
            memory=self.memory,
            llm=self.llm,
            http=self.http,
            task_id=state.id,
        )

        # Onay kararı zaten verilmişse (doğrudan döngü çağrısı) planı koru.
        resume = resume or (state.plan is not None and state.pending_action is not None)

        if resume and state.plan is not None:
            # Plan zaten var: yalnızca onay kararını işleyip normal akışa dön.
            state.status = TaskStatus.RUNNING
            await self._save(state)
            await self._emit("status", {"status": "running", "task_id": state.id, "resumed": True})
        else:
            # --------------------------------------------------------- planla
            state.status = TaskStatus.PLANNING
            await self._save(state)
            await self._emit("status", {"status": "planning", "task_id": state.id})
            try:
                state.plan = await self.planner.make_plan(state, self.registry)
            except LLMError as exc:
                return await self._fail(state, f"plan üretilemedi: {exc}")
            state.status = TaskStatus.RUNNING
            await self._save(state)
            await self._emit("plan", state.plan.model_dump(mode="json"))

        # ------------------------------------------------------------- döngü
        while True:
            if state.meta.get("cancel"):
                state.status = TaskStatus.CANCELLED
                state.answer = state.answer or await self._synth(state, note="Kullanıcı görevi iptal etti.")
                await self._save(state)
                await self._emit("status", {"status": "cancelled"})
                return state

            # Onay kararı verilmiş bekleyen eylemi planlayıcıyı atlayarak işle.
            pending = state.meta.get("pending_action")
            if isinstance(pending, dict):
                if "approved" not in pending:
                    # Karar yok: görev askıda kalır (normalde buraya gelinmez).
                    state.status = TaskStatus.WAITING_HUMAN
                    await self._save(state)
                    return state
                tool = str(pending.get("tool") or "")
                args = pending.get("args") if isinstance(pending.get("args"), dict) else {}
                approved = bool(pending.get("approved"))
                note = pending.get("note")
                state.meta.pop("pending_action", None)
                if approved:
                    try:
                        state.budget_guard.charge_step()
                        state.budget_guard.charge_tool_call()
                    except BudgetExceeded as exc:
                        return await self._finish_with_note(state, f"Bütçe sınırı: {exc}")
                    await self._emit(
                        "decision",
                        {
                            "thought": "onaylanan eylem doğrudan yürütülüyor",
                            "tool": tool,
                            "step": state.budget_guard.usage.steps,
                            "resumed": True,
                        },
                    )
                    await self._run_tool(state, tool, args, ctx)
                else:
                    summary = "kullanıcı bu eylemi reddetti"
                    if note:
                        summary = f"{summary} (not: {note})"
                    observation = Observation(
                        tool=tool,
                        ok=False,
                        summary=summary,
                        args=self._observation_args(args),
                        error="insan onayı reddedildi",
                    )
                    state.observations.append(observation)
                    state.touch()
                    await self._save(state)
                    await self._emit(
                        "observation",
                        {
                            "tool": tool,
                            "ok": False,
                            "summary": summary,
                            "error": observation.error,
                            "approved": False,
                        },
                    )
                continue

            try:
                state.budget_guard.check_time()
            except BudgetExceeded as exc:
                return await self._finish_with_note(state, f"Bütçe sınırı: {exc}")

            if state.meta.get("token_budget_exceeded"):
                return await self._finish_with_note(
                    state, str(state.meta["token_budget_exceeded"]) + "; eldeki kanıtlarla yanıt yazıldı."
                )

            if state.budget_guard.remaining_steps() <= 0:
                return await self._finish_with_note(state, "Adım bütçesi tükendi; eldeki kanıtlarla yanıt yazıldı.")

            try:
                decision = await self.planner.next_action(state, self.registry)
            except BudgetExceeded as exc:
                return await self._finish_with_note(state, f"Bütçe sınırı: {exc}")
            except LLMError as exc:
                return await self._finish_with_note(state, f"Model hatası ({exc}); eldeki kanıtlarla yanıt yazıldı.")

            thought = str(decision.get("thought") or "")
            tool = str(decision.get("tool") or "finish")
            await self._emit("decision", {"thought": thought, "tool": tool, "step": state.budget_guard.usage.steps + 1})

            if tool == "finish":
                state.findings.extend(self.planner.parse_findings(decision.get("findings")))
                answer = str(decision.get("answer") or "").strip()
                if len(answer) < 40 and state.findings:
                    answer = await self._synth(state)
                state.answer = answer or await self._synth(state)
                state.status = TaskStatus.DONE
                await self._save(state)
                await self._emit(
                    "answer",
                    {"answer": state.answer, "findings": [f.model_dump() for f in state.findings]},
                )
                return state

            # ---------------------------------------------------------- eylem
            args = decision.get("args") if isinstance(decision.get("args"), dict) else {}
            reason = self._approval_reason(tool, args)
            if reason is not None:
                return await self._suspend(state, tool, args, reason)

            try:
                state.budget_guard.charge_step()
                state.budget_guard.charge_tool_call()
            except BudgetExceeded as exc:
                return await self._finish_with_note(state, f"Bütçe sınırı: {exc}")

            await self._run_tool(state, tool, args, ctx)

    async def aclose(self) -> None:
        await self.policy.aclose()
        if self._owns_http:
            await self.http.aclose()

    # ------------------------------------------------------------------ insan onayı
    @staticmethod
    def _observation_args(args: dict[str, Any]) -> dict[str, Any]:
        """Gözleme yazılacak güvenli argüman alt kümesi (ham gövde taşınmaz)."""
        return {k: v for k, v in args.items() if k in ("url", "query", "source", "max_results", "categories")}

    def _approval_reason(self, tool: str, args: dict[str, Any]) -> str | None:
        """Araç adı veya URL alan adı onay listesine takılıyorsa gerekçeyi döner.

        Listeler boşsa onay gerekmez (varsayılan davranış korunur).
        """
        if tool and tool in set(self.settings.approval_tools or []):
            return f"araç onay gerektiriyor: {tool}"
        url = args.get("url")
        if isinstance(url, str) and url and self.settings.approval_domains:
            host = (urlsplit(url).hostname or "").lower()
            if host and _host_matches(host, self.settings.approval_domains):
                return f"alan adı onay gerektiriyor: {host}"
        return None

    async def _suspend(self, state: TaskState, tool: str, args: dict[str, Any], reason: str) -> TaskState:
        """Eylemi insan onayına sunar: durumu kaydeder, olayı yayınlar ve döner.

        Süreç içinde beklenmez; onay/ret ``AgentRuntime.resume`` ile yeni bir
        asyncio görevi olarak gelir.
        """
        state.status = TaskStatus.WAITING_HUMAN
        state.meta["pending_action"] = {"tool": tool, "args": args, "reason": reason}
        await self._save(state)
        await self._emit(
            "human_required",
            {"tool": tool, "args": self._observation_args(args), "reason": reason},
        )
        return state

    async def _run_tool(
        self,
        state: TaskState,
        tool: str,
        args: dict[str, Any],
        ctx: ToolContext,
    ) -> Observation:
        """Aracı çalıştırır; gözlem, artefakt, bulgu ve plan defterini günceller."""
        result, elapsed_ms = await self.registry.run(tool, args, ctx)

        observation = Observation(
            tool=tool,
            ok=result.ok,
            summary=result.summary,
            args=self._observation_args(args),
            artifact_id=result.artifact.id if result.artifact else None,
            error=result.error,
            error_code=result.error_code,
            elapsed_ms=elapsed_ms,
            data=result.data,
        )
        state.observations.append(observation)
        if result.error_code == "human_required":
            # Araç kendi kendine insan devri istiyor (onay akışından farklı):
            # görev FAILED olmaz, planlayıcı bu bayrağı görür.
            state.meta["human_required"] = True
            state.meta["human_reason"] = result.summary
        try:
            state.budget_guard.charge_bytes(result.bytes)
        except BudgetExceeded as exc:
            state.meta["note"] = str(exc)

        if result.artifact:
            state.artifacts.append(result.artifact)
        if result.ok:
            state.meta["repeated_failures"] = 0
            self._collect_findings(state, tool, result)
        else:
            state.meta["repeated_failures"] = int(state.meta.get("repeated_failures", 0)) + 1
        self._advance_plan(state, tool, result.ok)

        state.touch()
        await self._save(state)
        await self._emit(
            "observation",
            {
                "tool": tool,
                "ok": result.ok,
                "summary": result.summary,
                "artifact_id": observation.artifact_id,
                "error": result.error,
                "error_code": result.error_code,
                "elapsed_ms": elapsed_ms,
            },
        )
        return observation

    # ------------------------------------------------------------------ yardımcı
    def _token_meter(self, state: TaskState) -> Callable[[int, int], None]:
        """Token tüketimini bütçeye işler; aşımı istisna yerine bayrak olarak tutar."""

        def _cb(prompt_tokens: int, completion_tokens: int) -> None:
            guard = state.budget_guard
            if guard is None:
                return
            try:
                guard.charge_tokens(prompt_tokens, completion_tokens)
            except BudgetExceeded as exc:
                state.meta["token_budget_exceeded"] = str(exc)

        return _cb

    def _collect_findings(self, state: TaskState, tool: str, result: Any) -> None:
        if tool != "extract" or not result.ok:
            return
        extracted = (result.data or {}).get("extracted") or {}
        source = str((result.data or {}).get("source") or "")
        existing = {f.claim for f in state.findings}
        for key, value in list(extracted.items())[:10]:
            claim = f"{key}: {value}"[:800]
            if claim in existing or str(value).strip().lower() in ("", "bulunamadı"):
                continue
            state.findings.append(
                Finding(
                    claim=claim,
                    source_url=source if source.startswith("http") else None,
                    confidence=0.65,
                    evidence=result.artifact.id if result.artifact else None,
                )
            )

    @staticmethod
    def _advance_plan(state: TaskState, tool: str, ok: bool) -> None:
        if not state.plan:
            return
        for step in state.plan.steps:
            if step.status in ("pending", "active"):
                step.status = "done" if ok else "failed"
                step.note = None if ok else "araç çağrısı başarısız"
                break

    async def _synth(self, state: TaskState, note: str = "") -> str:
        try:
            return await self.planner.synthesize(state, self.registry, note=note)
        except LLMError as exc:
            log.error("sentez başarısız: %s", exc)
            if state.findings:
                lines = [f"- {f.claim}" + (f" ({f.source_url})" if f.source_url else "") for f in state.findings]
                return "Kanıtlardan derlenen yanıt (model sentezi başarısız):\n" + "\n".join(lines)
            return "Görev tamamlanamadı: nihai yanıt üretilemedi."

    async def _finish_with_note(self, state: TaskState, note: str) -> TaskState:
        state.answer = await self._synth(state, note=note)
        state.status = TaskStatus.DONE if state.answer else TaskStatus.FAILED
        state.meta["note"] = note
        await self._save(state)
        await self._emit("answer", {"answer": state.answer, "note": note})
        return state

    async def _fail(self, state: TaskState, message: str) -> TaskState:
        state.status = TaskStatus.FAILED
        state.error = message
        state.answer = None
        await self._save(state)
        await self._emit("error", {"error": message})
        return state

    async def _save(self, state: TaskState) -> None:
        state.touch()
        try:
            await self.memory.save_task(state)
        except Exception:  # noqa: BLE001 - kalıcılık hatası görevi durdurmasın
            log.exception("durum kaydedilemedi")

    async def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        payload = {
            "kind": kind,
            **payload,
            "task_id": payload.get("task_id") or _current_task_id.get(),
            "ts": time.time(),
        }
        try:
            await self.memory.log_event(payload.get("task_id") or "", kind, payload)
        except Exception:  # noqa: BLE001
            log.debug("olay yazılamadı", exc_info=True)
        if self._emit_hook is not None:
            try:
                await self._emit_hook(kind, payload)
            except Exception:  # noqa: BLE001 - abone hatası döngüyü etkilemesin
                log.debug("olay abonesi hata verdi", exc_info=True)
