from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Settings:
    postgres_dsn: str
    ch_host: str
    ch_port: int | None
    ch_user: str
    ch_password: str
    ch_database: str
    db_path: Path
    cbr_timeout: float
    cbr_attempts: int


def get_settings() -> Settings:
    load_dotenv(ROOT / ".env")
    port = os.getenv("CH_PORT", "").strip()
    path = Path(os.getenv("HW4_DB_PATH", "data/hw4.sqlite")).expanduser()
    if not path.is_absolute():
        path = ROOT / path
    return Settings(
        postgres_dsn=os.getenv("PRIME_DSN", "").strip(),
        ch_host=os.getenv("CH_HOST", "").strip(),
        ch_port=int(port) if port else None,
        ch_user=os.getenv("CH_USER", "").strip(),
        ch_password=os.getenv("CH_PASSWORD", ""),
        ch_database=os.getenv("CH_DATABASE", "prime").strip(),
        db_path=path,
        cbr_timeout=float(os.getenv("CBR_TIMEOUT_SECONDS", "5")),
        cbr_attempts=int(os.getenv("CBR_MAX_ATTEMPTS", "3")),
    )


def validate_backend(settings: Settings, backend: str) -> None:
    missing = []
    if backend == "postgres" and not settings.postgres_dsn:
        missing.append("PRIME_DSN")
    if backend == "clickhouse":
        for name, value in (("CH_HOST", settings.ch_host), ("CH_PORT", settings.ch_port),
                            ("CH_USER", settings.ch_user), ("CH_PASSWORD", settings.ch_password)):
            if not value:
                missing.append(name)
    if missing:
        raise ValueError("Не заданы параметры в локальном .env: " + ", ".join(missing))
