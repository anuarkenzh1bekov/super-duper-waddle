"""Sport plugin registry and sync of DB reference data."""

from __future__ import annotations

from psycopg.types.json import Jsonb

from af_common.db import Conn
from af_sports.base import SportManifest
from af_sports.football import FOOTBALL
from af_sports.volleyball import VOLLEYBALL

_SPORTS: dict[str, SportManifest] = {s.code: s for s in (FOOTBALL, VOLLEYBALL)}


def get_sport(code: str) -> SportManifest:
    try:
        return _SPORTS[code]
    except KeyError:
        raise KeyError(f"unknown sport: {code}") from None


def all_sports() -> list[SportManifest]:
    return list(_SPORTS.values())


def sport_version(code: str) -> str:
    """Version of one plugin. It is a part of the cache key of every stage that uses the plugin."""
    return f"{code}@{get_sport(code).version}"


def plugin_version() -> str:
    return ",".join(sport_version(s.code) for s in all_sports())


def sync_registry(conn: Conn) -> None:
    """Idempotently write reference data into perception.* (the pipeline calls this on startup)."""
    for s in all_sports():
        for e in s.event_types:
            conn.execute(
                "insert into perception.sport_event_type "
                "(sport, code, kind, participant_roles, attrs_schema) values (%s,%s,%s,%s,%s) "
                "on conflict (sport, code) do update set kind = excluded.kind, "
                "participant_roles = excluded.participant_roles, attrs_schema = excluded.attrs_schema",
                [s.code, e.code, e.kind, Jsonb(list(e.participant_roles)), Jsonb(e.attrs_schema)],
            )
        for m in s.metrics:
            conn.execute(
                "insert into perception.sport_metric_def "
                "(sport, name, unit, scopes, min_effect, description_code) values (%s,%s,%s,%s,%s,%s) "
                "on conflict (sport, name) do update set unit = excluded.unit, "
                "scopes = excluded.scopes, min_effect = excluded.min_effect, "
                "description_code = excluded.description_code",
                [s.code, m.name, m.unit, list(m.scopes), m.min_effect, m.description_code],
            )
        for z in s.zones:
            conn.execute(
                "insert into perception.sport_zone (sport, code, polygon, relative_to_attack) "
                "values (%s,%s,%s,%s) on conflict (sport, code) do update set "
                "polygon = excluded.polygon, relative_to_attack = excluded.relative_to_attack",
                [s.code, z.code, Jsonb(z.polygon()), z.relative_to_attack],
            )
        # a zone removed from the plugin must not stay selectable (events and metrics may still refer to old codes)
        conn.execute("delete from perception.sport_zone where sport=%s and not (code = any(%s))",
                     [s.code, [z.code for z in s.zones]])
