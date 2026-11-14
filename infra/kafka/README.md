# Kafka 实验栈（K0）

独立 Kafka/PG/API 实验环境，用于事务 Outbox → Kafka → 两个消费组的演进。
**不共享**演示栈的网络、卷、端口。

## 固定版本（K0 §3.1-1）

| 组件 | 版本 | 备注 |
|---|---|---|
| Broker | `apache/kafka:4.4.0` | digest `sha256:833b867a9585a141da455dc2b57431c65cbccb27f11c91f694444cca9f777e0f` |
| PG | `postgres:17-alpine` | 独立容器/卷/账号 |
| 客户端 | `aiokafka==0.12.0` | 见 `requirements.txt`；实测 Python 3.12.4 |

## 启动 / 停止

```bash
# 启动（独立 project）
docker compose -p governance-kafka-lab -f infra/kafka/compose.yaml up -d

# 查看
docker compose -p governance-kafka-lab -f infra/kafka/compose.yaml ps
curl -s http://127.0.0.1:18090/health/ready

# 停止并删除实验卷（仅本 project；演示栈不受影响）
docker compose -p governance-kafka-lab -f infra/kafka/compose.yaml down -v
```

端口：API `127.0.0.1:18090`，Kafka 宿主 `127.0.0.1:19092`；PG 不暴露宿主端口。

## Listener（K0 §3.1-2）

| 客户端位置 | bootstrap | 说明 |
|---|---|---|
| 容器内 | `kafka:9092` | `PLAINTEXT` |
| 宿主机 | `127.0.0.1:19092` | `EXTERNAL`，advertised 为 `127.0.0.1:19092` |

注意：**容器客户端不要用 `127.0.0.1:19092`**——advertised 地址会指回客户端自身。

## Topic（`topics.sh`）

| Topic | 分区 | 保留 |
|---|---:|---:|
| `lab.ticket-events.v1` | 6 | 7 天 |
| `lab.ticket-events.stats.dlq.v1` | 1 | 14 天 |
| `lab.ticket-events.activity.dlq.v1` | 1 | 14 天 |
| `lab.ticket-events.stats.replay.v1` | 1 | 7 天 |
| `lab.ticket-events.activity.replay.v1` | 1 | 7 天 |

`KAFKA_AUTO_CREATE_TOPICS_ENABLE=false`，Topic 由 `topic-init` 一次性创建。

## K0 前置检查结果（2026-11-14 实测）

1. 镜像 tag + digest 固定 ✅（见上表）。
2. 容器 `PLAINTEXT` 与宿主 `EXTERNAL` 均真实 produce/consume ✅
   （容器 console 1 条；宿主 aiokafka 12/12）。
3. `aiokafka==0.12.0` 连接/发布/消费/重平衡冒烟 ✅；
   **`auto_offset_reset='none'` 新组首次 poll 抛出 `NoOffsetForPartitionError`**
   （注意：不是部分文档写的 `NoOffsetError`，K3 的初始化逻辑按此异常处理）。
4. `down -v` 后重建：Topic 由 `topic-init` 重建、consumer group 清空、
   PG 迁移回到 `0010_platform_admin` / `control` 29 表 / `cluster_meta` 1 行 ✅。
5. 隔离：网络 `governance-kafka-lab-net`、卷 `governance-kafka-lab-{pg-data,broker-data}`、
   端口 18090/19092；与演示栈（`embedded-*`, 8090）无重叠 ✅。
   实测量级：Kafka ≈ 369 MiB、API ≈ 66 MiB、PG ≈ 40 MiB（空载）。

## 冒烟脚本

```bash
# 需要 aiokafka==0.12.0（可用独立 venv，避免污染应用 venv）
python scripts/verify_kafka_k0.py --bootstrap 127.0.0.1:19092
```

覆盖：宿主 EXTERNAL 生产/消费、分区分布、`auto_offset_reset='none'` 行为、
两消费者重平衡（分区不重叠且覆盖全部 6 分区、双方均有消费）。

## 实现备注（踩过的坑）

- `apache/kafka` 镜像的 CLI 在 `/opt/kafka/bin/`，**不在 PATH**；healthcheck 与
  `topics.sh` 都用绝对路径，healthcheck 用 `127.0.0.1:9092`。
- 实验栈 API 使用占位密钥/口令，需显式 `CONTROL_ALLOW_INSECURE_DEFAULTS=true`
  （仅隔离实验栈；演示/生产默认 false）。
