import pytest

from af_agent.memory_backend import MemoryBackend
from af_agent.model import Event, EventFilter, FollowedBySpec, Period, Predicate, ToolError
from af_agent.toolbox import ToolBox
from af_agent.verifier import render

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


def spec(side, **kw):
    return FollowedBySpec(trigger=EventFilter(types=["possession_loss"], team_side=side),
                          predicate=Predicate(type_code="shot", within_ms=5000, team="opponent"), **kw)


def test_describe_data():
    r = ToolBox(make()).describe_data()
    assert r.data["event_counts"] == {"possession_loss": 80, "shot": 40}
    assert r.data["zones"] and len(r.data["periods"]) == 2


def test_followed_by_counts_and_rate():
    r = ToolBox(make()).followed_by(spec("A"))
    assert (r.data["k"], r.data["n"], r.data["rate"]) == (30, 40, 0.75)
    assert len(r.event_refs) == 30 and not r.truncated


def test_negated_predicate_gives_complement():
    s = spec("A")
    s.predicate.occurs = False
    assert ToolBox(make()).followed_by(s).data["rate"] == 0.25


def test_censored_windows_are_not_counted_as_misses():
    ev = [Event("a", "possession_loss", 298_000, "A", 1, None, 0.9),
          Event("b", "possession_loss", 100_000, "A", 1, None, 0.9),
          Event("c", "shot", 102_000, "B", 1, "fail", 0.9)]
    r = ToolBox(MemoryBackend("football", ev, PERIODS)).followed_by(spec("A"))
    assert (r.data["n_triggers"], r.data["n_censored"], r.data["k"], r.data["n"]) == (2, 1, 1, 1)


def test_window_does_not_cross_period_boundary():
    ev = [Event("a", "possession_loss", 297_000, "A", 1, None, 0.9),
          Event("c", "shot", 301_000, "B", 2, "fail", 0.9)]
    r = ToolBox(MemoryBackend("football", ev, PERIODS)).followed_by(spec("A"))
    assert r.data["k"] == 0  # the shot is in period 2


def test_dedupe_collapses_bursts_per_team():
    ev = [Event(f"a{i}", "possession_loss", 10_000 + i * 500, "A", 1, None, 0.9) for i in range(4)]
    tb = ToolBox(MemoryBackend("football", ev, PERIODS, event_types_=["possession_loss", "shot"]))
    assert tb.followed_by(spec("A")).data["n_triggers"] == 4
    assert tb.followed_by(spec("A", dedupe_ms=3000)).data["n_triggers"] == 1


def test_compare_cohorts_confirms_a_real_effect():
    tb = ToolBox(make())
    r = tb.compare_cohorts(spec("A"), spec("B"))
    d = r.data
    assert d["group"]["rate"] == 0.75 and d["baseline"]["rate"] == 0.25
    assert d["verdict"] == "confirmed" and d["reason"] == "effect_above_threshold"
    assert d["diff_pp"] == pytest.approx(50.0) and d["ci_low_pp"] > 0 and d["p_value"] < 0.001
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
        tb.followed_by(FollowedBySpec(trigger=LOSS, predicate=Predicate(type_code="goal", within_ms=1000)))
    assert e.value.code == "unknown_event_type"


def test_call_budget():
    tb = ToolBox(make(), max_calls=2)
    tb.describe_data()
    tb.describe_data()
    with pytest.raises(ToolError) as e:
        tb.describe_data()
    assert e.value.code == "call_budget_exceeded"


def test_result_ids_are_deterministic_and_track_corrections():
    a = ToolBox(make()).followed_by(spec("A")).result_id
    assert a == ToolBox(make()).followed_by(spec("A")).result_id
    assert a != ToolBox(make(version=1)).followed_by(spec("A")).result_id
    assert a != ToolBox(make()).followed_by(spec("B")).result_id


def test_aggregate_group_by_and_share():
    tb = ToolBox(make())
    r = tb.aggregate(EventFilter(types=["possession_loss"]), group_by="team_side")
    assert r.data["rows"] == {"A": 40, "B": 40}
    s = tb.aggregate(EventFilter(), op="share", group_by="type_code")
    assert s.data["rows"]["possession_loss"] == pytest.approx(80 / 120)
    with pytest.raises(ToolError):
        tb.aggregate(EventFilter(), op="mean", field="nope")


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


def test_metric_state_and_clips():
    be = make()
    be.metrics_ = [{"name": "pass_accuracy", "scope": "team", "team_side": "A", "value": 81.5}]
    be.team_state_ = {("A", 1000): {"width_cm": 3000}, ("A", 7000): {"width_cm": 5000}}
    tb = ToolBox(be)
    assert tb.get_metric("pass_accuracy", team_side="A").data["rows"][0]["value"] == 81.5
    with pytest.raises(ToolError):
        tb.get_metric("nope")
    r = tb.state_at_events(EventFilter(types=["possession_loss"], team_side="A"), field="width_cm")
    assert r.data["n"] == 2 and r.data["mean"] == 4000
    c = tb.to_clips(["e:0", "e:1"], before_ms=500, after_ms=1000)
    assert c.data["clips"][0] == {"event_ref": "e:0", "t_start_ms": 500, "t_end_ms": 2000}
    with pytest.raises(ToolError) as e:
        tb.to_clips(["zzz"])
    assert e.value.code == "unknown_event_ref"
