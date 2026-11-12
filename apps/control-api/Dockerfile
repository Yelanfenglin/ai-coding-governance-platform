FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /srv/control-api

COPY pyproject.toml ./
COPY app ./app
COPY alembic.ini ./
COPY alembic ./alembic
RUN pip install --no-cache-dir .

# DDL 来自仓库 infra/control/schema-a0a.sql，由 compose 只读挂载并通过
# CONTROL_SCHEMA_SQL 指给 Alembic；镜像内不复制第二份 DDL。
EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import json,sys,urllib.request; d=json.load(urllib.request.urlopen('http://127.0.0.1:8090/health/ready',timeout=3)); sys.exit(0 if d.get('ready') else 1)"

CMD ["python", "-m", "app.run"]
