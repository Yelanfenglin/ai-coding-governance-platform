
## A1a 模型网关与 Redis 配额

- 治理层在 `app/model_ai/gateway.py`：token 配额、调用记录、失败分类；不重写 provider。
- `RAG_LLM_TOKEN_QUOTA=0` 表示不限制（默认，行为与旧版一致）。
- `RAG_LLM_QUOTA_BACKEND=redis` 用 `RAG_REDIS_URL` 做多副本共享窗口；`memory` 为单实例计数。
- Redis 运行期不可用会自动回退 memory（warning 日志），不阻断主链路。
- compose 内置 `redis` 服务；宿主机验收：`python scripts/verify_a1a_redis.py`。

## A1a RAG ACL（按 team_id 隔离）

- 每条文档带 `team_id`（默认 `legacy`）；入库多部分表单可传 `team_id`。
- 检索先用 `repo.resolve_search_documents(SearchScope(team_id=...))` 在 Postgres 解析允许的 `document_ids`，Milvus 只在这些文档内搜索；跨团队不会进入向量检索，也不需要改 Milvus schema。
- `GET /search` 用 query 参数 `team_id`；`POST /query` 用请求体 `team_id`（默认 `legacy`）。
- 迁移：`0002_team_acl`（documents.team_id + 团队维度唯一约束/索引）。

## A1a RAG 身份绑定（API key → 团队）

- 数据端点使用 `require_api_scope`：无 key → 401；未知/已吊销 key → 401。
- 平台 key（`RAG_API_KEY`，服务间使用）可指定 team_id；团队 key 存在 `rag_api_keys`（只存 sha256），只能访问自己团队，越界 → 403。
- 迁移 `0003_api_keys`；团队 key 用 SQL/运维脚本插入 `key_hash`（sha256）与 `team_id`。
- 健康检查仍走 `require_api_key`（不暴露数据，便于探针）。
