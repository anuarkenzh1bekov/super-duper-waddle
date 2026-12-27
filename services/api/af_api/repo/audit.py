"""Who did what. The application role may only add rows; old ones are removed by core.cleanup_expired."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from af_common.db import Conn


def record(conn: Conn, actor: str, action: str, match_id: UUID | str | None = None, /, **details: Any) -> None:
    """``details`` hold ids and codes, never names, tokens or free text."""
    conn.execute("insert into core.audit_log (actor, action, match_id, details) values (%s,%s,%s,%s)",
                 [actor, action, match_id, Jsonb({k: str(v) if isinstance(v, UUID) else v for k, v in details.items()})])
