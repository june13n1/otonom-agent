"""Çevrimdışı golden değerlendirme koşucusu.

Gerçek ``AgentLoop``u sahte bir model (``ScriptedModel``) ve gömülü fixture
araçlarıyla (``FixtureTools``) çalıştırır. Ağ erişimi ve gerçek model çağrısı
yoktur; her görev kendi geçici SQLite bellek deposunu kullanır.

Golden biçimi (JSON)::

    {
      "name": "temel-bilgi",
      "prompt": "...",
      "scenario": {"plan": {...}, "decisions": [...]},
      "expect": {
        "must_contain": ["..."],
        "min_findings": 2,
        "max_steps": 3,
        "must_cite": true,
        "artifacts_min": 1
      }
    }
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..config import Settings
from ..loop import AgentLoop
from ..memory import MemoryStore
from ..state import TaskState, TaskStatus, Usage
from .fixtures import FixtureTools
from .scripted import ScriptedModel

_DEFAULT_SUITE = Path("evals") / "golden"


def _repo_root() -> Path:
    """``orchestrator/otonom/eval/harness.py`` konumundan depo kökünü bulur."""
    return Path(__file__).resolve().parents[3]


def resolve_suite_path(suite: str | Path | None = None) -> Path:
    """Verilen yolu; verilmediyse bilinen konumlardan golden paketini bulur."""
    if suite:
        candidate = Path(suite).expanduser()
        if candidate.exists():
            return candidate
        rooted = _repo_root() / candidate
        return rooted if rooted.exists() else candidate

    candidates = [
        Path.cwd() / _DEFAULT_SUITE,
        Path.cwd().parent / _DEFAULT_SUITE,
        _repo_root() / _DEFAULT_SUITE,
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


# ---------------------------------------------------------------------- modeller
@dataclass(slots=True)
class Expectations:
    """Bir golden görevin geçme ölçütleri."""

    must_contain: list[str] = field(default_factory=list)
    min_findings: int = 0
    max_steps: int = 24
    must_cite: bool = False
    artifacts_min: int = 0

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> Expectations:
        data = raw or {}
        must_contain = data.get("must_contain") or []
        if isinstance(must_contain, str):
            must_contain = [must_contain]
        return cls(
            must_contain=[str(item) for item in must_contain if str(item).strip()],
            min_findings=_as_int(data.get("min_findings"), 0),
            max_steps=_as_int(data.get("max_steps"), 24),
            must_cite=bool(data.get("must_cite", False)),
            artifacts_min=_as_int(data.get("artifacts_min"), 0),
        )


@dataclass(slots=True)
class GoldenTask:
    """Tek bir golden görev: istem + senaryo + beklentiler."""

    name: str
    prompt: str
    scenario: dict[str, Any]
    expect: Expectations = field(default_factory=Expectations)
    source: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any], source: str = "") -> GoldenTask:
        if not isinstance(raw, dict):
            raise ValueError(f"golden görev nesne olmalı ({source or 'bilinmeyen kaynak'})")
        name = str(raw.get("name") or "").strip()
        prompt = str(raw.get("prompt") or "").strip()
        scenario = raw.get("scenario") or {}
        if not name or not prompt:
            raise ValueError(f"golden görevde 'name' ve 'prompt' zorunlu ({source or 'bilinmeyen kaynak'})")
        if not isinstance(scenario, dict) or not isinstance(scenario.get("plan"), dict):
            raise ValueError(f"'{name}' için scenario.plan nesnesi zorunlu")
        if not isinstance(scenario.get("decisions"), list):
            raise ValueError(f"'{name}' için scenario.decisions listesi zorunlu")
        return cls(
            name=name,
            prompt=prompt,
            scenario=scenario,
            expect=Expectations.from_dict(raw.get("expect")),
            source=source,
        )


@dataclass(slots=True)
class TaskResult:
    """Bir golden görevin çalıştırma sonucu ve geçme gerekçeleri."""

    name: str
    passed: bool
    reasons: list[str] = field(default_factory=list)
    status: str = "unknown"
    answer: str = ""
    steps: int = 0
    tool_calls: int = 0
    findings: int = 0
    artifacts: int = 0
    model_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    elapsed_s: float = 0.0
    checks: dict[str, bool] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("events", None)
        data["elapsed_s"] = round(self.elapsed_s, 3)
        return data


@dataclass(slots=True)
class SuiteReport:
    """Bir golden paketin tüm görev sonuçları."""

    results: list[TaskResult] = field(default_factory=list)
    suite: str = ""
    elapsed_s: float = 0.0

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def passed_count(self) -> int:
        return sum(1 for result in self.results if result.passed)

    @property
    def failed_count(self) -> int:
        return self.total - self.passed_count

    @property
    def passed(self) -> bool:
        return self.total > 0 and self.failed_count == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite": self.suite,
            "passed": self.passed,
            "total": self.total,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "elapsed_s": round(self.elapsed_s, 3),
            "results": [result.to_dict() for result in self.results],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    def format_table(self) -> str:
        """İnsan-okur özet tablo; başarısız görevlerin nedeni altında yazar."""
        if not self.results:
            return f"Golden paket boş: hiç görev bulunamadı ({self.suite})."

        name_width = max([len("GÖREV"), *(len(result.name) for result in self.results)])
        header = f"{'DURUM':<5}  {'GÖREV':<{name_width}}  {'ADIM':>4}  {'KANIT':>5}  {'SÜRE':>6}"
        lines = [f"Golden paket: {self.suite}", "", header, "-" * len(header)]
        for result in self.results:
            state = "GEÇTİ" if result.passed else "KALDI"
            lines.append(
                f"{state:<5}  {result.name:<{name_width}}  {result.steps:>4}  "
                f"{result.findings:>5}  {result.elapsed_s:>5.2f}s"
            )
            for reason in result.reasons:
                lines.append(f"      - {reason}")
        lines.append("")
        lines.append(f"{self.passed_count}/{self.total} görev geçti | {self.elapsed_s:.2f}s")
        return "\n".join(lines)


# --------------------------------------------------------------------- yükleme
def load_suite(path: str | Path) -> list[GoldenTask]:
    """JSON golden dosyalarını (tek dosya veya dizin) yükler. YAML kullanılmaz."""
    source = Path(path)
    if source.is_dir():
        files = sorted(item for item in source.iterdir() if item.suffix.lower() == ".json")
        if not files:
            raise FileNotFoundError(f"golden dizininde .json dosyası yok: {source}")
    elif source.is_file():
        files = [source]
    else:
        raise FileNotFoundError(f"golden paket bulunamadı: {source}")

    tasks: list[GoldenTask] = []
    for file in files:
        try:
            raw = json.loads(file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"geçersiz JSON: {file}: {exc}") from exc
        for item in _task_items(raw):
            tasks.append(GoldenTask.from_dict(item, source=str(file)))

    if not tasks:
        raise ValueError(f"golden pakette görev yok: {source}")
    return tasks


def _task_items(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict) and isinstance(raw.get("tasks"), list):
        return [item for item in raw["tasks"] if isinstance(item, dict)]
    return [raw] if isinstance(raw, dict) else []


# ------------------------------------------------------------------- çalıştırma
async def run_task(
    task: GoldenTask,
    tmp_dir: str | Path,
    *,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
) -> TaskResult:
    """Bir golden görevi gerçek ``AgentLoop`` ile, ağsız olarak çalıştırır."""
    started = time.perf_counter()
    settings = _build_settings(tmp_dir, task.expect)
    memory = MemoryStore(settings)
    await memory.init()

    events: list[dict[str, Any]] = []

    async def _emit(kind: str, payload: dict[str, Any]) -> None:
        events.append({"kind": kind, **payload})
        if on_event is not None:
            try:
                on_event(kind, payload)
            except Exception:  # noqa: BLE001 - dinleyici hatası görevi durdurmasın
                pass

    fixtures = FixtureTools()
    model = ScriptedModel(task.scenario)
    loop = AgentLoop(
        settings=settings,
        llm=model,  # type: ignore[arg-type] - LocalLLM ile aynı yüzey
        memory=memory,
        registry=fixtures.registry(),
        emit=_emit,
    )
    state = TaskState(prompt=task.prompt)
    try:
        final = await loop.run(state)
    finally:
        await loop.aclose()
        await memory.aclose()

    return _evaluate(task, final, model, events, time.perf_counter() - started)


def _build_settings(tmp_dir: str | Path, expect: Expectations) -> Settings:
    """Ağsız, küçük bütçeli ve geçici dizinli ayarlar üretir."""
    return Settings(
        _env_file=None,
        data_dir=Path(tmp_dir),
        llm_base_url="http://127.0.0.1:9/v1",
        searxng_url="http://127.0.0.1:9",
        crawl4ai_url="http://127.0.0.1:9",
        browse_url="http://127.0.0.1:9",
        crawl4ai_mode="off",
        browse_mode="off",
        respect_robots_txt=False,
        block_private_networks=False,
        per_domain_rps=1000.0,
        per_domain_burst=16,
        max_steps=max(8, expect.max_steps + 3),
        max_tool_calls=max(16, expect.max_steps + 6),
        max_tokens=160_000,
        max_seconds=60.0,
        max_download_bytes=60_000_000,
    )


def _evaluate(
    task: GoldenTask,
    final: TaskState,
    model: ScriptedModel,
    events: list[dict[str, Any]],
    elapsed_s: float,
) -> TaskResult:
    """Görev sonucunu beklentilerle karşılaştırır; gerekçeleri Türkçe yazar."""
    answer = final.answer or ""
    usage: Usage = final.budget_guard.usage if final.budget_guard else Usage()
    findings = len(final.findings)
    artifacts = len(final.artifacts)
    expect = task.expect

    checks: dict[str, bool] = {}
    reasons: list[str] = []

    checks["status_done"] = final.status is TaskStatus.DONE
    if not checks["status_done"]:
        reasons.append(f"görev durumu '{final.status.value}' (beklenen 'done')")
    if final.error:
        reasons.append(f"görev hatası: {final.error}")

    checks["answer_nonempty"] = bool(answer.strip())
    if not checks["answer_nonempty"]:
        reasons.append("nihai yanıt boş")

    missing = [needle for needle in expect.must_contain if needle.casefold() not in answer.casefold()]
    checks["must_contain"] = not missing
    if missing:
        quoted = ", ".join(f"'{needle}'" for needle in missing)
        reasons.append(f"yanıtta şu ifadeler yok: {quoted}")

    checks["must_cite"] = (not expect.must_cite) or ("http" in answer.casefold())
    if expect.must_cite and not checks["must_cite"]:
        reasons.append("yanıtta kaynak bağlantısı (http) yok")

    checks["min_findings"] = findings >= expect.min_findings
    if not checks["min_findings"]:
        reasons.append(f"kanıt sayısı {findings} < beklenen {expect.min_findings}")

    checks["max_steps"] = usage.steps <= expect.max_steps
    if not checks["max_steps"]:
        reasons.append(f"adım sayısı {usage.steps} > izin verilen {expect.max_steps}")

    checks["artifacts_min"] = artifacts >= expect.artifacts_min
    if not checks["artifacts_min"]:
        reasons.append(f"artefakt sayısı {artifacts} < beklenen {expect.artifacts_min}")

    return TaskResult(
        name=task.name,
        passed=not reasons,
        reasons=reasons,
        status=final.status.value,
        answer=answer,
        steps=usage.steps,
        tool_calls=usage.tool_calls,
        findings=findings,
        artifacts=artifacts,
        model_calls=model.call_count,
        prompt_tokens=usage.prompt_tokens,
        completion_tokens=usage.completion_tokens,
        elapsed_s=elapsed_s,
        checks=checks,
        events=events,
    )


async def run_suite(path: str | Path | None = None) -> SuiteReport:
    """Golden paketi çalıştırır; her görev için geçti/kaldı ve nedenini toplar."""
    started = time.perf_counter()
    suite_path = resolve_suite_path(path)
    tasks = load_suite(suite_path)
    results: list[TaskResult] = []

    for task in tasks:
        tmp_dir = tempfile.mkdtemp(prefix="otonom-eval-")
        try:
            results.append(await run_task(task, tmp_dir))
        except Exception as exc:  # noqa: BLE001 - tek görev çökmesi paketi durdurmasın
            results.append(
                TaskResult(
                    name=task.name,
                    passed=False,
                    reasons=[f"görev çalıştırılamadı: {type(exc).__name__}: {exc}"],
                    status="error",
                )
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    return SuiteReport(
        results=results,
        suite=str(suite_path),
        elapsed_s=time.perf_counter() - started,
    )


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def main(argv: list[str] | None = None) -> int:
    """``python -m otonom.eval`` giriş noktası."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(prog="otonom-eval", description="Çevrimdışı golden değerlendirme")
    parser.add_argument("--suite", default=None, help="Golden dosya veya dizin (varsayılan: evals/golden)")
    parser.add_argument("--json", action="store_true", help="Raporu JSON olarak yazdır")
    args = parser.parse_args(argv)

    try:
        report = asyncio.run(run_suite(args.suite))
    except (FileNotFoundError, ValueError) as exc:
        print(f"eval paketi yüklenemedi: {exc}", file=sys.stderr)
        return 2
    print(report.to_json() if args.json else report.format_table())
    return 0 if report.passed else 1
