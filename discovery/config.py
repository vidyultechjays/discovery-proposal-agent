"""Settings loaded from .env (keys never live in code)."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import BaseModel


class Settings(BaseModel):
    openai_base_url: str = "http://127.0.0.1:8787/v1"
    openai_api_key: str = "local-dev"
    model: str = "claude/sonnet"
    judge_model: str = "claude/sonnet"
    search_provider: Literal["ddgs", "tavily"] = "ddgs"
    tavily_api_key: str | None = None
    max_research_steps: int = 8
    runs_dir: Path = Path("runs")
    retry_base_delay: float = 1.0
    research_context_tokens: int = 24_000
    max_run_cost_usd: float = 0.50
    max_run_model_calls: int = 25
    disabled_tools: str = ""  # comma-separated tool names to leave out, e.g. "company_research"
    max_bundle_tokens: int = 150_000
    fault: Literal["search_down", "fetch_timeout", "malformed", "empty", "injection"] | None = None


def load_settings(env_file: Path | None = Path(".env")) -> Settings:
    """Values from the .env file, overridden by real environment variables."""
    file_values = dotenv_values(env_file) if env_file and Path(env_file).exists() else {}
    values = {}
    for name in Settings.model_fields:
        key = name.upper()
        if key in os.environ:
            values[name] = os.environ[key]
        elif file_values.get(key) not in (None, ""):
            values[name] = file_values[key]
    return Settings(**values)
