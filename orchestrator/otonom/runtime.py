"""Görev çalıştırma servisi: kuyruk, eşzamanlılık, olay abonelikleri.

API ve CLI bu sınıfı paylaşır. Durum makinesi ``AgentLoop`` içindedir; burası
yalnızca yaşam döngüsü ve kaynak yönetimi yapar.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .config import Settings, get_settings
from .llm import LocalLLM
from .loop import AgentLoop
from .memory import MemoryStore
from .state import Budget, BudgetGuard, TaskState, TaskStatus, Usage
from .tools import build_registry

log = logging.getLogger("otonom.runtime")

EventQueue = asyncio.Queue


class AgentRuntime:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.settings.ensure_dirs()
        self.memory = MemoryStore(self.settings)
        self.llm = LocalLLM(self.settings)
        self.registry = build_registry(self.settings)
        self.loop = AgentLoop(
            settings=self.settings,
            llm=self.llm,
            memory=self.memory,
            registry=self.registry,
            emit=self._emit_event,
        )
        self._semaphore = asyncio.Semaphore(self.settings.task_concurrency)
        self._tasks: dict[str, asyncio.Task[TaskState]] = {}
        self._states: dict[str, TaskState] = {}
        self._subscribers: dict[str, list[EventQueue]] = {}
        self._started = False
        # Prometheus sayaçları (ek bağımlılık yok): sonlanan görevler, süre,
        # araç çağrısı ve token toplamları.
        self._status_counts: dict[str, int] = {status.value: 0 for status in TaskStatus}
        self._task_duration_sum = 0.0
        self._task_duration_count = 0
        self._tool_calls_total = 0
        self._tokens_total = 0
        self._usage_accounted: dict[str, tuple[int, int]] = {}

    # ------------------------------------------------------------------ yaşam
    async def start(self) -> None:
        if not self._started:
            await self.memory.init()
            stale = await self.memory.fail_stale_tasks(
                [TaskStatus.QUEUED.value, TaskStatus.PLANNING.value, TaskStatus.RUNNING.value],
                "süreç yeniden başladı; görev yarıda kaldı",
            )
            if stale:
                log.warning("açılış temizliği: %d yarıda kalmış görev FAILED yapıldı", stale)
            self._started = True

    async def aclose(self) -> None:
        for task in list(self._tasks.values()):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        await self.loop.aclose()
        await self.llm.aclose()
        await self.memory.aclose()

    # ------------------------------------------------------------------ görev
    def new_state(self, prompt: str) -> TaskState:
        state = TaskState(prompt=prompt)
        state.budget_guard = BudgetGuard(
            Budget(
                max_steps=self.settings.max_steps,
                max_tool_calls=self.settings.max_tool_calls,
                max_tokens=self.settings.max_tokens,
                max_seconds=self.settings.max_seconds,
                max_download_bytes=self.settings.max_download_bytes,
            ),
            Usage(),
        )
        return state

    async def submit(self, prompt: str) -> TaskState:
        """Görevi kuyruğa alır; hemen ``queued`` durumundaki hâlini döner."""
        await self.start()
        state = self.new_state(prompt.strip())
        await self.memory.save_task(state)
        self._states[state.id] = state
        self._tasks[state.id] = asyncio.create_task(self._run_guarded(state), name=f"task:{state.id}")
        return state

    async def run_blocking(self, prompt: str) -> TaskState:
        """CLI için: görev bitene kadar bekler."""
        await self.start()
        state = self.new_state(prompt.strip())
        await self.memory.save_task(state)
        self._states[state.id] = state
        return await self._run_guarded(state)

    async def _run_guarded(self, state: TaskState, *, resume: bool = False) -> TaskState:
        """Görevi semafor altında çalıştırır; görev düzeyi zaman aşımını uygular."""
        final: TaskState = state
        async with self._semaphore:
            started = time.monotonic()
            state.status = TaskStatus.RUNNING
            self._broadcast(state.id, {"kind": "status", "status": "running", "task_id": state.id})
            try:
                final = await asyncio.wait_for(
                    self.loop.run(state, resume=resume),
                    timeout=self.settings.max_seconds + 60,
                )
            except asyncio.CancelledError:
                state.status = TaskStatus.CANCELLED
                await self.memory.save_task(state)
                raise
            except TimeoutError:
                log.error("görev zaman aşımı: %s", state.id)
                state.status = TaskStatus.FAILED
                state.error = "görev zaman aşımı"
                await self.memory.save_task(state)
                await self._publish_error(state, state.error)
                final = state
            except Exception as exc:  # noqa: BLE001 - tek görev çökse de servis ayakta kalsın
                log.exception("görev çöktü: %s", state.id)
                state.status = TaskStatus.FAILED
                state.error = f"{type(exc).__name__}: {exc}"
                await self.memory.save_task(state)
                await self._publish_error(state, state.error)
            finally:
                self._states[state.id] = state
                self._record_terminal(state, time.monotonic() - started)
                self._broadcast(state.id, {"kind": "end", "status": state.status.value, "task_id": state.id})
                self._tasks.pop(state.id, None)
            return final

    async def _publish_error(self, state: TaskState, message: str) -> None:
        """Hata olayını abonelere ve olay günlüğüne yayınlar."""
        payload = {"kind": "error", "error": message, "task_id": state.id}
        self._broadcast(state.id, payload)
        try:
            await self.memory.log_event(state.id, "error", payload)
        except Exception:  # noqa: BLE001 - kalıcılık hatası akışı durdurmasın
            log.debug("hata olayı yazılamadı", exc_info=True)

    async def resume(self, task_id: str, approved: bool, note: str | None = None) -> TaskState | None:
        """Askıdaki (``WAITING_HUMAN``) görevi onay/ret kararıyla sürdürür.

        Görev yeni bir asyncio görevi olarak kuyruğa alınır (``self._tasks`` ve
        semafor yeniden kullanılır); hemen ``queued`` durumundaki hâli döner.
        Görev yoksa ya da askıda değilse ``None`` döner.

        Karar ``state.meta["pending_action"]`` içine yazılır: onayda döngü
        planlayıcıyı atlayıp eylemi doğrudan yürütür, rette eylemi çalıştırmaz ve
        reddi gözlem olarak ekleyip planlayıcıya döner.
        """
        await self.start()
        state = self._states.get(task_id)
        if state is None:
            stored = await self.memory.load_task(task_id)
            if stored is None:
                return None
            try:
                state = TaskState.model_validate(stored)
            except Exception:  # noqa: BLE001 - bozuk kayıt sürdürülemez
                log.exception("görev kaydı çözümlenemedi: %s", task_id)
                return None
            self._states[state.id] = state

        pending = state.meta.get("pending_action")
        if state.status is not TaskStatus.WAITING_HUMAN or not isinstance(pending, dict):
            return None
        running = self._tasks.get(task_id)
        if running is not None and not running.done():
            # Askıya alma ile onay aynı anda gelebilir: eski görev ``finally``
            # bloğunda henüz kapanmadıysa onu bekleyip yarışı önle.
            if running is asyncio.current_task():
                return None
            try:
                await asyncio.wait_for(asyncio.shield(running), timeout=2.0)
            except TimeoutError:
                log.warning("askıdaki görev henüz kapanmadı; onay erteleniyor: %s", task_id)
                return None
            except asyncio.CancelledError:
                if running.cancelled():
                    return None
                raise
            pending = state.meta.get("pending_action")
            if state.status is not TaskStatus.WAITING_HUMAN or not isinstance(pending, dict):
                return None

        pending["approved"] = bool(approved)
        if note:
            pending["note"] = str(note)
        state.meta["pending_action"] = pending
        state.status = TaskStatus.QUEUED
        await self.memory.save_task(state)
        self._tasks[task_id] = asyncio.create_task(
            self._run_guarded(state, resume=True),
            name=f"task:{task_id}",
        )
        log.info("görev insan kararıyla sürdürülüyor: %s onay=%s", task_id, approved)
        return state

    def get_state(self, task_id: str) -> TaskState | None:
        return self._states.get(task_id)

    def cancel(self, task_id: str) -> bool:
        state = self._states.get(task_id)
        task = self._tasks.get(task_id)
        if state is None:
            return False
        state.meta["cancel"] = True
        if task and not task.done():
            task.cancel()
        return True

    # ------------------------------------------------------------------ metrikler
    def metrics_text(self) -> str:
        """Sayaçları Prometheus metin biçiminde döndürür (ek bağımlılık yok).

        Güvenlik kararı: döküm yalnızca toplam sayaçları içerir, görev içeriği
        veya URL taşımaz; bu yüzden ``/metrics`` uç noktası **API anahtarı
        gerektirmez**. Dağıtımda uç noktanın dışarıya kapalı tutulması önerilir.
        """
        lines: list[str] = [
            "# HELP otonom_tasks_total Sonlanan görev sayısı (son duruma göre).",
            "# TYPE otonom_tasks_total counter",
        ]
        for status in TaskStatus:
            count = self._status_counts.get(status.value, 0)
            lines.append(f'otonom_tasks_total{{status="{status.value}"}} {count}')
        lines.extend(
            [
                "# HELP otonom_task_duration_seconds Görev çalışma süresi (saniye).",
                "# TYPE otonom_task_duration_seconds summary",
                f"otonom_task_duration_seconds_sum {self._task_duration_sum:.6f}",
                f"otonom_task_duration_seconds_count {self._task_duration_count}",
                "# HELP otonom_tool_calls_total Yürütülen araç çağrısı sayısı.",
                "# TYPE otonom_tool_calls_total counter",
                f"otonom_tool_calls_total {self._tool_calls_total}",
                "# HELP otonom_tokens_total Tüketilen toplam token sayısı.",
                "# TYPE otonom_tokens_total counter",
                f"otonom_tokens_total {self._tokens_total}",
            ]
        )
        return "\n".join(lines) + "\n"

    def _record_terminal(self, state: TaskState, duration_s: float) -> None:
        """Sonlanan görev sayacını, süreyi ve kullanım farkını işler."""
        if state.status not in (TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED):
            return
        self._status_counts[state.status.value] = self._status_counts.get(state.status.value, 0) + 1
        self._task_duration_sum += max(0.0, duration_s)
        self._task_duration_count += 1
        self._account_usage(state)

    def _account_usage(self, state: TaskState) -> None:
        """Araç çağrısı/token toplamlarını görev başına fark üzerinden ekler.

        Askıya alınıp sürdürülen görevlerde bütçe korunduğu için fark hesabı
        çift saymayı önler.
        """
        guard = state.budget_guard
        if guard is None:
            return
        previous = self._usage_accounted.get(state.id, (0, 0))
        current = (guard.usage.tool_calls, guard.usage.total_tokens)
        self._tool_calls_total += max(0, current[0] - previous[0])
        self._tokens_total += max(0, current[1] - previous[1])
        self._usage_accounted[state.id] = current

    # ------------------------------------------------------------------ olaylar
    def subscribe(self, task_id: str) -> EventQueue:
        queue: EventQueue = asyncio.Queue(maxsize=500)
        self._subscribers.setdefault(task_id, []).append(queue)
        return queue

    def unsubscribe(self, task_id: str, queue: EventQueue) -> None:
        subs = self._subscribers.get(task_id, [])
        if queue in subs:
            subs.remove(queue)
        if not subs:
            self._subscribers.pop(task_id, None)

    def _broadcast(self, task_id: str, payload: dict[str, Any]) -> None:
        for queue in list(self._subscribers.get(task_id, [])):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                log.debug("abone kuyruğu dolu, olay düşürüldü: %s", task_id)

    async def _emit_event(self, kind: str, payload: dict[str, Any]) -> None:
        self._broadcast(str(payload.get("task_id") or ""), payload)

    async def health(self) -> dict[str, Any]:
        llm = await self.llm.health()
        return {
            "llm": llm,
            "tools": self.registry.names(),
            "modes": {
                "crawl4ai": self.settings.crawl4ai_mode,
                "browse": self.settings.browse_mode,
            },
            "budget": {
                "max_steps": self.settings.max_steps,
                "max_tool_calls": self.settings.max_tool_calls,
                "max_tokens": self.settings.max_tokens,
            },
        }
