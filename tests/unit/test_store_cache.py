import pytest

from af_pipeline.cache import compute_cache_key
from af_pipeline.stages.mock import Detect, Events
from af_pipeline.store import LocalStore, attempt_prefix, commit_files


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


def test_cache_key_stable_and_selective():
    d = Detect()
    k = compute_cache_key(d, cfg(), {"probe": "h"}, {})
    assert k == compute_cache_key(d, cfg(), {"probe": "h"}, {})
    assert k != compute_cache_key(d, cfg(), {"probe": "other"}, {})
    changed = cfg()
    changed["chunk_ms"] = 60000
    assert k != compute_cache_key(d, changed, {"probe": "h"}, {})
    # events do not depend on chunk_ms, so nothing is recomputed
    e = Events()
    assert compute_cache_key(e, cfg(), {"game_state": "h"}, {}) == compute_cache_key(
        e, changed, {"game_state": "h"}, {})
    # external input (manual calibration) changes the key
    assert k != compute_cache_key(d, cfg(), {"probe": "h"}, {"manual": [1, "x"]})
