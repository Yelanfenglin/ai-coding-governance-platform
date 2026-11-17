"""Score saved conversation checkpoints; this module never executes a model."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from evaluation.runner import score


def score_scenario(scenario_path: Path, runs_path: Path, out: Path) -> dict:
    scenario_path, runs_path, out = (p.resolve() for p in (scenario_path, runs_path, out))
    scenario = json.loads(scenario_path.read_text(encoding="utf-8"))
    entries = [json.loads(line) for line in runs_path.read_text(encoding="utf-8").splitlines()
               if line.strip()]
    if len(entries) > len(scenario["steps"]):
        raise ValueError("scenario manifest has undeclared extra steps")
    previous, previous_session, blocked, results = None, None, False, []
    for index, step in enumerate(scenario["steps"]):
        if index >= len(entries):
            results.append({"id": step["id"], "passed": False, "status": "missing"})
            blocked = True
            continue
        entry = entries[index]
        if entry["step_id"] != step["id"]:
            raise ValueError(f"scenario step order mismatch: {step['id']}")
        if blocked:
            results.append({"id": step["id"], "passed": False,
                            "status": "blocked_by_previous_step", "input": entry})
            continue
        try:
            delivery_path = (runs_path.parent / entry["delivery"]).resolve()
            delivery = json.loads(delivery_path.read_text(encoding="utf-8"))
            verdict = score(
                scenario_path.parent / step["case"], delivery_path,
                runs_path.parent / entry["workspace"], out / step["id"],
                entry.get("human_interventions"), baseline=previous,
            )
            session = delivery.get("session")
            resumed = delivery["response"].get("resumed_messages")
            has_count = isinstance(resumed, int) and not isinstance(resumed, bool)
            if step["session"] == "continue":
                session_ok = bool(has_count and session and session == previous_session
                                  and resumed > 0)
            else:
                session_ok = bool(has_count and session and session != previous_session
                                  and resumed == 0)
            verdict["checks"].append({"id": "scenario_session", "passed": session_ok})
            same_question = delivery["question"] == step["question"]
            verdict["checks"].append({"id": "scenario_question", "passed": same_question})
            verdict["passed"] = verdict["passed"] and session_ok and same_question
            automatic_passed = verdict["passed"]
            review_pending = False
            for criterion in step.get("review", []):
                review = entry.get("review", {}).get(criterion["id"])
                recorded = (isinstance(review, dict)
                            and isinstance(review.get("passed"), bool)
                            and isinstance(review.get("note"), str)
                            and bool(review["note"].strip()))
                review_pending |= not recorded
                accepted = recorded and review["passed"]
                verdict["checks"].append({
                    "id": f"review:{criterion['id']}", "passed": bool(accepted),
                    "pending": not recorded, "criterion": criterion["criterion"],
                    "record": review,
                })
                verdict["passed"] = verdict["passed"] and bool(accepted)
            verdict["autonomous_pass"] = (
                verdict["passed"] and entry["human_interventions"] == 0
                if entry.get("human_interventions") is not None else None
            )
            verdict["status"] = "passed" if verdict["passed"] else "failed"
            if review_pending and automatic_passed:
                verdict["status"] = "review_pending"
            previous, previous_session = delivery["after"], session
        except (OSError, ValueError, KeyError, IndexError) as exc:
            verdict = {"passed": False, "status": "failed", "error": str(exc)}
        results.append({**verdict, "id": step["id"]})
        blocked = not verdict["passed"]
    summary = {"id": scenario["id"], "revision": scenario.get("revision", 1),
               "total": len(scenario["steps"]),
               "passed": sum(item["passed"] for item in results), "results": results,
               "scenario_passed": all(item["passed"] for item in results),
               "model_calls": 0}
    out.mkdir(parents=True, exist_ok=True)
    (out / "scenario.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                                       encoding="utf-8")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", type=Path, required=True)
    parser.add_argument("--runs", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = score_scenario(args.scenario, args.runs, args.out)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["passed"] == result["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