- Windows + Git Bash 调 `docker exec ... /opt/...` 会被 MSYS 改写为宿主路径，
  需 `export MSYS_NO_PATHCONV=1`。
- 单节点 KRaft、`replication.factor=1`；`acks=all` 在本栈不代表跨节点容灾。

## K1：同事务集成事件与 Outbox

- 开关：`CONTROL_KAFKA_EVENTS_ENABLED`（settings 统一 `CONTROL_` 前缀；默认 false）。
  实验栈 compose 已设为 true。
- 接入点：`append_ticket_event` 在写入 `ticket_events` 后，对受支持类型调用
  `app.kafka.outbox.enqueue_integration_event`，在同一 PG 事务写 `domain_events` +
  `outbox_events`（destination `kafka.ticket-events.v1`）。
- `event_id` 是 UUIDv5（`team+ticket+ticket_sequence+event_type`），两张表
  `on conflict do nothing`，ack 重投/重放不会产生重复事件或 Outbox。
- 契约：`app/kafka/contracts.py` 只放行 UUID/序号/状态/布尔/短串；`reason` 自由文本、
  Prompt、Diff、工具输出、绝对路径一律不进消息；信封上限 32 KiB。
- 迁移 `0011_kafka_outbox`：Outbox 认领索引（供 K2 Relay）。

```bash
# 重建实验 API 并跑 K1 真实验证（HTTP 建单 -> Outbox；回滚无残留；重复入队幂等）
docker compose -p governance-kafka-lab -f infra/kafka/compose.yaml build control-api
docker compose -p governance-kafka-lab -f infra/kafka/compose.yaml up -d control-api
python scripts/verify_kafka_k1.py --base-url http://127.0.0.1:18090
```

K1 实测：6/6（`ticket.created` 写 domain/outbox；payload 不含 prompt；rollback 三表无
残留；重复入队同一 event_id 且各 1 行）。control-api 单测 218 passed。

## K2：Outbox Relay

- `app/kafka/relay.py`：短事务 `FOR UPDATE SKIP LOCKED` 认领 pending（到期）或
  processing（租约过期）行，写 `claim_token`/`locked_until`/`attempts` 后提交；
  锁释放后发送，ACK 后只更新 `id + claim_token + state='processing'` 匹配的行。
- **发送正文 = `domain_events.payload` 里的完整信封**，不重新生成 event_id/时间/正文。
- `enable_idempotence=True` + `acks=all`；发送超时视为「可能已送达」：重建 Producer、
  回到 pending（有界指数退避 1/2/4…封顶 30s），允许重复，消费者按 event_id 去重。
- 旧 `claim_token` 晚到更新 0 行，不能覆盖新认领者；合约/序列化错误标 `dead`。
- 配置：`CONTROL_KAFKA_BOOTSTRAP_SERVERS`（容器 `kafka:9092`，宿主 `127.0.0.1:19092`）、
  `CONTROL_KAFKA_RELAY_{CLAIM_LEASE_SECONDS,POLL_SECONDS,SEND_TIMEOUT_SECONDS,MAX_BACKOFF_SECONDS}`。

```bash
# 一次性发布（验证/排障）
docker exec governance-kafka-lab-control-api-1 python -m app.kafka.relay --once

# 常驻 Relay（compose profile，默认不启动）
docker compose -p governance-kafka-lab -f infra/kafka/compose.yaml --profile relay up -d relay
```

K2 实测 `scripts/verify_kafka_k2.py` **7/7**：建单+取消两条 Outbox 被发送并标 done；
Kafka 消息正文与 `domain_events.payload` 完全一致；Broker 不可用时回到 pending 且
`attempts` 递增、**不误标 done**；Broker 恢复后发送成功；processing 租约过期的行可
被重新认领并发送（模拟 Relay 发完未标 done 即退出）。

## K3：两个消费组与幂等投影

- `app/kafka/consumer.py`：`enable_auto_commit=False`，一条消息的
  `processed_events` 收件记录与业务投影**同一 PG 事务**，提交成功后才提交
  offset（按分区连续，提到 `last+1`）。
- 位点初始化：`auto_offset_reset='none'`，在 poll 前对没有 committed offset 的
  分区 `seek_to_beginning`（放在 rebalance 回调里会被随后的位点解析覆盖，实测仍抛
  `NoOffsetForPartitionError`）；`getmany` 抛该异常时再初始化一次并重试。
