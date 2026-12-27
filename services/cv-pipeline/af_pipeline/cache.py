"""Stage cache key and reuse of results within one match.

Key = hash(stage name, implementation version, version of the sport plugin if the stage uses it, output_hash of the
dependencies, relevant part of config, external inputs such as manual calibration). Only the listed dependencies are in it, so
a stage may read nothing else: ``StageContext.upstream`` and ``StageContext.cfg`` refuse what is not declared.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from af_common.db import Conn, Row
from af_common.hashing import sha256_file, stable_hash
from af_pipeline.stages.base import StageImpl
from af_pipeline.store import MANIFEST, SUCCESS, ArtifactStore, is_missing, read_manifest


class MissingWeights(Exception):
    """A model file of a stage is not in the worker. Not an outage: the image or the setup is wrong."""


_digests: dict[tuple[str, int, int], str] = {}


def weights_digest(paths: tuple[str, ...]) -> str:
    """Content hash of the model files of a stage. Read once per file and version: the key is looked up while the run
    row is locked, so the files must be hashed before that transaction opens (see Dispatcher._pass)."""
    out: dict[str, str] = {}
    for p in paths:
        try:
            st = os.stat(p)
        except OSError as e:
            raise MissingWeights(f"model file {os.path.basename(p)} is not in the worker") from e
        k = (p, st.st_mtime_ns, st.st_size)
        if k not in _digests:
            _digests[k] = sha256_file(Path(p))
        out[p] = _digests[k]
    return stable_hash(out)


def compute_cache_key(
    impl: StageImpl,
    config: Mapping[str, Any],
    dep_hashes: Mapping[str, str],
    external: Mapping[str, Any],
    plugin: str,
    weights: str | None = None,
) -> str:
    """``plugin`` is ``af_sports.sport_version`` of the sport of the match. It counts only for the stages that use the
    plugin, so a new version of it does not repeat detection and tracking. ``weights`` is ``weights_digest`` of the
    model files of a stage that has any."""
    return stable_hash({
        "stage": impl.name,
        "impl_version": impl.version,
        "deps": dict(sorted(dep_hashes.items())),
        "config": impl.config_fingerprint(config),
        "external": dict(external),
        **({"plugin": plugin} if impl.uses_plugin else {}),
        **({"weights": weights or ""} if impl.weights else {}),
    })


def find_hit(conn: Conn, match_id: uuid.UUID | str, stage: str, key: str) -> Row | None:
    """Successful stage of the same match with the same key (the most recent one). Runs whose files are about to be removed
    offer nothing, see ``retention``."""
    return conn.execute(
        "select s.id, s.artifact_prefix, s.output_hash, s.quality, s.gate, s.warnings"
        "  from perception.stage_run s join perception.run r on r.id = s.run_id"
        " where r.match_id = %s and s.stage = %s and s.cache_key = %s and s.status = 'succeeded'"
        "   and s.output_hash is not null and s.artifact_prefix is not null and r.files_expired_at is null"
        " order by s.finished_at desc limit 1",
        [match_id, stage, key],
    ).fetchone()


def artifact_complete(store: ArtifactStore, prefix: str) -> bool:
    """Every file of the manifest is still in the storage. One listing of the prefix, not a request per file: a hit
    with a lost file would otherwise be replayed again and again."""
    try:
        names = {k[len(prefix):] for k in store.list(prefix)}
        if SUCCESS not in names or MANIFEST not in names:
            return False
        return set(read_manifest(store, prefix)["files"]) <= names
    except Exception as e:  # noqa: BLE001 - only a missing object means "not complete"
        if is_missing(e):
            return False
        raise
