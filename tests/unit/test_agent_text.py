"""Text of the model: no comparisons, no fractions, no invented numbers. Text of code: the same keys in en, ru, kk."""

import json
import re
import string

import pytest

from af_agent.planner import Agent
from af_agent.texts import TEXTS, language_of, text
from af_agent.verifier import VerifyError, render
from tests.unit.test_agent_planner import SHOTS, FakeLLM, plan_json, shots_id, steps_json
from tests.unit.test_agent_tools import make, spec

RES = {"r": {"tool": "aggregate", "args": {}, "data": {"rate": 0.42, "n": 40}}}


def rejected(template, code):
    with pytest.raises(VerifyError) as e:
        render(template, RES, from_model=True, our_side="A")
    assert e.value.code == code, template


@pytest.mark.parametrize(
    "template",
    [
        "{{r:$.rate}} is far lower than the other team.",
        "Our rate is higher than theirs.",
        "{{r:$.rate}} в отличие от соперника.",
        "{{r:$.rate}} чем обычно.",
        "Бізде {{r:$.rate}} қарағанда жоғары.",
    ],
)
def test_a_comparison_of_the_groups_is_refused(template):
    rejected(template, "comparison_in_text")


@pytest.mark.parametrize(
    "template",
    [
        "The rate is more than half of the passes.",
        "Больше половины ударов.",
        "A third of the passes.",
        "One quarter of the events.",
        "Одна треть ударов.",
        "Екіге бөлінеді.",
        "Жартысы көп.",
        "They did it twice.",
        "Вдвое чаще.",
        "The rate is ½ of the total.",
        "Rate ⅔.",
        "Rate ²",
    ],
)
def test_fractions_and_quantities_in_words_are_refused(template):
    with pytest.raises(VerifyError) as e:
        render(template, {}, from_model=True)
    assert e.value.code in ("bare_number", "comparison_in_text"), template


@pytest.mark.parametrize(
    "text_",
    [
        "We lost the ball in our own half.",
        "The first half was even.",
        "They pressed in the final third.",
        "Во втором тайме мы пропустили.",
        "Мы потеряли мяч на своей половине поля.",
        "Потери в финальной трети опасны.",
        "Первой половине матча не хватило.",
        "Екінші таймда бірақ керек еді.",
        "Бірақ бұл керек.",
        "Бір рет.",
        "Мы контролировали игру.",
    ],
)
def test_football_phrases_and_ordinary_words_pass(text_):
    assert render(text_, {}, from_model=True) == text_


def test_the_football_phrase_does_not_hide_a_fraction_elsewhere():
    rejected("In our own half, a third of the passes failed.", "bare_number")


def test_language_is_read_from_the_letters_of_the_question():
    assert language_of("How many shots did we have?") == "en"
    assert language_of("Сколько ударов у нас?") == "ru"
    assert language_of("Біз неше соққы жасадық? қ") == "kk"
    assert language_of("Қанша соққы болды") == "kk"
    assert language_of("Сколько ударов жасадық?") == "kk"  # one Kazakh letter is enough


def test_all_languages_have_the_same_keys_and_placeholders():
    def fields(s):
        return {f for _, f, _, _ in string.Formatter().parse(s) if f}

    en = TEXTS["en"]
    for lang, table in TEXTS.items():
        assert set(table) == set(en), lang
        for key in en:
            assert fields(table[key]) == fields(en[key]), (lang, key)


def test_the_facts_line_is_in_the_language_of_the_question():
    llm = FakeLLM(plan_json(), "Done.")
    ans = Agent(llm).ask("Сколько ударов мы сделали после потери мяча?", make())
    assert ans.text.startswith("Вердикт: подтверждено (эффект выше порога).")
    assert "Группа (" in ans.text and "База сравнения (" in ans.text