- 去重与冲突：同 `(consumer_id, event_id)` 同内容 → 跳过投影；同 ID 不同
  `payload_hash` → 死信台账 `control_lab.consumer_dead_letters`（只存脱敏摘要：
  `detail`/`bytes`/`sha256`，不留原始正文）。
- 故障分类：连接级故障（PG 不可用等）**不推进位点**，`seek` 回该条并退避；
  其他错误重试 4 次（1/2/4s）后进死信，写成功才推进位点。
- 投影（`control_lab` schema，不启用 RLS，查询 API 显式 `team_id` 过滤）：
  - `ticket_event_stats` PK `(team_id, event_date, event_type)`，`event_count` 增量累加，
    `event_date` 取信封 `occurred_at` 的 UTC 日期；
  - `ticket_activity` PK `event_id`，`on conflict do nothing`，重放无副作用。
- 查询 API：`GET /api/v1/teams/{team_id}/event-stats?from&to&event_type`、
  `GET /api/v1/teams/{team_id}/activity?ticket_id&limit`。
- 最小权限（迁移 `0012_kafka_projections`）：`control_relay`（outbox select/update +
  domain_events select）、`kafka_stats`（processed_events select/insert + 统计表
  select/insert/update）、`kafka_activity`（processed_events select/insert + 活动表
  select/insert）；API 角色只有投影表只读；三者在 `verify_schema_0012.sql` 里有正负
  授权断言。密码默认 `kafka-lab-dev`，仅实验栈使用。

```bash
# 两个消费组（compose profile，默认不启动）
docker compose -p governance-kafka-lab -f infra/kafka/compose.yaml \
  --profile relay --profile consumers up -d relay consumer-stats consumer-activity

# 一次性排空（排障用；正常是常驻服务）
docker exec governance-kafka-lab-consumer-stats-1 python -m app.kafka.consumer --group stats --once
```

K3 实测 `scripts/verify_kafka_k3.py` **21/21**（真实 PG + WSS + 常驻消费者）：
relay 排空 Outbox；先只起活动组 → 活动投影到齐而统计表仍为空（两组独立推进）；
再起统计组 → 计数与 `domain_events` 一致；两个查询 API 与库内口径一致且跨团队被拒；
**重复投递同一信封不重复计数**；**坏消息被两组各写一条死信且不阻塞后续消息**；
三个工作账号分别以 `control_relay`/`kafka_stats`/`kafka_activity` 连接、读不到
`control.users`，且只有统计组能读统计表。

> 迁移与演示栈：`0011`/`0012` 目前只应用到实验库（`kafka_lab`）。演示库
> （`control`）仍停在 `0010`；重建演示栈前先跑 `alembic upgrade head`，否则
> `/event-stats`、`/activity` 会因 `control_lab` 不存在而 500。

## K4：死信（DLQ）、背压与定向重放

**错误分类与顺序**

- 合约失败 / 内容冲突 / 重试用尽 → 写本组 DLQ（`lab.ticket-events.{stats,activity}.dlq.v1`，
  1 分区、14 天）；**先 `send_and_wait` 拿到 ACK，再提交源 offset**。
- DLQ 不可用时 `publish` 抛错 → 分区退回该条并暂停，绝不跳过消息。
- PG/网络整体不可用仍走「不推进位点 + 退避」，不会批量塞死信。
- DLQ 发布与 offset 提交不是原子操作：两步之间崩溃会重复写死信，`failure_id`
  （由 消费组 + 源 topic/partition/offset 生成 UUIDv5）让重放工具能去重。

**死信正文（`app/kafka/dlq.py`）**

- 固定字段：`failure_id`、`failed_consumer`、`source_*`、`event_id`（可为空）、
  `error_category`（contract/conflict/retry_exhausted）、`error_class`、`attempts`、
  首次/最后失败时间、`record_bytes`、`record_sha256`。
- **只有通过合约校验的信封才随死信保存**（附 `envelope_sha256`）；非法 JSON、未知
  `schema_version`、超限等只存元数据，不带原始 bytes/文本摘要。
- 错误详情只用固定文案，不复用可能含正文的异常信息。

**定向重放（`app/kafka/replay.py`）**

```bash
# 默认 dry-run：只报告将要重放什么
docker exec governance-kafka-lab-control-api-1 python -m app.kafka.replay --group stats

# 真正执行：只写本组 replay Topic，绝不回灌主 Topic
docker exec governance-kafka-lab-control-api-1 python -m app.kafka.replay \
  --group stats --failure-id <id> --execute
```

