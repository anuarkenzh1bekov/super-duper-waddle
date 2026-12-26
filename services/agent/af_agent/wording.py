"""Text written by code: the facts line that opens every comparison and the answer used when the model's text fails."""

from __future__ import annotations

from typing import Any

from af_agent.verifier import show


def _who(side: str | None, our_side: str | None) -> str:
    if side is None:
        return "both teams"
    if our_side is None:
        return f"team {side}"
    return "our team" if side == our_side else "the opponent"


def describe_filter(f: dict[str, Any], our_side: str | None) -> str:
    parts = [" or ".join(f.get("types") or ["all events"]), _who(f.get("team_side"), our_side)]
    if f.get("period_no") is not None:
        parts.append(f"period {f['period_no']}")
    if f.get("t_from_ms") is not None or f.get("t_to_ms") is not None:
        lo, hi = (show(f, f"$.{k}") if f.get(k) is not None else "" for k in ("t_from_ms", "t_to_ms"))
        parts.append(f"time {lo}-{hi}")
    if f.get("zone"):
        parts.append(f"in {f['zone']}")
    if f.get("not_in_zone"):
        parts.append(f"outside {f['not_in_zone']}")
    if f.get("outcome"):
        parts.append(f"outcome {f['outcome']}")
    if f.get("min_confidence") is not None:
        parts.append(f"confidence from {f['min_confidence']}")
    for sign, key in (("=", "attrs"), (">=", "attr_min"), ("<=", "attr_max")):
        parts += [f"{k} {sign} {v}" for k, v in (f.get(key) or {}).items()]
    return ", ".join(parts)


def describe_cohort(c: dict[str, Any], our_side: str | None) -> str:
    text = describe_filter(c["trigger"], our_side)
    if c.get("outcome_is"):
        return f"{text}; share with outcome {c['outcome_is']}"
    p = c["predicate"]
    team = {"same": "the same team", "opponent": "the other team", "any": "any team"}[p.get("team", "same")]
    what = p["type_code"] + (f" ({p['outcome']})" if p.get("outcome") else "")
    return f"{text}; then {'' if p.get('occurs', True) else 'no '}{what} by {team} within {p['within_ms'] / 1000:g} s"


def facts(main: dict[str, Any], our_side: str | None) -> str:
    """Verdict, both groups and both rates. The reader sees them even if the model's text mixes something up."""
    def v(path: str) -> str:
        return show(main, "$.data." + path)

    def group(name: str) -> str:
        return (f"{name.capitalize()} ({describe_cohort(main['args'][name], our_side)}): "
                f"{v(name + '.rate')} ({v(name + '.k')}/{v(name + '.n')}).")

    text = f"Verdict: {v('verdict')} ({v('reason')}). {group('group')} {group('baseline')}"
    if main["data"]["reason"] != "few_episodes":  # with few episodes no interval is computed
        text += f" Difference {v('diff_pp')}, 95% interval from {v('ci_low_pp')} to {v('ci_high_pp')}."
    return text


def value_paths(data: Any, prefix: str = "$.data") -> list[str]:
    if isinstance(data, dict):
        return [p for k, v in data.items() for p in value_paths(v, f"{prefix}.{k}")]
    if isinstance(data, list):
        return [p for i, v in enumerate(data[:10]) for p in value_paths(v, f"{prefix}[{i}]")]
    return [prefix]


def plain_results(results: dict[str, dict[str, Any]], our_side: str | None) -> str:
    """The numbers of a descriptive answer without any wording."""
    lines = []
    for r in results.values():
        name = r["args"].get("name") or describe_filter(r["args"].get("flt") or {}, our_side)
        if r["tool"] == "rate":
            name = describe_cohort(r["args"]["spec"], our_side)
        values = [f"{p.removeprefix('$.data.').removeprefix('rows.')}: {show(r, p)}"
                  for p in value_paths(r["data"]) if not p.endswith(".unit")][:20]
        lines.append(f"{r['tool']} ({name}): " + ", ".join(values) + ".")
    return " ".join(lines) or "Nothing was computed."
