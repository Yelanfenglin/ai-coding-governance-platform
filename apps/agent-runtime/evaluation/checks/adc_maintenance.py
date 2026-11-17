"""Extend the existing ADC host oracle with idle/ready/null-output lifecycle checks."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from evaluation.checks.adc import ADC_TEST, build_checker  # noqa: E402

LIFECYCLE = r'''
 /* Check paths absent from the original fixed sampling loop. */
 Demo_Adc0_Poll();
 ok = ok && expect_adc("ADC.Idle.no_result", Demo_Adc0_Read(&value), 0)
         && expect_adc("ADC.Idle.output_unchanged", value, 0xBEEF);
 ok = ok && expect_adc("ADC.Lifecycle.start", Demo_Adc0_Start(), 1)
         && expect_adc("ADC.Lifecycle.busy_rejected", Demo_Adc0_Start(), 0);
 AD = 0x123; ADS = 0; Demo_Adc0_Poll();
 ok = ok && expect_adc("ADC.Ready.restart_rejected", Demo_Adc0_Start(), 0)
         && expect_adc("ADC.Ready.null_not_consumed", Demo_Adc0_Read(0), 0)
         && expect_adc("ADC.Ready.read_after_null", Demo_Adc0_Read(&value), 1)
         && expect_adc("ADC.Ready.sample_after_null", value, 0x123);
 value = 0xBEEF;
 ok = ok && expect_adc("ADC.Lifecycle.consumed", Demo_Adc0_Read(&value), 0)
         && expect_adc("ADC.Lifecycle.output_unchanged", value, 0xBEEF);
 Demo_Adc0_Init();
 value = 0xBEEF;
'''


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    marker = " if (mode == 4) {"
    if ADC_TEST.count(marker) != 1:
        raise ValueError("ADC oracle insertion point changed")
    oracle = build_checker(adc_test=ADC_TEST.replace(marker, LIFECYCLE + marker, 1))
    return oracle(workspace=args.workspace, seed=args.seed, out=args.out,
                  duty_register=60, compiler=os.environ.get("CC", "gcc"))


if __name__ == "__main__":
    raise SystemExit(main())