- 选择维度：`--failure-id`、`--event-id`、`--source-offset topic:partition:offset`、`--limit`；
  按 `failure_id` 去重。
- 有信封：校验 `envelope_sha256` 与 `event_id`，正文原样保留（改正文的重放会被拒）。
- 只有元数据：按原位置重读源记录，核对 `record_sha256` 并重新过合约校验；源记录已被
  保留策略清除则**明确失败**。
- 写入本组 replay Topic 时带 `replay_id`/`failure_id`/`original-*` headers；消费组同时
  订阅「主 Topic + 本组 replay Topic」，已成功处理的事件按 `processed_events` no-op。

**背压（计划 §6.3 初始值）**：`max_poll_records=30`、`fetch_max_bytes=4MiB`、
`max_partition_fetch_bytes=1MiB`、`max_poll_interval_ms=300000`、`session_timeout_ms=10000`、
`heartbeat_interval_ms=3000`、`rebalance_timeout_ms=30000`。心跳时限、poll 时限与退出预算
分开配置，不用同一个数字。

**迁移 `0013_kafka_dead_letters`**：台账补 `failure_id`/`source_*` 列与
`(consumer_id, failure_id)` 唯一索引，重复死信在库里也只留一行。

K4 实测 `scripts/verify_kafka_k4.py` **15/15**（真实 PG + Kafka + 常驻消费者）：
合约坏消息被两组各自写 DLQ 且**不含原始正文**；冲突死信带可重放信封；毒消息不阻塞分区；
dry-run 不写 replay Topic；只重放统计组可补齐而活动组不重复接收；重复重放 no-op；
篡改正文与合约不通过的坏消息都被拒绝；消费组确实订阅了本组 replay Topic，
DLQ 为 1 分区 / 14 天保留。

**K4 复验后的三处修复**

1. `poll_once` 在某个分区失败时只回退该分区并 `return`，而 `getmany` 已经推进了**所有**
   返回分区的本地 position → 其他分区的整批消息被丢弃。改为记录失败分区、继续处理其余
   分区、最后统一回退失败分区（其他分区照常提交）。
2. 0012 建表时的 `unique (consumer_id, event_id)` 与 K4 的「一条源记录一条死信」冲突：
   同一 event_id 的第二份冲突副本（不同 offset）插入失败 → 消费端反复重拉。迁移
   `0014_kafka_dlq_constraint` 删除旧约束，幂等仍由 `(consumer_id, failure_id)` 唯一索引保证。
3. `decode_envelope` 只查必填字段与类型，不拒绝未知根字段/未知 payload 字段，夹带
   Prompt/Diff 的信封会被当成「内容冲突」把整份正文写进 DLQ。改为统一走
   `contracts.validate_envelope`：未知字段、非法 timestamp、类型不符一律判合约错误，
   死信只留元数据。

## K5：运行指标与积压实验

指标是**运维侧**工具（`app/kafka/metrics.py`），不挂公共 API：它要读 `outbox_events`、
`processed_events` 和死信台账，超出 API 角色的只读范围，因此在容器里以运维账号运行：

```bash
docker exec governance-kafka-lab-control-api-1 python -m app.kafka.metrics
docker exec governance-kafka-lab-control-api-1 python -m app.kafka.metrics --no-kafka  # 只读库
```

输出分四块：

| 块 | 内容 |
|---|---|
| `outbox` | 各状态行数、`backlog = pending + processing`、最老未完成记录的年龄（秒） |
| `consumers[]` | 每组的 `lag` 与 `by_partition`（`log_end − committed`；无位点按 log-start 计）、`processed_events`、`dead_letters` |
| `dead_letters` | 按组、按 `error_category`（contract/conflict/retry_exhausted）计数 |
| `reconciliation` | 逐团队对比「有 Outbox 的 domain_events 行数」与两份投影，列出不一致团队 |

lag 用 Broker 的 log-end 与**已提交**位点差值，不用进程拉取位置冒充；lag=0 也可能表示
消息被隔离进 DLQ，所以同时看 `dead_letters` 与 `reconciliation`。

K5 实测 `scripts/verify_kafka_k5.py` **11/11**（真实 PG + Kafka，25+25 个工单）：