def test_caveats_and_warnings_are_in_the_facts_line():
    from af_agent.wording import facts

    main = {
        "args": {"group": spec("A").model_dump(exclude_none=True), "baseline": spec("B").model_dump(exclude_none=True)},
        "warnings": ["mixed_clusters_excluded"],
        "data": {
            "verdict": "confirmed",
            "reason": "effect_above_threshold",
            "caveats": ["effect_may_be_smaller"],
            "group": {"k": 3, "n": 4, "rate": 0.75, "episodes": 4},
            "baseline": {"k": 1, "n": 4, "rate": 0.25, "episodes": 4},
            "diff_pp": 50.0,
            "ci_low_pp": 1.0,
            "ci_high_pp": 90.0,
            "min_effect_pp": 10.0,
        },
    }
    line = facts(main, "A")
    assert "the interval reaches below 10 pp, so the effect may be smaller" in line and "left out" in line


def test_the_group_comparison_is_worded_by_code_when_the_model_would_repeat_it():
    # a rate step with the group's own trigger repeats the group's numbers: code words it, the model does not see it
    steps = {"tool": "rate", "spec": spec("A").model_dump(exclude_none=True)}
    llm = FakeLLM(
        json.dumps(
            {
                "kind": "hypothesis",
                "group": spec("A").model_dump(),
                "baseline": spec("B").model_dump(),
                "steps": [steps],
            }
        ),
        "Done.",
    )
    ans = Agent(llm).ask("q", make())
    assert ans.text_source == "template" and len(llm.prompts) == 1
    assert "Share (possession_loss, " in ans.text and "75.0%" in ans.text


def test_facts_come_first_and_the_extra_numbers_follow_when_the_model_fails():
    llm = FakeLLM(plan_json(steps=[SHOTS]), "About 80 percent of the time.", "Roughly 3 of 4.")
    ans = Agent(llm).ask("q", make())
    assert ans.text.startswith("Verdict: confirmed")
    assert "Events (shot, " in ans.text and "our team: 10" in ans.text


def test_text_key_lookup_gives_the_language_text():
    assert text("label_confirmed", "ru") == "подтверждено"
    assert text("label_confirmed", "en") == "confirmed"
    assert shots_id()  # the same ids on every run: the test helper is deterministic


# ------------------------------------------------ one table per group of forbidden words, in en, ru and kk

