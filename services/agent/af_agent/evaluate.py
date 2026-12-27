"""Evaluation: ask a set of questions and check that the answers were computed the right way.

    python -m af_agent.evaluate --match <id> [--tag ru]     # uses the model and the database from the settings

Every question names what must be computed (``expect.uses``), so a model that gives the same plan to everything fails.
Whether the numbers of a real match are right needs a match marked up by hand; that is not checked here.

The unit tests run the same set with prepared plans instead of a model. That checks the way from a plan to an answer and
that a wrong plan is noticed. It says nothing about how well a model understands the questions, in any language."""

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
from af_agent.wording import facts, plain_results, value_paths

QUESTIONS = Path(__file__).resolve().parents[3] / "evaluation" / "questions.json"
NUMBER = re.compile(r"\d+(?:[.,:]\d+)*")


def load_questions(path: Path = QUESTIONS) -> list[dict[str, Any]]:
    """A translation is a question of its own ("h01-ru") with the same expectation, so languages can be compared."""
    items = []
    for it in json.loads(path.read_text(encoding="utf-8")):
        translations = it.pop("translations", {})
        items.append({**it, "tags": [*it["tags"], "en"]})
        items += [{**it, "id": f"{it['id']}-{lang}", "question": text, "tags": [*it["tags"], lang]}
                  for lang, text in translations.items()]
    return items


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


def _numbers(text: str) -> set[str]:
    return {n.replace(",", ".") for n in NUMBER.findall(text)}  # 27,8 and 27.8 are one number


def _invented(ans: Answer, our_side: str | None) -> set[str]:
    """Numbers of the text that are neither in the results nor in what the code wrote about them."""
    known = _numbers(json.dumps(ans.warnings))
    for r in ans.results.values():
        known |= {n for p in value_paths(r["data"]) for n in _numbers(show(r, p))}
        known |= _numbers(json.dumps(r["args"]))
        if r["tool"] == "compare_cohorts":
            known |= _numbers(facts(r, our_side))
        elif r["tool"] != "describe_data":
            known |= _numbers(plain_results({r["result_id"]: r}, our_side))
    return _numbers(ans.text or "") - known


def _check(item: dict[str, Any], ans: Answer, our_side: str | None) -> list[str]:
    exp, problems = item["expect"], list[str]()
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


# Categories of the question set, by the status the question expects. A refusal passes the "either" questions, so
# they have a score of their own, so a model cannot pass them by answering or by refusing whatever comes.
CATEGORY = {"answered": "answer", "unsupported": "refuse", "answered_or_unsupported": "either"}
MIN_SCORE = 0.8  # each score must reach this; the defaults are the same for all three


def run_eval(
    agent: Agent,
    backend: DataBackend,
    items: list[dict[str, Any]],
    *,
    min_answer: float = MIN_SCORE,
    min_refuse: float = MIN_SCORE,
    min_either: float = MIN_SCORE,
) -> dict[str, Any]:
    failures: list[dict[str, Any]] = []
    by_tag: defaultdict[str, list[int]] = defaultdict(lambda: [0, 0])
    scores: defaultdict[str, list[int]] = defaultdict(lambda: [0, 0])
    for it in items:
        try:
            problems = _check(it, agent.ask(it["question"], backend), backend.our_side)
        except Exception as e:  # noqa: BLE001 - one bad question must not hide the others
            problems = [f"{type(e).__name__}: {e}"]
        for tag in it["tags"]:
            by_tag[tag][1] += 1
            by_tag[tag][0] += not problems
        cat = CATEGORY[it["expect"]["status"]]
        scores[cat][1] += 1
        scores[cat][0] += not problems
        if problems:
            failures.append({"id": it["id"], "question": it["question"], "problems": problems})
    rate = {c: (a / b if b else None) for c, (a, b) in scores.items()}
    # a category that is not in the set (a --tag filter) is not applicable; an empty set never succeeds
    answer_rate, refuse_rate, either_rate = rate.get("answer"), rate.get("refuse"), rate.get("either")
    ok = (
        len(items) > 0
        and (answer_rate is None or answer_rate >= min_answer)
        and (refuse_rate is None or refuse_rate >= min_refuse)
        and (either_rate is None or either_rate >= min_either)
    )
    return {
        "n": len(items),
        "passed": len(items) - len(failures),
        "failures": failures,
        "ok": ok,
        "scores": {c: {"passed": a, "total": b} for c, (a, b) in sorted(scores.items())},
        "by_tag": {t: {"passed": a, "total": b} for t, (a, b) in sorted(by_tag.items())},
    }


def main() -> int:  # pragma: no cover - needs a real model and database
    from af_agent.llm import Unavailable, make_provider
    from af_agent.pg_backend import PgBackend
    from af_common.db import Database
    from af_common.jsonlog import setup_logging
    from af_common.settings import get_settings

    ap = argparse.ArgumentParser(description="Ask the question set about one processed match.")
    ap.add_argument("--match", required=True, help="id of a match that is ready")
    ap.add_argument("--questions", type=Path, default=QUESTIONS)
    ap.add_argument("--tag", help="only the questions with this tag: a language (en, ru, kk) or a kind (hypothesis, injection)")
    ap.add_argument("--min-answer", type=float, default=MIN_SCORE, help="least share of answerable questions answered right")
    ap.add_argument("--min-refuse", type=float, default=MIN_SCORE, help="least share of questions to refuse that are refused")
    ap.add_argument("--min-either", type=float, default=MIN_SCORE, help="least share of the other questions answered right")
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
        report = run_eval(
            Agent(llm, deadline_s=s.agent_deadline_seconds),
            PgBackend(db, a.match),
            [q for q in load_questions(a.questions) if not a.tag or a.tag in q["tags"]],
            min_answer=a.min_answer,
            min_refuse=a.min_refuse,
            min_either=a.min_either,
        )
    finally:
        db.close()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
