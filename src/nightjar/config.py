"""Runtime settings, loaded from the environment and `.env`."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env", extra="ignore", populate_by_name=True
    )

    # Warehouse / local CRM sandbox
    duckdb_path: Path = Field(default=REPO_ROOT / "data" / "crm.duckdb", alias="DUCKDB_PATH")

    # Nace.AI System One (Drex)
    nace_api_key: str = Field(default="", alias="NACE_API_KEY")
    nace_base_url: str = Field(default="https://console.nace.ai", alias="NACE_BASE_URL")
    drex_model: str = Field(default="drex-max-v1.2", alias="DREX_MODEL")
    drex_timeout_seconds: float = Field(default=30.0, alias="DREX_TIMEOUT_SECONDS")

    # CRM provider
    crm_provider: str = Field(default="local", alias="CRM_PROVIDER")
    hubspot_access_token: str = Field(default="", alias="HUBSPOT_ACCESS_TOKEN")

    # Slack
    slack_bot_token: str = Field(default="", alias="SLACK_BOT_TOKEN")
    slack_channel_id: str = Field(default="", alias="SLACK_CHANNEL_ID")

    # Hygiene thresholds (rapidfuzz 0-100 scale)
    dedupe_auto_merge_score: float = Field(default=92.0, alias="DEDUPE_AUTO_MERGE_SCORE")
    dedupe_review_score: float = Field(default=70.0, alias="DEDUPE_REVIEW_SCORE")
    # Drex probability needed to merge a gray-zone pair
    dedupe_drex_merge_prob: float = Field(default=0.85, alias="DEDUPE_DREX_MERGE_PROB")
    # Below this Choice confidence, a reply is routed to a human instead of auto-acted on
    reply_min_confidence: float = Field(default=0.55, alias="REPLY_MIN_CONFIDENCE")

    @property
    def drex_url(self) -> str:
        base = self.nace_base_url.strip().rstrip("/")
        if base.endswith("/v1/systemone"):
            return base
        if base.endswith("/v1"):
            return f"{base}/systemone"
        return f"{base}/v1/systemone"

    @property
    def slack_ready(self) -> bool:
        return self.slack_bot_token.startswith("xoxb-") and bool(self.slack_channel_id)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
