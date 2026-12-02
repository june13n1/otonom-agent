"""Planlama ve karar üretimi.

Üç çağrı türü vardır ve hepsi **planlayıcı** rolünü kullanır (ham web metni
görmez):

* ``make_plan``   — görevi adımlara böler (ilk çağrı),
* ``next_action`` — sıradaki tek aracı seçer,
* ``synthesize``  — kanıtlardan nihai yanıtı yazar.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from . import prompts
from .config import Settings
from .llm import LocalLLM
from .state import Finding, Plan, PlanStep, TaskState
from .tools import ToolRegistry

log = logging.getLogger("otonom.planner")

PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "objective": {"type": "string", "description": "Görevin tek cümlelik yeniden ifadesi."},
        "assumptions": {"type": "array", "items": {"type": "string"}, "description": "Yapılan varsayımlar."},
        "steps": {
            "type": "array",
            "description": "En fazla 8 adım; her adım tek bir araç çağrısına karşılık gelir.",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "goal": {"type": "string"},
                    "tool": {"type": "string"},
                    "depends_on": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["id", "goal", "tool"],
            },
        },
        "success_criteria": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["objective", "steps"],
}

DECISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "thought": {"type": "string"},
        "tool": {"type": "string", "description": "Araç adı veya 'finish'."},
        "args": {"type": "object", "additionalProperties": True},
        "answer": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "claim": {"type": "string"},
                    "source_url": {"type": "string"},
                    "confidence": {"type": "number"},
                },
                "required": ["claim"],
            },
        },
    },
    "required": ["thought", "tool"],
}

_MAX_SUMMARY = 1400


class Planner:
    def __init__(self, llm: LocalLLM, settings: Settings):
        self.llm = llm
        self.settings = settings

    # ------------------------------------------------------------------ istem
    def _system(self, registry: ToolRegistry) -> str:
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        return prompts.load("planner").format(today=today, tools=registry.catalog())

    def _state_view(self, state: TaskState) -> dict[str, Any]:
        read_urls: list[str] = []
        for obs in state.observations:
            if obs.tool in ("read", "browse") and obs.ok and obs.args.get("url"):
                read_urls.append(str(obs.args["url"]))
        recent = []
        for obs in state.observations[-5:]:
            recent.append(
                {
                    "tool": obs.tool,
                    "ok": obs.ok,
                    "args": obs.args,
                    "summary": obs.summary[:_MAX_SUMMARY],
                    "artifact_id": obs.artifact_id,
                    "error": obs.error,
                }
            )
        return {
            "objective": state.prompt,
            "plan": [s.model_dump(mode="json") for s in (state.plan.steps if state.plan else [])],
            "recent_observations": recent,
            "findings": [f.model_dump(mode="json") for f in state.findings[-10:]],
            "already_read_urls": read_urls[-10:],
            "steps_left": state.budget_guard.remaining_steps() if state.budget_guard else None,
            "repeated_failures": state.meta.get("repeated_failures", 0),
        }

    # ------------------------------------------------------------------ plan
    async def make_plan(self, state: TaskState, registry: ToolRegistry) -> Plan:
        user = (
            f"KULLANICI GÖREVİ:\n{state.prompt}\n\n"
            f"Adım bütçesi: {self.settings.max_steps} araç çağrısı.\n"
            f"Geçerli araçlar: {', '.join(registry.names())}\n\n"
            "Görevi en fazla 6 adıma böl ve JSON planı üret. Basit bir soruysa 1-2 adım yeterlidir."
        )
        raw = await self.llm.json(
            system=self._system(registry),
            user=user,
            schema=PLAN_SCHEMA,
            schema_name="plan",
            model=self.settings.planner_model,
            temperature=self.settings.planner_temperature,
            max_tokens=1200,
        )
        steps: list[PlanStep] = []
        valid_tools = set(registry.names())
        for i, item in enumerate(raw.get("steps") or [], 1):
            if not isinstance(item, dict):
                continue
            tool = str(item.get("tool") or "").strip()
            steps.append(
                PlanStep(
                    id=str(item.get("id") or f"s{i}"),
                    goal=str(item.get("goal") or "adım"),
                    tool=tool if tool in valid_tools else None,
                    depends_on=[str(d) for d in (item.get("depends_on") or [])],
                )
            )
        if not steps:
            steps = [PlanStep(id="s1", goal=state.prompt[:300], tool=None)]
        return Plan(
            objective=str(raw.get("objective") or state.prompt),
            assumptions=[str(a) for a in (raw.get("assumptions") or [])][:8],
            steps=steps[:8],
            success_criteria=[str(c) for c in (raw.get("success_criteria") or [])][:6],
        )

    # ------------------------------------------------------------------ karar
    async def next_action(self, state: TaskState, registry: ToolRegistry) -> dict[str, Any]:
        view = json.dumps(self._state_view(state), ensure_ascii=False, indent=1)
        user = (
            "GÖREV DURUMU:\n```json\n"
            f"{view}\n```\n\n"
            "Sıradaki tek eylemi seç. Yeterli kanıt varsa 'finish' ile nihai yanıtı ver. "
            "Yalnızca JSON döndür."
        )
        decision = await self.llm.json(
            system=self._system(registry),
            user=user,
            schema=DECISION_SCHEMA,
            schema_name="decision",
            model=self.settings.planner_model,
            temperature=self.settings.planner_temperature,
            max_tokens=1600,
        )
        decision.setdefault("thought", "")
        decision.setdefault("tool", "finish")
        if decision["tool"] not in set(registry.names()) | {"finish"}:
            log.warning("planner geçersiz araç önerdi: %s", decision["tool"])
            decision["tool"] = "finish"
        if not isinstance(decision.get("args"), dict):
            decision["args"] = {}
        return decision

    # ------------------------------------------------------------------ sentez
    async def synthesize(self, state: TaskState, registry: ToolRegistry, note: str = "") -> str:
        findings = [f.model_dump(mode="json") for f in state.findings]
        obs = [
            {"tool": o.tool, "ok": o.ok, "summary": o.summary[:1000], "url": o.args.get("url"), "error": o.error}
            for o in state.observations[-12:]
        ]
        user = (
            f"GÖREV:\n{state.prompt}\n\n"
            f"KANITLAR (JSON):\n{json.dumps(findings, ensure_ascii=False)[:12000]}\n\n"
            f"ARAÇ GÖZLEMLERİ:\n{json.dumps(obs, ensure_ascii=False)[:12000]}\n\n"
            + (f"EK NOT: {note}\n\n" if note else "")
            + "Nihai yanıtı yaz. Atıfları [1], [2] biçiminde kullan ve sonunda kaynak listesi ver."
        )
        return await self.llm.text(
            system=prompts.load("synthesizer"),
            user=user,
            model=self.settings.planner_model,
            temperature=self.settings.planner_temperature,
            max_tokens=self.settings.llm_max_output_tokens,
        )

    @staticmethod
    def parse_findings(raw: Any) -> list[Finding]:
        out: list[Finding] = []
        for item in raw or []:
            if not isinstance(item, dict) or not item.get("claim"):
                continue
            try:
                confidence = float(item.get("confidence", 0.5))
            except (TypeError, ValueError):
                confidence = 0.5
            out.append(
                Finding(
                    claim=str(item["claim"])[:800],
                    source_url=str(item.get("source_url") or "") or None,
                    confidence=max(0.0, min(1.0, confidence)),
                )
            )
        return out[:12]
