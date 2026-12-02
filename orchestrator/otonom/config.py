"""Merkezi yapılandırma.

Tüm ayarlar ortam değişkenleriyle (``OTONOM_`` öneki) veya ``.env`` dosyasıyla
ezilebilir. Varsayılanlar tek makinede ``docker compose up`` ile çalışacak
şekilde seçilmiştir.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="OTONOM_",
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ------------------------------------------------------------------ model
    # Yerel model sunucusu OpenAI-uyumlu olmalı (vLLM, Ollama, llama.cpp server).
    llm_base_url: str = "http://127.0.0.1:8000/v1"
    llm_api_key: str = "local"
    planner_model: str = "qwen3-32b-instruct"
    extractor_model: str = "qwen3-8b-instruct"
    planner_temperature: float = 0.15
    extractor_temperature: float = 0.0
    llm_timeout_s: float = 180.0
    llm_max_retries: int = 3
    # Modelin tek yanıtta üretebileceği üst sınır; plan/özüt için yeterli.
    llm_max_output_tokens: int = 2048

    # ------------------------------------------------------------------ araçlar
    searxng_url: str = "http://127.0.0.1:8080"
    searxng_language: str = "tr"
    searxng_categories: str = "general"
    searxng_safesearch: int = 1
    searxng_timeout_s: float = 20.0
    search_max_results: int = 8
    search_result_snippet_chars: int = 320

    crawl4ai_mode: Literal["service", "local", "off"] = "service"
    crawl4ai_url: str = "http://127.0.0.1:11235"
    crawl4ai_token: str = ""
    crawl4ai_timeout_s: float = 90.0
    crawl4ai_word_threshold: int = 40
    crawl_max_chars: int = 24_000

    browse_mode: Literal["service", "local", "off"] = "service"
    browse_url: str = "http://127.0.0.1:8088"
    browse_timeout_s: float = 120.0
    browse_max_chars: int = 24_000

    # ------------------------------------------------------------------ politika
    # Boş liste = tüm herkese açık alan adları serbest. Doluysa yalnızca eşleşenler.
    allowed_domains: list[str] = Field(default_factory=list)
    denied_domains: list[str] = Field(
        default_factory=lambda: ["localhost", "*.local", "*.internal", "metadata.google.internal"]
    )
    # SSRF koruması: özel/ayrılmış IP'lere gidişi engelle.
    block_private_networks: bool = True
    respect_robots_txt: bool = True
    max_page_bytes: int = 4_000_000
    # Alan adı başına saniyede istek (kaba token bucket).
    per_domain_rps: float = 0.5
    per_domain_burst: int = 2

    # ------------------------------------------------------------------ bütçe
    max_steps: int = 24
    max_tool_calls: int = 60
    max_tokens: int = 160_000
    max_seconds: float = 900.0
    max_download_bytes: int = 60_000_000

    # ------------------------------------------------------------------ altyapı
    data_dir: Path = Path("./data")
    task_concurrency: int = 2
    log_level: str = "INFO"
    # API anahtarı; boşsa kimlik doğrulama kapalı (yalnız yerel kullanım).
    api_key: str = ""

    # ------------------------------------------------------------------ insan onayı
    # Bu araçlardan biri çağrılmadan önce görev WAITING_HUMAN'a alınır.
    # Boş liste = onay gerekmez.
    approval_tools: list[str] = Field(default_factory=list)
    # URL'lerin alan adı desenleri (ör. "*.banka.example"); eşleşen çağrılar
    # insan onayı gerektirir. Boş liste = onay gerekmez.
    approval_domains: list[str] = Field(default_factory=list)

    # ------------------------------------------------------------------ türetilen
    @property
    def artifact_dir(self) -> Path:
        return self.data_dir / "artifacts"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "otonom.sqlite3"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.artifact_dir.mkdir(parents=True, exist_ok=True)


_settings: Settings | None = None


def get_settings() -> Settings:
    """Süreç içi tekil ayar nesnesi (testlerde ``reset_settings`` ile sıfırlanır)."""
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def reset_settings() -> None:
    global _settings
    _settings = None
