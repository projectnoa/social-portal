"""Process configuration, read from environment variables (see deploy/portal.env.example)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    data_dir: Path
    host: str = "0.0.0.0"
    port: int = 8080
    tls_cert: str = ""
    tls_key: str = ""
    workers: bool = True  # run the background jobs (DM checks, publishing, emails)

    @property
    def tls(self) -> bool:
        return bool(self.tls_cert and self.tls_key)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "portal.db"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def keys_dir(self) -> Path:
        return self.data_dir / "keys"

    @property
    def setup_code_path(self) -> Path:
        return self.data_dir / "setup-code"


def _flag(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def load_config(env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    port = env.get("PORTAL_PORT", "8080")
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise SystemExit(f"PORTAL_PORT must be a port number, not {port!r}")
    return Config(
        data_dir=Path(env.get("PORTAL_DATA_DIR", "/var/lib/social-portal")),
        host=env.get("PORTAL_HOST", "0.0.0.0"),
        port=int(port),
        tls_cert=env.get("PORTAL_TLS_CERT", ""),
        tls_key=env.get("PORTAL_TLS_KEY", ""),
        workers=_flag(env.get("PORTAL_WORKERS"), True),
    )
