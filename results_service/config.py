from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


def _positive_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer") from exc
    if value <= 0:
        raise RuntimeError(f"{name} must be positive")
    return value


def _boolean(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    storage_dir: Path
    db_path: Path
    secure_cookies: bool
    max_compressed_bytes: int
    max_uncompressed_bytes: int
    max_zip_entries: int
    max_compression_ratio: int
    session_seconds: int

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        storage = Path(os.getenv("RESULTS_STORAGE_DIR", "results_data")).expanduser().resolve()
        db_value = os.getenv("RESULTS_DB_PATH")
        db_path = Path(db_value).expanduser().resolve() if db_value else storage / "catalog.sqlite3"
        return cls(
            storage_dir=storage,
            db_path=db_path,
            secure_cookies=_boolean("RESULTS_SECURE_COOKIES"),
            max_compressed_bytes=_positive_int("RESULTS_MAX_COMPRESSED_BYTES", 100 * 1024 * 1024),
            max_uncompressed_bytes=_positive_int("RESULTS_MAX_UNCOMPRESSED_BYTES", 1024 * 1024 * 1024),
            max_zip_entries=_positive_int("RESULTS_MAX_ZIP_ENTRIES", 1000),
            max_compression_ratio=_positive_int("RESULTS_MAX_COMPRESSION_RATIO", 200),
            session_seconds=_positive_int("RESULTS_SESSION_SECONDS", 12 * 60 * 60),
        )

    @property
    def jobs_dir(self) -> Path:
        return self.storage_dir / "jobs"

    @property
    def bundles_dir(self) -> Path:
        return self.storage_dir / "bundles"

    @property
    def staging_dir(self) -> Path:
        return self.storage_dir / "staging"

    def initialize_directories(self) -> None:
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_dir.mkdir(exist_ok=True)
        self.bundles_dir.mkdir(exist_ok=True)
        self.staging_dir.mkdir(exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