| 场景 | 结果 |
|---|---|
| 稳态 | 两组 lag 均 0，投影 25 = 源事件 25，对账无差异 |
| 停掉统计组后再产生 25 个事件 | 统计组 lag **25**，活动组 lag **0**（互不影响） |
| 消费者停机期间 | Outbox `backlog=0`（Relay 与消费者解耦） |
| 重启统计组 | lag 归零，投影 50/50，追平 **0.9s** |
| 正常负载 | 无死信，对账一致 |

**进程内指标（Prometheus / Grafana）**

三个 worker 各自在 `CONTROL_KAFKA_METRICS_PORT`（relay 9101 / stats 9102 / activity 9103）
暴露 `/metrics` 标准 exposition 文本：

| 指标 | 含义 |
|---|---|
| `kafka_events_handled_total{group,outcome}` | applied / duplicate / dead |
| `kafka_event_handle_seconds_{sum,count}` | 单条处理耗时 |
| `kafka_offset_commits_total{group}` | 位点提交次数 |
| `kafka_consumer_paused_total{group}` | 因 DLQ/存储不可用暂停分区的次数 |
| `kafka_rebalances_total{group}` | 分区分配/撤销次数 |
| `kafka_relay_publish_total{result}` / `kafka_relay_publish_seconds` | 发布结果与耗时 |

观测栈（Prometheus + Grafana，独立 project，端口只绑 127.0.0.1）：

```bash
docker compose -p governance-kafka-lab-obs -f infra/kafka/observability/compose.yaml up -d
# Grafana    http://127.0.0.1:13000  (admin / kafka-lab)
# Prometheus http://127.0.0.1:19090
```

看板 `Kafka / Kafka ticket-events 管道` 由 Grafana 自动加载（
`observability/grafana/dashboards/kafka-pipeline.json`），9 个面板覆盖处理速率/重复占比/
处理耗时/发布结果/发布耗时/重平衡/位点提交/分区暂停/死信。Outbox 年龄与两组 lag 是
跨进程口径，由 `app.kafka.metrics` 给（Grafana 侧需要 PG exporter，本轮未接）。

抓取用 **DNS SD**（`names: [consumer-stats]`，port 9102）而不是静态地址：`consumer-stats`
扩到 N 个副本时服务名会解析出多个 A 记录，Prometheus 为每个副本建一个 target（指标是
每进程计数，静态单 target 只能看到一个副本）；看板按 `group` 聚合。缩容后旧 target 会在
DNS 刷新周期（约 30s）内以 `down` 状态短暂残留。

**故障矩阵（`scripts/verify_kafka_k5_faults.py`，11/11）**

| 场景 | 结果 |
|---|---|
| `consumer-stats` 1→2→3 副本 | 每步重平衡后投影仍精确等于源事件（不重复、不丢失） |
| 处理积压时 `kill -9`，重启 | **必须命中「已开始处理且仍有积压」的窗口**（用 `CONTROL_KAFKA_CONSUMER_HANDLER_DELAY_MS` 注入处理延迟制造可控窗口，默认 0、不影响生产）；连续 3 轮均命中并追平 |
| 全过程 | 无死信（进程死亡不会被误判为坏消息） |

**负载实验（`scripts/verify_kafka_k5_load.py`，8/8）**

1000 个工单、目标 50/s（实测 42.5/s，受单进程 HTTP 客户端限制）：

| 指标 | 结果 |
|---|---|
| 发布延迟 p50 / p95 | **265ms / 492ms**（入队 → Broker ACK） |
| 端到端 p50 / p95 | **294ms / 636ms**（入队 → 活动投影落库） |
| 消费速率 | **41.8 events/s**，分母是**计数实际采样区间 23.63s**（不是生产耗时），采样滞后 0.06s；区间内两组各处理 987/1000（在途 13） |
| 尾部追平 | **区间 [0.13s, 0.56s]**；DB 侧独立观测到最后一条收件记录写入于 **0.29s**，落在区间内（2 次观测、首观测滞后 0.13s） |
| 资源（**仅生产期**，窗口 23.51s，每 3s 采样共 5 次） | Kafka **197.2% CPU / 1172MiB**；control-api 40.4% / 98.6MiB；PostgreSQL 23.0% / 61.8MiB；两个消费者 ~15.5% / 53MiB；relay 13.7% / 52.1MiB |

> 速率的分母是「计数采样区间」；尾部追平报**严格区间**：下界 = 最后一次仍看到积压的查询
> **开始**时刻，上界 = 首次全清的查询**结束**时刻（首次即清零则下界取 0）。查询中点只是估计，
> 慢响应时不能当边界。资源峰值只取生产期（`t1` 发停止信号），不含尾部追平。

