"""Offline adapter tests and an opt-in, loopback-only PostgreSQL fixture."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.reserve_access import VoucherStoreUnavailable, totp_at_step
from app.services.reserve_postgres import PostgresReserveIssuer, read_parameters


TEST_SECRET = b"12345678901234567890"
TEST_DSN = "synthetic-dsn-not-for-a-server"
PARAMS = {"host": "fixture.invalid", "user": "fixture", "password": "synthetic", "dbname": "fixture"}


class DriverError(Exception):
    pass


class FakeConnection:
    def __init__(self, *, version=1, ready=True):
        self.version, self.ready = version, ready
        self.calls = []
        self.exit_type = None

    def __enter__(self):
        return self

    def __exit__(self, kind, *_):
        self.exit_type = kind

    def execute(self, query, args=()):
        query = " ".join(query.split())
        self.calls.append((query, args))
        rows = None
        if "FOR UPDATE" in query:
            rows = (self.version,)
        if "has_schema_privilege" in query:
            rows = (self.ready,)
        if "COUNT(*) FROM admin_sessions" in query:
            rows = (0,)
        return SimpleNamespace(fetchone=lambda: rows, rowcount=1)


class PostgresAdapterTests(unittest.TestCase):
    def install_driver(self, *, connect=None):
        driver = ModuleType("psycopg")
        driver.Error = DriverError
        driver.connect = connect if connect is not None else Mock(side_effect=lambda **_: FakeConnection())
        conninfo = ModuleType("psycopg.conninfo")
        conninfo.conninfo_to_dict = Mock(return_value=dict(PARAMS))
        patcher = patch.dict(sys.modules, {"psycopg": driver, "psycopg.conninfo": conninfo})
        patcher.start()
        self.addCleanup(patcher.stop)
        return driver

    def test_tls_and_transaction_timeouts_before_serialized_transitions(self):
        opened = []

        def connect(**_):
            obj = FakeConnection()
            opened.append(obj)
            return obj

        driver = self.install_driver(connect=Mock(side_effect=connect))
        issuer = PostgresReserveIssuer(TEST_DSN, TEST_SECRET, lambda: 20000)
        self.assertEqual(issuer.start(321, 321, 501), "started")
        self.assertEqual(len(opened), 2)
        for invocation in driver.connect.call_args_list:
            args = invocation.kwargs
            self.assertEqual(args["sslmode"], "verify-full")
            self.assertEqual(args["ssl_min_protocol_version"], "TLSv1.2")
            self.assertEqual(args["gssencmode"], "disable")
            self.assertEqual(args["target_session_attrs"], "read-write")
            self.assertEqual(args["connect_timeout"], 5)
        statements = [sql for sql, _ in opened[1].calls]
        lock_index = next(i for i, statement in enumerate(statements) if "FOR UPDATE" in statement)
        self.assertIn("statement_timeout", " ".join(statements[:lock_index]))
        self.assertIn("lock_timeout", " ".join(statements[:lock_index]))
        self.assertIn("synchronous_commit", " ".join(statements[:lock_index]))
        self.assertTrue(all("?" not in sql for sql in statements))
        self.assertIn("INSERT INTO admin_updates VALUES(%s,%s) ON CONFLICT(id) DO NOTHING", statements)
        self.assertTrue(statements[-1].startswith("INSERT INTO admin_sessions"))
        self.assertIsNone(opened[1].exit_type)

    def test_version_and_persistence_checks_fail_closed(self):
        for options in ({"version": 9}, {"ready": False}):
            with self.subTest(options=options):
                conn = FakeConnection(**options)
                self.install_driver(connect=Mock(return_value=conn))
                with self.assertRaises(VoucherStoreUnavailable):
                    PostgresReserveIssuer(TEST_DSN, TEST_SECRET)
                self.assertEqual(conn.exit_type, VoucherStoreUnavailable)
                self.assertFalse(any("INSERT" in sql for sql, _ in conn.calls))

    def test_driver_error_is_sanitized_and_dsns_cannot_weaken_tls(self):
        self.install_driver(connect=Mock(side_effect=DriverError(TEST_DSN)))
        with self.assertRaises(VoucherStoreUnavailable) as error:
            PostgresReserveIssuer(TEST_DSN, TEST_SECRET)
        self.assertNotIn(TEST_DSN, str(error.exception))
        self.assertTrue(error.exception.__suppress_context__)
        for override in ({"sslmode": "require"}, {"host": "a,b"}, {"host": "/socket"},
                         {"service": "unknown"}, {"options": "-c statement_timeout=0"}, {"password": ""}):
            with self.subTest(override=override), self.assertRaises(VoucherStoreUnavailable):
                read_parameters(TEST_DSN, lambda _: PARAMS | override)


class LocalPostgresFixture(unittest.TestCase):
    @unittest.skipUnless(os.getenv("VOUCHER_TEST_POSTGRES_DSN"), "no explicitly selected local PostgreSQL")
    def test_loopback_durable_replay_and_atomic_redeem(self):
        from psycopg.conninfo import conninfo_to_dict

        dsn = os.environ["VOUCHER_TEST_POSTGRES_DSN"]
        parameters = read_parameters(dsn, conninfo_to_dict)
        self.assertIn(parameters["host"], {"localhost", "127.0.0.1", "::1"})
        self.assertEqual(parameters["dbname"], "vedavector_voucher_test")
        self.assertIn(os.getenv("PGHOSTADDR", ""), {"", "127.0.0.1", "::1"})
        self.assertFalse(os.getenv("PGSERVICE"), "unset service overrides for the local fixture")
        now = 20010
        first = PostgresReserveIssuer(dsn, TEST_SECRET, lambda: now)
        with first._transaction() as conn:
            for table in ("admin_sessions", "admin_updates", "admin_attempts", "admin_totp", "admin_vouchers"):
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM " + table).fetchone(), (0,),
                                 "use a fresh disposable local fixture database")
        second = PostgresReserveIssuer(dsn, TEST_SECRET, lambda: now)
        first.start(801, 801, 100)
        second.start(802, 802, 101)
        proof = totp_at_step(TEST_SECRET, now // 30)

        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(first.confirm, 801, 801, 102, proof)
            b = pool.submit(second.confirm, 802, 802, 103, proof)
            outcomes = (a.result(), b.result())
            self.assertCountEqual([item.status for item in outcomes], ["issued", "invalid"])
            code = next(item.code for item in outcomes if item.status == "issued")
            one = pool.submit(first.redeem, code)
            two = pool.submit(second.redeem, code)
            self.assertEqual(sum(value is not None for value in (one.result(), two.result())), 1)

        reopened = PostgresReserveIssuer(dsn, TEST_SECRET, lambda: now)
        self.assertIsNone(reopened.redeem(code))


if __name__ == "__main__":
    if sys.flags.no_site:
        venv = Path(sys.executable).parents[1]
        packages = venv / "Lib" if sys.platform == "win32" else venv / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}"
        sys.path.append(str(packages / "site-packages"))
    if not os.getenv("VOUCHER_TEST_POSTGRES_DSN"):
        def reject_network(event, _):
            if event.startswith("socket."):
                raise AssertionError("Network disabled for adapter tests")
        sys.addaudithook(reject_network)
    unittest.main(verbosity=2)
