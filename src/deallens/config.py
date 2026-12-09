"""Runtime settings, read from the environment (and an optional local .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def load_dotenv(path: Path = Path(".env")) -> None:
    """Load KEY=VALUE lines from a .env file without overriding variables already set."""
    if not path.is_file():
        return
    # utf-8-sig: Windows PowerShell 5.1 writes a byte-order mark with -Encoding utf8.
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class Settings:
    sec_user_agent: str
    sec_max_rps: float
    data_dir: Path

    @classmethod
    def from_env(cls) -> Settings:
        load_dotenv()
        return cls(
            sec_user_agent=os.environ.get("SEC_USER_AGENT", ""),
            sec_max_rps=float(os.environ.get("SEC_MAX_RPS", "5")),
            data_dir=Path(os.environ.get("DEALLENS_DATA_DIR", "data")),
        )
