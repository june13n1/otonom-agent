from __future__ import annotations

import json
from typing import Any

import pytest

from otonom.loop import AgentLoop
from otonom.memory import MemoryStore
from otonom.state import TaskState, TaskStatus
from otonom.tools.base import ToolRegistry, ToolResult


class ScriptedLLM:
    """Plan + karar dizisi döndüren sahte model (ağ yok)."""

    def __init__(self, plan: dict[str, Any], decisions: list[dict[str, Any]]):
        self.plan = plan
        self.decisions = list(decisions)
        self.calls: list[str] = []
        self._on_usage = None

    async def json(self, *, schema_name: str = "", **_kwargs):
        self.calls.append(schema_name)
        if schema_name == "plan":
            return self.plan
        if self.decisions:
            return self.decisions.pop(0)
        return {"thought": "bitti", "tool": "finish", "answer": "varsayılan yanıt"}

    async def text(self, **_kwargs) -> str:
        return "Sentezlenmiş nihai yanıt."


class FakeTool:
    name = "search"
    description = "sahte arama"
    parameters = {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}

    def __init__(self) -> None:
        self.calls = 0

    async def run(self, args, ctx) -> ToolResult:
        self.calls += 1
        return ToolResult(ok=True, summary=f"'{args.get('query')}' için 1 sonuç: https://ornek.test", data={})


async def _run(settings, prompt: str, llm, tool=None):
    settings.ensure_dirs()
    memory = MemoryStore(settings)
    await memory.init()
    registry = ToolRegistry([tool or FakeTool()])
    loop = AgentLoop(settings=settings, llm=llm, memory=memory, registry=registry)
    state = TaskState(prompt=prompt)
    try:
        final = await loop.run(state)
    finally:
        await loop.aclose()
        await memory.aclose()
    return final


PLAN = {
    "objective": "test",
    "steps": [{"id": "s1", "goal": "ara", "tool": "search"}],
    "success_criteria": ["kaynak"],
}


@pytest.mark.asyncio
async def test_happy_path_executes_tool_then_finishes(settings):
    tool = FakeTool()
    llm = ScriptedLLM(
        PLAN,
        [
            {"thought": "aramak gerek", "tool": "search", "args": {"query": "pytest"}},
            {
                "thought": "yeterli",
                "tool": "finish",
                "answer": "Yanıt: pytest bir test çerçevesidir. Kaynak: https://ornek.test",
                "findings": [{"claim": "pytest test çerçevesidir", "source_url": "https://ornek.test"}],
            },
        ],
    )
    final = await _run(settings, "pytest nedir?", llm, tool)
    assert final.status is TaskStatus.DONE
    assert tool.calls == 1
    assert "pytest" in (final.answer or "")
    assert final.observations and final.observations[0].ok
    assert final.findings[0].source_url == "https://ornek.test"


@pytest.mark.asyncio
async def test_budget_exhaustion_still_produces_answer(settings):
    settings.max_steps = 1
    tool = FakeTool()
    llm = ScriptedLLM(
        PLAN,
        [{"thought": "döngü", "tool": "search", "args": {"query": "x"}}] * 5,
    )
    final = await _run(settings, "sonsuz döngü testi", llm, tool)
    assert final.status is TaskStatus.DONE
    assert final.answer
    assert tool.calls == 1  # yalnızca bütçe kadar çağrı


@pytest.mark.asyncio
async def test_planner_failure_marks_task_failed(settings):
    class BrokenLLM(ScriptedLLM):
        async def json(self, *, schema_name: str = "", **_kwargs):
            from otonom.llm import LLMError

            raise LLMError("model kapalı")

    final = await _run(settings, "başarısız", BrokenLLM(PLAN, []))
    assert final.status is TaskStatus.FAILED
    assert "plan üretilemedi" in (final.error or "")


@pytest.mark.asyncio
async def test_events_are_persisted(settings):
    settings.ensure_dirs()
    memory = MemoryStore(settings)
    await memory.init()
    loop = AgentLoop(
        settings=settings,
        llm=ScriptedLLM(PLAN, [{"thought": "bitti", "tool": "finish", "answer": "kısa yanıt " * 5}]),
        memory=memory,
        registry=ToolRegistry([FakeTool()]),
    )
    state = TaskState(prompt="olay kaydı")
    try:
        await loop.run(state)
        events = await memory.events(state.id)
    finally:
        await loop.aclose()
        await memory.aclose()
    kinds = [e["kind"] for e in events]
    assert "plan" in kinds and "answer" in kinds
    assert json.dumps(events[0]["payload"])  # serileştirilebilir