**K5 复验后的四处修复**

1. 枚举字段（`from`/`to`/`previous_state`/`prompt_storage`）先判 `str` 再查集合：
   `from=[]` 这类不可哈希值原来会抛 `TypeError`，绕过 `ContractError`→DLQ 路径卡死分区。
2. 对账改为「源事件 / 统计 / 活动」三份数据的团队并集：只从源表左连接会漏掉
   「投影有、源事件没有」的团队，把不一致报成一致。
3. Outbox 计数与年龄按 `destination` 过滤：之前混入其他 destination 的 pending 行。
4. `AIOKafkaAdminClient` 用 `close()`（0.12 没有 `stop()`），原来 `AttributeError` 被吞、
   Admin 客户端实际未关闭。

**K5 收尾的三处（评审复验）**

1. 吞吐口径：原来用「总条数 ÷ 尾部追平时间」，而消费者在生产期间一直在跑，严重高估。
   改为同一生产窗口内进程计数增量 ÷ 生产耗时（40.6/s），尾部追平只报时间。
2. `kill -9` 必须命中处理窗口：新增启动确认（`processed` 增长）与「仍有积压」双重判据，
   未命中则该轮作废重试；用 `CONTROL_KAFKA_CONSUMER_HANDLER_DELAY_MS`（默认 0）注入
   50ms 处理延迟制造稳定窗口，避免靠固定 sleep 碰运气。
3. Prometheus 改 DNS SD 逐副本抓取：`--scale 3` 时能看到 3 个 `consumer-stats` target
   并按 `group` 聚合，静态单 target 会漏算扩容后的处理量。

**K5 验收后的三处（评审复验）**

1. 「重复处理占比」面板分母从 `clamp_min(..., 1)` 改为 `1e-9`：低流量时把分母抬到 1 会把
   真实比例压掉。实测同一时刻 duplicate rate=0.013659、total rate=0.027346（真实 49.95%），
   旧表达式显示 **1.37%**，修正后 **50.0%**。
2. 负载计时基准：原来在两次计数采样与两次 PG 查询之后才起表，尾部计时晚了约 0.9s（此时
   已追平，报出的是巡检耗时）。改为生产结束时刻 `t1` 起算，用 PG 单语句判定追平（0.2s
   轮询，精度 ±0.4s），采样滞后单独记在 `counter_sample_lag_seconds`。
3. 资源「峰值」：原先只有负载前后两次快照（空载），不足以称峰值；改为生产期间每 3s 采样，
   记录每个容器的最大 CPU/内存与采样次数。

**K5 二次验收后的两处**

1. 消费速率的分母改为**计数实际采样区间**（`counter_interval_seconds`）：`applied` 增量在
   `t1` 之后才抓到，除以生产耗时会把采样滞后算进去。边界实验（30 工单 + 注入 500ms 处理
   延迟）现在如实报告「区间内处理 0 条、速率 0.0/s」，而不是 30/s。
2. 尾部追平改为**区间**并如实标注观测起点：`t1` 之后第一件事就是取一次计数（~0.2s）然后
   立刻进入观测，输出 `tail_drain_seconds`（上界）、`tail_drain_lower_seconds`（最后一次
   仍有积压的观测）、`tail_drain_first_observation_lag_seconds`。同一边界实验：真实追平
   约 15s，脚本给出 **[15.15s, 15.46s]**，首次观测滞后 0.17s，共 49 次观测。

**K5 三次验收后的两处**

1. 追平区间改用**查询起止时间**构造边界（原来用请求中点，慢响应时会把真实追平时刻排除在区间外）。
   边界实验：8 工单 + 500ms 处理延迟 + 每次追平查询注入 4s 响应延迟，DB 侧独立确认 **4.44s** 追平，
   脚本给出 **[4.44s, 12.86s]**（包含真实值）；同时新增断言「DB 观测到的追平时刻必须落在区间内」。
2. 资源采样窗口收敛到**生产期**：`t1` 立刻发停止信号（只置事件、不 join，避免推迟追平观测），
   追平循环结束后才 join。同一边界实验生产仅 0.17s，采样窗口 **0.18s / 1 次**，
   不会再出现「峰值来自生产结束后 9.74s」的情况。

## 下一步

K6：运行说明、退出协议（SIGTERM 20s 预算）与 K8s 接口（Relay / 两个消费者各一个
Deployment，KEDA 按统计组 lag 扩容 1–6 副本）。
