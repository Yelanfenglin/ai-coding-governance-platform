"""Exercise SAMPLE -> actual ADC completion -> UART reply through delivered main."""
from __future__ import annotations

import argparse
import configparser
import contextlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from evaluation.checks.adc import build_checker  # noqa: E402

SEED = Path(__file__).resolve().parents[1] / "fixtures/pwm_usart_adc"

WORKFLOW = r'''
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <setjmp.h>
#include "COMMON.H"
#include "agent_demo/modules/demo_usart0.h"
void firmware_main(void); void int_h(void);
extern unsigned int business_cycles;
static jmp_buf end;
static unsigned char incoming;
static volatile unsigned char sent[512];
static unsigned int sent_count, ticks, starts, previous_ads, mode, sample;
static int status=1;
volatile unsigned char *host_tx_slot(void) {
    if(sent_count>=sizeof(sent)-1) { fprintf(stderr,"UART output overflow\n"); exit(1); }
    return &sent[sent_count++];
}
unsigned char host_read_rx(void) {
    RX0IF=0; FR0ER=0; RX0CR&=(unsigned char)~6u;
    return incoming;
}
static void require(int condition, const char *message) {
    if(!condition) { fprintf(stderr,"tick %u: %s\n",ticks,message); longjmp(end,1); }
}
static void inject(char value, int bad_frame) {
    incoming=(unsigned char)value; FR0ER=(unsigned char)bad_frame;
    RX0IF=1; int_h();
}
void test_watchdog(void) {
    const char *request=(mode==2)?"WHAT\n":
                        ((mode==6 || mode==7)?"12345678901234567\n":"SAMPLE\n");
    unsigned int length=(unsigned int)strlen(request), i;
    ticks++;
    if(ADS && !previous_ads) starts++;
    previous_ads=ADS;
    if(ticks==200) {
        char expected[128], prefix[DEMO_USART0_TXQ_SIZE];
        const char *actual=(const char *)sent;
        if(mode==2 || mode==3 || mode==6) strcpy(expected,"ERR\n");
        else if(mode==7) snprintf(expected,sizeof(expected),"ERR\nADC %u\n",sample);
        else if(mode==1) snprintf(expected,sizeof(expected),"BUSY\nADC %u\n",sample);
        else if(mode==4) {
            memset(prefix,'P',sizeof(prefix)-1); prefix[sizeof(prefix)-1]=0;
            snprintf(expected,sizeof(expected),"%sADC %u\n",prefix,sample);
        } else if(mode==5) snprintf(expected,sizeof(expected),"ADC %u\nADC %u\n",
                                   sample,(sample+123u)&4095u);
        else snprintf(expected,sizeof(expected),"ADC %u\n",sample);
        if(strcmp(actual,expected)) {
            fprintf(stderr,"UART expected=[%s] actual=[%s]\n",expected,actual);
            longjmp(end,1);
        }
        require(starts==((mode==2 || mode==3 || mode==6)?0u:(mode==5?2u:1u)),
                "unexpected conversion count / auto sampling / duplicate request");
        require(!ADS,"conversion still active after response");
        require(business_cycles==398 && TC1IF==0 && b_TC1_Flag==0 && IOC1!=0,
                "old main-loop business or TC1 heartbeat stopped");
        status=0; longjmp(end,1);
    }
    TX0IF=(mode==4 && ticks<60)?0:1;
    TC1IF=1; int_h();
    if(mode==4 && ticks==1) {
        for(i=0;i<DEMO_USART0_TXQ_SIZE-1;i++)
            require(Demo_Usart0_WriteByte('P'),"unable to prefill shared TX queue");
    }
    if(ticks>=2 && ticks<2+length) inject(request[ticks-2],mode==3 && ticks==2);
    if(mode==1 && ticks>=12 && ticks<19) inject("SAMPLE\n"[ticks-12],0);
    if((mode==5 || mode==7) && ticks>=70 && ticks<77) inject("SAMPLE\n"[ticks-70],0);
    if(ticks==9 && mode!=2 && mode!=3 && mode!=6 && mode!=7)
        require(ADS,"SAMPLE did not start a conversion");
    if(ticks==30 && mode==0)
        require(sent_count==0 && ADS,"reply arrived before hardware completion");
    if(ticks==31 && mode!=2 && mode!=3 && mode!=6 && mode!=7) {
        AD=(unsigned short)sample; ADS=0; previous_ads=0;
    }
    if(ticks==77 && (mode==5 || mode==7))
        require(ADS,"next command did not start a new conversion after the previous line");
    if(ticks==100 && mode==5) { AD=(unsigned short)((sample+123u)&4095u); ADS=0; previous_ads=0; }
    if(ticks==100 && mode==7) { AD=(unsigned short)sample; ADS=0; previous_ads=0; }
}
int main(int argc, char **argv) {
    if(argc!=3) return 2;
    mode=(unsigned int)atoi(argv[1]); sample=(unsigned int)atoi(argv[2]);
    if(setjmp(end)==0) {
        firmware_main();
        fprintf(stderr,"firmware main returned\n");
    }
    if(!status) puts("command / hardware completion / UART reply / TC1 business passed");
    return status;
}
'''


