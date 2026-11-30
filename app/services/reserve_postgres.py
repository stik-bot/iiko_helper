"""Strict PostgreSQL adapter for voucher state. The schema is installed separately."""
from __future__ import annotations

from contextlib import contextmanager
import re
from time import time

from app.services.reserve_access import VoucherService, VoucherStoreUnavailable


SCHEMA = "vedavector_vouchers"
NEON_HOST = re.compile(r"ep-[a-z0-9](?:[a-z0-9-]{0,58}[a-z0-9])?(?:\.[a-z0-9]+(?:-[a-z0-9]+)*)+\.aws\.neon\.tech")
PARAMETERS = frozenset(("host", "port", "dbname", "user", "password", "sslmode", "sslrootcert", "channel_binding"))
OPERATIONS = {
    "admin_store": ("SELECT", "UPDATE"),
    "admin_sessions": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "admin_updates": ("SELECT", "INSERT", "DELETE"),
    "admin_attempts": ("SELECT", "INSERT", "DELETE"),
    "admin_totp": ("SELECT", "INSERT", "UPDATE"),
    "admin_vouchers": ("SELECT", "INSERT", "UPDATE", "DELETE"),
}


def read_parameters(dsn, parse, *, mode="postgres"):
    parameters = parse(dsn)
    host = parameters.get("host", "")
    if (set(parameters) - PARAMETERS or not re.fullmatch(r"[A-Za-z0-9_.:-]+", host)
            or any(not parameters.get(key) for key in ("dbname", "user", "password"))
            or parameters.get("sslmode", "verify-full") != "verify-full"):
        raise VoucherStoreUnavailable("Invalid PostgreSQL voucher store configuration")
    if mode == "neon":
        host = host.lower()
        if (not NEON_HOST.fullmatch(host) or "-pooler" in host.split(".", 1)[0]
                or parameters.get("sslrootcert", "system") != "system"):
            raise VoucherStoreUnavailable("Invalid direct Neon voucher store configuration")
        return parameters | {"host": host, "sslrootcert": "system", "sslsni": "1"}
    if mode != "postgres":
        raise VoucherStoreUnavailable("Invalid PostgreSQL voucher storage mode")
    return parameters


class PostgresQueries:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, statement, args=()):
        # The shared voucher statements are static SQL with DB-API positional placeholders.
        return self.connection.execute(statement.replace("?", "%s"), args)


class PostgresReserveIssuer(VoucherService):
    def __init__(self, dsn: str, secret: bytes = b"", clock=time, *, mode="postgres") -> None:
        try:
            import psycopg
            from psycopg.conninfo import conninfo_to_dict

            self._parameters = read_parameters(dsn, conninfo_to_dict, mode=mode)
            if mode == "neon" and psycopg.pq.version() < 160000:
                raise VoucherStoreUnavailable("Neon voucher storage requires system CA support in libpq")
            if mode == "neon":
                # Use an explicit public trust bundle: the bundled libpq/OpenSSL
                # may look outside the host's system certificate directory.
                import certifi
                self._parameters["sslrootcert"] = certifi.where()
                self._parameters["channel_binding"] = "require"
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
            self._check_schema(conn, neon=(mode == "neon"))

    @staticmethod
    def _check_schema(conn, *, neon):
        rules = [(f"{SCHEMA}.{table}", operation) for table, operations in OPERATIONS.items()
                 for operation in operations]
        names, operations = map(list, zip(*rules))
        ready = conn.execute("""
            SELECT CASE WHEN ? THEN pg_catalog.current_setting('server_version_num')::integer >= 180000
                        ELSE pg_catalog.current_setting('fsync') = 'on' END
                AND pg_catalog.current_setting('synchronous_commit') = 'on'
                AND pg_catalog.has_schema_privilege(?, 'USAGE')
                AND COALESCE(bool_and(c.oid IS NOT NULL AND c.relkind='r' AND c.relpersistence='p'
                      AND pg_catalog.has_table_privilege(c.oid, rules.operation)), false)
            FROM unnest(?::text[], ?::text[]) AS rules(name, operation)
            LEFT JOIN pg_catalog.pg_class c ON c.oid=pg_catalog.to_regclass(rules.name)
        """, (neon, SCHEMA, names, operations)).fetchone()
        if ready != (True,):
            raise VoucherStoreUnavailable("Persistent PostgreSQL voucher schema or privileges unavailable")

    @contextmanager
    def _transaction(self):
        stage = "connect"
        try:
            with self._connect(**(self._parameters | {
                "sslmode": "verify-full", "gssencmode": "disable", "ssl_min_protocol_version": "TLSv1.2",
                "connect_timeout": 5, "target_session_attrs": "read-write",
            })) as connection:
                stage = "transaction"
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
                stage = "query"
                yield PostgresQueries(connection)
        except (self._db_error, OSError):
            # Driver diagnostics can embed DSNs, hosts and secret material.
            raise VoucherStoreUnavailable(f"PostgreSQL voucher storage unavailable ({stage})") from None
