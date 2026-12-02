"""İstem şablonlarını paket içinden yükler."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

_PROMPT_DIR = Path(__file__).resolve().parent / "prompts"


@lru_cache(maxsize=64)
def load(name: str) -> str:
    path = _PROMPT_DIR / f"{name}.md"
    if not path.exists():
        raise FileNotFoundError(f"istem dosyası yok: {path}")
    return path.read_text(encoding="utf-8").strip()