def check(workspace: Path, out: Path) -> dict:
    workspace, out = workspace.resolve(), out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    compiler = os.environ.get("CC", "gcc")
    base = out / "preserved"
    with contextlib.redirect_stdout(io.StringIO()):
        code = build_checker()(workspace=workspace, seed=SEED, out=base,
                               duty_register=60, compiler=compiler)
    legacy = json.loads((base / "independent_checks.json").read_text(encoding="utf-8"))
    checks = [{"id": "existing_modules_and_business", "passed": code == 0,
               "failures": legacy["failures"]}]
    build = out / "workflow"
    build.mkdir(exist_ok=True)
    if code == 0:
        header = (base / "build/zc.h").read_text(encoding="utf-8")
        marker = "extern volatile unsigned char TX0REG;"
        if header.count(marker) != 1:
            raise ValueError("UART host-shim declaration changed")
        header = header.replace(marker, "volatile unsigned char *host_tx_slot(void);\n"
                                "#define TX0REG (*host_tx_slot())")
        (build / "zc.h").write_text(header, encoding="utf-8")
        registers = (base / "build/registers.c").read_text(encoding="utf-8")
        (build / "registers.c").write_text(
            registers.replace("volatile unsigned char TX0REG;", ""), encoding="utf-8",
        )
        (build / "workflow.c").write_text(WORKFLOW, encoding="utf-8")
        project = configparser.ConfigParser()
        project.read(workspace / "M9P6362_TC1.prj", encoding="utf-8")
        sources = [str(workspace / value.replace("\\", "/"))
                   for value in project["Project Files"].values()
                   if Path(value).suffix.lower() == ".c" and Path(value).name.lower() != "main.c"]
        env = {**os.environ, "PATH": str(Path(compiler).resolve().parent)
               + os.pathsep + os.environ.get("PATH", "")}

        def run(identity, command, timeout=25):
            try:
                p = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", env=env, timeout=timeout)
                row = {"id": identity, "passed": p.returncode == 0, "command": command,
                       "stdout": p.stdout, "stderr": p.stderr, "exit_code": p.returncode}
            except (OSError, subprocess.TimeoutExpired) as exc:
                row = {"id": identity, "passed": False, "error": str(exc)}
            checks.append(row)
            return row["passed"]

        common = [compiler, "-std=c11", "-fcommon", "-Wall", "-Werror", "-Wno-main",
                  "-I", str(build), "-I", str(workspace)]
        obj, executable = build / "main.o", build / "workflow.exe"
        if (run("compile_main", [*common, "-Dmain=firmware_main", "-x", "c", "-c",
                                str(workspace / "main.C"), "-o", str(obj)])
                and run("compile_workflow", [*common, str(obj), *sources,
                        str(build / "registers.c"), str(build / "workflow.c"),
                        "-o", str(executable)])):
            trials = [("normal", 0, value) for value in (0, 1, 2048, 4095)]
            trials += [("busy", 1, 1234), ("unknown", 2, 0), ("bad_frame", 3, 0),
                       ("backpressure", 4, 4095), ("repeat", 5, 321), ("overlong", 6, 0),
                       ("recover_after_overlong", 7, 2048)]
            for name, mode, value in trials:
                if not run(f"{name}:{value}", [str(executable), str(mode), str(value)], 3):
                    break
    report = {"passed": all(row["passed"] for row in checks), "checks": checks,
              "oracle_revision": 2,
              "validation_layer": "actual_main_ISR_ADC_completion_and_UART_host_model",
              "vendor_compile": "not_run", "hardware": "not_run"}
    (out / "workflow_checks.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = check(args.workspace, args.out)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
