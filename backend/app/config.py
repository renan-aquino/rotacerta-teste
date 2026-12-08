"""Settings from environment variables (and `.env` when run natively). Shared by collector and API."""

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Portal (secrets: never logged)
    rotacerta_base_url: str = "https://rotacerta.solucoesterceirizadas.com.br"
    rotacerta_user: SecretStr = SecretStr("")
    rotacerta_password: SecretStr = SecretStr("")

    database_url: str = "postgresql://rotacerta:rotacerta@localhost:5432/rotacerta"

    # Rate & resilience policy
    portal_max_rps: float = 2.0
    detail_concurrency: int = 3
    max_attempts: int = 6
    backoff_cap_seconds: float = 20.0
    breaker_threshold: int = 10
    breaker_open_seconds: float = 30.0

    # Sync schedule (§4)
    poll_interval_seconds: float = 30.0
    sweep_interval_seconds: float = 1800.0
    watermark_overlap_seconds: int = 300
    page_size: int = 50
    account_check_seconds: float = 600.0
    closed_recheck_seconds: float = 90.0  # while portal_closed: one /conta/estado every 90 s
    db_connect_timeout_seconds: float = 60.0  # startup: keep retrying the DB connection this long

    # List-first fill + history backfill
    fill_threshold: int = 100  # more items than this behind the cursor -> write rows from the list
    backfill_per_cycle: int = 12  # details per poll cycle for rows whose history is not loaded yet

    log_level: str = "INFO"
