# 嵌入式编程助手与任务治理平台

**面向 MCU 模块开发和芯片迁移，将后端任务治理与本地 Agent 执行连接起来。**

团队在管理台创建、审批和派发工单；设备 daemon 在宿主工作区复用 Agent 执行循环，查规格、定位源码、修改工程并运行检查，再回传事件与 Diff。工程工具使用当前用户权限，模型凭据由宿主管理。

## 一次交付 · 修复温度寄存器解码

2026-11-26 的隔离工单使用 `deepseek-flash` 修复一段合成的 16 位补码解码代码。`0xFFF8` 原先解为 `4095.5 °C`，修复后得到 `−0.5 °C`。

1. **审批派工**。批准前派工被拒绝，批准后由绑定工作区的设备领取。
2. **检查与修复**。Agent 先调用宿主检查，读取失败输出，修改 `temperature.py` 后重新检查。
3. **交付复验**。宿主在最终版本运行两项单测，全部通过。服务端将工单置为 `COMPLETED`，SSE 回放与已保存事件一致，下载的 Diff 通过哈希校验。

![同一工单的关键事件、失败检查和交付 Diff](docs/images/control-delivery.png)

[用受控 runner 复现同一流程，无需模型 API Key](docs/development.md#隔离环境复现完整交付)

![系统架构](docs/images/architecture.svg)

## 当前能力

| 模块 | 已实现的行为 |
|---|---|
| 团队与权限 | 会话登录、CSRF、团队 RBAC；核心业务表使用 PostgreSQL FORCE RLS，其余团队数据显式过滤 |
| 工单与派工 | 项目、会话、加密 Prompt、审批门禁、attempt/epoch、设备签名握手、工作区互斥与租约 |
| 执行与交付 | daemon 复用 `cli.run_once`；本地 journal/outbox、事件幂等、SSE 时间线、Diff 工件与保留期清理 |
| 知识检索 | API key 绑定团队、文档范围过滤、型号/版本检索、原文展开、可选重排；模型网关支持 token 配额与调用记录 |
| Git 自动化 | GitHub/Gitea PR webhook 验签、delivery 去重、规则匹配，生成待审批工单 |

[系统架构与任务时序](docs/architecture.md) · [Control API](apps/control-api/README.md) · [RAG API](apps/rag-api/README.md)

## 运行与验证

按[运行指南](docs/development.md)配置 Python 虚拟环境、模型与知识库，再启动后端、管理台和设备 daemon。管理台入口为 `/control/login`，原本地工作台保留在 `/`。

```powershell
$env:PYTHONNOUSERSITE='1'
& apps/rag-api/.venv/Scripts/python.exe scripts/verify_all.py
& apps/rag-api/.venv/Scripts/python.exe scripts/verify_all.py --with-e2e
```

基础检查包含三端 pytest、Ruff、协议/Compose 与 SQL 守卫；`--with-e2e` 追加真实服务验证脚本。脚本执行会创建临时测试数据并操作派工门禁，应使用独立验证环境。宿主 C 行为测试需要可用的 GCC，检索评测需要对应语料和索引。

## 部署说明

- 租约、过期 offer 和工件的自动清理由对应 Worker 执行；只启动 API 不会启动这些后台任务。
- RAG 的团队身份由其 API key 确定，设备端需要配置对应团队 key；控制面的登录会话不会自动成为 RAG 凭据。Redis 不可用时配额退回单进程计数。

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
- **完成前验收**：最终工程检查失败会回到原执行循环修复，默认最多1轮，可用 `--completion-repairs 0` 关闭修复续跑。可选的 `--delivery-review` 或 `AGENT_DELIVERY_REVIEW=true` 区分规格、工程、执行结果与前提，核对原文并程序复算数值；审核器的格式/引用错误由审核器限次更正，仍无法核实则独立记录，不占工程修复轮次。额外审核共用原任务模型、步数和时间预算，采用上游默认输出空间，默认关闭。厂商编译与板卡验证分别记录。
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

源码入口：`apps/control-api/` 为控制面，`apps/agent-runtime/` 为执行端，`apps/rag-api/` 为知识服务，`apps/web-next/` 为前端。

**技术栈**：Python / FastAPI · Vue / TypeScript · PostgreSQL / Milvus · Tree-sitter · OpenTelemetry

源码与示例配置公开；原始规格书、凭据、会话、运行记录和验收产物不随仓库发布。[MIT License](LICENSE)
