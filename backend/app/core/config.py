import json
import os
from typing import Annotated, List, Optional
from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

class Settings(BaseSettings):
    PROJECT_NAME: str = "InsightSQL: Natural Language Data Explorer"
    VERSION: str = "1.0.0"
    API_V1_PREFIX: str = "/api/v1"
    
    # Database
    DATABASE_URL: str = "postgresql+psycopg://postgres@localhost:5432/ai_analyst"
    READONLY_DATABASE_URL: Optional[str] = None

    # Optional API key for authenticating /api/v1 endpoints (except /health)
    APP_API_KEY: Optional[str] = None

    # Model configuration
    LLM_API_KEY: Optional[str] = None
    LLM_MODEL: str = "openai/gpt-oss-120b"
    LLM_PROVIDER: str = "groq"

    # Safety and limits
    MAX_UPLOAD_MB: int = 100
    MAX_IMPORT_ROWS: int = 1000000
    QUERY_TIMEOUT_MS: int = 5000
    MAX_RESULT_ROWS: int = 500
    RATE_LIMIT_CHAT_PER_MIN: int = 20
    RATE_LIMIT_UPLOAD_PER_MIN: int = 10
    DATA_TTL_HOURS: float = 6.0
    
    # CORS: accepts a JSON array or a comma-separated list.
    ALLOWED_ORIGINS: Annotated[List[str], NoDecode] = [
        "http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:3000"
    ]

    @field_validator("ALLOWED_ORIGINS", mode="before")
    @classmethod
    def _parse_allowed_origins(cls, value):
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return []
            if raw.startswith("["):
                try:
                    value = json.loads(raw)
                except json.JSONDecodeError:
                    value = raw.strip("[]").split(",")
            else:
                value = raw.split(",")
            if isinstance(value, str):
                value = [value]
            return [str(item).strip().strip('"').strip("'") for item in value if str(item).strip()]
        return value

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def SQL_DIALECT(self) -> str:
        """sqlglot dialect matching the configured database."""
        return "sqlite" if self.DATABASE_URL.startswith("sqlite") else "postgres"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        if not self.LLM_API_KEY:
            self.LLM_API_KEY = os.getenv("LLM_API_KEY") or os.getenv("GROQ_API_KEY")

settings = Settings()
