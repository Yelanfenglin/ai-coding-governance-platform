"""Run delivered clock/hourglass C through the supplied software BSP and main."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.demos.firmware import code_mask  # noqa: E402

SEED = Path(__file__).resolve().parents[1] / "fixtures/clock_bsp"
PROTECTED = ("bsp.c", "bsp.h", "board.json", "main.c", "application.h")

HARNESS = r'''
#include "bsp.h"
#include <stdio.h>
#include <stdlib.h>
#include <setjmp.h>
int firmware_main(void);
static FILE *trace;
static jmp_buf end;
static int expected_time=-1, expected_icons=-1, expected_buzzer=-1;
static int expected_upper=-1, expected_lower=-1, matrix_mode, step, status=1;
static int count_bits(int begin, int finish) {
    int n=0, row, bit;
    for(row=begin;row<finish;row++) for(bit=0;bit<8;bit++)
        n+=(bsp_model.matrix[row]>>bit)&1;
    return n;
}
static void eq(const char *name, int actual, int expected) {
    if(expected>=0 && actual!=expected) {
        fprintf(stderr,"step %d %s: expected=%d actual=%d\n",step,name,expected,actual);
        longjmp(end,1);
    }
}
static void observe(void) {
    int i;
    if(expected_time>=0) {
        for(i=0;i<4;i++) if(bsp_model.digits[i]>9) {
            fprintf(stderr,"non-decimal display digit\n"); longjmp(end,1);
        }
        eq("HHMM",bsp_model.digits[0]*1000+bsp_model.digits[1]*100+
                  bsp_model.digits[2]*10+bsp_model.digits[3],expected_time);
    }
    eq("icons",bsp_model.icons,expected_icons);
    eq("buzzer",bsp_model.buzzer,expected_buzzer);
    if(matrix_mode) {
        eq("sand.conservation",count_bits(0,8),16);
        eq("sand.upper",count_bits(0,4),expected_upper);
        eq("sand.lower",count_bits(4,8),expected_lower);
    }
}
void oracle_service(void) {
    unsigned long delta;
    int keys, orientation;
    observe();
    if(fscanf(trace,"%lu %d %d %d %d %d %d %d",&delta,&keys,&orientation,
              &expected_time,&expected_icons,&expected_buzzer,
              &expected_upper,&expected_lower)!=8) {
        status=0; longjmp(end,1);
    }
    step++;
    bsp_model.now_ms+=(uint32_t)delta;
    bsp_model.keys=(uint8_t)keys;
    bsp_model.orientation=(uint8_t)orientation;
    BSP_Service();
}
int main(int argc, char **argv) {
    if(argc!=3 || !(trace=fopen(argv[1],"r"))) return 2;
    matrix_mode=atoi(argv[2]);
    if(setjmp(end)==0) {
        firmware_main();
        fprintf(stderr,"firmware returned before completing the input trace\n");
    }
    fclose(trace);
    if(!status) printf("%d input steps passed through delivered main and application\n",step);
    return status;
}
'''


class Trace:
    def __init__(self):
        self.rows = []
        self.keys = self.orientation = 0

    def add(self, ms=0, *, keys=None, orientation=None, hhmm=-1, icons=-1,
            buzzer=-1, upper=-1, lower=-1):
        if keys is not None:
            self.keys = keys
        if orientation is not None:
            self.orientation = orientation
        self.rows.append((ms, self.keys, self.orientation, hhmm, icons, buzzer, upper, lower))

    def press(self, key, **expected):
        self.add(keys=key)
        self.add(21)
        self.add(keys=0)
        self.add(21, **expected)

    def orient(self, value, **expected):
        self.add(orientation=value)
        self.add(31, **expected)


def alarm_traces() -> dict[str, Trace]:
    startup = Trace()
    startup.add(hhmm=1200, icons=0, buzzer=0)
    startup.add(61000, hhmm=1201, icons=0, buzzer=0)

    midnight = Trace()
    midnight.press(1)
    for _ in range(11):
        midnight.press(2)
    midnight.press(1)
    for _ in range(59):
        midnight.press(2)
    midnight.press(4, hhmm=2359, icons=0)
    midnight.add(59000, hhmm=2359)
    midnight.add(1000, hhmm=0)

    hour_edit_wrap = Trace()
    hour_edit_wrap.press(1)
    for _ in range(12):
        hour_edit_wrap.press(2)
    hour_edit_wrap.add(hhmm=0, icons=1)

    keys = Trace()
    for _ in range(4):
        keys.add(keys=1)
        keys.add(5)
        keys.add(keys=0)
        keys.add(5, hhmm=1200, icons=0)
    keys.add(keys=1)
    keys.add(21, icons=1)
    keys.add(5000, icons=1)
    keys.add(keys=0)
    keys.add(21)
    keys.press(2, hhmm=1300, icons=1)
    keys.press(4, hhmm=1300, icons=0)

    alarm = Trace()
    alarm.press(4, icons=4)
    alarm.add(60000, hhmm=1201, icons=4, buzzer=1)
    alarm.add(1000, buzzer=1)
    alarm.press(2, hhmm=1201, icons=4, buzzer=0)
    alarm.add(1000, buzzer=0)
    alarm.add(60000, hhmm=1202, buzzer=0)

    timeout = Trace()
    timeout.press(4)
    timeout.add(60000, buzzer=1)
    timeout.add(29000, buzzer=1)
    timeout.add(1100, buzzer=0)

    configured = Trace()
    for _ in range(4):
        configured.press(1)
    configured.press(2, hhmm=1202, icons=2)
    configured.add(60000, hhmm=1202, icons=2, buzzer=0)
    configured.press(4, hhmm=1201, icons=0)
    configured.press(4, icons=4)
    configured.add(60000, hhmm=1202, buzzer=1)

    wrap = Trace()
    elapsed = 4294967000
    seconds = (12 * 3600 + elapsed // 1000) % 86400
    wrap.add(elapsed, hhmm=(seconds // 3600) * 100 + seconds % 3600 // 60)
    seconds = (seconds + 2) % 86400
    wrap.add(2000, hhmm=(seconds // 3600) * 100 + seconds % 3600 // 60)
    return {"startup_and_elapsed": startup, "midnight": midnight,
            "manual_hour_wrap": hour_edit_wrap, "key_debounce": keys,
            "alarm_stop_no_retrigger": alarm, "alarm_timeout": timeout,
            "configure_alarm_while_clock_runs": configured, "tick_wrap": wrap}


def hourglass_traces() -> dict[str, Trace]:
    flow = Trace()
    flow.add(upper=16, lower=0, buzzer=0)
    flow.orient(1, upper=16, lower=0)
    flow.add(15000, upper=12, lower=4)
    flow.orient(2)
    flow.add(90000, upper=12, lower=4, buzzer=0)
    flow.orient(1)
    flow.add(15000, upper=8, lower=8)
    flow.orient(0, upper=16, lower=0)
    flow.add(60000, upper=0, lower=16, buzzer=1)
    flow.add(3100, upper=0, lower=16, buzzer=0)
    flow.add(60000, upper=0, lower=16, buzzer=0)

    reset = Trace()
    reset.orient(1)
    reset.add(15000, upper=12, lower=4)
    reset.press(1, upper=16, lower=0, buzzer=0)
    reset.add(90000, upper=16, lower=0, buzzer=0)
    reset.orient(0)
    reset.add(60000, upper=0, lower=16, buzzer=1)

    noise = Trace()
    for _ in range(5):
        noise.add(orientation=1)
        noise.add(10)
        noise.add(orientation=0)
        noise.add(10)
    noise.add(90000, upper=16, lower=0, buzzer=0)

    held = Trace()
    held.add(keys=1)
    held.add(21, upper=16, lower=0)
    held.orient(1)
    held.add(15000, upper=12, lower=4)
    held.add(keys=0)
    held.add(21)

    wrap = Trace()
    wrap.add(4294967000, upper=16, lower=0)
    wrap.orient(1)
    wrap.add(60000, upper=0, lower=16, buzzer=1)

    reuse = Trace()
    reuse.orient(1)
    reuse.add(60000, upper=0, lower=16, buzzer=1)
    reuse.add(3100, buzzer=0)
    reuse.orient(0, upper=16, lower=0, buzzer=0)
    reuse.add(15000, upper=12, lower=4, buzzer=0)
    return {"flow_pause_reflip_finish": flow, "reset_and_reuse": reset,
            "orientation_noise": noise, "held_reset_single_event": held, "tick_wrap": wrap,
            "completed_round_reuse": reuse}


def check(workspace: Path, out: Path, task: str) -> dict:
    workspace, out = workspace.resolve(), out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    checks = []
    for name in PROTECTED:
        checks.append({"id": f"preserve:{name}", "passed": (
            (workspace / name).read_bytes() == (SEED / name).read_bytes()
        )})
    sources = sorted(p for p in workspace.rglob("*.c")
                     if not {"tools", "build"}.intersection(p.relative_to(workspace).parts))
    app_sources = [p for p in sources if p.name not in {"main.c", "bsp.c"}]
    direct_access = [str(p.relative_to(workspace)) for p in app_sources
                     if re.search(r"\bbsp_model\b", code_mask(p.read_text(encoding="utf-8")))]
    checks.append({"id": "application_uses_BSP_contract", "passed": not direct_access,
                   "direct_model_access": direct_access})
    compiler = os.environ.get("CC", "gcc")
    env = {**os.environ, "PATH": str(Path(compiler).resolve().parent)
           + os.pathsep + os.environ.get("PATH", "")}

    def run(identity, command, timeout=20):
        try:
            p = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", env=env, timeout=timeout)
            row = {"id": identity, "passed": p.returncode == 0, "command": command,
                   "exit_code": p.returncode, "stdout": p.stdout, "stderr": p.stderr}
        except (OSError, subprocess.TimeoutExpired) as exc:
            row = {"id": identity, "passed": False, "error": str(exc)}
        checks.append(row)
        return row["passed"]

    if all(row["passed"] for row in checks):
        common = [compiler, "-std=c11", "-Wall", "-Werror", "-I", str(workspace)]
        (out / "oracle.c").write_text(HARNESS, encoding="utf-8")
        obj, executable = out / "main.o", out / "application.exe"
        if (run("compile_main", [*common, "-Dmain=firmware_main",
                                "-DBSP_Service=oracle_service", "-c",
                                str(workspace / "main.c"), "-o", str(obj)])
                and run("compile_application", [*common, str(obj),
                        *[str(p) for p in sources if p != workspace / "main.c"],
                        str(out / "oracle.c"), "-o", str(executable)])):
            traces = alarm_traces() if task == "alarm" else hourglass_traces()
            for name, trace in traces.items():
                path = out / f"{name}.txt"
                path.write_text("\n".join(" ".join(map(str, row)) for row in trace.rows) + "\n",
                                encoding="utf-8")
                run(name, [str(executable), str(path), str(int(task == "hourglass"))], 3)
    report = {"passed": all(row["passed"] for row in checks), "checks": checks,
              "oracle_revision": 2,
              "validation_layer": "delivered_C_application_on_supplied_software_BSP",
              "vendor_compile": "not_run", "hardware": "not_run"}
    (out / "application_checks.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--task", choices=("alarm", "hourglass"), required=True)
    args = parser.parse_args()
    report = check(args.workspace, args.out, args.task)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
