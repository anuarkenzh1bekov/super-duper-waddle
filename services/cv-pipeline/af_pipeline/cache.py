"""Stage cache key and reuse of results within one match.

Key = hash(stage name, implementation version, output_hash of direct dependencies, relevant part of
config, external inputs such as manual calibration). Input hashes transitively cover everything that
is upstream in the graph.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from typing import Any

import psycopg

from af_common.hashing import stable_hash
from af_pipeline.store import MANIFEST, SUCCESS, ArtifactStore
from af_pipeline.stages.base import StageImpl


def compute_cache_key(
    impl: StageImpl,
    config: Mapping[str, Any],
    dep_hashes: Mapping[str, str],
    external: Mapping[str, Any],
) -> str:
    return stable_hash({
        "stage": impl.name,
        "impl_version": impl.version,
        "deps": dict(sorted(dep_hashes.items())),
        "config": impl.config_fingerprint(config),
        "external": dict(external),
    })


def find_hit(conn: psycopg.Connection, match_id: uuid.UUID | str, stage: str, key: str):
    """Successful stage of the same match with the same key (the most recent one)."""
    return conn.execute(
        "select s.id, s.artifact_prefix, s.output_hash, s.quality, s.gate"
        "  from perception.stage_run s join perception.run r on r.id = s.run_id"
        " where r.match_id = %s and s.stage = %s and s.cache_key = %s and s.status = 'succeeded'"
        "   and s.output_hash is not null and s.artifact_prefix is not null"
        " order by s.finished_at desc limit 1",
        [match_id, stage, key],
    ).fetchone()


def load_files(store: ArtifactStore, prefix: str) -> dict[str, bytes]:
    """All artifact files (from the manifest) needed to replay DB writes on a cache hit."""
    manifest = json.loads(store.get(prefix + MANIFEST))
    return {name: store.get(prefix + name) for name in manifest["files"]}


def artifact_complete(store: ArtifactStore, prefix: str) -> bool:
    return store.exists(prefix + SUCCESS) and store.exists(prefix + MANIFEST)
