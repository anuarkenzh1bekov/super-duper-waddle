"""Answer text with no invented numbers.

The model writes placeholders ``{{result_id:$.path}}`` and the code fills in the values. A text of the model is
rejected if it has a number of its own (digits or words), states a verdict, points to something that does not exist or
gives a number of one team to the other. Words are checked in the languages of the coaches: English, Russian, Kazakh.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from af_common.hashing import stable_hash

PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_-]+)\s*:\s*(\$(?:\.[A-Za-z0-9_]+|\[\d+\])+)\s*\}\}")


def _words(*groups: str) -> re.Pattern[str]:
    return re.compile(r"\b(?:" + "|".join(groups) + r")\b", re.IGNORECASE)


# "one", "один", "бір" are left out: they are mostly not numbers ("one of the reasons"). So is the Kazakh "он" (ten),
# which is "he" in Russian. Ordinals are allowed: "the second half", "во втором тайме".
NUMBER_WORDS = _words(
    r"two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|\w+teen|twenty|thirty|forty|fifty|sixty|seventy",
    r"eighty|ninety|hundreds?|thousands?|dozens?|percent|per cent|twice|thrice|doubled?|tripled?",
    r"два|две|двух|двум|двумя|двое|дважды|вдвое|три|тр[её]х|тр[её]м|тремя|трое|трижды|втрое|четыр\w+|пять|пяти|пятью",
    r"шесть|шести|шестью|семь|семи|семью|восемь|восьми|девять|девяти|десят\w+|\w+надцат\w+|двадцат\w+|тридцат\w+",
    r"сорок|сорока|девяност\w+|\w+десят\w*|сто|ста|двести|триста|(?:пять|шесть|семь|восемь|девять)сот|тысяч\w*",
    r"процент\w*",
    r"екі|үш|төрт|бес|алты|жеті|сегіз|тоғыз|жиырма|отыз|қырық|елу|алпыс|жетпіс|сексен|тоқсан|жүз|мың|пайыз\w*")

# Words that state or hint at a verdict. The verdict is code's job.
VERDICT_WORDS = re.compile(
    r"confirm|insufficient|inconclusive|\bprov(?:e|es|ed|en|ing)\b|disprov|refut|reject|statistical|significan|hypothes"
    r"|подтвер|опроверг|доказ|недостаточн|статистич|значим|гипотез"
    r"|болжам|раста[лу]|жеткілікс|дәлел"
    r"|^\W*(?:yes|no|да|нет|иә|жоқ)\s*[,.!:;—–-]", re.IGNORECASE)

OURS = _words(r"our|ours|we|us|наш\w*|мы|нас|нам|нами|біз\w*")
OPPONENT = _words(r"opponents?|opposition|rivals?|other team|соперник\w*|противник\w*|қарсылас\w*")
NAMED = re.compile(r"\b(?i:team|side|команд\w*)\s+([ABАВ])\b")


class VerifyError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def result_id(tool: str, args: Mapping[str, Any], scope: Mapping[str, Any], corrections_version: Any) -> str:
    """Deterministic result id: the same request gives the same id."""
    return stable_hash({"tool": tool, "args": args, "scope": scope, "v": corrections_version})[:16]


def _walk(data: Any, path: str) -> list[Any]:
    """Everything on the way to the value, the value last."""
    chain = [data]
    for key, idx in re.findall(r"\.([A-Za-z0-9_]+)|\[(\d+)\]", path):
        try:
            chain.append(chain[-1][key] if key else chain[-1][int(idx)])
        except (KeyError, IndexError, TypeError) as e:
            raise VerifyError("path_not_found", path) from e
    return chain


def _number(v: float) -> str:
    if float(v).is_integer():
        return str(int(v))
    return f"{v:.2g}" if abs(v) < 1 else f"{v:.1f}"


def _clock(ms: float) -> str:
    return f"{int(ms) // 60_000}:{int(ms) // 1000 % 60:02d}"


COUNTS = {"n", "k", "total", "n_samples", "period_no", "track_id"}
SHARES = {"rate", "confidence", "mean_conf", "low_conf_share"}


def show(data: Any, path: str) -> str:
    """One value the way a person reads it: 66.7%, 4.5 pp, 40.0 m, 61:05."""
    chain = _walk(data, path)
    v, last = chain[-1], re.findall(r"\.([A-Za-z0-9_]+)", path)[-1]
    if v is None:
        return "no data"
    if isinstance(v, (dict, list)):
        raise VerifyError("not_a_value", path)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return str(v)
    if last == "p_value":
        return "<0.001" if v < 0.001 else f"{v:.3f}"
    if last in COUNTS:
        return _number(v)
    if last.endswith("_pp"):
        return f"{_number(v)} pp"
    unit = next((c["unit"] for c in reversed(chain) if isinstance(c, dict) and c.get("unit")), None)
    if last in SHARES or unit == "share":
        return f"{v * 100:.1f}%"
    if last.endswith("_ms") or unit == "ms":
        return _clock(v)
    if unit == "cm":
        return f"{v / 100:.1f} m"
    if unit == "cm2":
        return f"{_number(v / 10_000)} m2"
    return _number(v) + ("%" if unit == "%" else f" {unit}" if unit else "")


def _other(side: str | None) -> str | None:
    return {"A": "B", "B": "A"}.get(side or "")


def _side_of(result: Mapping[str, Any], path: str) -> str | None:
    """Whose number it is, when that is beyond doubt."""
    args = result.get("args") or {}
    m = re.match(r"\$\.data\.(group|baseline)\.", path)
    if m or result.get("tool") == "rate":
        spec = args[m.group(1)] if m else args["spec"]
        after = spec.get("predicate")
        # "the opponent shot after 40% of our losses": a number about both teams
        return None if after and after.get("team", "same") != "same" else spec["trigger"].get("team_side")
    if args.get("group_by") == "team_side":
        key = path.rsplit(".", 1)[-1]
        return key if key in ("A", "B") else None
    for node in reversed(_walk(result, path)):
        if isinstance(node, dict) and (node.get("team_side") or node.get("team")) in ("A", "B"):
            return node.get("team_side") or node.get("team")
    side = (args.get("flt") or {}).get("team_side")
    return _other(side) if args.get("side") == "opponent" else side


def _check_teams(template: str, results: Mapping[str, Mapping[str, Any]], our_side: str | None) -> None:
    """In a sentence that names one team only, all numbers must be of this team."""
    refs = PLACEHOLDER.findall(template)
    marked = PLACEHOLDER.sub("\x00", template)
    i = 0
    for sentence in re.split(r"(?<=[.!?;\n])\s+", marked):
        n = sentence.count("\x00")
        subjects = {_side_of(results[rid], path) for rid, path in refs[i:i + n]} - {None}
        i += n
        named = {{"А": "A", "В": "B"}.get(x, x) for x in NAMED.findall(sentence)}
        if our_side and OURS.search(sentence):
            named.add(our_side)
        if our_side and OPPONENT.search(sentence):
            named.add(_other(our_side))
        if len(named) == 1 and subjects and not subjects & named:
            raise VerifyError("wrong_team", f"the sentence is about team {named.pop()}, the numbers are not")


def render(template: str, results: Mapping[str, Mapping[str, Any]], *, from_model: bool = False,
           our_side: str | None = None) -> str:
    """Substitute the numbers. Raises VerifyError if the text has numbers of its own or broken references.

    ``from_model`` adds the checks that need words: numbers in words, a verdict, numbers of the wrong team."""
    bare = PLACEHOLDER.sub("", template)
    if re.search(r"\d", bare):
        raise VerifyError("bare_number", "a digit outside a placeholder")
    if "{{" in bare or "}}" in bare:
        raise VerifyError("malformed_placeholder")
    if from_model:
        if m := NUMBER_WORDS.search(bare):
            raise VerifyError("bare_number", f"the word {m.group(0)!r}")
        if m := VERDICT_WORDS.search(bare):
            raise VerifyError("verdict_in_text", f"the word {m.group(0).strip()!r}")

    def sub(m: re.Match) -> str:
        rid, path = m.group(1), m.group(2)
        if rid not in results:
            raise VerifyError("unknown_result", rid)
        return show(results[rid], path)

    text = PLACEHOLDER.sub(sub, template)
    if from_model:
        _check_teams(template, results, our_side)
    return text
