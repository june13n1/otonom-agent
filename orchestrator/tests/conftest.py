from __future__ import annotations

from pathlib import Path

import pytest

from otonom.config import Settings


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        llm_base_url="http://127.0.0.1:9/v1",
        searxng_url="http://127.0.0.1:9",
        crawl4ai_url="http://127.0.0.1:9",
        browse_url="http://127.0.0.1:9",
        respect_robots_txt=False,
        per_domain_rps=100,
        max_steps=4,
        max_tool_calls=8,
    )
