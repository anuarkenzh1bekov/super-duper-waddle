"""Создание прогона: общий код для api (ручной запуск) и пайплайна (автозапуск после валидации).

Прогон создаёт только SQL-функция ``perception.create_run`` (SECURITY DEFINER): она проверяет, что
у матча есть готовое видео и не слишком много активных прогонов, и заводит строки стадий.
"""

from __future__ import annotations

import uuid
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from af_common.hashing import stable_hash
from af_common.ids import new_id
from af_contracts import STAGES, queue_of

# SQLSTATE функций-«ворот» → код ошибки API (см. комментарий в 0004_functions_grants.sql)
GATE_ERRORS = {
    "AF001": "not_found",
    "AF002": "match_not_ready",
    "AF003": "conflict",
    "AF004": "run_not_activatable",
    "AF005": "validation_error",
}


def gate_error_code(exc: BaseException) -> str | None:
    state = getattr(exc, "sqlstate", None)
    return GATE_ERRORS.get(state) if state else None


def source_fingerprint(conn: psycopg.Connection, match_id: uuid.UUID | str) -> dict[str, Any]:
    """Идентичность исходного видео для ключей кэша: без привязки к id загрузки."""
    rows = conn.execute(
        "select seq_no, size_bytes, coalesce(sha256, etag, '') as ident "
        "from core.video_asset where match_id = %s and status = 'ready' order by seq_no",
        [match_id],
    ).fetchall()
    return {"assets": [{"seq": r["seq_no"], "size": r["size_bytes"], "id": r["ident"]} for r in rows]}


def create_run(
    conn: psycopg.Connection,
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
    config = dict(overrides or {})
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
            pipeline_version,
            max_active,
        ],
    )
    return run_id
