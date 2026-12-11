"""Settings, read from environment variables (and an optional .env file)."""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader: KEY=VALUE lines; real environment wins."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


class Settings(BaseModel):
    data_dir: Path = PROJECT_ROOT / "data"
    prompts_dir: Path = PROJECT_ROOT / "prompts"
    var_dir: Path = PROJECT_ROOT / "var"
    db_path: Path = PROJECT_ROOT / "var" / "trailmice.db"
    model: str = "gpt-4.1-mini"
    prompt_version: str = "system_v4"
    crm: str = "fake"  # fake | hubspot
    max_steps: int = 8
    max_cost_usd: float = 0.05
    max_tokens_per_run: int = 60_000
    max_attempts: int = 3
    lease_seconds: int = 300
    max_consecutive_invalid_calls: int = 2

    @classmethod
    def from_env(cls) -> "Settings":
        _load_dotenv(PROJECT_ROOT / ".env")
        s = cls()
        env = os.environ
        if v := env.get("TRAILMICE_VAR_DIR"):
            p = Path(v)
            s.var_dir = p if p.is_absolute() else PROJECT_ROOT / p
            s.db_path = s.var_dir / "trailmice.db"
        if v := env.get("TRAILMICE_DB_PATH"):
            p = Path(v)
            s.db_path = p if p.is_absolute() else PROJECT_ROOT / p
        if v := env.get("TRAILMICE_MODEL"):
            s.model = v
        if v := env.get("TRAILMICE_CRM"):
            s.crm = v
        if v := env.get("TRAILMICE_PROMPT"):
            s.prompt_version = v
        if v := env.get("TRAILMICE_MAX_STEPS"):
            s.max_steps = int(v)
        if v := env.get("TRAILMICE_MAX_COST_USD"):
            s.max_cost_usd = float(v)
        return s
