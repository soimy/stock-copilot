"""Configuration and local secure data paths for Stock-Copilot."""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = PROJECT_ROOT / ".env"


def dotenv_values(env_path: Path | None = None) -> dict[str, str]:
    values = {}
    env_path = env_path or ENV_FILE
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip("'").strip('"')
            if key:
                values.setdefault(key, val)
    except (OSError, UnicodeError):
        pass
    return values


def load_dotenv_file(env_path: Path | None = None, *, only: set[str] | None = None) -> None:
    for key, val in dotenv_values(env_path).items():
        # The long-lived market client reads this key on demand, including rotations and removal.
        if key == "TUSHARE_TOKEN" or (only is not None and key not in only):
            continue
        if key not in os.environ or (only and not os.getenv(key)):
            os.environ[key] = val


load_dotenv_file()


def data_root() -> Path:
    default = (
        PROJECT_ROOT / ".data"
        if (PROJECT_ROOT / "src" / "stock_copilot").is_dir()
        else (Path.home() / ".local" / "share" / "stock-copilot")
    )
    return Path(os.environ.get("STOCK_COPILOT_DATA_DIR", default)).expanduser().resolve()


def private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def iso_date(value: str) -> str:
    from datetime import date

    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("日期必须为 YYYY-MM-DD")
    return value
