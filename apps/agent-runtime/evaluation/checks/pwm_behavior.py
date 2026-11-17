"""Judge PWM output from executed register values, accepting equivalent dividers."""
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--frequency-hz", type=float, default=20000)
    parser.add_argument("--duty-percent", type=float, default=40)
    args = parser.parse_args()
    with contextlib.redirect_stdout(io.StringIO()):
        code = firmware_check(
            workspace=args.workspace, seed=args.seed, out=args.out, duty_register=80,
            compiler=os.environ.get("CC", "gcc"),
            pwm_targets=(args.frequency_hz, args.duty_percent),
        )
    report = json.loads((args.out / "independent_checks.json").read_text(encoding="utf-8"))
    issues = []
    if code == 0:
        measured = json.loads(report["checks"]["configuration_and_old_behavior"]["stdout"])
        manifest = json.loads((args.workspace / "demo-project.json").read_text(encoding="utf-8"))
        pwm = next(item for item in manifest["modules"] if item["id"] == "pwm0")
        for key, actual_key, tolerance in (
            ("pwm_frequency_hz", "frequency_hz", 0.1),
            ("pwm_duty_percent", "duty_percent", 0.01),
        ):
            recorded = pwm["actual"].get(actual_key)
            if (not isinstance(recorded, (int, float)) or isinstance(recorded, bool)
                    or not math.isfinite(recorded)
                    or abs(recorded - measured[key]) > tolerance):
                issues.append(f"manifest {actual_key}: measured={measured[key]}, actual={recorded}")
    print(json.dumps({"passed": code == 0 and not issues, "failures": report["failures"],
                      "manifest_issues": issues, "validation_layer": "executed_host_pwm_behavior"},
                     ensure_ascii=False, indent=2))
    return 1 if code or issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
