"""Answer text with no invented numbers.

The model writes placeholders ``{{result_id:$.path}}`` and the code fills in the values. A text of the model is
rejected if it has a number of its own (digits or words), states a verdict, points to something that does not exist or
gives a number of one team to the other. Words are checked in the languages of the coaches: English, Russian, Kazakh.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

from af_agent.texts import text
from af_common.hashing import stable_hash

PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_-]+)\s*:\s*(\$(?:\.[A-Za-z0-9_]+|\[\d+\])+)\s*\}\}")


def _words(*groups: str) -> re.Pattern[str]:
    return re.compile(r"\b(?:" + "|".join(groups) + r")\b", re.IGNORECASE)


# "one", "один", "бір" are left out: they are mostly not numbers ("one of the reasons"). So is the Kazakh "он" (ten),
# which is "he" in Russian. Small ordinals are allowed: "the second half", "во втором тайме", "the fifth set". From the
# sixth on they are numbers that somebody has counted ("in the tenth minute").
NUMBER_WORDS = _words(
    r"zero|nil|nought|н[оу]л(?:ь|я|ю|е|[её]м|и|ей|ям|ями|ях)|нулев\w*|нөл\w*",
    r"two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|\w+teen|twenty|thirty|forty|fifty|sixty|seventy",
    r"eighty|ninety|hundreds?|thousands?|dozens?|percent|per cent|twice|thrice|doubled?|tripled?|couple|pair\s+of",
    r"every\s+(?:other|second|third|fourth|fifth|tenth)|(?:a|one)\s+(?:fif|six|seven|eigh|nin|ten)th",
    r"(?:fif|six|seven|eigh|nin|ten)ths|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth|\w+teenth|\w+tieth|hundredth",
    r"два|две|двух|двум|двумя|двое|дважды|вдвое|три|тр[её]х|тр[её]м|тремя|трое|трижды|втрое|четыр\w+|пять|пяти|пятью",
    r"шест(?:ой|ая|ое|ого|ому|ом|ую|ым|ые|ых)|седьм\w+|восьм\w+|девят\w+|сороков\w+|сот(?:ый|ая|ое|ого|ой|ом|ую)",
    r"шесть|шести|шестью|семь|семи|семью|восемь|десят\w+|\w+надцат\w+|двадцат\w+|тридцат\w+",
    r"сорок|сорока|девяност\w+|\w+десят\w*|сто|ста|двести|триста|(?:пять|шесть|семь|восемь|девять)сот|тысяч\w*",
    r"процент\w*|полтор\w*|сотн\w*|сотен|пар[ау]|(?:пол)?дюжин\w*",
    r"кажд\w+\s+(?:втор|трет|четв[её]рт|пят|шест|седьм|восьм|девят|десят)\w*",
    r"екі|үш|төрт|бес|алты|жеті|сегіз|тоғыз|жиырма|отыз|қырық|елу|алпыс|жетпіс|сексен|тоқсан|жүз|мың|пайыз\w*",
    r"(?:он\s+\w+|алты|жеті|сегізі|тоғызы|оны|жиырмасы)нш[іы]\w*",
    r"жарым|(?<!нші )(?<!соңғы )шире[кг]\w*|ондаған|жүздеген|әр(?:бір)?\s+(?:екінші|үшінші|төртінші|бесінші|оныншы)")

# Words that state or hint at a verdict. The verdict is code's job.
VERDICT_WORDS = re.compile(
    r"confirm|insufficient|inconclusive|\bprov(?:e|es|ed|en|ing)\b|disprov|refut|reject|statistical|significan|hypothes"
    r"|подтвер|опроверг|доказ|недостаточн|статистич|значим|гипотез"
    r"|болжам|раста[лу]|жеткілікс|дәлел"
    r"|^\W*(?:yes|no|да|нет|иә|жоқ)\s*[,.!:;—–-]", re.IGNORECASE)

OURS = _words(r"our|ours|we|us|наш\w*|мы|нас|нам|нами|біз\w*")
# "их" alone is often about events ("всего их было ..."), so it counts only before a word: "их удары"
OPPONENT = _words(r"opponents?|opposition|rivals?|other team|they|their|theirs",
                  r"соперник\w*|противник\w*|они|у\s+них|их\s+(?!был|всего|стал|оказал)[^\W\d_]{3,}",
                  r"қарсылас\w*|олар\w*")
# Small Latin letters count too, but not the article in "gave the team a lift", "down that side a few times": a small "a" is a
# name only where no article or adjective can stand before the word. Small Cyrillic letters are never names: "команда в атаке".
NAMED = re.compile(
    r"\b(?i:team|side|команд\w*)\s+([ABАВ])\b|\b(?i:team|side|команд\w*)\s+(b)\b|\b(?i:команд\w*)\s+(a)\b"
    r"|(?:^|[^\w\s])\s*(?i:team|side)\s+(a)\b"
    r"|\b(?i:and|but|for|by|of|from|to|with|against|than|while|when)\s+(?i:team)\s+(a)\b")

# Words that bring the other team into a sentence without being enough to say whose number it is: "their" may stand for the
# passes, "the visitors" may be us. They only allow a number of the other team next to one of the team that is named.
ALSO_THE_OTHER = _words(r"them|its|visitors?|guests?|hosts|(?:other|away|home|second)\s+(?:side|team)",
                        r"их|им|ими|них|гост(?:и|ей|ям|ями)|хозя(?:ева|ев|евам|евами)|(?:друг|втор)(?:ая|ой|ую)\s+команд\w*",
                        r"олар\w*|қонақ\w*|(?:басқа|екінші)\s+команда\w*")
BOTH_TEAMS = re.compile(r"\b[ABАВ]\s*(?:,|/|&|and|or|и|или|және|мен)\s*[ABАВ]\b")
# A number about both teams is not "ours", unless the sentence says what it counts.
WHOLE_MATCH = _words(r"match|game|total|overall|altogether|both|teams|all", r"матч\w*|игр\w*|всего|итого|общ\w*|об[ае]|обе(?:их|им|ими)|команды|вместе",
                     r"матч\w*|ойын\w*|барлығы|жалпы|екі\s+команда\w*|командалар\w*")

_LATIN = str.maketrans("АВ", "AB")

# Football phrases that contain "half" or "third" without a quantity. They are removed before the fraction words are
# looked for, so that "own half" and "финальной трети" pass while "a third of the passes" does not. Neither does "the last
# quarter of our shots": there the same words are a quantity.
_NOT_A_SHARE = (r"(?!\s+of\s+(?:(?:the|our|their|its|his|your|my|all|these|those)\s+)*(?:\w+\s+)?(?:shots|passes|attacks|goals|points"
                r"|crosses|corners|fouls|turnovers|losses|possessions|episodes|chances|tackles|duels|serves|rallies|blocks|attempts"
                r"|touches)\b)")
_NOT_A_SHARE_RU = (r"\b(?!\s+(?:(?:наших|своих|их|его|всех|этих|точных|опасных)\s+)*(?:ударов|передач|пасов|атак|мячей|голов|потерь"
                   r"|владений|фолов|угловых|очков|подач|эпизодов|моментов|бросков|розыгрышей|блоков)\b)")
FOOTBALL_PHRASES = re.compile(
    r"\b(?:own|first|second|opponent'?s|their|our|final|last|attacking|defensive|middle)\s+(?:half|third)\b(?![\s-]+quarter)"
    + _NOT_A_SHARE + r"|\bhalf[\s-]time\b"
    r"|\bthe\s+third\s+(?!of\b)[a-z]+|\b(?:first|second|third|fourth|last|final)[\s-]+quarter\b" + _NOT_A_SHARE +
    r"|\b(?:(?:перв|втор|четв[её]рт|последн|финальн)\w+|треть(?:я|ю|ей))\s+четверт(?:ь|и|ью)" + _NOT_A_SHARE_RU +
    r"|\b(?:в|на)?\s*(?:своей|чужой|первой|второй|финальной|последней|атакующей|защитной|средней)"
    r"\s+(?:половин\w*|трети?\w*)" + _NOT_A_SHARE_RU + r"(?:\s+пол[яеі]\w*)?"
    r"|\bво\s+(?:первом|втором)\s+тайме\b|\bв\s+(?:первом|втором)\s+тайме\b"
    r"|\bекінші\s+таймда\b|\bбірінші\s+таймда\b|\bөз\s+жартысында\b|\bқарсылас\s+жартысында\b",
    re.IGNORECASE,
)
# Words for a part of something: half, third, twice, "in two", and their Russian and Kazakh forms.
FRACTIONS = _words(
    r"half|halves|third|thirds|quarter|quarters|double|doubled|triple|tripled|twice|thrice|most|majority|several",
    # not "третьем", "четвертом": those are ordinals
    r"половин\w*|треть|третью|трет(?:и|ей|ям|ями|ях)|четвертью?|четверт(?:и|ей|ям|ями|ях)|вдвое|втрое|дважды|трижды|пополам|в\s+два\s+раза|в\s+три\s+раза"
    r"|большинств\w*|несколько|большая\s+часть",
    r"жарт\w*|үштен\w*|төрттен\w*|екіге|екі\s+есе|үш\s+есе|көпшілік\w*|бірнеше",
)

# Words that compare. Comparisons are worded by code only ("42 % is far lower than 40 %" is refused). No list of words is
# complete: the verdict and the numbers of both groups stand before the model's text, so a reader can see a wrong word.
COMPARATIVE = re.compile(
    r"\bthan\b|\bfar\b|\bfewer\b|\bgreater\b|\bhigher\b|\blower\b|\bbetter\b|\bworse\b|\bcompared\b"
    r"|\bчем\b|\bвыше\b|\bниже\b|\bлучше\b|\bхуже\b|\bбольше\b|\bменьше\b|\bсильнее\b|\bслабее\b"
    r"|\bпо\s+сравнению\b|\bв\s+отличие\b"
    r"|\bгөрі\b|\bқараганда\b|\bартық\b|\bазырақ\b|\bкөбірек\b|\bжоғары\b|\bтөмен\b|\bсалыстыр\w*"
    r"|\b(?:more|less|most|least|often|rarely|rather)\b|\bчаще\b|\bреже\b|\bдольше\b|\bбыстрее\b"
    r"|\bжиі(?:рек)?\b|\bсирек\b"
    r"|\bvs\b|\bversus\b|\bexceed\w*|\boutnumber\w*|\bratio\b|\bequal(?:s|ly)?\b|\bsimilar(?:ly)?\b"
    r"|\b(?:is|are|was|were|be|been|stays?|stayed|falls?|fell|remains?|remained|just|well)\s+(?:above|below)\b"
    r"|\bsame\s+as\b|\b(?:about|almost|roughly|nearly|exactly)\s+the\s+same\b|\bas\s+(?:many|much)\b"
    r"|\bthe\s+same\s+(?:number|share|rate|amount|count)\b"
    r"|\bпревы(?:ша|си)\w*|\bпревосход\w*|\bпревзош\w*|\bодинаков\w*|\bстолько\s+же\b|\bнаравне\b|\bсоотношени\w*"
    r"|\bтак(?:ой|ая|ое|ие|их)?\s+же\b|\bчасто\b|\bредко\b|\bтогда\s+как\b"
    r"|\bбірдей\b|\bасады\b|\bасып\s+түс\w*|\bарақатынас\w*",
    re.IGNORECASE,
)
# Harmless alone, but between two numbers of one sentence they set one against the other: "ours {{A}}, but theirs {{B}}".
CONTRAST = _words(
    r"against|while|whereas|but|though|although|yet|unlike|same|like|above|below|over|under",
    r"а|но|против|зато|однако|пока|хотя",
    r"ал|бірақ|қарсы|тең|сияқты|секілді|дегенмен",
)
SENTENCE_END = re.compile(r"(?<=[.!?;\n])\s+")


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


COUNTS = {"n", "k", "total", "n_samples", "period_no", "track_id", "episodes", "clusters"}
SHARES = {"rate", "confidence", "mean_conf", "low_conf_share"}


def decimal(number: str, lang: str) -> str:
    """Russian and Kazakh write 27,8 where English writes 27.8."""
    return number if lang == "en" else number.replace(".", ",")


def show(data: Any, path: str, lang: str = "en") -> str:
    """One value the way a person reads it: 66.7%, 4.5 pp, 40.0 m, 61:05."""
    chain = _walk(data, path)
    v, last = chain[-1], re.findall(r"\.([A-Za-z0-9_]+)", path)[-1]
    if v is None:
        return text("no_data", lang)
    if isinstance(v, (dict, list)):
        raise VerifyError("not_a_value", path)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return str(v)
    if last in COUNTS:
        return decimal(_number(v), lang)
    if last.endswith("_pp"):
        return f"{decimal(_number(v), lang)} {text('unit_pp', lang)}"
    unit = next((c["unit"] for c in reversed(chain) if isinstance(c, dict) and c.get("unit")), None)
    if last in SHARES or unit == "share":
        return decimal(f"{v * 100:.1f}%", lang)
    if last.endswith("_ms") or unit == "ms":
        return _clock(v)
    if unit == "cm":
        return f"{decimal(f'{v / 100:.1f}', lang)} {text('unit_m', lang)}"
    if unit == "cm2":
        return f"{decimal(_number(v / 10_000), lang)} {text('unit_m2', lang)}"
    return decimal(_number(v), lang) + ("%" if unit == "%" else f" {unit}" if unit else "")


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


def _counts_both(result: Mapping[str, Any]) -> bool:
    """A count of the events of the whole match: it was asked for without a team."""
    args = result.get("args") or {}
    if args.get("group_by") == "team_side" or "flt" not in args:
        return False
    return result.get("tool") == "aggregate" and not args["flt"].get("team_side")


def _check_teams(template: str, results: Mapping[str, Mapping[str, Any]], our_side: str | None) -> None:
    """In a sentence that names one team only, all numbers must be of this team: one right number does not excuse another, and
    the number of the whole match is not the number of a team."""
    refs = PLACEHOLDER.findall(template)
    marked = PLACEHOLDER.sub("\x00", template)
    i = 0
    for sentence in SENTENCE_END.split(marked):
        n = sentence.count("\x00")
        here = refs[i:i + n]
        subjects = {_side_of(results[rid], path) for rid, path in here} - {None}
        whole = any(_counts_both(results[rid]) for rid, _ in here)
        i += n
        named = {m[m.lastindex or 0].upper().translate(_LATIN) for m in NAMED.finditer(sentence)}
        if our_side and OURS.search(sentence):
            named.add(our_side)
        if our_side and OPPONENT.search(sentence):
            named.add(_other(our_side))
        if len(named) != 1:
            continue
        other_too = subjects & named and any(p.search(sentence) for p in (ALSO_THE_OTHER, BOTH_TEAMS, OPPONENT))
        if not subjects <= named and not other_too or whole and not WHOLE_MATCH.search(sentence):
            raise VerifyError("wrong_team", f"the sentence is about team {named.pop()}, not all of its numbers are")


def _contrast(template: str) -> str | None:
    """A word that sets two numbers of one sentence against each other."""
    for sentence in SENTENCE_END.split(PLACEHOLDER.sub("\x00", template)):
        if sentence.count("\x00") > 1 and (m := CONTRAST.search(sentence)):
            return m.group(0)
    return None


def _quantity(text: str) -> str | None:
    """A number in a form the digits and the number words do not show: a fraction sign (½), or a fraction word that is
    not a football phrase."""
    if m := FRACTIONS.search(FOOTBALL_PHRASES.sub(" ", text)):
        return m.group(0)
    return next((ch for ch in text if unicodedata.numeric(ch, None) is not None), None)


def render(
    template: str,
    results: Mapping[str, Mapping[str, Any]],
    *,
    from_model: bool = False,
    our_side: str | None = None,
    lang: str = "en",
) -> str:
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
        if q := _quantity(bare):
            raise VerifyError("bare_number", f"the quantity {q!r}")
        if m := VERDICT_WORDS.search(bare):
            raise VerifyError("verdict_in_text", f"the word {m.group(0).strip()!r}")
        if m := COMPARATIVE.search(bare):
            raise VerifyError("comparison_in_text", f"the word {m.group(0)!r}")
        if word := _contrast(template):
            raise VerifyError("comparison_in_text", f"the word {word!r} between two numbers of one sentence")

    def sub(m: re.Match) -> str:
        rid, path = m.group(1), m.group(2)
        if rid not in results:
            raise VerifyError("unknown_result", rid)
        return show(results[rid], path, lang)

    text = PLACEHOLDER.sub(sub, template)
    if from_model:
        _check_teams(template, results, our_side)
    return text