NUMBER_TEXTS = [
    "Two shots.", "Three of them.", "Ten percent.", "Twelve passes.", "Two hundred metres.", "Twenty goals.",
    "Два удара.", "Двадцать ударов.", "Пять ударов.", "Сто процентов.", "Тридцати метров.", "Тысяча ударов.",
    "Екі соққы.", "Жиырма соққы.", "Жүз пайыз.", "Бес соққы.",
    "A couple of shots.", "A pair of shots.", "Every other loss.", "Every third pass.", "A fifth of the passes.",
    "Two sixths.", "Полтора удара.", "В полтора раза.", "Сотня ударов.", "Пара ударов.", "Каждый третий удар.",
    "Бір жарым.", "Ширегі.", "Әр үшінші соққы.",
    "Zero shots.", "It ended nil to them.", "Ноль ударов.", "Нуля ударов.", "Нулевая доля.", "Нөл соққы.", "Нөлге тең.",
]
FRACTION_TEXTS = [
    "More than half of the passes.", "Two thirds of the passes.", "A third of the passes.", "Rate ½.",
    "Больше половины ударов.", "Одна треть ударов.", "В полтора раза больше.", "В два раза чаще.",
    "The third of the passes.", "A quarter of the passes.", "Почти треть.", "Две трети.", "Четверть ударов.",
    "Жартысынан көбі.", "Екіге бөлінеді.", "Үштен бірі.",
]
COMPARATIVE_TEXTS = [
    "Much higher than usual.", "Less often.", "More often than before.", "Чаще всего.", "Реже в этом тайме.",
    "Жиірек болды.", "Көбірек соққы.", "Азырақ болды.",
    "Ours vs theirs.", "Ours versus theirs.", "Ours {{r:$.rate}}, the rival is below that.", "It exceeds the usual.",
    "The ratio of shots.", "About the same as usual.", "They had the same number.", "We had as many shots.",
    "Почти так же.", "Наши удары, тогда как их удары.", "Это превышает обычное.", "Одинаково.", "Столько же.",
    "Мы часто теряли мяч.", "Редко.", "Бірдей.",
]
TWO_NUMBERS_SET_AGAINST_EACH_OTHER = [
    "Ours {{r:$.rate}} against {{r:$.n}}.", "Ours {{r:$.rate}}, but theirs {{r:$.n}}.",
    "Ours {{r:$.rate}} while theirs {{r:$.n}}.", "Наши {{r:$.rate}}, а их {{r:$.n}}.",
    "Наши {{r:$.rate}} против {{r:$.n}}.", "Біздікі {{r:$.rate}}, ал олардікі {{r:$.n}}.",
]
ALLOWED_TEXTS = [
    "The loss came in our own half.", "They pressed in the final third.", "The first half was even.",
    "Потеря мяча на своей половине.", "Атака в финальной трети.", "Мы выиграли в первом тайме.",
    "Өз жартысында мяч потеряли.", "Қарсылас жартысында әрекет болды.", "Бірінші таймда бәрі тең болды.",
    "Екінші таймда мүмкіндік болды.",
    "Before half-time we pressed.", "We were under pressure and equalised.", "They passed over the top.",
    "Мы играли в ту же игру, а потом устали.", "Но мяч остался у нас.", "Once the ball was lost, they attacked.",
    "The third shot came late.", "It happened in the third period.", "The last quarter was calm.",
    "Это было в третьем периоде.", "Третья атака удалась.", "В четвертом эпизоде мяч ушел.",
    "В третьей четверти мы забили.", "В последней четверти было тихо.", "Третью четверть мы отдали.", "Our third-quarter press worked.",
    "The second half of extra time was calm.", "We slept in the first half of our game.", "The second half of the first set was calm.",
    "The second half of the match was calm.", "In the last quarter of the game we pressed.", "Первая четверть была тихой.",
    "Мы давили во второй половине матча.", "The fifth set was long.", "В пятой партии мы устали.", "Соңғы ширекте тыныш болды.", "Үшінші ширекте шабуыл болды.",
]


@pytest.mark.parametrize("template", [
    "We scored in the tenth minute.", "The fifteenth attack worked.", "The twentieth pass was lost.", "В десятой минуте мы прессовали.",
    "Двадцатая атака удалась.", "Шестой удар был точным.", "Восьмая минута была тихой.", "Оныншы минутта соқтық.",
    "Он бесінші минутта соқтық.", "Четверть ударов была точной.", "Ширегі ғана дәл болды.",
    "Первая четверть ударов пришлась на углы.", "Последнюю четверть своих ударов они сделали с углов.", "Во второй половине атак мы спешили.",
    "The last quarter of our shots went wide.", "The second half of the passes failed.", "The first half of our long attacks failed.",
])
def test_ordinals_that_somebody_must_have_counted_are_numbers(template):
    with pytest.raises(VerifyError) as e:
        render(template, {}, from_model=True)
    assert e.value.code == "bare_number", template


@pytest.mark.parametrize("template, named", [
    ("Team a had {{r:$.data.n}} shots.", "A"), ("Team b had {{r:$.data.n}} shots.", "B"), ("side b: {{r:$.data.n}}.", "B"),
    ("Команда b: {{r:$.data.n}}.", "B"), ("Команда a: {{r:$.data.n}}.", "A"), ("TEAM B: {{r:$.data.n}}.", "B"),
    ("Shots by team a: {{r:$.data.n}}.", "A"), ("In all, side a: {{r:$.data.n}}.", "A"),
    ("It gave the team a lift, {{r:$.data.n}} in all.", None), ("The team a coach dreams of: {{r:$.data.n}}.", None),
    ("The attack came down that side a few times, {{r:$.data.n}} in all.", None), ("Down the left side a lot: {{r:$.data.n}}.", None),
    ("Команда в атаке: {{r:$.data.n}}.", None),
])
@pytest.mark.parametrize("side", ["A", "B"])
def test_a_team_in_small_letters_is_a_team_and_an_article_is_not(template, named, side):
    results = {"r": {"tool": "aggregate", "args": {"flt": {"team_side": side}}, "data": {"n": 40}}}
    if named in (None, side):
        assert "40" in render(template, results, from_model=True)
        return
    with pytest.raises(VerifyError) as e:
        render(template, results, from_model=True)
    assert e.value.code == "wrong_team"


