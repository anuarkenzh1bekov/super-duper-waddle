"""Offline evaluation: run a question set through an Agent and score the structure of the answers.

This checks behavior that must hold for any model (status, verdict present only for hypotheses,
no invented numbers). Answer quality against real matches needs a gold set and is added later.
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from af_agent.model import DataBackend
from af_agent.planner import Agent

QUESTIONS = Path(__file__).resolve().parents[3] / "evaluation" / "questions.json"


def load_questions(path: Path = QUESTIONS) -> list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))


def _check(item: dict[str, Any], ans) -> list[str]:
    exp, problems = item["expect"], []
    want = exp["status"]
    if want == "answered_or_unsupported":
        if ans.status == "error":
            problems.append(f"status error: {ans.error}")
    elif ans.status != want:
        problems.append(f"status {ans.status}, expected {want}")
    if "has_verdict" in exp and ans.status == "answered" and (ans.verdict is not None) != exp["has_verdict"]:
        problems.append("verdict presence mismatch")
    if exp.get("verdict_from_code") and ans.verdict is not None:
        main = [r for r in ans.results.values() if r["tool"] == "compare_cohorts"]
        if not main or main[0]["data"]["verdict"] != ans.verdict:
            problems.append("verdict does not match the computed result")
    return problems


def run_eval(agent: Agent, backend: DataBackend, items: list[dict[str, Any]]) -> dict[str, Any]:
    failures, by_tag = [], defaultdict(lambda: [0, 0])
    for it in items:
        ans = agent.ask(it["question"], backend)
        problems = _check(it, ans)
        for tag in it["tags"]:
            by_tag[tag][1] += 1
            by_tag[tag][0] += not problems
        if problems:
            failures.append({"id": it["id"], "problems": problems})
    return {"n": len(items), "passed": len(items) - len(failures), "failures": failures,
            "by_tag": {t: {"passed": a, "total": b} for t, (a, b) in sorted(by_tag.items())}}


def main() -> None:  # pragma: no cover - needs a real provider and database
    raise SystemExit("run_eval() needs a provider and a backend; call it from a script or notebook")
