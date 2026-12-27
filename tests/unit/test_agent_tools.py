import pytest

from af_agent.model import CohortSpec, Event, EventFilter, Period, Predicate, ToolError
from af_agent.toolbox import ToolBox
from af_agent.verifier import render
from af_agent.wording import plain_results
from tests.agent_fakes import MemoryBackend

PERIODS = [Period(1, 0, 300_000), Period(2, 300_000, 600_000)]
LOSS = EventFilter(types=["possession_loss"])


def period_of(t):
    return 1 if t < 300_000 else 2


def make(shot_conf_a=0.9, version=0):
    """80 possession losses 6 s apart: 30/40 of team A's and 10/40 of team B's are followed by an opponent shot."""
    ev = []
    for i in range(80):
        t, side = 1000 + i * 6000, "A" if i < 40 else "B"
        k = i if i < 40 else i - 40
        followed = k < (30 if side == "A" else 10)
        ev.append(Event(f"e:{i}", "possession_loss", t, side, period_of(t), None, 0.9, 5000 + i * 100, 3400))
        if followed:
            conf = shot_conf_a if side == "A" else 0.9
            ev.append(Event(f"s:{i}", "shot", t + 2000, "B" if side == "A" else "A", period_of(t), "fail", conf,
                            9000, 3400))
    return MemoryBackend("football", ev, PERIODS, event_types_=["possession_loss", "shot", "pass"], version=version)


def losses(times, side="A", period=1, **kw):
    return [Event(f"l{t}", "possession_loss", t, side, period, None, 0.9, **kw) for t in times]


def shots(times, side="B", period=1):
    return [Event(f"s{t}", "shot", t, side, period, "fail", 0.9) for t in times]


TYPES = ["pass", "possession_loss", "set_piece", "shot"]


def box(events, **kw):
    return ToolBox(MemoryBackend("football", events, PERIODS, event_types_=TYPES, **kw))


def spec(side, **kw):
    return CohortSpec(trigger=EventFilter(types=["possession_loss"], team_side=side),
                          predicate=Predicate(type_code="shot", within_ms=5000, team="opponent"), **kw)


def test_describe_data():
    r = ToolBox(make()).describe_data()
    assert r.data["event_counts"] == {"possession_loss": 80, "shot": 40}
    assert r.data["zones"] and len(r.data["periods"]) == 2


def test_followed_by_counts_and_rate():
    r = ToolBox(make()).rate(spec("A"))
    assert (r.data["k"], r.data["n"], r.data["rate"]) == (30, 40, 0.75)
    assert len(r.event_refs) == 30 and not r.truncated


def test_negated_predicate_gives_complement():
    s = spec("A")
    s.predicate.occurs = False
    assert ToolBox(make()).rate(s).data["rate"] == 0.25


def test_censored_windows_are_not_counted_as_misses():
    ev = [Event("a", "possession_loss", 298_000, "A", 1, None, 0.9),
          Event("b", "possession_loss", 100_000, "A", 1, None, 0.9),
          Event("c", "shot", 102_000, "B", 1, "fail", 0.9)]
    r = ToolBox(MemoryBackend("football", ev, PERIODS)).rate(spec("A"))
    assert (r.data["n_triggers"], r.data["n_censored"], r.data["k"], r.data["n"]) == (2, 1, 1, 1)


def test_window_does_not_cross_period_boundary():
    ev = [Event("a", "possession_loss", 297_000, "A", 1, None, 0.9),
          Event("c", "shot", 301_000, "B", 2, "fail", 0.9)]
    r = ToolBox(MemoryBackend("football", ev, PERIODS)).rate(spec("A"))
    assert r.data["k"] == 0  # the shot is in period 2


def test_dedupe_collapses_bursts_per_team():
    ev = [Event(f"a{i}", "possession_loss", 10_000 + i * 500, "A", 1, None, 0.9) for i in range(4)]
    tb = ToolBox(MemoryBackend("football", ev, PERIODS, event_types_=["possession_loss", "shot"]))
    assert tb.rate(spec("A")).data["n_triggers"] == 4
    assert tb.rate(spec("A", dedupe_ms=3000)).data["n_triggers"] == 1


def test_compare_cohorts_confirms_a_real_effect():
    tb = ToolBox(make())
    r = tb.compare_cohorts(spec("A"), spec("B"))
    d = r.data
    assert d["group"]["rate"] == 0.75 and d["baseline"]["rate"] == 0.25
    assert d["verdict"] == "confirmed" and d["reason"] == "effect_above_threshold"
    assert d["diff_pp"] == pytest.approx(50.0) and d["ci_low_pp"] > 0 and "p_value" not in d
    text = render("Group {{%s:$.data.group.rate}} vs baseline {{%s:$.data.baseline.rate}}, verdict {{%s:$.data.verdict}}"
                  % ((r.result_id,) * 3), {r.result_id: r.as_dict()})
    assert text == "Group 75.0% vs baseline 25.0%, verdict confirmed"


