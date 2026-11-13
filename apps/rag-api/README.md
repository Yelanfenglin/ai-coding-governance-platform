
## A1a 模型网关与 Redis 配额

- 治理层在 `app/model_ai/gateway.py`：token 配额、调用记录、失败分类；不重写 provider。
- `RAG_LLM_TOKEN_QUOTA=0` 表示不限制（默认，行为与旧版一致）。
- `RAG_LLM_QUOTA_BACKEND=redis` 用 `RAG_REDIS_URL` 做多副本共享窗口；`memory` 为单实例计数。
- Redis 运行期不可用会自动回退 memory（warning 日志），不阻断主链路。
- compose 内置 `redis` 服务；宿主机验收：`python scripts/verify_a1a_redis.py`。
