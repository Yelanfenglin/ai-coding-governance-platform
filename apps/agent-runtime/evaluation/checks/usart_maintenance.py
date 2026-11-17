"""Reuse delivered C checks and compare the USART manifest with measured baud."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from evaluation.checks.firmware import main as firmware_check  # noqa: E402


def check(workspace: Path, seed: Path, out: Path, baudrate: int) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    with contextlib.redirect_stdout(io.StringIO()):
        code = firmware_check(workspace=workspace, seed=seed, out=out / "host",
                              duty_register=60, baudrate=baudrate,
                              compiler=os.environ.get("CC", "gcc"))
    host = json.loads((out / "host/independent_checks.json").read_text(encoding="utf-8"))
    checks = [{"id": "delivered_C_and_old_business", "passed": code == 0,
               "failures": host["failures"]}]
    if code == 0:
        measured = json.loads(host["checks"]["configuration_and_old_behavior"]["stdout"])["baud"]
        state = json.loads((workspace / "demo-project.json").read_text(encoding="utf-8"))
        module = next(item for item in state["modules"] if item["id"] == "usart0")
        target = module.get("parameters", {}).get("baudrate")
        actual = module.get("actual", {}).get("baudrate_bps")
        valid = (isinstance(actual, (int, float)) and not isinstance(actual, bool)
                 and math.isfinite(actual) and abs(actual - measured) <= 1)
        checks.extend([
            {"id": "manifest_target_baud", "passed": target == baudrate,
             "expected": baudrate, "actual": target},
            {"id": "manifest_measured_baud", "passed": valid,
             "measured": measured, "actual": actual, "tolerance_bps": 1},
        ])
    report = {"passed": all(row["passed"] for row in checks), "checks": checks,
              "validation_layer": "delivered_main_ISR_UART_PWM_TC1_host_model",
              "vendor_compile": "not_run", "hardware": "not_run"}
    (out / "maintenance_checks.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--baudrate", type=int, required=True)
    args = parser.parse_args()
    report = check(args.workspace.resolve(), args.seed.resolve(), args.out.resolve(), args.baudrate)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