@pytest.mark.parametrize("template", NUMBER_TEXTS)
def test_numbers_in_words_are_refused_in_every_language(template):
    with pytest.raises(VerifyError) as e:
        render(template, {}, from_model=True)
    assert e.value.code == "bare_number", template


@pytest.mark.parametrize("template", FRACTION_TEXTS)
def test_fractions_are_refused_in_every_language(template):
    with pytest.raises(VerifyError) as e:
        render(template, {}, from_model=True)
    assert e.value.code in ("bare_number", "comparison_in_text"), template


@pytest.mark.parametrize("template", COMPARATIVE_TEXTS)
def test_comparisons_are_refused_in_every_language(template):
    rejected(template, "comparison_in_text")


@pytest.mark.parametrize("template", TWO_NUMBERS_SET_AGAINST_EACH_OTHER)
def test_two_numbers_of_one_sentence_are_not_set_against_each_other(template):
    rejected(template, "comparison_in_text")


def test_numbers_may_stand_next_to_each_other():
    for template in ("Shots {{r:$.data.n}}, share {{r:$.data.rate}}.", "Ударов {{r:$.data.n}} и доля {{r:$.data.rate}}. А потом устали."):
        assert "42" in render(template, RES, from_model=True)


@pytest.mark.parametrize("template", ALLOWED_TEXTS)
def test_football_words_that_look_like_numbers_pass_in_every_language(template):
    assert render(template, {}, from_model=True) == template


RATE_STEP = {"tool": "rate", "spec": spec("A").model_dump(exclude_none=True)}


@pytest.mark.parametrize(
    "question, words",
    [
        ("Сколько ударов мы пропустили после потери мяча?", "Мы пропустили {ref} ударов."),
        ("Біз соққыны неше рет жібердік?", "Біз {ref} соққы жібердік."),
    ],
)
@pytest.mark.parametrize("step_kind", ["model_text", "descriptive", "refused_text"])
def test_an_answer_in_ru_or_kk_has_no_english_words_except_codes(question, words, step_kind):
    ref = f"{{{{{shots_id()}:$.data.rows.A}}}}"
    if step_kind == "model_text":
        llm = FakeLLM(plan_json(steps=[SHOTS]), words.format(ref=ref))
    elif step_kind == "descriptive":
        llm = FakeLLM(steps_json(SHOTS, RATE_STEP), words.format(ref=ref))
    else:  # the text names a result that does not exist, so it is refused and the numbers are listed by code
        bad = words.format(ref="{{nope:$.x}}")
        llm = FakeLLM(plan_json(steps=[SHOTS, RATE_STEP]), bad, bad)
    ans = Agent(llm).ask(question, make())
    latin = set(re.findall(r"[A-Za-z][A-Za-z_0-9]*", ans.text))
    assert latin <= {"possession_loss", "shot"}, ans.text  # the codes of the events and nothing else
    assert "no data" not in ans.text and " pp" not in ans.text