def test_sensitivity_flags_dependence_on_low_confidence_events():
    r = ToolBox(make(shot_conf_a=0.3)).compare_cohorts(spec("A"), spec("B"))
    assert (r.data["verdict"], r.data["reason"]) == ("insufficient", "depends_on_recognition_quality")


def test_overlapping_groups_are_rejected():
    with pytest.raises(ToolError) as e:
        ToolBox(make()).compare_cohorts(spec("A"), spec("A"))
    assert e.value.code == "groups_overlap"


def test_few_episodes_is_insufficient():
    ev = [Event(f"a{i}", "possession_loss", 10_000 + i * 10_000, "A", 1, None, 0.9) for i in range(3)]
    ev += [Event(f"b{i}", "possession_loss", 100_000 + i * 10_000, "B", 1, None, 0.9) for i in range(3)]
    r = ToolBox(MemoryBackend("football", ev, PERIODS, event_types_=["possession_loss", "shot"])
                ).compare_cohorts(spec("A"), spec("B"))
    assert r.data["reason"] == "few_episodes"


def test_validation_errors_are_structured():
    tb = ToolBox(make())
    with pytest.raises(ToolError) as e:
        tb.aggregate(EventFilter(types=["goal"]))
    assert e.value.code == "unknown_event_type" and "shot" in e.value.params["known"]
    with pytest.raises(ToolError) as e:
        tb.list_events(EventFilter(zone="nowhere"))
    assert e.value.code == "unknown_zone"
    with pytest.raises(ToolError) as e:
        tb.rate(CohortSpec(trigger=LOSS, predicate=Predicate(type_code="goal", within_ms=1000)))
    assert e.value.code == "unknown_event_type"


def test_call_budget():
    tb = ToolBox(make(), max_calls=2)
    tb.describe_data()
    tb.describe_data()
    with pytest.raises(ToolError) as e:
        tb.describe_data()
    assert e.value.code == "call_budget_exceeded"


def test_result_ids_are_deterministic_and_track_corrections():
    a = ToolBox(make()).rate(spec("A")).result_id
    assert a == ToolBox(make()).rate(spec("A")).result_id
    assert a != ToolBox(make(version=1)).rate(spec("A")).result_id
    assert a != ToolBox(make()).rate(spec("B")).result_id


def test_aggregate_group_by_and_share():
    tb = ToolBox(make())
    r = tb.aggregate(EventFilter(types=["possession_loss"]), group_by="team_side")
    assert r.data["rows"] == {"A": 40, "B": 40}
    s = tb.aggregate(EventFilter(), op="share", group_by="type_code")
    assert s.data["rows"]["possession_loss"] == pytest.approx(80 / 120)
    with pytest.raises(ToolError):
        tb.aggregate(EventFilter(), op="mean")


def test_zone_filter_uses_attack_normalized_coordinates():
    ev = [Event("a", "pass", 1000, "A", 1, None, 0.9, 10_000, 3400),  # final third, central
          Event("b", "pass", 2000, "A", 1, None, 0.9, 1000, 3400)]  # own third
    tb = ToolBox(MemoryBackend("football", ev, PERIODS))
    assert tb.list_events(EventFilter(zone="final_third")).event_refs == ["a"]


def test_list_events_cap_and_truncation_flag():
    ev = [Event(f"e:{i}", "pass", i * 10, "A", 1, None, 0.9) for i in range(300)]
    tb = ToolBox(MemoryBackend("football", ev, PERIODS))
    assert len(tb.list_events(EventFilter(), limit=500).event_refs) == 50
    r = tb.aggregate(EventFilter())
    assert r.n == 300 and r.truncated is True and len(r.event_refs) == 200
    assert r.warnings == []  # only the references are cut, the count itself is complete


def test_a_list_that_shows_a_part_says_so():
    ev = [Event(f"e:{i}", "pass", i * 10, "A", 1, None, 0.9) for i in range(8)]
    tb = ToolBox(MemoryBackend("football", ev, PERIODS))
    for tool in (tb.list_events, tb.to_clips):
        part, full = tool(EventFilter(), limit=5), tool(EventFilter(), limit=20)
        assert part.truncated and part.warnings == ["more_found_than_listed"]
        assert not full.truncated and full.warnings == []
        assert "a part of what was found" in plain_results({part.result_id: part.as_dict()}, "A")
        assert "a part of what was found" not in plain_results({full.result_id: full.as_dict()}, "A")


