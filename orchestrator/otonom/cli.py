"""Komut satırı arayüzü.

Örnekler::

    otonom health
    otonom run "Türkiye'de 2026 asgari ücret zammı ne kadar? Kaynak göster."
    otonom run "..." --stream
    otonom serve --port 8077
    otonom eval --suite evals/golden
    otonom demo
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

from .config import get_settings
from .runtime import AgentRuntime
from .state import TaskStatus


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


async def _cmd_run(prompt: str, as_json: bool, stream: bool) -> int:
    rt = AgentRuntime(get_settings())
    await rt.start()
    try:
        if not stream and not as_json:
            print("⏳ çalışıyor…\n", file=sys.stderr)
        state = await rt.run_blocking(prompt)
        if as_json:
            print(json.dumps(state.model_dump(mode="json", exclude={"budget_guard"}), ensure_ascii=False, indent=2))
        else:
            print(f"\n{state.status.value.upper()}  ({state.id})")
            if state.error:
                print(f"hata: {state.error}")
            print()
            print(state.answer or "(yanıt üretilmedi)")
            if state.budget_guard:
                u = state.budget_guard.usage
                print(
                    f"\n— {u.steps} adım · {u.tool_calls} araç çağrısı · "
                    f"{u.total_tokens} token · {u.elapsed_s:.1f}s · {u.downloaded_bytes/1024:.0f} KiB",
                    file=sys.stderr,
                )
        return 0 if state.status == TaskStatus.DONE else 1
    finally:
        await rt.aclose()


async def _cmd_health() -> int:
    rt = AgentRuntime(get_settings())
    await rt.start()
    try:
        report = await rt.health()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        ok = bool(report["llm"].get("ok"))
        return 0 if ok else 1
    finally:
        await rt.aclose()


def _cmd_serve(host: str, port: int) -> int:
    import uvicorn

    uvicorn.run("otonom.api:app", host=host, port=port, log_level=get_settings().log_level.lower())
    return 0


async def _cmd_tools() -> int:
    from .tools import build_registry

    registry = build_registry(get_settings())
    for spec in registry.specs():
        fn = spec["function"]
        required = fn["parameters"].get("required") or []
        print(f"- {fn['name']}: {fn['description'].split('.')[0]} (zorunlu: {', '.join(required) or '—'})")
    return 0


async def _cmd_eval(suite: str | None, as_json: bool) -> int:
    """Çevrimdışı golden paketi çalıştırır; çıkış kodu sonucu yansıtır."""
    from .eval.harness import resolve_suite_path, run_suite

    try:
        report = await run_suite(resolve_suite_path(suite))
    except (FileNotFoundError, ValueError) as exc:
        print(f"eval paketi yüklenemedi: {exc}", file=sys.stderr)
        return 2
    print(report.to_json() if as_json else report.format_table())
    return 0 if report.passed else 1


def _print_event(kind: str, payload: dict[str, object]) -> None:
    """Demo sırasında döngü olaylarını tek satırlık, okunur biçimde yazar."""
    if kind == "status" and payload.get("status") == "planning":
        print("[durum] planlanıyor...")
    elif kind == "plan":
        print(f"[plan] {payload.get('objective') or '-'}")
        steps = payload.get("steps")
        if isinstance(steps, list):
            for index, step in enumerate(steps, 1):
                if isinstance(step, dict):
                    print(f"       {index}. {step.get('tool') or '-'} - {step.get('goal') or ''}")
    elif kind == "decision":
        print(f"[karar {payload.get('step')}] {payload.get('tool')} - {payload.get('thought') or ''}")
    elif kind == "observation":
        state = "ok" if payload.get("ok") else "HATA"
        summary = str(payload.get("summary") or "").splitlines()[0][:200]
        print(f"[gözlem] {payload.get('tool')} ({state}) - {summary}")
    elif kind == "answer":
        print("[yanıt]")
        print(str(payload.get("answer") or ""))
    elif kind == "error":
        print(f"[hata] {payload.get('error')}")


# Demo için tek gömülü görev: arama → okuma → yanıt. Model ve ağ gerekmez.
_DEMO_TASK: dict[str, object] = {
    "name": "demo",
    "prompt": "2026 asgari ücret zammı ne kadar? Kaynak göster.",
    "scenario": {
        "plan": {
            "objective": "2026 asgari ücret zammını resmî kaynaktan öğrenmek",
            "assumptions": ["Resmî Bakanlık duyurusu esas alınır"],
            "steps": [
                {"id": "s1", "goal": "2026 asgari ücret zammını ara", "tool": "search", "depends_on": []},
                {
                    "id": "s2",
                    "goal": "Bakanlık duyurusunu oku ve oranı doğrula",
                    "tool": "read",
                    "depends_on": ["s1"],
                },
            ],
            "success_criteria": ["Zam oranı kaynağıyla verilir"],
        },
        "decisions": [
            {
                "thought": "Önce 2026 asgari ücret zammı hakkında resmî açıklamayı arıyorum.",
                "tool": "search",
                "args": {"query": "2026 asgari ücret zammı"},
            },
            {
                "thought": "Arama sonucundaki Bakanlık duyurusunu okuyorum.",
                "tool": "read",
                "args": {"url": "https://www.csgb.gov.tr/haberler/asgari-ucret-2026"},
            },
            {
                "thought": "Duyuruda zam %30 ve net asgari ücret 28.500 TL olarak doğrulandı.",
                "tool": "finish",
                "answer": (
                    "2026 asgari ücret zammı, Çalışma ve Sosyal Güvenlik Bakanlığı'nın "
                    "duyurusuna göre %30 olarak belirlendi; net asgari ücret 28.500 TL'dir. "
                    "Ayrıntı ve resmî metin: https://www.csgb.gov.tr/haberler/asgari-ucret-2026"
                ),
                "findings": [
                    {
                        "claim": "2026 asgari ücret zammı %30",
                        "source_url": "https://www.csgb.gov.tr/haberler/asgari-ucret-2026",
                        "confidence": 0.95,
                    },
                    {
                        "claim": "Net asgari ücret 28.500 TL",
                        "source_url": "https://www.csgb.gov.tr/haberler/asgari-ucret-2026",
                        "confidence": 0.9,
                    },
                ],
            },
        ],
    },
    "expect": {
        "must_contain": ["%30", "28.500"],
        "min_findings": 2,
        "max_steps": 3,
        "must_cite": True,
        "artifacts_min": 1,
    },
}


async def _cmd_demo() -> int:
    """Tek gömülü görevi model/internet olmadan çalıştırıp olayları yazdırır."""
    import shutil
    import tempfile
    from pathlib import Path

    from .eval.harness import GoldenTask, run_task

    task = GoldenTask.from_dict(_DEMO_TASK, source="cli:demo")
    tmp_dir = Path(tempfile.mkdtemp(prefix="otonom-demo-"))
    try:
        result = await run_task(task, tmp_dir, on_event=_print_event)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    print()
    state = "GEÇTİ" if result.passed else "KALDI"
    print(f"- demo {state} | {result.steps} adım | {result.tool_calls} araç çağrısı | {result.elapsed_s:.2f}s")
    for reason in result.reasons:
        print(f"  - {reason}", file=sys.stderr)
    return 0 if result.passed else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="otonom", description="Yerel LLM orkestratörlü otonom ajan")
    parser.add_argument("--log-level", default=None, help="DEBUG/INFO/WARNING")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Tek bir görevi çalıştır")
    run_p.add_argument("prompt", help="Görev tanımı")
    run_p.add_argument("--json", action="store_true", help="Tam durumu JSON olarak yazdır")
    run_p.add_argument("--stream", action="store_true", help="Adımları anlık göster")

    serve_p = sub.add_parser("serve", help="HTTP API'yi başlat")
    serve_p.add_argument("--host", default="127.0.0.1")
    serve_p.add_argument("--port", type=int, default=8077)

    sub.add_parser("health", help="Model ve araç bağlantılarını denetle")
    sub.add_parser("tools", help="Kayıtlı araçları listele")

    eval_p = sub.add_parser("eval", help="Çevrimdışı golden değerlendirme paketini çalıştır")
    eval_p.add_argument(
        "--suite",
        default=None,
        help="Golden dosya veya dizini (varsayılan: evals/golden)",
    )
    eval_p.add_argument("--json", action="store_true", help="Raporu JSON olarak yazdır")

    sub.add_parser("demo", help="Model ve internet olmadan uçtan uca demo çalıştır")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = get_settings()
    _setup_logging(args.log_level or settings.log_level)
    if args.command == "run":
        return asyncio.run(_cmd_run(args.prompt, args.json, args.stream))
    if args.command == "serve":
        return _cmd_serve(args.host, args.port)
    if args.command == "health":
        return asyncio.run(_cmd_health())
    if args.command == "tools":
        return asyncio.run(_cmd_tools())
    if args.command == "eval":
        return asyncio.run(_cmd_eval(args.suite, args.json))
    if args.command == "demo":
        return asyncio.run(_cmd_demo())
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