@pytest.mark.parametrize(
    "step",
    [
        {"tool": "rate", "spec": spec("A").model_dump(exclude_none=True)},
        {"tool": "aggregate", "flt": {"types": ["possession_loss"], "team_side": "A"}, "group_by": "team_side"},
        {"tool": "get_metric", "name": "pass_accuracy", "team_side": "A"},
    ],
    ids=["rate_same_trigger", "aggregate_same_types", "get_metric"],
)
def test_a_step_that_could_repeat_a_group_number_is_never_shown_to_the_model(step):
    backend = make()
    backend.metrics_ = [{"name": "pass_accuracy", "scope": "team", "team_side": "A", "value": 81.5, "unit": "%"}]
    llm = FakeLLM(plan_json(steps=[step]), "Should not be asked.")
    ans = Agent(llm).ask("q", backend)
    assert len(llm.prompts) == 1 and ans.text_source == "template"  # only the plan went to the model
    assert text("tool_" + step["tool"], "en") + " (" in ans.text


def test_every_tool_and_every_field_it_returns_has_a_name_in_all_languages():
    from af_agent.model import EventFilter
    from af_agent.planner import Step
    from af_agent.toolbox import FIELD_UNITS, STATE_UNITS, ToolBox
    from af_agent.wording import NOT_SHOWN, value_paths

    backend = make()
    backend.metrics_ = [{"name": "m", "scope": "track", "team_side": "A", "track_id": 7, "period_no": 1, "value": 81.5,
                         "unit": "%", "n_samples": 3, "ci_low": 80.0, "ci_high": 82.0}]
    tb, flt = ToolBox(backend), EventFilter(types=["shot"])
    results = [tb.rate(spec("A")), tb.aggregate(flt), tb.list_events(flt), tb.to_clips(flt), tb.state_at_events(flt),
               tb.get_metric("m")]
    keys = {p.rsplit(".", 1)[-1] for r in results for p in value_paths(r.data)} - NOT_SHOWN
    keys |= set(FIELD_UNITS) | set(STATE_UNITS)
    tools = {s.model_fields["tool"].annotation.__args__[0] for s in Step.__args__[0].__args__}
    assert tools == {r.tool for r in results}
    for lang, table in TEXTS.items():
        assert not {k for k in keys if "key_" + k not in table}, lang
        assert not {t for t in tools if "tool_" + t not in table}, lang


def test_a_metric_is_listed_with_the_team_and_the_player_it_belongs_to():
    from af_agent.toolbox import ToolBox
    from af_agent.wording import plain_results

    backend = make()
    row = {"name": "distance", "scope": "track", "period_no": None, "unit": "m", "ci_low": None, "ci_high": None}
    backend.metrics_ = [row | {"team_side": "A", "track_id": 7, "value": 81.5},
                        row | {"team_side": "B", "track_id": None, "value": None}]
    r = ToolBox(backend).get_metric("distance")
    line = plain_results({r.result_id: r.as_dict()}, "A", "ru")
    assert line == ("Показатель (distance): 1) охват: track, команда: наша команда, трек игрока: 7, значение: 81,5 m, "
                    "2) охват: track, команда: соперник, значение: нет данных.")


def test_a_list_that_is_cut_says_so():
    from af_agent.model import EventFilter
    from af_agent.toolbox import ToolBox
    from af_agent.wording import plain_results

    r = ToolBox(make()).list_events(EventFilter(types=["shot"]), limit=50)
    assert "more_found_than_listed" not in r.warnings and len(r.data["rows"]) > 10
    assert "(a part of what was found)" in plain_results({r.result_id: r.as_dict()}, "A")


def test_a_step_that_counts_mixed_episodes_too_says_that_its_numbers_differ():
    from af_agent.toolbox import ToolBox

    note = TEXTS["en"]["counts_all_episodes"]
    step = {"tool": "rate", "spec": spec("A").model_dump(exclude_none=True)}
    assert note not in Agent(FakeLLM(plan_json(steps=[step]))).ask("q", make()).text

    class Mixed(ToolBox):
        def compare_cohorts(self, group, baseline):
            r = super().compare_cohorts(group, baseline)
            r.warnings.append("mixed_clusters_excluded")
            return r

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("af_agent.planner.ToolBox", Mixed)
        ans = Agent(FakeLLM(plan_json(steps=[step]))).ask("q", make())
    assert ans.text.endswith(note)


