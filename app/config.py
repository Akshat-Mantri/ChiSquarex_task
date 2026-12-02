"""Runtime configuration, read from environment variables (or a local .env file).

Secrets are typed as SecretStr so they never show up in reprs, logs or tracebacks.
"""

from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "sqlite+aiosqlite:///./local.db"

    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = ""
    llm_rpm: int = 20
    llm_timeout_s: float = 15.0
    # Only for reasoning models (e.g. gpt-oss): "low" keeps extraction fast and cheap.
    llm_reasoning_effort: str = ""

    batch_concurrency: int = 3


@lru_cache
def get_settings() -> Settings:
    return Settings()
