"""Disposable kind cluster and diagnostics shared by the Kubernetes checks."""

from __future__ import annotations

import base64
import contextlib
import json
import re
import secrets
import shlex
import shutil
import subprocess
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAMESPACE = "embedded-control-lab"
KEDA_IMAGES = ("ghcr.io/kedacore/keda:2.21.0", "ghcr.io/kedacore/keda-metrics-apiserver:2.21.0")


def pod_ready(pod: dict) -> bool:
    return not pod["metadata"].get("deletionTimestamp") and any(
        row["type"] == "Ready" and row["status"] == "True"
        for row in pod.get("status", {}).get("conditions", [])
    )


class Harness:
    def __init__(self, args):
        self.args = args
        self.output = args.output.resolve()
        self.output.mkdir(parents=True, exist_ok=False)
        self.private = self.output / "private"
        self.logs = self.output / "logs"
        self.diagnostics = self.output / "diagnostics"
        for path in (self.private, self.logs, self.diagnostics):
            path.mkdir()
        self.cluster = "embedded-ci-" + uuid.uuid4().hex[:10]
        self.image = "embedded-control-k8s:" + self.cluster
        self.kubeconfig = self.private / "kubeconfig"
        self.credentials = {"email": "ci@example.local", "password": secrets.token_hex(24)}
        self.redactions = [self.credentials["password"]]
        self.created = False
        (self.output / "cluster-name").write_text(self.cluster, encoding="utf-8")

    def redact(self, value: str) -> str:
        for secret in sorted(set(self.redactions), key=len, reverse=True):
            value = value.replace(secret, "[REDACTED]")
            value = value.replace(base64.b64encode(secret.encode()).decode(), "[REDACTED]")
        return value

    def save(self, name: str, value) -> None:
        text = json.dumps(value, ensure_ascii=False, indent=2)
        (self.output / name).write_text(self.redact(text), encoding="utf-8")

    def run(self, argv, *, stdin=None, timeout=120, check=True):
        argv = [str(part) for part in argv]
        result = subprocess.run(
            argv,
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=ROOT,
        )
        with (self.logs / "commands.log").open("a", encoding="utf-8") as stream:
            stream.write(
                self.redact(
                    f"$ {shlex.join(argv)}\nexit={result.returncode}\n"
                    + result.stdout
                    + result.stderr
                    + "\n"
                )
            )
        if check and result.returncode:
            raise RuntimeError(
                self.redact(
                    f"Command failed ({result.returncode}): {shlex.join(argv)}\n"
                    + (result.stderr or result.stdout)[-2500:]
                )
            )
        return result

    def kube(self, *argv, namespace=NAMESPACE, **kwargs) -> str:
        return self.run(
            [self.args.kubectl, "--kubeconfig", self.kubeconfig, "-n", namespace, *argv],
            **kwargs,
        ).stdout.strip()

    def sql(self, statement: str) -> str:
        return self.kube(
            "exec",
            "-i",
            "postgres-0",
            "--",
            "psql",
            "-U",
            "control_owner",
            "-d",
            "control_lab",
            "-At",
            "-v",
            "ON_ERROR_STOP=1",
            stdin=statement,
        )

    def apply(self, resource) -> None:
        if isinstance(resource, Path):
            text = resource.read_text(encoding="utf-8").replace(
                "embedded-control-k8s:local", self.image
            )
        else:
            text = json.dumps(resource)
        self.kube("apply", "-f", "-", stdin=text)

    def secret(self, name, values):
        self.redactions.extend(values.values())
        self.apply(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "type": "Opaque",
                "metadata": {"name": name, "namespace": NAMESPACE},
                "stringData": values,
            }
        )

    def pods(self, app: str) -> list[dict]:
        return json.loads(self.kube("get", "pods", "-l", "app=" + app, "-o", "json"))["items"]

    def rollout(self, resource: str, *, namespace=NAMESPACE) -> None:
        self.kube("rollout", "status", resource, "--timeout=180s", namespace=namespace, timeout=200)

    @contextlib.contextmanager
    def forward(self, resource: str, port: int, label: str):
        path = self.logs / ("forward-" + label + ".log")
        with path.open("w", encoding="utf-8") as stream:
            process = subprocess.Popen(
                [
                    self.args.kubectl,
                    "--kubeconfig",
                    str(self.kubeconfig),
                    "-n",
                    NAMESPACE,
                    "port-forward",
                    resource,
                    f":{port}",
                    "--address=127.0.0.1",
                ],
                stdout=stream,
                stderr=subprocess.STDOUT,
            )
            try:
                end = time.monotonic() + 20
                while time.monotonic() < end:
                    match = re.search(
                        r"Forwarding from 127\.0\.0\.1:(\d+)", path.read_text(encoding="utf-8")
                    )
                    if match:
                        yield "http://127.0.0.1:" + match.group(1)
                        return
                    if process.poll() is not None:
                        raise RuntimeError("port-forward failed: " + label)
                    time.sleep(0.1)
                raise TimeoutError("port-forward: " + label)
            finally:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=10)

    def prepare(self) -> dict:
        context = self.private / "build"
        context.mkdir()
        source = ROOT / "apps/control-api"
        for name in ("Dockerfile", "pyproject.toml", "alembic.ini"):
            shutil.copy2(source / name, context / name)
        for name in ("app", "alembic"):
            shutil.copytree(
                source / name, context / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
            )
        self.run(["docker", "build", "-t", self.image, context], timeout=600)
        images = ["postgres:17-alpine", "redis:7-alpine", "apache/kafka:4.4.0", *KEDA_IMAGES]
        for image in images:
            if self.run(["docker", "image", "inspect", image], check=False).returncode:
                self.run(["docker", "pull", image], timeout=300)
        self.created = True
        self.run(
            [
                self.args.kind,
                "create",
                "cluster",
                "--name",
                self.cluster,
                "--image",
                "kindest/node:v1.37.0",
                "--kubeconfig",
                self.kubeconfig,
                "--wait",
                "120s",
                "--retain",
            ],
            timeout=240,
        )
        archive = self.private / "images.tar"
        self.run(
            [
                "docker",
                "image",
                "save",
                "--platform",
                "linux/amd64",
                "--output",
                archive,
                self.image,
                *images,
            ],
            timeout=240,
        )
        self.run(
            [self.args.kind, "load", "image-archive", archive, "--name", self.cluster], timeout=240
        )
        self.apply(ROOT / "infra/k8s/namespace.yaml")
        db_password, app_password = secrets.token_hex(24), secrets.token_hex(24)
        self.redactions.extend((db_password, app_password))
        self.secret(
            "control-db-admin",
            {
                "POSTGRES_PASSWORD": db_password,
                "CONTROL_DATABASE_URL": f"postgresql+psycopg://control_owner:{db_password}@postgres:5432/control_lab",
            },
        )
        api_secret = {
            "CONTROL_APP_DATABASE_URL": f"postgresql+psycopg://control_api_app:{app_password}@postgres:5432/control_lab",
            "CONTROL_PROMPT_KEY": secrets.token_urlsafe(32),
        }
        self.secret("control-api-secrets", api_secret)
        self.secret(
            "control-bootstrap",
            {
                "CONTROL_BOOTSTRAP_EMAIL": self.credentials["email"],
                "CONTROL_BOOTSTRAP_PASSWORD": self.credentials["password"],
            },
        )
        self.apply(
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "control-schema", "namespace": NAMESPACE},
                "data": {
                    path.name: path.read_text(encoding="utf-8")
                    for path in (ROOT / "infra/control").glob("schema*.sql")
                },
            }
        )
        for name, resource in (("postgres", "statefulset/postgres"), ("redis", "deployment/redis")):
            self.apply(ROOT / f"infra/k8s/{name}.yaml")
            self.rollout(resource)
        for name in ("migrate", "bootstrap"):
            self.apply(ROOT / f"infra/k8s/{name}.yaml")
            self.kube(
                "wait",
                "--for=condition=complete",
                "job/control-" + name,
                "--timeout=180s",
                timeout=200,
            )
        api_secret["CONTROL_EXPECTED_INCARNATION"] = self.sql(
            "select incarnation_id from control.cluster_meta where id;"
        )
        self.secret("control-api-secrets", api_secret)
        self.apply(ROOT / "infra/k8s/control-api.yaml")
        self.rollout("deployment/control-api")
        self.apply(ROOT / "infra/k8s/workers.yaml")
        for name in ("reconcile-worker", "artifact-retention-worker"):
            self.rollout("deployment/" + name)
        self.sql("update control.cluster_meta set dispatch_enabled=true where id;")
        pods = [pod for pod in self.pods("control-api") if pod_ready(pod)]
        assert len(pods) == 2
        probe = 'import urllib.request; print(urllib.request.urlopen("http://control-api:8090/health/ready").read().decode())'
        health = json.loads(
            self.kube("exec", "deployment/control-api", "--", "python", "-c", probe)
        )
        assert health["ready"] and health["checks"]["dispatch_gate"]["allowed"]
        return {
            "api_ready_replicas": 2,
            "service_dns_ready": True,
            "migration": self.sql("select version_num from public.alembic_version;"),
            "maintenance_workers_ready": 2,
        }

    def prepare_kafka(self) -> None:
        relay_password, stats_password = secrets.token_hex(24), secrets.token_hex(24)
        self.redactions.extend((relay_password, stats_password))
        self.sql(
            f"alter role control_relay password '{relay_password}';\n"
            f"alter role kafka_stats password '{stats_password}';"
        )
        self.secret(
            "kafka-workers",
            {
                "CONTROL_KAFKA_RELAY_DATABASE_URL": f"postgresql+psycopg://control_relay:{relay_password}@postgres:5432/control_lab",
                "CONTROL_KAFKA_STATS_DATABASE_URL": f"postgresql+psycopg://kafka_stats:{stats_password}@postgres:5432/control_lab",
            },
        )
        self.apply(ROOT / "infra/k8s/kafka/kafka.yaml")
        self.rollout("statefulset/kafka")
        self.apply(
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "kafka-topics", "namespace": NAMESPACE},
                "data": {"topics.sh": (ROOT / "infra/kafka/topics.sh").read_text(encoding="utf-8")},
            }
        )
        self.apply(ROOT / "infra/k8s/kafka/topic-init.yaml")
        self.kube(
            "wait",
            "--for=condition=complete",
            "job/kafka-topic-init",
            "--timeout=240s",
            timeout=260,
        )
        if self.args.keda_manifest:
            shutil.copy2(self.args.keda_manifest, self.private / "keda-2.21.0-core.yaml")
        self.run(
            [
                "pwsh",
                "-NoProfile",
                "-File",
                ROOT / "infra/k8s/kafka/install-keda.ps1",
                "-Kubeconfig",
                self.kubeconfig,
                "-StateDirectory",
                self.private,
            ],
            timeout=180,
        )
        for name in ("keda-operator", "keda-metrics-apiserver"):
            self.rollout("deployment/" + name, namespace="keda")
        self.kube(
            "wait",
            "--for=condition=Available",
            "apiservice/v1beta1.external.metrics.k8s.io",
            "--timeout=120s",
            timeout=140,
        )
        self.apply(ROOT / "infra/k8s/kafka/workers.yaml")
        for name in ("kafka-relay", "consumer-stats"):
            self.rollout("deployment/" + name)
        self.apply(ROOT / "infra/k8s/kafka/scaledobject.yaml")
        self.kube(
            "wait",
            "--for=condition=Ready",
            "scaledobject/ticket-stats",
            "--timeout=120s",
            timeout=140,
        )
        self.kube(
            "set",
            "env",
            "deployment/control-api",
            "CONTROL_KAFKA_EVENTS_ENABLED=true",
            "CONTROL_KAFKA_BOOTSTRAP_SERVERS=kafka:9092",
        )
        self.rollout("deployment/control-api")

    def collect_diagnostics(self) -> None:
        if not self.kubeconfig.exists():
            return
        result = self.run(
            [
                self.args.kubectl,
                "--kubeconfig",
                self.kubeconfig,
                "get",
                "pods",
                "--all-namespaces",
                "-o",
                "json",
            ],
            check=False,
            timeout=20,
        )
        (self.diagnostics / "pods.json").write_text(self.redact(result.stdout), encoding="utf-8")
        if result.returncode:
            return
        for namespace in (NAMESPACE, "keda"):
            for resource in ("events", "deployments,hpa,scaledobjects"):
                response = self.run(
                    [
                        self.args.kubectl,
                        "--kubeconfig",
                        self.kubeconfig,
                        "-n",
                        namespace,
                        "get",
                        resource,
                        "-o",
                        "json",
                    ],
                    check=False,
                    timeout=20,
                )
                name = namespace + "-" + resource.replace(",", "-") + ".json"
                (self.diagnostics / name).write_text(self.redact(response.stdout), encoding="utf-8")
        for pod in json.loads(result.stdout)["items"]:
            namespace = pod["metadata"]["namespace"]
            if namespace not in (NAMESPACE, "keda"):
                continue
            name = pod["metadata"]["name"]
            for previous in (False, True):
                response = self.run(
                    [
                        self.args.kubectl,
                        "--kubeconfig",
                        self.kubeconfig,
                        "-n",
                        namespace,
                        "logs",
                        name,
                        "--all-containers",
                        "--tail=300",
                        *(["--previous"] if previous else []),
                    ],
                    check=False,
                    timeout=20,
                )
                suffix = "-previous" if previous else ""
                (self.diagnostics / (name + suffix + ".log")).write_text(
                    self.redact(response.stdout + response.stderr), encoding="utf-8"
                )

    def cleanup(self) -> None:
        if self.created:
            self.run(
                [
                    self.args.kind,
                    "delete",
                    "cluster",
                    "--name",
                    self.cluster,
                    "--kubeconfig",
                    self.kubeconfig,
                ],
                timeout=120,
            )


def parse_watch(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    decoder = json.JSONDecoder()
    events = []
    while text.strip():
        value, end = decoder.raw_decode(text.lstrip())
        events.append(value)
        text = text.lstrip()[end:]
    return events