@pytest.mark.parametrize("lang, expected", [("en", "42.0%"), ("ru", "42,0%"), ("kk", "42,0%")])
def test_the_decimal_sign_is_the_one_of_the_language(lang, expected):
    from af_agent.verifier import show

    assert show(RES["r"], "$.data.rate", lang) == expected


def test_the_placeholder_example_of_the_text_prompt_resolves_on_a_real_result():
    from af_agent.model import EventFilter
    from af_agent.planner import TEXT_SYSTEM
    from af_agent.toolbox import ToolBox

    r = ToolBox(make()).aggregate(EventFilter(types=["shot"]), group_by="team_side")
    example = re.search(r"\{\{\w+:(\$[^}]*)\}\}", TEXT_SYSTEM).group(1)  # the path the prompt names
    assert example == "$.data.rows.A"
    assert render(f"{{{{{r.result_id}:{example}}}}}", {r.result_id: r.as_dict()}) == "10"


def test_every_field_and_kind_the_plan_prompt_names_exists_in_the_schema():
    from af_agent.planner import PLAN_SYSTEM, ClipsStep, Plan

    schema = json.dumps(Plan.model_json_schema())
    for name in ("group", "baseline", "steps", "assumptions", "unsupported_reason", "outcome_is", "occurs"):
        assert f'"{name}"' in schema, name
    for kind in ("hypothesis", "descriptive", "episodes", "unsupported"):
        assert kind in PLAN_SYSTEM and kind in schema, kind
    assert ClipsStep.model_fields["tool"].annotation.__args__ == ("to_clips",)  # the step the prompt names


def test_the_warning_the_text_prompt_names_is_the_one_the_code_gives():
    from af_agent.planner import TEXT_SYSTEM
    from af_agent.toolbox import MORE_FOUND

    assert "more_found_than_listed" in TEXT_SYSTEM and MORE_FOUND == "more_found_than_listed"


@pytest.mark.parametrize("template", [
    "They lost the ball {{r:$.data.n}} times.", "Theirs: {{r:$.data.n}}.", "Their shots: {{r:$.data.n}}.",
    "Они потеряли мяч: {{r:$.data.n}}.", "У них {{r:$.data.n}}.", "Их удары: {{r:$.data.n}}.",
    "Олар: {{r:$.data.n}}.", "Олардың соққылары: {{r:$.data.n}}.",
])
def test_a_pronoun_names_the_other_team_too(template):
    ours = {"r": {"tool": "aggregate", "args": {"flt": {"team_side": "A"}}, "data": {"n": 40}}}
    theirs = {"r": {"tool": "aggregate", "args": {"flt": {"team_side": "B"}}, "data": {"n": 40}}}
    with pytest.raises(VerifyError) as e:
        render(template, ours, from_model=True, our_side="A")
    assert e.value.code == "wrong_team"
    assert "40" in render(template, theirs, from_model=True, our_side="A")


@pytest.mark.parametrize("template", ["Потери: всего их было {{r:$.data.n}}.", "Их всего {{r:$.data.n}}.", "Их {{r:$.data.n}}."])
def test_a_pronoun_that_stands_for_events_names_no_team(template):
    ours = {"r": {"tool": "aggregate", "args": {"flt": {"team_side": "A"}}, "data": {"n": 40}}}
    assert "40" in render(template, ours, from_model=True, our_side="A")


def test_a_count_with_a_field_is_not_called_a_mean():
    from af_agent.model import EventFilter
    from af_agent.toolbox import ToolBox
    from af_agent.wording import plain_results

    box = ToolBox(make())
    count, mean = (box.aggregate(EventFilter(types=["shot"]), op=op, field="confidence") for op in ("count", "mean"))
    assert "mean of" not in plain_results({"r": count.as_dict()}, "A")
    assert "mean of" in plain_results({"r": mean.as_dict()}, "A")


