import pytest

from af_contracts import (STAGE_DEFS, STAGES, Queue, deps_of, downstream_of, queue_of, ready_stages,
                          validate_graph)


def test_graph_is_valid_and_topological():
    validate_graph()
    assert STAGES[0] == "probe" and STAGES[-1] == "finalize"


def test_finalize_is_the_only_sink():
    used = {d for s in STAGES for d in deps_of(s)}
    assert set(STAGES) - used == {"finalize"}


def test_queues():
    assert {s for s in STAGES if queue_of(s) == Queue.GPU} == {"calibrate", "detect", "teams"}


def test_calibrate_and_detect_start_in_parallel_after_probe():
    st = {s: "pending" for s in STAGES}
    st["probe"] = "succeeded"
    assert set(ready_stages(st)) == {"proxy", "calibrate", "detect"}


def test_waiting_calibration_blocks_only_dependents():
    st = {s: "pending" for s in STAGES}
    st.update(probe="succeeded", proxy="succeeded", calibrate="waiting_for_input", detect="succeeded")
    assert ready_stages(st) == ["track"]
    st.update(track="succeeded", teams="succeeded")
    assert ready_stages(st) == []  # game_state waits for calibration
    assert "game_state" in downstream_of("calibrate")
    assert "detect" not in downstream_of("calibrate")


def test_only_pending_stages_are_ready():
    st = {s: "succeeded" for s in STAGES}
    assert ready_stages(st) == []


def test_unknown_dependency_is_rejected(monkeypatch):
    from af_contracts import stages

    bad = stages.StageDef("x", ("nope",), Queue.CPU)
    monkeypatch.setattr(stages, "_DEFS", (bad,))
    with pytest.raises(ValueError):
        stages.validate_graph()
    assert STAGE_DEFS  # the original dict is untouched
