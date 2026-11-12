from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Control API 配置。

    环境变量统一以 CONTROL_ 为前缀；.env 只放本机默认值，不进镜像。
    - CONTROL_DATABASE_URL: 独立 control 库，不复用 rag_kb
    - CONTROL_EXPECTED_INCARNATION: PITR 恢复门禁的外部期望值（不随 PG 备份回滚）
    """

    model_config = SettingsConfigDict(env_file=".env", env_prefix="CONTROL_", extra="ignore")

    database_url: str = "postgresql+psycopg://rag:change-me@127.0.0.1:5433/control"
    expected_incarnation: str | None = None
    cookie_secure: bool = False
    session_ttl_hours: int = 12
    log_level: str = "INFO"


settings = Settings()