def test_metric_and_state():
    be = make()
    be.metrics_ = [{"name": "pass_accuracy", "scope": "team", "team_side": "A", "value": 81.5, "unit": "%"}]
    be.team_state_ = {("A", 1000): {"width_cm": 3000}, ("A", 7000): {"width_cm": 5000}}
    tb = ToolBox(be)
    assert tb.get_metric("pass_accuracy", team_side="A").data["rows"][0]["value"] == 81.5
    with pytest.raises(ToolError) as e:
        tb.get_metric("nope")
    assert e.value.params["known"] == ["pass_accuracy"]
    r = tb.state_at_events(EventFilter(types=["possession_loss"], team_side="A"), field="width_cm")
    assert r.data["n"] == 2 and r.data["mean"] == 4000


def test_a_window_cut_by_the_end_of_the_period_is_left_out_even_if_it_has_a_hit():
    """Counting the hits and dropping the misses of cut windows would raise the rate."""
    ev = losses([100_000, 297_000, 298_000]) + shots([298_500])
    d = box(ev).rate(spec("A")).data
    assert (d["n_triggers"], d["n_censored"], d["k"], d["n"]) == (3, 2, 0, 1)


def test_the_followed_event_type_of_a_comparison_is_checked():
    s = CohortSpec(trigger=EventFilter(types=["possession_loss"], team_side="A"),
                   predicate=Predicate(type_code="goal", within_ms=1000))
    with pytest.raises(ToolError) as e:
        ToolBox(make()).compare_cohorts(s, s.model_copy(update={"trigger": EventFilter(team_side="B")}))
    assert e.value.code == "unknown_event_type"


def test_groups_must_be_measured_in_the_same_way():
    with pytest.raises(ToolError) as e:
        ToolBox(make()).compare_cohorts(spec("A"), CohortSpec(trigger=spec("B").trigger, outcome_is="success"))
    assert e.value.code == "measures_differ"


def test_share_of_successful_events_can_be_compared():
    # the outcomes are spread over the passes: a block of failures in ten seconds would count as one episode
    ev = [
        Event(
            f"p{i}",
            "pass",
            i * 1000,
            "A",
            1 if i < 100 else 2,
            "success" if (i * 37) % 100 < (90 if i < 100 else 50) else "fail",
            0.9,
        )
        for i in range(200)
    ]
    ev.append(Event("x", "pass", 250_000, "A", 2, None, 0.9))  # the outcome is unknown: not counted

    def in_period(n):
        return CohortSpec(trigger=EventFilter(types=["pass"], team_side="A", period_no=n), outcome_is="success")

    d = box(ev).compare_cohorts(in_period(1), in_period(2)).data
    assert (d["group"]["rate"], d["baseline"]["rate"], d["baseline"]["n"]) == (0.9, 0.5, 100)
    assert d["verdict"] == "confirmed" and d["min_effect_pp"] == 5.0  # the threshold of the metric pass_accuracy
    assert ToolBox(make()).compare_cohorts(spec("A"), spec("B")).data["min_effect_pp"] == 10.0


def test_filter_by_length_and_kind_of_a_pass():
    ev = [Event(f"p{i}", "pass", i * 1000, "A", 1, None, 0.9, attrs={"restart_kind": "goal_kick",
                                                                      "pass_length_cm": 1000 * i}) for i in range(6)]
    ev.append(Event("q", "pass", 9000, "A", 1, None, 0.9))
    tb = box(ev)
    kicks = {"types": ["pass"], "attrs": {"restart_kind": "goal_kick"}}
    assert tb.list_events(EventFilter(**kicks, attr_min={"pass_length_cm": 3000})).event_refs == ["p3", "p4", "p5"]
    assert tb.list_events(EventFilter(**kicks, attr_max={"pass_length_cm": 2999})).event_refs == ["p0", "p1", "p2"]
    for bad in ({"attrs": {"speed": 1}}, {"attr_min": {"restart_kind": 1}}, {"attrs": {"restart_kind": "kickoff"}}):
        with pytest.raises(ToolError) as e:
            tb.list_events(EventFilter(types=["pass"], **bad))
        assert e.value.code == "unknown_attribute", bad


def test_zones_do_not_overlap_and_can_be_excluded():
    edge = 10_500 // 3
    ev = [Event("own", "pass", 1, "A", 1, None, 0.9, 0, 0), Event("edge", "pass", 2, "A", 1, None, 0.9, edge, 100),
          Event("goal_line", "pass", 3, "A", 1, None, 0.9, 10_500, 6_800),
          Event("outside", "pass", 4, "A", 1, None, 0.9, 10_530, -20), Event("nowhere", "pass", 5, "A", 1, None, 0.9)]
    tb = box(ev)

    def refs(**f):
        return tb.list_events(EventFilter(**f)).event_refs

    assert refs(zone="own_third") == ["own"] and refs(zone="middle_third") == ["edge"]
    assert refs(zone="final_third") == ["goal_line", "outside"]  # a ball just over the line belongs to the nearest zone
    assert refs(not_in_zone="final_third") == ["own", "edge"]  # an unknown position is in neither group


