"""İnsan onayı, açılış temizliği, metrikler ve süreklilik testleri (ağ yok).

Sahte model ve sahte araç kullanılır; hiçbir HTTP/LLM sunucusuna gidilmez.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi import HTTPException

from otonom import api as api_module
from otonom.loop import AgentLoop
from otonom.memory import MemoryStore
from otonom.planner import Planner
from otonom.runtime import AgentRuntime
from otonom.state import TaskState, TaskStatus
from otonom.tools.base import ToolRegistry, ToolResult

FINISH_ANSWER = "Yeterince uzun nihai yanıt; kaynak: https://ornek.test (test)"


class ScriptedLLM:
    """Plan + karar dizisi döndüren sahte model (ağ yok)."""

    def __init__(self, plan: dict[str, Any], decisions: list[dict[str, Any]]):
        self.plan = plan
        self.decisions = list(decisions)
        self.calls: list[str] = []

    async def json(self, *, schema_name: str = "", **_kwargs):
        self.calls.append(schema_name)
        if schema_name == "plan":
            return self.plan
        if self.decisions:
            return self.decisions.pop(0)
        return {"thought": "bitti", "tool": "finish", "answer": FINISH_ANSWER}

    async def text(self, **_kwargs) -> str:
        return FINISH_ANSWER


class FakeSearchTool:
    name = "search"
    description = "sahte arama"
    parameters = {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}

    def __init__(self) -> None:
        self.calls = 0

    async def run(self, args, ctx) -> ToolResult:
        self.calls += 1
        return ToolResult(ok=True, summary=f"'{args.get('query')}' için 1 sonuç: https://ornek.test", data={})


class FakeReadTool:
    name = "read"
    description = "sahte okuma"
    parameters = {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}

    def __init__(self) -> None:
        self.calls = 0

    async def run(self, args, ctx) -> ToolResult:
        self.calls += 1
        return ToolResult(ok=True, summary=f"okundu: {args.get('url')}", data={})


class HandoffTool:
    """Kendi kendine insan devri isteyen sahte araç (ör. CAPTCHA)."""

    name = "browse"
    description = "sahte tarayıcı"
    parameters = {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}

    def __init__(self) -> None:
        self.calls = 0

    async def run(self, args, ctx) -> ToolResult:
        self.calls += 1
        return ToolResult(
            ok=False,
            summary="CAPTCHA: insan devri gerekli",
            error="captcha",
            error_code="human_required",
        )


def _plan(tool: str) -> dict[str, Any]:
    return {
        "objective": "test görevi",
        "steps": [{"id": "s1", "goal": "tek adım", "tool": tool}],
        "success_criteria": ["kaynak"],
    }


async def _build_loop(settings, llm, tool):
    settings.ensure_dirs()
    memory = MemoryStore(settings)
    await memory.init()
    registry = ToolRegistry([tool])
    loop = AgentLoop(settings=settings, llm=llm, memory=memory, registry=registry)
    return loop, memory


async def _wait_until(predicate, limit_s: float = 5.0) -> None:
    """Koşul sağlanana kadar kısa aralıklarla bekler (ağ/olay bağımlılığı yok)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit_s
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("beklenen koşul zamanında sağlanmadı")


# --------------------------------------------------------------- insan onayı
@pytest.mark.asyncio
async def test_approval_suspends_and_before_tool_call(settings):
    settings.approval_tools = ["search"]
    tool = FakeSearchTool()
    llm = ScriptedLLM(
        _plan("search"),
        [
            {"thought": "aramak gerek", "tool": "search", "args": {"query": "pytest"}},
            {"thought": "yeterli", "tool": "finish", "answer": FINISH_ANSWER},
        ],
    )
    loop, memory = await _build_loop(settings, llm, tool)
    state = TaskState(prompt="onay gerektiren arama")
    try:
        suspended = await loop.run(state)
        assert suspended.status is TaskStatus.WAITING_HUMAN
        pending = suspended.meta["pending_action"]
        assert pending["tool"] == "search"
        assert pending["args"] == {"query": "pytest"}
        assert pending["reason"]
        assert tool.calls == 0  # araç çağrılmadan askıya alındı
        assert llm.calls.count("plan") == 1

        kinds = [e["kind"] for e in await memory.events(state.id)]
        assert "human_required" in kinds
        assert "observation" not in kinds
    finally:
        await loop.aclose()
        await memory.aclose()


