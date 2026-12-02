"""Çevrimdışı değerlendirme ve demo paketi.

Model ve internet olmadan ``AgentLoop``u uçtan uca çalıştırmak için sahte model
(``ScriptedModel``), gömülü fixture araçları (``FixtureTools``) ve JSON golden
görev koşucusu (``run_suite``) sunar.

Örnek::

    python -m otonom.eval --suite evals/golden
"""

from __future__ import annotations

from .fixtures import FixtureTools
from .harness import (
    Expectations,
    GoldenTask,
    SuiteReport,
    TaskResult,
    load_suite,
    resolve_suite_path,
    run_suite,
    run_task,
)
from .scripted import ScriptedModel

__all__ = [
    "Expectations",
    "FixtureTools",
    "GoldenTask",
    "ScriptedModel",
    "SuiteReport",
    "TaskResult",
    "load_suite",
    "resolve_suite_path",
    "run_suite",
    "run_task",
]
