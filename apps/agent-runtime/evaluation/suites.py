"""Validate a suite's task families and paired cases without running an Agent."""
from __future__ import annotations

import json
from pathlib import Path

from evaluation.inputs import initial_files


def validate_suite(path: Path) -> dict:
    suite = json.loads(path.read_text(encoding="utf-8"))
    entries = [*suite["cases"], *suite.get("scenarios", [])]
    families, pairs, identifiers = {}, {}, set()
    counts = {"development": 0, "holdout": 0}
    for entry in entries:
        target = (path.parent / entry["path"]).resolve()
        item = json.loads(target.read_text(encoding="utf-8"))
        identity = item["id"]
        if identity in identifiers:
            raise ValueError(f"duplicate suite item: {identity}")
        identifiers.add(identity)
        split, family = entry["split"], entry["family"]
        if split not in counts:
            raise ValueError(f"unknown split: {split}")
        if family in families and families[family] != split:
            raise ValueError(f"task family crosses splits: {family}")
        families[family] = split
        counts[split] += 1
        if entry in suite["cases"]:
            if not item["question"].strip() or not item["checks"]:
                raise ValueError(f"missing question/checks: {identity}")
            initial_files(target)
        else:
            if not item["steps"]:
                raise ValueError(f"empty scenario: {identity}")
            for step in item["steps"]:
                case_path = (target.parent / step["case"]).resolve()
                initial_files(case_path)
                if not step["question"].strip():
                    raise ValueError(f"missing scenario question: {step['id']}")
                review = step.get("review", [])
                if (len({item["id"] for item in review}) != len(review)
                        or any(not item["id"].strip() or not item["criterion"].strip()
                               for item in review)):
                    raise ValueError(f"invalid scenario review criteria: {step['id']}")
        if pair := entry.get("pair"):
            members = pairs.setdefault(pair, [])
            members.append((entry["role"], family, split))
    for pair, members in pairs.items():
        if (len(members) != 2 or {member[0] for member in members} != {"act", "preserve"}
                or len({member[1:] for member in members}) != 1):
            raise ValueError(f"pair must contain act/preserve in one family/split: {pair}")
    return {"id": suite["id"], "version": suite.get("version", 1), "cases": len(suite["cases"]),
            "scenarios": len(suite.get("scenarios", [])), "families": families,
            "splits": counts, "pairs": len(pairs), "model_calls": 0}