@pytest.mark.asyncio
async def test_approved_action_runs_without_replanning(settings):
    settings.approval_tools = ["search"]
    tool = FakeSearchTool()
    llm = ScriptedLLM(
        _plan("search"),
        [
            {"thought": "aramak gerek", "tool": "search", "args": {"query": "pytest"}},
            {"thought": "yeterli", "tool": "finish", "answer": FINISH_ANSWER},
        ],
    )
    loop, memory = await _build_loop(settings, llm, tool)
    state = TaskState(prompt="onaylı arama")
    try:
        suspended = await loop.run(state)
        assert suspended.status is TaskStatus.WAITING_HUMAN
        suspended.meta["pending_action"]["approved"] = True

        final = await loop.run(state, resume=True)
        assert final.status is TaskStatus.DONE
        assert tool.calls == 1
        assert final.observations and final.observations[0].ok
        assert final.observations[0].tool == "search"
        assert llm.calls.count("plan") == 1  # plan yeniden üretilmedi
    finally:
        await loop.aclose()
        await memory.aclose()


@pytest.mark.asyncio
async def test_rejected_action_returns_to_planner(settings):
    settings.approval_tools = ["search"]
    tool = FakeSearchTool()
    llm = ScriptedLLM(
        _plan("search"),
        [
            {"thought": "aramak gerek", "tool": "search", "args": {"query": "pytest"}},
            {"thought": "yeterli", "tool": "finish", "answer": FINISH_ANSWER},
        ],
    )
    loop, memory = await _build_loop(settings, llm, tool)
    state = TaskState(prompt="reddedilen arama")
    try:
        suspended = await loop.run(state)
        suspended.meta["pending_action"]["approved"] = False
        suspended.meta["pending_action"]["note"] = "elle yapacağım"

        final = await loop.run(state, resume=True)
        assert final.status is TaskStatus.DONE
        assert tool.calls == 0  # ret: araç hiç çalışmadı
        rejection = final.observations[-1]
        assert rejection.ok is False
        assert "kullanıcı bu eylemi reddetti" in rejection.summary
        assert "elle yapacağım" in rejection.summary
    finally:
        await loop.aclose()
        await memory.aclose()


@pytest.mark.asyncio
async def test_approval_domain_matches_url_host(settings):
    settings.approval_domains = ["*.banka.test"]
    tool = FakeReadTool()
    llm = ScriptedLLM(
        _plan("read"),
        [
            {"thought": "hesabı oku", "tool": "read", "args": {"url": "https://sub.banka.test/hesap"}},
            {"thought": "yeterli", "tool": "finish", "answer": FINISH_ANSWER},
        ],
    )
    loop, memory = await _build_loop(settings, llm, tool)
    state = TaskState(prompt="banka sayfası")
    try:
        suspended = await loop.run(state)
        assert suspended.status is TaskStatus.WAITING_HUMAN
        assert "banka.test" in suspended.meta["pending_action"]["reason"]
        assert tool.calls == 0
    finally:
        await loop.aclose()
        await memory.aclose()


@pytest.mark.asyncio
async def test_non_matching_domain_runs_normally(settings):
    settings.approval_domains = ["*.banka.test"]
    tool = FakeReadTool()
    llm = ScriptedLLM(
        _plan("read"),
        [
            {"thought": "haberi oku", "tool": "read", "args": {"url": "https://haber.test/x"}},
            {"thought": "yeterli", "tool": "finish", "answer": FINISH_ANSWER},
        ],
    )
    loop, memory = await _build_loop(settings, llm, tool)
    state = TaskState(prompt="haber sayfası")
    try:
        final = await loop.run(state)
        assert final.status is TaskStatus.DONE
        assert tool.calls == 1
        assert "pending_action" not in final.meta
    finally:
        await loop.aclose()
        await memory.aclose()


