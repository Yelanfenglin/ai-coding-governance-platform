"""KEDA scaling checks against the real ticket/outbox/consumer path."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import time
import uuid

import httpx
from k8s_harness import Harness, pod_ready

GROUP = "lab-ticket-stats-v1"
TICKETS = 600
REDELIVER = """import asyncio,json,sys
from aiokafka import AIOKafkaProducer
from app.kafka.contracts import canonical_json
async def main():
    rows=json.load(sys.stdin)
    producer=AIOKafkaProducer(bootstrap_servers="kafka:9092",enable_idempotence=True)
    await producer.start()
    try:
        for envelope in rows:
            await producer.send_and_wait("lab.ticket-events.v1",
                value=canonical_json(envelope).encode("utf-8"),key=envelope["aggregate_id"].encode())
    finally:
        await producer.stop()
    print(json.dumps({"redelivered":len(rows)}))
asyncio.run(main())"""
SCRAPE = """import json,sys,urllib.request
result=[]
for target in json.load(sys.stdin):
    text=urllib.request.urlopen("http://"+target["ip"]+":9102/metrics",timeout=5).read().decode()
    result.append({"pod":target["pod"],"metrics":text})
print(json.dumps(result))"""


def snapshot(h: Harness) -> dict:
    data = json.loads(
        h.kube("get", "deployment/consumer-stats", "hpa/keda-hpa-ticket-stats", "-o", "json")
    )["items"]
    deployment = next(row for row in data if row["kind"] == "Deployment")
    targets = [
        {"pod": pod["metadata"]["name"], "ip": pod["status"]["podIP"]}
        for pod in h.pods("consumer-stats")
        if pod["status"].get("podIP") and pod_ready(pod)
    ]
    counters = []
    if targets:
        response = h.kube(
            "exec",
            "-i",
            "deployment/kafka-relay",
            "--",
            "python",
            "-c",
            SCRAPE,
            stdin=json.dumps(targets),
        )
        for target in json.loads(response):
            for line in target["metrics"].splitlines():
                if line.startswith("kafka_events_handled_total{"):
                    outcome = re.search(r'outcome="([^"]+)"', line).group(1)
                    counters.append(
                        {
                            "pod": target["pod"],
                            "outcome": outcome,
                            "value": float(line.rsplit(" ", 1)[1]),
                        }
                    )
    return {
        "at": time.time(),
        "replicas": deployment["spec"]["replicas"],
        "ready": deployment.get("status", {}).get("readyReplicas", 0),
        "hpa": next(
            row.get("status", {}) for row in data if row["kind"] == "HorizontalPodAutoscaler"
        ),
        "counters": counters,
    }


def lag(h: Harness) -> dict:
    code = (
        "import asyncio,json; from app.kafka.metrics import _group_lag; "
        f'print(json.dumps(asyncio.run(_group_lag("{GROUP}",'
        '["lab.ticket-events.v1","lab.ticket-events.stats.replay.v1"],"kafka:9092"))))'
    )
    return json.loads(h.kube("exec", "deployment/consumer-stats", "--", "python", "-c", code))


async def check_kafka(h: Harness) -> dict:
    timeline = []
    producer = None
    h.kube("set", "env", "deployment/consumer-stats", "CONTROL_KAFKA_CONSUMER_HANDLER_DELAY_MS=200")
    await asyncio.to_thread(h.rollout, "deployment/consumer-stats")
    try:
        with contextlib.ExitStack() as stack:
            base = stack.enter_context(h.forward("service/control-api", 8090, "kafka-api"))
            async with httpx.AsyncClient(base_url=base, timeout=30, trust_env=False) as http:

                async def api(method, path, body=None, expected=200):
                    response = await http.request(method, path, json=body)
                    assert response.status_code == expected, (
                        path,
                        response.status_code,
                        response.text[:400],
                    )
                    return response.json()

                login = await api("POST", "/api/v1/auth/login", h.credentials)
                http.headers["X-CSRF-Token"] = login["csrf_token"]
                team = str(uuid.UUID((await api("GET", "/api/v1/auth/me"))["teams"][0]["id"]))
                prefix = "/api/v1/teams/" + team
                project = str(
                    uuid.UUID(
                        (
                            await api(
                                "POST",
                                prefix + "/projects",
                                {
                                    "slug": "scale-" + uuid.uuid4().hex[:10],
                                    "name": "CI backlog",
                                },
                                201,
                            )
                        )["id"]
                    )
                )
                conversation = (
                    await api(
                        "POST",
                        prefix + f"/projects/{project}/conversations",
                        {"title": "Scale and drain"},
                        201,
                    )
                )["id"]
                before_stats = int(
                    h.sql(
                        f"select coalesce(sum(event_count),0) from "
                        f"control_lab.ticket_event_stats where team_id='{team}'"
                    )
                )

                def state():
                    return json.loads(
                        h.sql(f"""with source as (
select d.event_id from control.domain_events d join control.tickets t on t.id=d.aggregate_id
where t.project_id='{project}')
select json_build_object(
'source',(select count(*) from source),
'processed',(select count(*) from source s join control.processed_events p using(event_id)
             where p.consumer_id='{GROUP}'),
'outbox_done',(select count(*) from source s join control.outbox_events o using(event_id)
               where o.state='done'),
'stats_delta',(select coalesce(sum(event_count),0)-{before_stats}
               from control_lab.ticket_event_stats where team_id='{team}'),
'dead',(select count(*) from source s join control_lab.consumer_dead_letters d using(event_id)
        where d.consumer_id='{GROUP}'))""")
                    )

                async def produce():
                    semaphore = asyncio.Semaphore(4)

                    async def create(index):
                        label = f"CI scale fixture {index}"
                        async with semaphore:
                            return await api(
                                "POST",
                                prefix + f"/projects/{project}/tickets",
                                {
                                    "conversation_id": conversation,
                                    "idempotency_key": uuid.uuid4().hex,
                                    "request_hash": hashlib.sha256(label.encode()).hexdigest(),
                                    "policy_version": "k8s-ci",
                                    "prompt": label,
                                },
                                201,
                            )

                    return await asyncio.gather(*(create(index) for index in range(TICKETS)))

                baseline = await asyncio.to_thread(snapshot, h)
                assert baseline["replicas"] == baseline["ready"] == 1
                timeline.append(baseline)
                producer = asyncio.create_task(produce())
                injected = False
                three_working = False
                end = time.monotonic() + 240
                while time.monotonic() < end:
                    observed = await asyncio.to_thread(snapshot, h)
                    observed["db"] = await asyncio.to_thread(state)
                    timeline.append(observed)
                    h.save("logs/keda-timeline.json", timeline)
                    if producer.done():
                        assert len(producer.result()) == TICKETS
                    if observed["ready"] == 3:
                        applied = [
                            row
                            for row in observed["counters"]
                            if row["outcome"] == "applied" and row["value"] > 0
                        ]
                        three_working = three_working or len(applied) == 3
                        if not injected and observed["db"]["processed"] >= 20:
                            payloads = await asyncio.to_thread(
                                h.sql,
                                f"""select json_agg(payload) from (
select d.payload from control.domain_events d join control.tickets t on t.id=d.aggregate_id
join control.processed_events p using(event_id)
where t.project_id='{project}' and p.consumer_id='{GROUP}' order by d.id limit 20) q""",
                            )
                            assert len(json.loads(payloads)) == 20
                            sent = await asyncio.to_thread(
                                h.kube,
                                "exec",
                                "-i",
                                "deployment/consumer-stats",
                                "--",
                                "python",
                                "-c",
                                REDELIVER,
                                stdin=payloads,
                            )
                            assert json.loads(sent)["redelivered"] == 20
                            injected = True
                            print(
                                "[KEDA] Three ready consumers; redelivered 20 known events.",
                                flush=True,
                            )
                    duplicates = sum(
                        row["value"]
                        for row in observed["counters"]
                        if row["outcome"] == "duplicate"
                    )
                    expected = {
                        "source": TICKETS,
                        "processed": TICKETS,
                        "outbox_done": TICKETS,
                        "stats_delta": TICKETS,
                        "dead": 0,
                    }
                    if (
                        producer.done()
                        and observed["db"] == expected
                        and three_working
                        and injected
                        and duplicates >= 20
                    ):
                        drained_lag = await asyncio.to_thread(lag, h)
                        if drained_lag["total"] == 0:
                            drained = observed
                            break
                    await asyncio.sleep(2)
                else:
                    raise TimeoutError("KEDA did not scale and drain the complete backlog")
                print(
                    "[KEDA] 600/600 applied, duplicate effects 0, lag 0; waiting for scale-down.",
                    flush=True,
                )
                end = time.monotonic() + 150
                while time.monotonic() < end:
                    observed = await asyncio.to_thread(snapshot, h)
                    timeline.append(observed)
                    h.save("logs/keda-timeline.json", timeline)
                    if observed["replicas"] == observed["ready"] == 1:
                        break
                    await asyncio.sleep(3)
                else:
                    raise TimeoutError("HPA did not scale back to one consumer")
                assert await asyncio.to_thread(state) == drained["db"]
                final_lag = await asyncio.to_thread(lag, h)
                assert final_lag["total"] == 0
                replica_changes = [
                    row["replicas"]
                    for index, row in enumerate(timeline)
                    if index == 0 or row["replicas"] != timeline[index - 1]["replicas"]
                ]
                return {
                    "tickets": TICKETS,
                    "redeliveries": 20,
                    "projection": drained["db"],
                    "three_consumers_worked": three_working,
                    "per_pod_counters": drained["counters"],
                    "replicas": replica_changes,
                    "final_lag": final_lag,
                    "handler_delay_ms": 200,
                    "model_calls": 0,
                }
    finally:
        if producer is not None and not producer.done():
            producer.cancel()
        if producer is not None:
            await asyncio.gather(producer, return_exceptions=True)
        h.kube(
            "set", "env", "deployment/consumer-stats", "CONTROL_KAFKA_CONSUMER_HANDLER_DELAY_MS=0"
        )
        await asyncio.to_thread(h.rollout, "deployment/consumer-stats")
