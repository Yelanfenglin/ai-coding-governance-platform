FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple

WORKDIR /app

COPY pyproject.toml ./
COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app
RUN pip install --no-cache-dir ".[observability]"

EXPOSE 8080

# /api/rag/health 走 require_api_key；配置 RAG_API_KEY 后探测必须携带同一把 key，
# 否则健康检查恒为 401，容器永远 unhealthy、依赖链永远起不来。
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import json,os,sys,urllib.request; key=os.environ.get('RAG_API_KEY',''); req=urllib.request.Request('http://127.0.0.1:8080/api/rag/health',headers={'X-API-Key':key} if key else {}); d=json.load(urllib.request.urlopen(req,timeout=3)); sys.exit(0 if d.get('ready') else 1)"

# app.main 暴露的是 app = create_app()；不存在 application 这个属性。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