@pytest.mark.asyncio
async def test_tool_level_human_handoff_keeps_task_alive(settings):
    """Araç ``human_required`` derse görev FAILED olmaz; meta bayrağı yazılır."""
    tool = HandoffTool()
    llm = ScriptedLLM(
        _plan("browse"),
        [
            {"thought": "sayfayı aç", "tool": "browse", "args": {"url": "https://x.test"}},
            {"thought": "yeterli", "tool": "finish", "answer": FINISH_ANSWER},
        ],
    )
    loop, memory = await _build_loop(settings, llm, tool)
    state = TaskState(prompt="captcha sayfası")
    try:
        final = await loop.run(state)
        assert final.status is TaskStatus.DONE
        assert tool.calls == 1
        assert final.observations[0].error_code == "human_required"
        assert final.meta["human_required"] is True
        assert "CAPTCHA" in final.meta["human_reason"]
        view = final.prompt_view()
        assert view["recent_observations"][0]["error_code"] == "human_required"
    finally:
        await loop.aclose()
        await memory.aclose()


# --------------------------------------------------------------- dayanıklılık
@pytest.mark.asyncio
async def test_fail_stale_tasks_updates_rows_and_json(settings):
    settings.ensure_dirs()
    memory = MemoryStore(settings)
    await memory.init()
    try:
        running = TaskState(prompt="yarıda kaldı")
        running.status = TaskStatus.RUNNING
        await memory.save_task(running)
        queued = TaskState(prompt="kuyrukta kaldı")
        await memory.save_task(queued)
        done = TaskState(prompt="bitmiş")
        done.status = TaskStatus.DONE
        await memory.save_task(done)

        count = await memory.fail_stale_tasks(["queued", "planning", "running"], "açılış temizliği")
        assert count == 2
        stale = await memory.load_task(running.id)
        assert stale is not None
        assert stale["status"] == TaskStatus.FAILED.value
        assert stale["error"] == "açılış temizliği"
        assert (await memory.load_task(queued.id))["status"] == TaskStatus.FAILED.value
        assert (await memory.load_task(done.id))["status"] == TaskStatus.DONE.value
    finally:
        await memory.aclose()


# --------------------------------------------------------------- runtime/API
@pytest.mark.asyncio
async def test_runtime_approve_api_and_metrics(settings):
    settings.approval_tools = ["search"]
    rt = AgentRuntime(settings)
    tool = FakeSearchTool()
    llm = ScriptedLLM(
        _plan("search"),
        [
            {"thought": "ara", "tool": "search", "args": {"query": "x"}},
            {"thought": "yeterli", "tool": "finish", "answer": FINISH_ANSWER},
        ],
    )
    # Gerçek modeli ve kayıt defterini sahteleriyle değiştir (ağ yok).
    rt.loop.planner = Planner(llm, settings)
    rt.loop.llm = llm
    rt.loop.registry = ToolRegistry([tool])
    api_module._runtime = rt
    try:
        await rt.start()
        state = await rt.submit("onay akışı")
        await _wait_until(lambda: rt.get_state(state.id).status is TaskStatus.WAITING_HUMAN)
        assert tool.calls == 0

        body = await api_module.approve_task(
            state.id,
            api_module.ApprovalRequest(approved=True, note="onaylandı"),
        )
        assert body["task_id"] == state.id
        assert body["status"] == TaskStatus.QUEUED.value

        await _wait_until(lambda: state.id not in rt._tasks)
        assert rt.get_state(state.id).status is TaskStatus.DONE
        assert tool.calls == 1

        text = rt.metrics_text()
        assert 'otonom_tasks_total{status="done"} 1' in text
        assert "otonom_task_duration_seconds_sum" in text
        assert "otonom_task_duration_seconds_count 1" in text
        assert "otonom_tool_calls_total 1" in text
        assert "otonom_tokens_total 0" in text
    finally:
        api_module._runtime = None
        await rt.aclose()


@pytest.mark.asyncio
async def test_approve_unknown_task_returns_404_and_not_pending_409(settings):
    rt = AgentRuntime(settings)
    api_module._runtime = rt
    try:
        await rt.start()
        with pytest.raises(HTTPException) as not_found:
            await api_module.approve_task(
                "task_yok",
                api_module.ApprovalRequest(approved=True),
            )
        assert not_found.value.status_code == 404

        state = TaskState(prompt="çalışıyor")
        state.status = TaskStatus.RUNNING
        rt._states[state.id] = state
        with pytest.raises(HTTPException) as conflict:
            await api_module.approve_task(state.id, api_module.ApprovalRequest(approved=True))
        assert conflict.value.status_code == 409
    finally:
        api_module._runtime = None
        await rt.aclose()
