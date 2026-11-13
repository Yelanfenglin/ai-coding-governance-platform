FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /srv/control-api

# 依赖层单独缓存：只有 pyproject.toml 变化才重装依赖。
# 之前把 COPY app 放前面，任何代码改动都会让 pip install 整层失效。
COPY pyproject.toml ./
RUN python -c "import tomllib, subprocess, sys; \
deps = tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']; \
subprocess.check_call([sys.executable, '-m', 'pip', 'install', '--no-cache-dir', *deps])"

COPY app ./app
COPY alembic.ini ./
COPY alembic ./alembic

# 不再执行 `pip install --no-deps .`：
#   1) 它会触发 build isolation 去下载 setuptools，是构建卡住的主因；
#   2) 它会把 app 复制进 site-packages，与 /srv/control-api/app 形成两份代码，
#      曾出现「镜像里缺新模块、运行容器却被 docker cp 改过」的不可复现交付。
# WORKDIR 就是源码根，CMD 的 `python -m app.run` 直接可用。
# 构建期强制导入关键模块：任何文件漏进镜像都会在 build 阶段直接失败。
RUN python -m compileall -q app && \
    python -c "import app.main, app.artifact_store, app.artifact_retention, app.routes.artifacts; print('control-api modules ok')"

# DDL 来自仓库 infra/control/schema-a0a.sql，由 compose 只读挂载并通过
# CONTROL_SCHEMA_SQL 指给 Alembic；镜像内不复制第二份 DDL。
EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import json,sys,urllib.request; d=json.load(urllib.request.urlopen('http://127.0.0.1:8090/health/ready',timeout=3)); sys.exit(0 if d.get('ready') else 1)"

CMD ["python", "-m", "app.run"]
