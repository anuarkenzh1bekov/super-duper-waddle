"""Накат миграций: одна общая линейная история SQL-файлов ``infra/migrations/versions``.

Отличие от первоначального плана (Alembic): миграции состоят из чистого SQL (схемы, views,
функции, права), и тащить ради этого SQLAlchemy смысла нет. Принципы те же: одна история,
контейнер ``migrate`` перед стартом сервисов, версии учитываются в таблице.

Запускать нужно под ролью, которая может ``SET ROLE af_owner`` (суперпользователь или владелец
кластера): объекты создаются от имени ``af_owner`` (NOLOGIN, не суперпользователь), поэтому
функции SECURITY DEFINER исполняются без лишних привилегий.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import psycopg
from psycopg import sql

OWNER_ROLE = "af_owner"
LOGIN_ROLES = ("api_rw", "pipeline_rw", "agent_ro", "eval_rw", "metrics_ro")
MIGRATIONS_TABLE = "public.af_schema_migrations"


def default_migrations_dir() -> Path:
    env = os.environ.get("AF_MIGRATIONS_DIR")
    if env:
        return Path(env)
    # .../packages/common/af_common/migrate.py -> корень репозитория -> infra/migrations/versions
    return Path(__file__).resolve().parents[3] / "infra" / "migrations" / "versions"


def ensure_roles(conn: psycopg.Connection, passwords: dict[str, str] | None = None) -> None:
    """Роли общие для кластера, поэтому создаются идемпотентно вне миграций.

    ``conn`` должен быть в autocommit. Пароль задаётся, только если передан явно; без пароля
    роль создаётся с LOGIN (для trust-аутентификации в тестах и локально).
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


def applied_versions(conn: psycopg.Connection) -> set[str]:
    conn.execute(
        f"create table if not exists {MIGRATIONS_TABLE} ("
        "version text primary key, applied_at timestamptz not null default now())"
    )
    return {r[0] for r in conn.execute(f"select version from {MIGRATIONS_TABLE}").fetchall()}


def migrate(
    admin_dsn: str,
    *,
    passwords: dict[str, str] | None = None,
    migrations_dir: Path | None = None,
) -> list[str]:
    """Применить новые миграции. Возвращает список применённых версий."""
    directory = migrations_dir or default_migrations_dir()
    files = sorted(directory.glob("*.sql"))
    if not files:
        raise RuntimeError(f"no migrations found in {directory}")

    applied_now: list[str] = []
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        ensure_roles(conn, passwords)
        dbname = conn.execute("select current_database()").fetchone()[0]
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
        # PUBLIC не должен ничего создавать в public-схеме
        conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        done = applied_versions(conn)
        for path in files:
            version = path.stem
            if version in done:
                continue
            with conn.transaction():
                conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(OWNER_ROLE)))
                # без параметров psycopg использует простой протокол: можно несколько команд
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("RESET ROLE")
                conn.execute(
                    f"insert into {MIGRATIONS_TABLE}(version) values (%s)", [version]
                )
            applied_now.append(version)
    return applied_now


def main() -> int:
    dsn = os.environ.get("AF_ADMIN_DATABASE_URL")
    if not dsn:
        print("AF_ADMIN_DATABASE_URL is required", file=sys.stderr)
        return 2
    passwords = {
        r: os.environ[f"AF_DB_PASSWORD_{r.upper()}"]
        for r in LOGIN_ROLES
        if os.environ.get(f"AF_DB_PASSWORD_{r.upper()}")
    }
    versions = migrate(dsn, passwords=passwords)
    print(f"applied: {versions or 'nothing (up to date)'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
