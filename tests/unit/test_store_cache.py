

import pytest

from af_pipeline.cache import artifact_complete, compute_cache_key
from af_pipeline.stages.mock import Detect, Events
from af_pipeline.store import LocalStore, attempt_prefix, commit_files, is_missing


def test_a_cache_hit_needs_every_file_of_its_manifest(tmp_path):
    st = LocalStore(tmp_path)
    prefix = attempt_prefix("run", "detect", 1)
    commit_files(st, prefix, {"a.json": b"1", "b.json": b"2"})
    assert artifact_complete(st, prefix)
    (tmp_path / prefix / "b.json").unlink()  # the manifest and _SUCCESS are still there
    assert not artifact_complete(st, prefix)


def test_a_missing_object_is_not_an_outage(tmp_path):
    st = LocalStore(tmp_path)
    with pytest.raises(FileNotFoundError) as e:
        st.get("runs/none/x")
    assert is_missing(e.value)
    assert not is_missing(OSError("disk on fire"))


def test_local_store_roundtrip_and_no_tmp_leftovers(tmp_path):
    st = LocalStore(tmp_path)
    st.put("runs/r/s/a1/f.bin", b"abc")
    assert st.get("runs/r/s/a1/f.bin") == b"abc"
    assert st.exists("runs/r/s/a1/f.bin")
    assert st.list("runs/r/s/") == ["runs/r/s/a1/f.bin"]
    assert st.delete_prefix("runs/r/") == 1
    assert not st.exists("runs/r/s/a1/f.bin")


def test_local_store_rejects_path_traversal(tmp_path):
    st = LocalStore(tmp_path / "root")
    with pytest.raises(ValueError):
        st.put("../evil", b"x")


def test_output_hash_depends_on_content_only(tmp_path):
    st = LocalStore(tmp_path)
    files = {"a.json": b"1", "b.json": b"2"}
    h1 = commit_files(st, attempt_prefix("run", "detect", 1), files)
    h2 = commit_files(st, attempt_prefix("run", "detect", 2), dict(reversed(list(files.items()))))
    h3 = commit_files(st, attempt_prefix("run", "detect", 3), {"a.json": b"1", "b.json": b"3"})
    assert h1 == h2 != h3
    assert st.exists("runs/run/detect/a1/_SUCCESS") and st.exists("runs/run/detect/a1/manifest.json")


def cfg(**mock):
    return {"chunk_ms": 120000, "analysis_fps": 10, "mock": {"seed": 5, "players_per_team": None, **mock}}


def key(impl, config, deps, external=None, plugin="football@1"):
    return compute_cache_key(impl, config, deps, external or {}, plugin)


def test_cache_key_stable_and_selective():
    d = Detect()
    k = key(d, cfg(), {"probe": "h"})
    assert k == key(d, cfg(), {"probe": "h"})
    assert k != key(d, cfg(), {"probe": "other"})
    changed = cfg()
    changed["chunk_ms"] = 60000
    assert k != key(d, changed, {"probe": "h"})
    # events do not depend on chunk_ms, so nothing is recomputed
    e = Events()
    assert key(e, cfg(), {"game_state": "h"}) == key(e, changed, {"game_state": "h"})
    # external input (manual calibration) changes the key
    assert k != key(d, cfg(), {"probe": "h"}, {"manual": [1, "x"]})
    # a new version of the sport plugin repeats the events, but not the detection
    assert k == key(d, cfg(), {"probe": "h"}, plugin="football@2")
    assert key(e, cfg(), {"game_state": "h"}) != key(e, cfg(), {"game_state": "h"}, plugin="football@2")




def test_model_files_are_part_of_the_key_and_a_missing_one_is_not_an_outage(tmp_path):
    from af_pipeline.cache import MissingWeights, weights_digest

    class WithWeights(Detect):
        name = "detect"

    model = tmp_path / "model.bin"
    model.write_bytes(b"v1")
    impl = WithWeights()
    impl.weights = (str(model),)
    k1 = compute_cache_key(impl, cfg(), {}, {}, "football@1", weights_digest(impl.weights))
    model.write_bytes(b"v2")  # same name, other content: the stage must be computed again
    k2 = compute_cache_key(impl, cfg(), {}, {}, "football@1", weights_digest(impl.weights))
    assert k1 != k2
    assert k1 != key(impl, cfg(), {})  # the key has the weights; a stage without them gets no such field
    model.unlink()
    with pytest.raises(MissingWeights):
        weights_digest(impl.weights)


def test_a_stage_without_weights_keeps_its_key():
    d = Detect()
    assert key(d, cfg(), {"probe": "h"}) == compute_cache_key(d, cfg(), {"probe": "h"}, {}, "football@1", "anything")


def test_a_setting_outside_the_declared_keys_cannot_be_read(tmp_path):
    import threading

    from af_common.settings import Settings
    from af_pipeline.stages.base import PermanentStageError, StageContext

    ctx = StageContext(db=None, store=LocalStore(tmp_path), settings=Settings(), run={"id": "r"}, match={"id": "m"},
                       assets=[], config={"chunk_ms": 1, "mock": {"fail": None}}, stage="detect", attempt=1,
                       stage_run_id="s", deps={}, cancel=threading.Event(), declared_keys=("analysis_fps",))
    with pytest.raises(PermanentStageError, match="chunk_ms"):
        ctx.cfg("chunk_ms")
    assert ctx.cfg("mock.fail") is None  # the test switch is allowed, it is not part of the key on purpose


def test_a_new_version_of_a_stage_gets_a_new_key():
    class Newer(Detect):
        version = "mock-2"

    d = Detect()
    assert key(d, cfg(), {"probe": "h"}) != key(Newer(), cfg(), {"probe": "h"})
