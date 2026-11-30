"""Strict PostgreSQL adapter for voucher state. The schema is installed separately."""
from __future__ import annotations

from contextlib import contextmanager
import re
from time import time

from app.services.reserve_access import VoucherService, VoucherStoreUnavailable


SCHEMA = "vedavector_vouchers"
PARAMETERS = frozenset(("host", "port", "dbname", "user", "password", "sslmode", "sslrootcert", "channel_binding"))
OPERATIONS = {
    "admin_store": ("SELECT", "UPDATE"),
    "admin_sessions": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "admin_updates": ("SELECT", "INSERT", "DELETE"),
    "admin_attempts": ("SELECT", "INSERT", "DELETE"),
    "admin_totp": ("SELECT", "INSERT", "UPDATE"),
    "admin_vouchers": ("SELECT", "INSERT", "UPDATE", "DELETE"),
}


def read_parameters(dsn, parse):
    parameters = parse(dsn)
    host = parameters.get("host", "")
    if (set(parameters) - PARAMETERS or not re.fullmatch(r"[A-Za-z0-9_.:-]+", host)
            or any(not parameters.get(key) for key in ("dbname", "user", "password"))
            or parameters.get("sslmode", "verify-full") != "verify-full"):
        raise VoucherStoreUnavailable("Invalid PostgreSQL voucher store configuration")
    return parameters


class PostgresQueries:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, statement, args=()):
        # The shared voucher statements are static SQL with DB-API positional placeholders.
        return self.connection.execute(statement.replace("?", "%s"), args)


class PostgresReserveIssuer(VoucherService):
    def __init__(self, dsn: str, secret: bytes, clock=time) -> None:
        try:
            import psycopg
            from psycopg.conninfo import conninfo_to_dict

            self._parameters = read_parameters(dsn, conninfo_to_dict)
        except (ImportError, ValueError):
            raise VoucherStoreUnavailable("PostgreSQL voucher configuration or driver unavailable") from None
        except VoucherStoreUnavailable:
            raise
        except Exception:
            raise VoucherStoreUnavailable("PostgreSQL voucher configuration unavailable") from None
        self._connect = psycopg.connect
        self._db_error = psycopg.Error
        self._secret = secret
        self.clock = clock
        with self._transaction() as conn:
            self._check_schema(conn)

    @staticmethod
    def _check_schema(conn):
        rules = [(f"{SCHEMA}.{table}", operation) for table, operations in OPERATIONS.items()
                 for operation in operations]
        names, operations = map(list, zip(*rules))
        ready = conn.execute("""
            SELECT pg_catalog.current_setting('fsync') = 'on'
                AND pg_catalog.has_schema_privilege(?, 'USAGE')
                AND COALESCE(bool_and(c.oid IS NOT NULL AND c.relkind='r' AND c.relpersistence='p'
                      AND pg_catalog.has_table_privilege(c.oid, rules.operation)), false)
            FROM unnest(?::text[], ?::text[]) AS rules(name, operation)
            LEFT JOIN pg_catalog.pg_class c ON c.oid=pg_catalog.to_regclass(rules.name)
        """, (SCHEMA, names, operations)).fetchone()
        if ready != (True,):
            raise VoucherStoreUnavailable("Persistent PostgreSQL voucher schema or privileges unavailable")

    @contextmanager
    def _transaction(self):
        try:
            with self._connect(**(self._parameters | {
                "sslmode": "verify-full", "gssencmode": "disable", "ssl_min_protocol_version": "TLSv1.2",
                "connect_timeout": 5, "target_session_attrs": "read-write",
            })) as connection:
                connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                connection.execute("SET LOCAL statement_timeout = '3500ms'")
                connection.execute("SET LOCAL lock_timeout = '1500ms'")
                connection.execute("SET LOCAL idle_in_transaction_session_timeout = '5000ms'")
                connection.execute("SET LOCAL synchronous_commit = on")
                connection.execute("SET LOCAL search_path = pg_catalog, vedavector_vouchers, pg_temp")
                # All voucher transitions share this lock across processes. Never create it during startup.
                version = connection.execute(
                    "SELECT version FROM vedavector_vouchers.admin_store WHERE id=1 FOR UPDATE"
                ).fetchone()
                if version != (1,):
                    raise VoucherStoreUnavailable("PostgreSQL voucher schema unavailable")
                yield PostgresQueries(connection)
        except (self._db_error, OSError):
            # Driver diagnostics can embed DSNs, hosts and secret material.
            raise VoucherStoreUnavailable("PostgreSQL voucher storage unavailable") from None
