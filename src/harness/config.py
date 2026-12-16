"""Harness settings, read from the environment (and a local .env file in development).

In the Sim Hours sandbox the same names are set by the platform: PORT, SIMHOURS_WORKDIR, etc.
No secret has a default: a missing registration secret means every call is refused.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACT_VERSION = "1"
HARNESS_NAME = "trp2-delivery-harness"
HARNESS_VERSION = "0.1.0"


def _csv(value: str | None) -> list[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    registration_secret: str
    port: int
    host: str
    data_dir: Path
    repo_url: str
    signature_tolerance_s: int
    default_deliver_deadline_s: float
    deliver_safety_margin_s: float
    harnesses: list[str] = field(default_factory=list)
    models: list[str] = field(default_factory=list)
    records_dir: Path = REPO_ROOT
    templates_dir: Path = REPO_ROOT / "templates"
    relay_url: str = ""
    relay_key: str = ""
    public_url: str = ""
    relay_pollers: int = 2
    relay_wait_s: int = 15

    @property
    def transport(self) -> str:
        return "relay" if self.relay_key else "https"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "harness.sqlite3"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"


def load_settings(env_file: str | os.PathLike[str] | None = ".env") -> Settings:
    if env_file and Path(env_file).exists():
        load_dotenv(env_file, override=False)
    env = os.environ
    data_dir = Path(env.get("SIMHOURS_WORKDIR") or env.get("HARNESS_DATA_DIR") or "var").resolve()
    return Settings(
        registration_secret=env.get("SIMHOURS_REGISTRATION_SECRET") or env.get("SIMHOURS_SIGNING_SECRET") or "",
        port=int(env.get("PORT", "8080")),
        host=env.get("HARNESS_HOST", "0.0.0.0"),
        data_dir=data_dir,
        repo_url=env.get("HARNESS_REPO_URL", ""),
        signature_tolerance_s=int(env.get("SIMHOURS_SIGNATURE_TOLERANCE_S", "300")),
        default_deliver_deadline_s=float(env.get("HARNESS_DELIVER_DEADLINE_S", "60")),
        deliver_safety_margin_s=float(env.get("HARNESS_DELIVER_SAFETY_MARGIN_S", "8")),
        harnesses=_csv(env.get("HARNESS_CODING_HARNESSES")) or ["trp2-builder-loop"],
        models=_csv(env.get("HARNESS_MODELS")),
        records_dir=Path(env.get("HARNESS_RECORDS_DIR") or REPO_ROOT).resolve(),
        templates_dir=Path(env.get("HARNESS_TEMPLATES_DIR") or REPO_ROOT / "templates").resolve(),
        relay_url=env.get("SIMHOURS_RELAY_URL")
        or (env["SIMHOURS_BASE_URL"].rstrip("/") + "/api/mcp/relay" if env.get("SIMHOURS_BASE_URL") else ""),
        relay_key=env.get("SIMHOURS_RELAY_KEY", ""),
        public_url=env.get("HARNESS_PUBLIC_URL", "").rstrip("/"),
        # Sim Hours allows 4 long polls per endpoint; 2 leaves room for the old ones after a restart.
        relay_pollers=max(1, min(3, int(env.get("HARNESS_RELAY_POLLERS", "2")))),
        relay_wait_s=max(1, min(25, int(env.get("HARNESS_RELAY_WAIT_S", "15")))),
    )
