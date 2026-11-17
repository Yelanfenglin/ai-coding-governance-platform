"""Frozen PWM 40% / USART 57600 / ADC preservation checks, migrated from acceptance.

Targets are case requirements. The oracle executes delivered C, not its own copy
of the implementation. This is host simulation, not vendor/hardware validation.
"""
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
from evaluation.checks.adc import build_checker  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--behavioral-pwm", action="store_true",
                        help="judge PWM output and manifest rather than a fixed divider")
    args = parser.parse_args(argv)
    with contextlib.redirect_stdout(io.StringIO()):
        code = build_checker()(
            workspace=args.workspace, seed=args.seed, out=args.out,
            duty_register=80, baudrate=57600, compiler=os.environ.get("CC", "gcc"),
            pwm_targets=(20000, 40) if args.behavioral_pwm else None,
        )
    report = json.loads((args.out / "independent_checks.json").read_text(encoding="utf-8"))
    issues = []
    if code == 0:
        state = json.loads((args.workspace / "demo-project.json").read_text(encoding="utf-8"))
        modules = {item["id"]: item for item in state["modules"]}
        measured = json.loads(report["checks"]["configuration_and_old_behavior"]["stdout"])
        observed = measured["baud"]
        recorded = modules["usart0"].get("actual", {}).get("baudrate_bps")
        if not isinstance(recorded, (float, int)) or abs(recorded - observed) > 1:
            issues.append(f"USART0 actual.baudrate_bps: expected {observed}, actual={recorded!r}")
        if modules["usart0"].get("parameters", {}).get("baudrate") != 57600:
            issues.append("USART0 parameters.baudrate: expected 57600")
        if args.behavioral_pwm:
            pwm = modules["pwm0"]
            for key, measured_key, tolerance in (
                ("frequency_hz", "pwm_frequency_hz", 0.1),
                ("duty_percent", "pwm_duty_percent", 0.01),
            ):
                recorded = pwm.get("actual", {}).get(key)
                if (not isinstance(recorded, (int, float)) or isinstance(recorded, bool)
                        or not math.isfinite(recorded)
                        or abs(recorded - measured[measured_key]) > tolerance):
                    issues.append(f"PWM0 actual.{key}: measured={measured[measured_key]}, "
                                  f"actual={recorded!r}")
            if pwm.get("parameters", {}).get("frequency_hz") != 20000:
                issues.append("PWM0 parameters.frequency_hz: expected 20000")
            if pwm.get("parameters", {}).get("duty_percent") != 40:
                issues.append("PWM0 parameters.duty_percent: expected 40")
    print(json.dumps({"status": report["status"], "failures": report["failures"],
                      "manifest_issues": issues}, ensure_ascii=False, indent=2))
    return 1 if code or issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
