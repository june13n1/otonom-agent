"""Çevrimdışı eval paketi testleri.

Golden paketin tamamının geçtiğini, kasıtlı başarısız bir görevin neden bildirdiğini ve
senaryo modelinin tükendiğinde güvenli biçimde bittiğini doğrular. Testler ağ
ve gerçek model kullanmaz; toplam süre birkaç saniyedir.
"""

from __future__ import annotations

from pathlib import Path

from otonom.eval.harness import Expectations, GoldenTask, load_suite, run_suite, run_task
from otonom.eval.scripted import ScriptedModel

SUITE = Path(__file__).resolve().parents[2] / "evals" / "golden"


async def test_golden_suite_passes():
    report = await run_suite(SUITE)
    # Paket büyüdükçe liste değişebilir; isim listesini sabitlemek yerine
    # tüm görevlerin geçtiğini ve paketin en az beş görev içerdiğini doğrula.
    assert report.total >= 5, report.format_table()
    assert report.passed, report.format_table()
    assert report.passed_count == report.total
    names = [result.name for result in report.results]
    for expected in ("alan-cikarma", "celisen-kaynak", "temel-bilgi"):
        assert expected in names


async def test_failing_task_reports_reason(tmp_path):
    source = load_suite(SUITE)[0]
    broken = GoldenTask(
        name="kasitli-basarisiz",
        prompt=source.prompt,
        scenario=source.scenario,
        expect=Expectations(
            must_contain=["kesinlikle-bulunmayan-ifade"],
            min_findings=0,
            max_steps=3,
            must_cite=False,
            artifacts_min=0,
        ),
    )
    result = await run_task(broken, tmp_path)
    assert not result.passed
    assert result.status == "done"
    assert any("kesinlikle-bulunmayan-ifade" in reason for reason in result.reasons), result.reasons
    assert result.checks["must_contain"] is False


async def test_scripted_model_exhaustion_finishes_and_meters_usage():
    model = ScriptedModel({"plan": {"objective": "test", "steps": []}, "decisions": []})
    plan = await model.json(schema_name="plan")
    assert plan["objective"] == "test"
    decision = await model.json(schema_name="decision")
    assert decision["tool"] == "finish"
    assert decision["answer"]
    assert model.call_count == 2
    assert model.usage["calls"] == 2
    assert model.usage["total_tokens"] == model.usage["prompt_tokens"] + model.usage["completion_tokens"]
