"""Runtime configuration loaded from environment variables / ``.env``."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = PROJECT_ROOT / ".env"


class Settings(BaseSettings):
    """Application settings.

    Environment variables use the upper-case names (``LLM_API_KEY``, ...);
    pydantic-settings maps them case-insensitively to these fields.
    """

    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    llm_api_key: str = ""
    llm_model: str = "meta/muse-ember-1.1:free"
    llm_base_url: str = "https://openrouter.ai/api/v1"
    llm_timeout_s: float = 6.5
    # "minimal" keeps this reasoning-first model fast enough for the 8s budget.
    # Set to an empty string to omit the parameter for non-reasoning models.
    llm_reasoning_effort: str = "minimal"
    llm_max_tokens: int = 1024
    llm_prewarm: bool = True


@lru_cache
def get_settings() -> Settings:
    return Settings()
