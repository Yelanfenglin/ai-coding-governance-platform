"""Create a disposable kind cluster and verify deployment, device delivery and KEDA.

Run with the Agent environment and PYTHONPATH=apps/agent-runtime. No model calls.
Private credentials and kubeconfig stay outside the CI artifact allowlist.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
import traceback
from pathlib import Path

from k8s_harness import ROOT, Harness


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", default="kind", help="kind executable")
    parser.add_argument("--kubectl", default="kubectl", help="kubectl executable")
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "output" / ("k8s-ci-" + time.strftime("%Y%m%d-%H%M%S")),
        help="new output directory; an existing directory is never overwritten",
    )
    parser.add_argument("--keda-manifest", type=Path, help="cached official 2.21.0 core manifest")
    args = parser.parse_args()
    os.environ["PYTHONNOUSERSITE"] = "1"
    h = Harness(args)
    report = {"cluster": h.cluster, "passed": False, "phases": {}, "model_calls": 0}
    try:
        from k8s_device_checks import check_device
        from k8s_kafka_checks import check_kafka

        print("[K8s] Building image and initializing isolated cluster " + h.cluster, flush=True)
        report["phases"]["deployment"] = h.prepare()
        h.save("report.json", report)
        print(
            "[PASS] Fresh schema, bootstrap, two API replicas, Redis and maintenance workers.",
            flush=True,
        )
        for mode in ("routing", "kill", "finish", "deadline"):
            print("[K8s] Device check: " + mode, flush=True)
            report["phases"][mode] = asyncio.run(check_device(h, mode))
            h.save("report.json", report)
            print("[PASS] Device check: " + mode, flush=True)
        h.sql("update control.cluster_meta set dispatch_enabled=false where id;")
        print("[K8s] Starting Kafka and KEDA.", flush=True)
        h.prepare_kafka()
        report["phases"]["autoscaling"] = asyncio.run(check_kafka(h))
        report["passed"] = True
        print(
            "[PASS] KEDA 1 -> 3 -> 1, complete projections and idempotent redelivery.", flush=True
        )
    except Exception as exc:  # noqa: BLE001 - preserve failure evidence before deleting the cluster
        report["error"] = h.redact(f"{type(exc).__name__}: {exc}")
        (h.logs / "failure.log").write_text(h.redact(traceback.format_exc()), encoding="utf-8")
        print("[FAIL] " + report["error"], file=sys.stderr, flush=True)
    finally:
        try:
            h.collect_diagnostics()
        except Exception as exc:  # noqa: BLE001 - cleanup must also run when diagnostics fail
            report["diagnostics_error"] = h.redact(str(exc))
        try:
            h.cleanup()
            report["cluster_deleted"] = True
        except Exception as exc:  # noqa: BLE001 - the workflow also retries this exact cluster
            report.update(passed=False, cleanup_error=h.redact(str(exc)), cluster_deleted=False)
        h.save("report.json", report)
        print("Evidence: " + str(h.output), flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