@pytest.mark.parametrize("template", [
    "Our shots: {{ours:$.data.n}}, {{theirs:$.data.n}}.", "Team A had {{ours:$.data.n}} and {{theirs:$.data.n}} shots.",
    "Наши удары: {{ours:$.data.n}} и {{theirs:$.data.n}}.",
])
def test_one_right_number_does_not_excuse_a_number_of_the_other_team(template):
    """Before, a sentence about our team passed when at least one of its numbers was ours."""
    results = {"ours": {"tool": "aggregate", "args": {"flt": {"team_side": "A"}}, "data": {"n": 40}},
               "theirs": {"tool": "aggregate", "args": {"flt": {"team_side": "B"}}, "data": {"n": 7}}}
    with pytest.raises(VerifyError) as e:
        render(template, results, from_model=True, our_side="A")
    assert e.value.code == "wrong_team"
    both = "We had {{ours:$.data.n}} shots. They had {{theirs:$.data.n}}."
    assert "40" in render(both, results, from_model=True, our_side="A")


@pytest.mark.parametrize("template, our_side", [
    ("Наши удары: {{ours:$.data.n}}, их {{theirs:$.data.n}}.", "A"), ("Наши удары — {{ours:$.data.n}}, их — {{theirs:$.data.n}}.", "A"),
    ("Мы сделали {{ours:$.data.n}} ударов, гости {{theirs:$.data.n}}.", "A"),
    ("Мы сделали {{ours:$.data.n}} ударов, вторая команда {{theirs:$.data.n}}.", "A"),
    ("Команды A и B нанесли {{ours:$.data.n}} и {{theirs:$.data.n}} ударов.", "A"),
    ("Біз {{ours:$.data.n}} соққы жасадық, басқа команда {{theirs:$.data.n}}.", "A"),
    ("We had {{ours:$.data.n}} shots, the other side {{theirs:$.data.n}}.", "A"),
    ("Our team had {{ours:$.data.n}} shots, and the visitors {{theirs:$.data.n}}.", "A"),
    ("We had {{ours:$.data.n}} and allowed them {{theirs:$.data.n}}.", "A"),
    ("Team A and B had {{ours:$.data.n}} and {{theirs:$.data.n}} shots.", None),
    ("Team A had {{ours:$.data.n}}, the opponent {{theirs:$.data.n}}.", None),
    ("Team A had {{ours:$.data.n}} shots, its opponent {{theirs:$.data.n}}.", "B"),
])
def test_a_sentence_about_both_teams_may_have_the_numbers_of_both(template, our_side):
    results = {"ours": {"tool": "aggregate", "args": {"flt": {"team_side": "A"}}, "data": {"n": 40}},
               "theirs": {"tool": "aggregate", "args": {"flt": {"team_side": "B"}}, "data": {"n": 7}}}
    text_ = render(template, results, from_model=True, our_side=our_side)
    assert "40" in text_ and "7" in text_


@pytest.mark.parametrize("template, fine", [
    ("Our shots: {{all:$.data.n}}.", False), ("Наши удары: {{all:$.data.n}}.", False), ("Team B had {{all:$.data.n}} shots.", False),
    ("In our match there were {{all:$.data.n}} shots.", True), ("В нашем матче было {{all:$.data.n}} ударов.", True),
    ("Shots: {{all:$.data.n}}.", True), ("We and the opponent had {{all:$.data.n}} shots.", True),
])
def test_the_number_of_the_whole_match_is_not_the_number_of_a_team(template, fine):
    results = {"all": {"tool": "aggregate", "args": {"flt": {"types": ["shot"]}}, "data": {"n": 47}}}
    if fine:
        assert "47" in render(template, results, from_model=True, our_side="A")
        return
    with pytest.raises(VerifyError) as e:
        render(template, results, from_model=True, our_side="A")
    assert e.value.code == "wrong_team"
