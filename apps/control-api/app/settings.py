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
    # 留空保持单实例本地路由；多副本共享 Redis，并用 namespace 隔离环境。
    device_routing_redis_url: str = ""
    device_routing_namespace: str = "control:devices"
    # Worker 指标端口，0 为关闭；K8s 清单使用内部端口 9400。
    worker_metrics_port: int = 0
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
    # Producer 启停的时间上限：Broker 不可达时 aiokafka 的 start/stop 都可能久不返回，
    # 不加上限会让 Outbox 行停在 processing、Relay 卡在重试路径上。
    kafka_relay_producer_start_timeout_seconds: float = 10.0
    kafka_relay_producer_stop_timeout_seconds: float = 5.0
    # K2/K3 独立数据库账号（最小权限）。留空则回落到 database_url（超级用户，仅限本地调试）。
    kafka_relay_database_url: str = ""
    kafka_stats_database_url: str = ""
    kafka_activity_database_url: str = ""
    # K3 消费者：两组独立 group，关闭自动提交，PG 提交后才提交 offset。
    kafka_stats_group_id: str = "lab-ticket-stats-v1"
    kafka_activity_group_id: str = "lab-ticket-activity-v1"
    # K4 背压初始值（计划 §6.3）：限制一次拉取的条数与字节数。
    kafka_consumer_max_poll_records: int = 30
    kafka_consumer_fetch_max_bytes: int = 4 * 1024 * 1024
    kafka_consumer_max_partition_fetch_bytes: int = 1024 * 1024
    # 必须显著大于单条最慢处理（含死信发布+落库），否则处理中被踢出组、反复重平衡。
    kafka_consumer_max_poll_interval_ms: int = 300_000
    kafka_consumer_session_timeout_ms: int = 10_000
    kafka_consumer_heartbeat_interval_ms: int = 3_000
    kafka_consumer_rebalance_timeout_ms: int = 30_000
    kafka_consumer_poll_seconds: float = 0.5
    kafka_consumer_retry_max_backoff_seconds: int = 30
    # K4 死信发布：DLQ 不可用时暂停分区，所以启停都要有时间边界。
    kafka_dlq_send_timeout_seconds: float = 10.0
    kafka_dlq_producer_start_timeout_seconds: float = 10.0
    kafka_dlq_producer_stop_timeout_seconds: float = 5.0
    # K4 定向重放：读死信用的临时 group 前缀与空闲退出时间。
    kafka_replay_reader_group_prefix: str = "lab-replay-reader"
    kafka_replay_idle_seconds: float = 3.0
    # K5：进程内 Prometheus 指标端点端口（0 = 关闭）。每个 worker 一个端口。
    kafka_metrics_port: int = 0
    # 仅用于故障注入测试：每条消息处理前人为延迟，制造稳定的「处理中」窗口。
    # 默认 0，生产行为不受影响。
    kafka_consumer_handler_delay_ms: int = 0


settings = Settings()
