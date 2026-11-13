# 嵌入式编程助手

**面向 MCU 模块开发和芯片迁移的本地 Agent。**

查规格、定位源码、修改工程、读取检查反馈，交付可审阅、可撤回的改动。
通过指标、日志与 Trace 追踪任务运行，治理模型与检索故障，并持续优化输入用量。

![系统架构](docs/images/architecture.svg)

> 仓库当前主线已扩展为 A0a–A1b 多租户控制面：登录/RBAC、项目/工单、派工/WSS、daemon 执行、事件时间线、Diff 工件、审批、自动化规则与 Git webhook。下方「运行观测与优化」保留的是早期本地单用户工作台说明。

## 当前主线快速验证

```bash
cp .env.example .env
cp apps/rag-api/.env.example apps/rag-api/.env
# 按 .env.example 设置 POSTGRES_PASSWORD、CONTROL_PROMPT_KEY 等必填项
docker network create rag-milvus-net
docker compose up -d --build
python scripts/verify_all.py
python scripts/verify_all.py --with-e2e
```

首次迁移后，派工门禁需要外部注入 `CONTROL_EXPECTED_INCARNATION`（取 `control.cluster_meta.incarnation_id`）；留空时系统会 fail-closed，不派工。会话登录后，所有非 GET 请求必须把登录响应中的 `csrf_token` 放入 `X-CSRF-Token`。

设备 daemon 的常驻入口为 `python -m app.daemon`（或安装包后的 `agent-daemon`），需要 `AGENT_DAEMON_WS_URL`、`AGENT_DAEMON_DEVICE_ID`、`AGENT_DAEMON_JOURNAL_DIR`、设备私钥与 `AGENT_DAEMON_WORKSPACE`。详见 `apps/agent-runtime/app/daemon/config.py`。

## 运行观测与优化

**Prometheus / Grafana 指标告警 · Loki 日志 · OpenTelemetry / Phoenix 调用追踪**

| 工程问题 | 已实现的机制 |
|---|---|
| 任务变慢或卡住 | 记录任务、模型、工具与 RAG 耗时，拆分首事件与首字延迟，按 `trace_id` 定位具体调用 |
| 外部调用连续失败 | 对空响应、超时和断流分类处理；有限重试、指数退避、依赖级熔断与半开单探测 |
| 服务与检索异常 | 监控依赖就绪、检索降级、入库队列及主机资源，配置服务、任务与熔断告警 |
| 输入用量增长 | 按实际请求统计缓存与未缓存输入、推理用量和重试终局，用同题对照验证符号检索与上下文优化 |

[查看观测链路、排障路径与实现](docs/observability.md)

## 开发与交付

- **规格与源码定位**：按型号、版本取证，用 C 符号检索找到定义和引用。
- **检查反馈修复**：独立检查把真实错误返回模型，ADC 操作序列可缩减为可重放反例。
- **可撤回交付**：保存修改前内容；撤回前检查整轮文件，保护后续修改。

## 效果与验证

| 验证场景 | 结果 |
|---|---|
| 87 道开发题：Top-5 完整证据覆盖 | **77.0% → 98.9%** |
| 20 道预留题：Top-5 完整证据覆盖 | **19/20，95.0%** |
| FreeRTOS 源码定位对照 | **累计输入 −57.0%，未缓存输入 −41.5%** |

<details>
<summary>评测数据与方法</summary>

**检索与引用｜2026-10-19**

- 指定型号与版本的开发题：向量基线 67/87，混合检索与重排后 86/87。
- 同范围预留题 19/20；无范围检索另测 11/17。
- 回答引用由模型判题：20 道正证据题中 19 道完整支撑，6 道边界题另评。

**工程检查｜2026-10-23–25**

- 4 类固定任务、12 次运行；6 次依据失败反馈修复并通过最终主机复验，人工代码修复 0 次。
- 5 类人工注入 ADC 回归：固定检查检出 2 类，序列探索检出 5 类，反例可重放。

**符号检索｜2026-10-26**

在同一 FreeRTOS 源码定位任务中，原始无符号工具与优化后符号工具各运行一次：累计输入 54,375 → 23,379，减少 57.0%；未缓存输入 16,103 → 9,427，减少 41.5%。

</details>

## 阅读与运行

[看系统原理](docs/architecture.md) · [安装与验证](docs/development.md) · [运行观测与排障](docs/observability.md)

完成环境与知识库配置后，在仓库根目录运行 `npm run dev`，打开 `http://127.0.0.1:5174`。

**技术栈**：Python / FastAPI · Vue / TypeScript · PostgreSQL / Milvus · Tree-sitter · OpenTelemetry

本地单用户工作台，工程工具沿用当前用户权限。[MIT License](LICENSE)
