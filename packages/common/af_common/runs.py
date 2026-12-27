"""Run creation: shared code for api (manual start) and the pipeline (auto start after validation).

Only the SQL function ``perception.create_run`` (SECURITY DEFINER) creates a run: it checks that
the match has a ready video and not too many active runs, and creates the stage rows.
"""

from __future__ import annotations

import hashlib
import importlib.util
import uuid
from functools import cache
from pathlib import Path
from typing import Any

from psycopg.types.json import Jsonb

from af_common.db import Conn
from af_common.hashing import stable_hash
from af_common.ids import new_id
from af_contracts import STAGES, RunOverrides, queue_of

# SQLSTATE of the gate functions -> API error code (see the comment in 0004_functions_grants.sql)
GATE_ERRORS = {
    "AF001": "not_found",
    "AF002": "match_not_ready",
    "AF003": "conflict",
    "AF004": "run_not_activatable",
    "AF005": "validation_error",
    "AF006": "consent_required",
}


# the code that decides what a run computes
SOURCES = ("af_common", "af_contracts", "af_sports", "af_pipeline")


@cache
def source_version() -> str:
    """The name of the code that computes a run: a hash of its source files. It changes with every change of the code, so a run
    says what made it although nobody remembered to raise a number. The api and the workers are one image and agree."""
    h = hashlib.sha256()
    for package in SOURCES:
        spec = importlib.util.find_spec(package)
        for root in (spec.submodule_search_locations or []) if spec else []:
            for path in sorted(Path(root).rglob("*.py")):
                h.update(f"{package}/{path.relative_to(root).as_posix()}\0".encode())
                h.update(path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return "src-" + h.hexdigest()[:12]


def gate_error_code(exc: BaseException) -> str | None:
    state = getattr(exc, "sqlstate", None)
    return GATE_ERRORS.get(state) if state else None


def source_fingerprint(conn: Conn, match_id: uuid.UUID | str) -> dict[str, Any]:
    """Identity of the source video for cache keys: not tied to the upload id."""
    rows = conn.execute(
        "select seq_no, size_bytes, coalesce(sha256, etag, '') as ident "
        "from core.video_asset where match_id = %s and status = 'ready' order by seq_no",
        [match_id],
    ).fetchall()
    return {"assets": [{"seq": r["seq_no"], "size": r["size_bytes"], "id": r["ident"]} for r in rows]}


def create_run(
    conn: Conn,
    *,
    match_id: uuid.UUID | str,
    purpose: str = "production",
    label: str | None = None,
    overrides: dict[str, Any] | None = None,
    parent_run_id: uuid.UUID | str | None = None,
    plugin_version: str | None = None,
    pipeline_version: str | None = None,
    max_active: int = 3,
) -> uuid.UUID:
    # refused here, before the run exists: a bad value inside the pipeline would only surface as a stuck run
    config = RunOverrides.model_validate(overrides or {}).model_dump(exclude_unset=True)
    config["source"] = source_fingerprint(conn, match_id)
    run_id = new_id()
    conn.execute(
        "select perception.create_run(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        [
            run_id,
            match_id,
            purpose,
            label,
            Jsonb(config),
            stable_hash(config),
            list(STAGES),
            [queue_of(s).value for s in STAGES],
            parent_run_id,
            plugin_version,
            pipeline_version or source_version(),
            max_active,
        ],
    )
    return run_id
