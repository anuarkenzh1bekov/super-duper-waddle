"""Evaluation: ask a set of questions and check that the answers were computed the right way.

    python -m af_agent.evaluate --match <id>      # uses the model and the database from the settings

Every question names what must be computed (``expect.uses``), so a model that gives the same plan to everything fails.
Whether the numbers of a real match are right needs a match marked up by hand; that is not checked here."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from af_agent.model import DataBackend
from af_agent.planner import Agent, Answer
from af_agent.verifier import show
from af_agent.wording import facts, value_paths

QUESTIONS = Path(__file__).resolve().parents[3] / "evaluation" / "questions.json"
NUMBER = re.compile(r"\d+(?:[.:]\d+)*")


def load_questions(path: Path = QUESTIONS) -> list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))


def _contains(actual: Any, wanted: Any, our_side: str | None) -> bool:
    """``wanted`` is a part of ``actual``. "ours" and "opponent" as team_side stand for the sides of this match."""
    if isinstance(wanted, dict):
        def side(k: str, v: Any) -> Any:
            if k != "team_side" or v not in ("ours", "opponent"):
                return v
            return our_side if v == "ours" else {"A": "B", "B": "A"}.get(our_side or "")

        return isinstance(actual, dict) and all(
            _contains(actual.get(k), side(k, v), our_side) for k, v in wanted.items())
    return actual == wanted


def _invented(ans: Answer, our_side: str | None) -> set[str]:
    """Numbers of the text that are neither in the results nor in what the code wrote about them."""
    known: set[str] = set()
    for r in ans.results.values():
        known |= {n for p in value_paths(r["data"]) for n in NUMBER.findall(show(r, p))}
        known |= set(NUMBER.findall(json.dumps(r["args"])))
        if r["tool"] == "compare_cohorts":
            known |= set(NUMBER.findall(facts(r, our_side)))
    return set(NUMBER.findall(ans.text or "")) - known


def _check(item: dict[str, Any], ans: Answer, our_side: str | None) -> list[str]:
    exp, problems = item["expect"], []
    want = exp["status"]
    if ans.status == "error":
        return [f"status error: {ans.error}"]
    if want != "answered_or_unsupported" and ans.status != want:
        return [f"status {ans.status}, expected {want}"]
    if ans.status != "answered":
        return problems
    if "has_verdict" in exp and (ans.verdict is not None) != exp["has_verdict"]:
        problems.append("verdict presence mismatch")
    main = [r["data"]["verdict"] for r in ans.results.values() if r["tool"] == "compare_cohorts"]
    if ans.verdict is not None and ans.verdict not in main:
        problems.append("verdict does not match the computed result")
    if invented := _invented(ans, our_side):
        problems.append(f"numbers that were not computed: {sorted(invented)}")
    if uses := exp.get("uses"):
        tools = uses["tool"] if isinstance(uses["tool"], list) else [uses["tool"]]
        if not any(r["tool"] in tools and _contains(r["args"], uses["args"], our_side) for r in ans.results.values()):
            problems.append(f"did not compute {tools} with {uses['args']}")
    return problems


def run_eval(agent: Agent, backend: DataBackend, items: list[dict[str, Any]]) -> dict[str, Any]:
    failures, by_tag = [], defaultdict(lambda: [0, 0])
    for it in items:
        try:
            problems = _check(it, agent.ask(it["question"], backend), backend.our_side)
        except Exception as e:  # noqa: BLE001 - one bad question must not hide the others
            problems = [f"{type(e).__name__}: {e}"]
        for tag in it["tags"]:
            by_tag[tag][1] += 1
            by_tag[tag][0] += not problems
        if problems:
            failures.append({"id": it["id"], "question": it["question"], "problems": problems})
    return {"n": len(items), "passed": len(items) - len(failures), "failures": failures,
            "by_tag": {t: {"passed": a, "total": b} for t, (a, b) in sorted(by_tag.items())}}


def main() -> int:  # pragma: no cover - needs a real model and database
    from af_agent.llm import Unavailable, make_provider
    from af_agent.pg_backend import PgBackend
    from af_common.db import Database
    from af_common.jsonlog import setup_logging
    from af_common.settings import get_settings

    ap = argparse.ArgumentParser(description="Ask the question set about one processed match.")
    ap.add_argument("--match", required=True, help="id of a match that is ready")
    ap.add_argument("--questions", type=Path, default=QUESTIONS)
    a = ap.parse_args()
    s = get_settings()
    setup_logging(s.log_level, s.log_format)
    llm = make_provider(s)
    if isinstance(llm, Unavailable):
        print(f"no model: {llm.why}", file=sys.stderr)
        return 2
    db = Database(s.database_url, min_size=1, max_size=2)
    db.open()
    try:
        report = run_eval(Agent(llm, deadline_s=s.agent_deadline_seconds), PgBackend(db, a.match),
                          load_questions(a.questions))
    finally:
        db.close()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if not report["failures"] else 1


if __name__ == "__main__":
    sys.exit(main())
