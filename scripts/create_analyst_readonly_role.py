"""Create/reconcile the least-privilege principal used by the analyst agent.

The analyst can SELECT only from the scoped views in the ``analytics`` schema.
It has no access to base tables, the public schema or the observability schema,
and its sessions are read-only with a short statement timeout.
"""

from __future__ import annotations

import argparse
import os

import psycopg
from psycopg import sql

DEFAULT_ROLE = "northstar_analyst_ro"
GRANTED_VIEWS = ("expenses_v", "employees_v", "live_expenses_v")
STATEMENT_TIMEOUT = "5s"


def reconcile_role(admin_dsn: str, role: str, password: str) -> None:
    if not password:
        raise ValueError("NORTHSTAR_ANALYST_DB_PASSWORD must be non-empty")
    dsn = admin_dsn.replace("postgresql+psycopg://", "postgresql://", 1)
    ident = sql.Identifier(role)
    with psycopg.connect(dsn, autocommit=True) as connection:
        exists = connection.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
        ).fetchone()
        verb = "ALTER" if exists else "CREATE"
        connection.execute(
            sql.SQL("{} ROLE {} LOGIN PASSWORD {}").format(
                sql.SQL(verb), ident, sql.Literal(password)
            )
        )
        connection.execute(
            sql.SQL(
                "ALTER ROLE {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION"
            ).format(ident)
        )
        # Defaults that apply to every session of this role.
        for setting, value in (
            ("default_transaction_read_only", "on"),
            ("statement_timeout", STATEMENT_TIMEOUT),
            ("idle_in_transaction_session_timeout", "10s"),
            ("lock_timeout", "2s"),
        ):
            connection.execute(
                sql.SQL("ALTER ROLE {} SET {} = {}").format(
                    ident, sql.Identifier(setting), sql.Literal(value)
                )
            )
        connection.execute(sql.SQL("REVOKE ALL ON SCHEMA public FROM {}").format(ident))
        connection.execute(
            sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}").format(ident)
        )
        connection.execute(
            sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA analytics FROM {}").format(ident)
        )
        connection.execute(sql.SQL("GRANT USAGE ON SCHEMA analytics TO {}").format(ident))
        for view in GRANTED_VIEWS:
            connection.execute(
                sql.SQL("GRANT SELECT ON analytics.{} TO {}").format(
                    sql.Identifier(view), ident
                )
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--admin-dsn", default=os.getenv("NORTHSTAR_DATABASE_URL"))
    parser.add_argument(
        "--role", default=os.getenv("NORTHSTAR_ANALYST_DB_USER", DEFAULT_ROLE)
    )
    args = parser.parse_args()
    password = os.getenv("NORTHSTAR_ANALYST_DB_PASSWORD", "")
    if not args.admin_dsn:
        parser.error("--admin-dsn or NORTHSTAR_DATABASE_URL is required")
    reconcile_role(args.admin_dsn, args.role, password)
    print(f"PASS: reconciled analyst read-only role {args.role!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
