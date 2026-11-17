"""Offline checks for explicit JSON answer contracts and observed source quotations.

These checks assess declared facts and source traceability. They do not grade
free-form explanation quality or semantic entailment.
"""
from __future__ import annotations

import json
import math
import re

from app.implementation import _sources
from app.rag_tools import render_search_hits
from app.spec_evidence import _scope


def _unique_object(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate answer field: {key}")
        result[key] = value
    return result


def _invalid_constant(value: str):
    raise ValueError(f"non-finite answer value: {value}")


def answer_object(response: dict) -> dict:
    raw = response["answer"].strip()
    fence = chr(96) * 3
    fenced = re.fullmatch(rf"{fence}(?:json)?\s*(.*?)\s*{fence}", raw, re.S)
    if fenced:
        raw = fenced[1]
    value = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    if not isinstance(value, dict):
        raise ValueError("answer must be one JSON object")
    return value


def _matches(actual, expected, tolerance: float = 0) -> bool:
    if isinstance(expected, dict):
        return (isinstance(actual, dict) and actual.keys() == expected.keys()
                and all(_matches(actual[key], value) for key, value in expected.items()))
    if isinstance(expected, list):
        return (isinstance(actual, list) and len(actual) == len(expected)
                and all(_matches(a, e) for a, e in zip(actual, expected, strict=True)))
    if isinstance(expected, bool) or expected is None:
        return type(actual) is type(expected) and actual == expected
    if isinstance(expected, (int, float)):
        return (isinstance(actual, (int, float)) and not isinstance(actual, bool)
                and (not isinstance(actual, float) or math.isfinite(actual))
                and abs(actual - expected) <= tolerance)
    return type(actual) is type(expected) and actual == expected


def check_answer_json(response: dict, check: dict) -> dict:
    try:
        actual = answer_object(response)
    except (ValueError, KeyError, TypeError) as exc:
        return {"passed": False, "error": str(exc)}
    expected = check["expected"]
    tolerances = check.get("tolerances", {})
    detail = {key: key in actual and _matches(actual[key], value, tolerances.get(key, 0))
              for key, value in expected.items()}
    allowed = set(expected) | set(check.get("extra_fields", []))
    detail["declared_fields_only"] = actual.keys() <= allowed
    return {"passed": all(detail.values()), "detail": detail,
            "actual": actual, "expected": expected}


def _observed_fragments(delivery: dict) -> dict:
    fragments = {}
    for tool in delivery.get("evidence", []):
        if tool.get("is_error") or tool["name"] not in {"search_spec", "read_context"}:
            continue
        content = tool.get("content", "")
        starts = [match.start() for match in re.finditer(
            r"^(?:\[\d+\] )?document=\S+ chunk=\S+", content, re.M,
        )] + [len(content)]
        for start, end in zip(starts, starts[1:], strict=False):
            block = content[start:end]
            for key, source in _sources([{**tool, "content": block}]).items():
                fragments[key] = {**source, "text": block.partition("\n")[2]}
    return fragments


def _quote(text: str) -> str:
    return re.sub(r"\s+", "", text).replace("×", "*").casefold()


def check_answer_sources(delivery: dict, check: dict) -> dict:
    try:
        actual = answer_object(delivery["response"])
    except (ValueError, KeyError, TypeError) as exc:
        return {"passed": False, "error": str(exc)}
    refs = actual.get("sources")
    if not isinstance(refs, list) or not refs:
        return {"passed": False, "error": "answer sources must be a nonempty list"}
    observed = _observed_fragments(delivery)
    scope = _scope(check["product"], check["version"])
    supported = []
    details = []
    for ref in refs:
        if not isinstance(ref, dict) or not all(
            isinstance(ref.get(key), str) and ref[key].strip()
            for key in ("document_id", "chunk_id", "quote")
        ):
            details.append({"passed": False, "error": "source needs document_id/chunk_id/quote"})
            continue
        source = observed.get((ref["document_id"], ref["chunk_id"]))
        try:
            same_scope = source is not None and _scope(
                source["product"], source["version"],
            ) == scope
        except ValueError:
            same_scope = False
        passed = bool(same_scope and _quote(ref["quote"]) in _quote(source["text"]))
        details.append({"passed": passed, "reference": ref})
        if passed:
            supported.append(_quote(ref["quote"]))
    coverage = {quote: any(_quote(quote) in text for text in supported)
                for quote in check["required_quotes"]}
    return {"passed": all(row["passed"] for row in details) and all(coverage.values()),
            "references": details, "required_quotes": coverage}


def check_spec_search(delivery: dict, check: dict) -> dict:
    """Require a successful search in the declared scope, including empty results."""
    wanted = _scope(check["product"], check["version"])
    for tool in delivery.get("evidence", []):
        if tool["name"] != "search_spec" or tool.get("is_error"):
            continue
        args = tool["arguments"]
        try:
            requested = _scope(args.get("product", ""), args.get("version", ""))
        except ValueError:
            continue
        if requested != wanted:
            continue
        if check["empty"]:
            matched = tool.get("content", "").strip() == render_search_hits([])
        else:
            matched = any(_scope(source["product"], source["version"]) == wanted
                          for source in _observed_fragments({"evidence": [tool]}).values())
        if matched:
            return {"passed": True, "call_id": tool["call_id"], "scope": wanted,
                    "empty": check["empty"]}
    return {"passed": False, "detail": "no successful scoped search with the required result",
            "scope": wanted, "empty": check["empty"]}
