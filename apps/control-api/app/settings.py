from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Control API 配置。

    环境变量统一以 CONTROL_ 为前缀；.env 只放本机默认值，不进镜像。
    - CONTROL_DATABASE_URL: 迁移用连接（需要建 schema/role 的 DDL 权限）
    - CONTROL_APP_DATABASE_URL: 应用运行时连接，必须用最小权限 control_api_app 角色；
      绝对不能填超级用户或 BYPASSRLS 角色，否则 FORCE RLS 全部失效
    - CONTROL_EXPECTED_INCARNATION: PITR 恢复门禁的外部期望值（不随 PG 备份回滚）
    """

    model_config = SettingsConfigDict(env_file=".env", env_prefix="CONTROL_", extra="ignore")

    database_url: str = "postgresql+psycopg://rag:change-me@127.0.0.1:5433/control"
    app_database_url: str = (
        "postgresql+psycopg://control_api_app:control-local-dev@127.0.0.1:5433/control"
    )
    expected_incarnation: str | None = None
    cookie_secure: bool = False
    session_ttl_hours: int = 12
    log_level: str = "INFO"
    # 容器内必须绑 0.0.0.0 端口映射才可达；本机开发默认 127.0.0.1
    host: str = "127.0.0.1"
    port: int = 8090
    # 本地开发允许占位密钥/口令；生产必须显式关闭并注入真实 secret。
    allow_insecure_defaults: bool = False
    # Prompt 加密密钥：base64url(32B)，生产由密钥管理注入，不进仓库/镜像
    prompt_key: str | None = None
    prompt_key_version: int = 1
    # Prompt 保留期（方案 §3.1 / §5 默认值）：终态交付后 7 天清除，
    # 30 天绝对上限；到期强制 purged，并取消仍未派工的工单。
    prompt_delivery_retention_days: int = 7
    prompt_absolute_retention_days: int = 30
    # 设备配对码 TTL（分钟）。码只存 sha256，一次性消费。
    pairing_code_ttl_minutes: int = 10
    # 工件落盘目录（A0a 本地持久卷）；容器里由 compose 挂卷。
    artifact_dir: str = "/data/artifacts"
    max_artifact_bytes: int = 2_000_000
    # 工件保留期（天）：到期由 `python -m app.artifact_retention --once` 清理文件内容。
    artifact_retention_days: int = 30
    # Kafka 集成事件（K1）：普通部署默认关闭；仅独立实验栈显式开启。
    # 开启后，受支持的工单事件在同一 PG 事务里写 domain_events + outbox_events。
    kafka_events_enabled: bool = False
    kafka_topic: str = "lab.ticket-events.v1"
    # outbox_events.destination 的规范值；Relay 只发布该 destination。
    kafka_destination: str = "kafka.ticket-events.v1"
    # K2 Relay：容器内用 kafka:9092，宿主进程用 127.0.0.1:19092。
    kafka_bootstrap_servers: str = "127.0.0.1:19092"
    kafka_relay_worker_id: str = "relay-1"
    kafka_relay_claim_lease_seconds: int = 60
    kafka_relay_poll_seconds: float = 0.5
    kafka_relay_send_timeout_seconds: int = 30
    kafka_relay_max_backoff_seconds: int = 30


settings = Settings()
