"""Text written by code: the facts line that opens every comparison and the answer used when the model's text fails.

Every function takes the language of the question. The words are in texts.py, the numbers come from show()."""

from __future__ import annotations

import re
from typing import Any

from af_agent.texts import TEXTS, text
from af_agent.verifier import decimal, show


def _who(side: str | None, our_side: str | None, lang: str) -> str:
    if side is None:
        return text("who_both", lang)
    if our_side is None:
        return text("who_team", lang, side=side)
    return text("who_ours", lang) if side == our_side else text("who_opponent", lang)


def describe_filter(f: dict[str, Any], our_side: str | None, lang: str = "en") -> str:
    parts = [
        text("joiner_or", lang).join(f.get("types") or [text("all_events", lang)]),
        _who(f.get("team_side"), our_side, lang),
    ]
    if f.get("period_no") is not None:
        parts.append(text("period", lang, no=f["period_no"]))
    if f.get("t_from_ms") is not None or f.get("t_to_ms") is not None:
        lo, hi = (show(f, f"$.{k}", lang) if f.get(k) is not None else "" for k in ("t_from_ms", "t_to_ms"))
        parts.append(text("time_range", lang, start=lo, end=hi))
    if f.get("zone"):
        parts.append(text("in_zone", lang, zone=f["zone"]))
    if f.get("not_in_zone"):
        parts.append(text("outside_zone", lang, zone=f["not_in_zone"]))
    if f.get("outcome"):
        parts.append(text("outcome", lang, outcome=f["outcome"]))
    if f.get("min_confidence") is not None:
        parts.append(text("confidence_from", lang, value=decimal(str(f["min_confidence"]), lang)))
    for sign, key in (("=", "attrs"), (">=", "attr_min"), ("<=", "attr_max")):
        parts += [f"{k} {sign} {v}" for k, v in (f.get(key) or {}).items()]
    return text("list_sep", lang).join(parts)


def describe_cohort(c: dict[str, Any], our_side: str | None, lang: str = "en") -> str:
    head = describe_filter(c["trigger"], our_side, lang)
    if c.get("outcome_is"):
        return f"{head}; {text('share_with_outcome', lang, outcome=c['outcome_is'])}"
    p = c["predicate"]
    what = p["type_code"] + (f" ({p['outcome']})" if p.get("outcome") else "")
    return text(
        "cohort_then",
        lang,
        trigger=head,
        negation=text("negation_none" if p.get("occurs", True) else "negation_no", lang),
        what=what,
        team=text({"same": "team_same", "opponent": "team_other", "any": "team_any"}[p.get("team", "same")], lang),
        seconds=decimal(f"{p['within_ms'] / 1000:g}", lang),
    )


def facts(main: dict[str, Any], our_side: str | None, lang: str = "en") -> str:
    """Verdict, both groups and both rates, with caveats and warnings. The reader sees them even if the model's text
    mixes something up."""
    data = main["data"]

    def v(path: str) -> str:
        return show(main, "$.data." + path, lang)

    line = text(
        "facts",
        lang,
        verdict=text("label_" + data["verdict"], lang),
        reason=text("reason_" + data["reason"], lang),
        group_desc=describe_cohort(main["args"]["group"], our_side, lang),
        group_rate=v("group.rate"),
        group_k=v("group.k"),
        group_n=v("group.n"),
        group_episodes=v("group.episodes"),
        baseline_desc=describe_cohort(main["args"]["baseline"], our_side, lang),
        baseline_rate=v("baseline.rate"),
        baseline_k=v("baseline.k"),
        baseline_n=v("baseline.n"),
        baseline_episodes=v("baseline.episodes"),
    )
    if data["reason"] != "few_episodes":  # with few episodes no interval is computed
        line += text("facts_interval", lang, diff=v("diff_pp"), low=v("ci_low_pp"), high=v("ci_high_pp"))
    notes = [text("caveat_" + c, lang, threshold=v("min_effect_pp")) for c in data["caveats"]]
    notes += [text("warning_" + w, lang) for w in main["warnings"] if "warning_" + w in TEXTS[lang]]
    if notes:
        line += text("facts_note", lang, note="; ".join(notes))
    return line


MAX_ITEMS = 10  # of a list


def value_paths(data: Any, prefix: str = "$.data") -> list[str]:
    if isinstance(data, dict):
        return [p for k, v in data.items() for p in value_paths(v, f"{prefix}.{k}")]
    if isinstance(data, list):
        return [p for i, v in enumerate(data[:MAX_ITEMS]) for p in value_paths(v, f"{prefix}[{i}]")]
    return [prefix]


NOT_SHOWN = {"unit", "ref", "event_ref", "name"}  # shown another way or of no use to a person
MAX_LISTED = 50


def _label(key: str, lang: str) -> str:
    return TEXTS[lang].get("key_" + key, key)  # what is not in the table is a code of the data, such as an event type


def _listed(r: dict[str, Any], our_side: str | None, lang: str) -> list[str]:
    """Every value with its name: "our team: 10, the opponent: 30", and with a number for the items of a list."""
    by = r["args"].get("group_by")
    out, item = [], None
    for path in value_paths(r["data"]):
        keys = re.findall(r"\.(\w+)", path)[1:]
        key = keys[-1]
        index = re.search(r"\[(\d+)\]", path)
        value = show(r, path, lang)
        if key in NOT_SHOWN or (index and key != "value" and value == text("no_data", lang)):
            continue
        if by == "team_side" and key in ("A", "B"):
            name = _who(key, our_side, lang)
        elif by == "period_no" and key.isdigit():
            name = text("period", lang, no=key)
        else:
            name = _label(key, lang)
        if key in ("team", "team_side") and value in ("A", "B"):
            value = _who(value, our_side, lang)
        start = f"{int(index[1]) + 1}) " if index and index[1] != item else ""
        item = index[1] if index else None
        out.append(f"{start}{name}: {value}")
    return out


def plain_results(results: dict[str, dict[str, Any]], our_side: str | None, lang: str = "en") -> str:
    """The numbers of a descriptive answer without any wording."""
    lines = []
    for r in results.values():
        args = r["args"]
        name = args.get("name") or describe_filter(args.get("flt") or {}, our_side, lang)
        if r["tool"] == "rate":
            name = describe_cohort(args["spec"], our_side, lang)
        if args.get("team_side") and r["tool"] == "get_metric":
            name += text("list_sep", lang) + _who(args["team_side"], our_side, lang)
        if args.get("field") and args.get("op", "mean") == "mean":  # a count has no field to take the mean of
            name += "; " + text("mean_of", lang, field=_label(args["field"], lang))
        values = _listed(r, our_side, lang)
        cut = len(values) > MAX_LISTED or any(isinstance(v, list) and len(v) > MAX_ITEMS for v in r["data"].values())
        part = text("descriptive_part", lang) if cut or "more_found_than_listed" in r["warnings"] else ""
        lines.append(f"{text('tool_' + r['tool'], lang)} ({name}){part}: {', '.join(values[:MAX_LISTED])}.")
    return " ".join(lines) or text("descriptive_none", lang)
