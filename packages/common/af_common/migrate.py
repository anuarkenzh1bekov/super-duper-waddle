"""Apply migrations: one shared linear history of SQL files in ``infra/migrations/versions``.

Unlike the original plan (Alembic), migrations are plain SQL (schemas, views,
functions, grants), so pulling in SQLAlchemy for them makes no sense. The principles are the same: one history,
the ``migrate`` container runs before the services start, and versions are tracked in a table together with a checksum of
the file: an applied migration must never be edited, because databases that already have it would stay different from new
ones without anybody noticing. A change is always a new file.

Views and functions are different: they are replaced as a whole, and a copy of the body in every migration that touches
them hides the change. Those that change more than once live in ``infra/migrations/repeatable``, one object per file, in
their current form (``create or replace``). They are applied after the versions, in the order of their names, whenever the
file differs from what this database has. A migration must not replace an object that has a repeatable file.

Run it as a role that can ``SET ROLE af_owner`` (a superuser or the cluster owner). Objects are
created as ``af_owner`` (NOLOGIN, not a superuser), so SECURITY DEFINER functions run
without extra privileges.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from pathlib import Path

import psycopg
from psycopg import sql

from af_common.jsonlog import setup_logging

log = logging.getLogger("af.migrate")

OWNER_ROLE = "af_owner"
LOGIN_ROLES = ("api_rw", "pipeline_rw", "agent_ro", "eval_rw", "metrics_ro")
MIGRATIONS_TABLE = "public.af_schema_migrations"
REPEATABLE = "repeatable"  # the folder next to "versions", and the prefix of these files in the table


def default_migrations_dir() -> Path:
    env = os.environ.get("AF_MIGRATIONS_DIR")
    if env:
        return Path(env)
    # .../packages/common/af_common/migrate.py -> repo root -> infra/migrations/versions
    return Path(__file__).resolve().parents[3] / "infra" / "migrations" / "versions"


def _with_retry(change, attempts: int = 30) -> None:
    """Roles belong to the whole cluster, but an advisory lock works inside one database only. Migrations of two
    databases of one cluster (parallel tests) can therefore change a role at the same moment; the loser tries again."""
    for n in range(attempts):
        try:
            return change()
        except (psycopg.errors.InternalError_, psycopg.errors.DuplicateObject, psycopg.errors.UniqueViolation) as e:
            if n == attempts - 1 or (isinstance(e, psycopg.errors.InternalError_) and "concurrently" not in str(e)):
                raise
            time.sleep(0.02 * (n + 1))


def ensure_roles(conn: psycopg.Connection, passwords: dict[str, str] | None = None) -> None:
    """Roles are cluster-wide, so they are created idempotently outside migrations.

    ``conn`` must be in autocommit. The password is set only when passed explicitly. Without a password
    the role is created with LOGIN (for trust authentication in tests and locally).
    """
    passwords = passwords or {}
    existing = {r[0] for r in conn.execute("select rolname from pg_roles").fetchall()}
    if OWNER_ROLE not in existing:
        conn.execute(
            sql.SQL("CREATE ROLE {} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE").format(
                sql.Identifier(OWNER_ROLE)
            )
        )
    for role in LOGIN_ROLES:
        if role not in existing:
            conn.execute(
                sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE").format(
                    sql.Identifier(role)
                )
            )
        pw = passwords.get(role)
        if pw:
            conn.execute(
                sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(role), sql.Literal(pw))
            )


def checksum(text: str) -> str:
    """Of the content, not of the bytes: a checkout with Windows line endings is the same migration."""
    return hashlib.sha256(text.replace("\r\n", "\n").encode()).hexdigest()


def applied_versions(conn: psycopg.Connection) -> dict[str, str | None]:
    """Version -> checksum of the file at the time it was applied (null: applied before checksums were kept)."""
    conn.execute(
        f"create table if not exists {MIGRATIONS_TABLE} ("
        "version text primary key, applied_at timestamptz not null default now())"
    )
    conn.execute(f"alter table {MIGRATIONS_TABLE} add column if not exists checksum text")
    return dict(conn.execute(f"select version, checksum from {MIGRATIONS_TABLE}").fetchall())


def check_applied(conn: psycopg.Connection, texts: dict[str, str]) -> set[str]:
    """Versions that are already in the database. Refuses to go on if one of their files was changed afterwards."""
    done = applied_versions(conn)
    changed = [v for v, text in texts.items() if done.get(v) and done[v] != checksum(text)]
    if changed:
        raise RuntimeError(
            f"applied migrations were edited: {', '.join(changed)}. This database keeps the old version of them. Restore the"
            " files (git checkout) and put the change into a new migration"
        )
    for version, text in texts.items():
        if version in done and done[version] is None:
            conn.execute(f"update {MIGRATIONS_TABLE} set checksum=%s where version=%s", [checksum(text), version])
    return set(done)


def migrate(
    admin_dsn: str,
    *,
    passwords: dict[str, str] | None = None,
    migrations_dir: Path | None = None,
) -> list[str]:
    """Apply new migrations and changed repeatable files. Returns what was applied."""
    directory = migrations_dir or default_migrations_dir()
    files = sorted(directory.glob("*.sql"))
    if not files:
        raise RuntimeError(f"no migrations found in {directory}")

    applied_now: list[str] = []
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        # two migrations of one database at the same time (a second deploy) wait for each other
        conn.execute("select pg_advisory_lock(727211, 1)")
        _with_retry(lambda: ensure_roles(conn, passwords))
        dbname = conn.info.dbname
        conn.execute(
            sql.SQL("GRANT CREATE, CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(dbname), sql.Identifier(OWNER_ROLE)
            )
        )
        for role in LOGIN_ROLES:
            conn.execute(
                sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    sql.Identifier(dbname), sql.Identifier(role)
                )
            )
        # PUBLIC must not create anything in the public schema
        conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        texts = {path.stem: path.read_text(encoding="utf-8") for path in files}
        done = check_applied(conn, texts)
        for version, text in texts.items():
            if version in done:
                continue
            _apply(conn, version, text)
            applied_now.append(version)
        known = applied_versions(conn)
        for path in sorted((directory.parent / REPEATABLE).glob("*.sql")):
            name, text = f"{REPEATABLE}/{path.stem}", path.read_text(encoding="utf-8")
            if known.get(name) != checksum(text):
                _apply(conn, name, text)
                applied_now.append(name)
    return applied_now


def _apply(conn: psycopg.Connection, name: str, text: str) -> None:
    log.info("applying %s", name)
    with conn.transaction():
        conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(OWNER_ROLE)))
        # psycopg uses the simple protocol without parameters, so several statements can run in one call
        conn.execute(text)
        conn.execute("RESET ROLE")
        conn.execute(
            f"insert into {MIGRATIONS_TABLE}(version, checksum) values (%s, %s)"
            " on conflict (version) do update set checksum = excluded.checksum, applied_at = now()",
            [name, checksum(text)])


def main() -> int:
    setup_logging()
    dsn = os.environ.get("AF_ADMIN_DATABASE_URL")
    if not dsn:
        log.error("AF_ADMIN_DATABASE_URL is required")
        return 2
    passwords = {
        r: os.environ[f"AF_DB_PASSWORD_{r.upper()}"]
        for r in LOGIN_ROLES
        if os.environ.get(f"AF_DB_PASSWORD_{r.upper()}")
    }
    try:
        versions = migrate(dsn, passwords=passwords)
    except (psycopg.Error, RuntimeError):
        # every file is one transaction: the database stays at the last version that was applied completely
        log.critical("the database was not migrated; the services must not start", exc_info=True)
        return 1
    log.info("the database is up to date, applied now: %s", ", ".join(versions) or "nothing")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