def test_events_can_be_ordered_by_confidence_and_turned_into_clips():
    ev = [Event(f"s{i}", "shot", 10_000 * (i + 1), "A", 1, None, c) for i, c in enumerate([0.5, 0.9, 0.7])]
    tb = box(ev)
    assert tb.list_events(EventFilter(types=["shot"]), order_by="confidence", limit=2).event_refs == ["s1", "s2"]
    c = tb.to_clips(EventFilter(types=["shot"]), order_by="confidence", limit=1, before_ms=500, after_ms=1000)
    assert c.data["clips"] == [{"event_ref": "s1", "t_start_ms": 19_500, "t_end_ms": 21_000}]


def test_result_keeps_the_arguments_it_was_computed_with():
    r = ToolBox(make()).rate(spec("A"))
    assert r.args["spec"]["trigger"]["team_side"] == "A"


def test_description_tells_what_the_plan_can_use():
    be = make()
    be.metrics_ = [{"name": "pass_accuracy", "scope": "team", "team_side": "A", "value": 81.5, "unit": "%"}]
    d = ToolBox(be).describe_data().data
    assert d["our_side"] == "A"
    assert d["metrics"] == [{"name": "pass_accuracy", "unit": "%", "scopes": ["team"]}]
    assert "pass_length_cm" in d["attributes"]["pass"]


@pytest.mark.parametrize("bad", [
    {"trigger": {}, "predicate": {"type_code": "shot", "within_ms": 1000}, "typo": 1},
    {"trigger": {"kind": "shot"}, "predicate": {"type_code": "shot", "within_ms": 1000}},
    {"trigger": {}}, {"trigger": {"outcome": "success"}, "outcome_is": "success"},
    {"trigger": {}, "outcome_is": "success", "predicate": {"type_code": "shot", "within_ms": 1000}}])
def test_misspelled_or_incomplete_specs_are_refused(bad):
    with pytest.raises(ValueError):
        CohortSpec.model_validate(bad)


def test_groups_without_events_are_shown_as_zero():
    ev = [Event("s", "shot", 400_000, "B", 2, None, 0.9)]
    tb = box(ev)
    assert tb.aggregate(EventFilter(types=["shot"]), group_by="team_side").data["rows"] == {"A": 0, "B": 1}
    assert tb.aggregate(EventFilter(types=["shot"]), group_by="period_no").data["rows"] == {"1": 0, "2": 1}
    d = tb.aggregate(EventFilter(types=["shot", "pass"]), op="share", group_by="type_code").data
    assert d["rows"] == {"pass": 0.0, "shot": 1.0}
    assert tb.aggregate(EventFilter(types=["shot"], team_side="B"), group_by="team_side").data["rows"] == {"B": 1}
    assert tb.aggregate(EventFilter(types=["pass"])).data["rows"] == {"all": 0}
    mean = tb.aggregate(EventFilter(types=["shot"]), op="mean", field="t_ms", group_by="team_side").data["rows"]
    assert mean == {"A": None, "B": 400_000}


def test_groups_measured_with_different_dedupe_are_refused():
    with pytest.raises(ToolError) as e:
        ToolBox(make()).compare_cohorts(spec("A", dedupe_ms=5000), spec("B"))
    assert e.value.code == "measures_differ" and "dedupe_ms" in e.value.params["hint"]


def test_the_window_is_open_at_the_trigger_and_closed_at_its_end():
    def k(*times):
        return box(losses([10_000]) + shots(times)).rate(spec("A")).data["k"]

    assert [k(9_999), k(10_000), k(10_001), k(15_000), k(15_001)] == [0, 0, 1, 1, 0]
    assert k(9_000, 16_000) == 0 and k(9_000, 12_000, 16_000) == 1
    # a hit of the wrong team does not hide the right one behind it
    assert box(losses([10_000]) + shots([11_000], side="A") + shots([12_000])).rate(spec("A")).data["k"] == 1


@pytest.mark.parametrize("flt, group_by", [
    ({"types": ["shot"]}, None), ({"team_side": "A"}, "team_side"), ({"types": ["shot"]}, "type_code"), ({"period_no": 1}, "period_no"),
])
def test_a_share_of_the_same_events_is_refused(flt, group_by):
    """It was always 100 %: "what share of our shots was on target" got "100 %" as a computed fact."""
    with pytest.raises(ToolError) as e:
        ToolBox(make()).aggregate(EventFilter(**flt), op="share", group_by=group_by)
    assert e.value.code == "bad_aggregate" and "rate" in e.value.params["hint"]
    ToolBox(make()).aggregate(EventFilter(**flt), op="count", group_by=group_by)  # counting them is fine
