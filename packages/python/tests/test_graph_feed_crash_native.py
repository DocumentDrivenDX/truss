# SPDX-License-Identifier: MIT OR Apache-2.0
"""CONTRACT-016 feed positions across a PostgreSQL crash, which can reissue writer numbers."""
import os
import signal
import time
import unittest

import psycopg

from truss import adopt_psycopg_host, create_reference_assembly, CatalogRuntimeConfiguration
from truss.graph import ExpectAbsent
import test_graph_interface_native as graph_tests
import test_receipt_visibility_native as receipt_tests


@unittest.skipUnless(hasattr(signal, 'SIGKILL'), 'needs SIGKILL')
class GraphFeedCrashTests(graph_tests.GraphInterfaceTests):
    for _name in tuple(n for n in dir(graph_tests.GraphInterfaceTests) if n.startswith('test_')):
        locals()[_name] = None
    readonly = receipt_tests.ReceiptVisibilityTests.readonly

    def setUp(self):
        super().setUp()
        self.addCleanup(lambda: self.admin.close())  # registered first, so it closes after the role cleanups

    def addCleanup(self, function, /, *args, **kwargs):
        # Fixture cleanups bind the admin connection that the crash ends; bind the current one instead.
        if getattr(function, '__name__', '') == 'execute':
            function = lambda *values: self.admin.execute(*values)
        super().addCleanup(function, *args, **kwargs)

    def admin_connection(self):
        return psycopg.connect(self.info.connection_uri, autocommit=True, options='-c statement_timeout=10000')

    def until(self, attempt):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                result = attempt()
            except psycopg.OperationalError:
                result = None
            if result is not None:
                return result
            time.sleep(0.05)
        self.fail('server did not crash and recover')

    def crash(self):
        def ended():
            try:
                self.admin.execute('SELECT 1')
            except psycopg.OperationalError:
                return True

        with self.admin_connection() as victim:
            os.kill(victim.info.backend_pid, signal.SIGKILL)
            self.until(ended)
        self.host.detach()
        self.consumer_connections.clear()
        self.admin = self.until(self.admin_connection)

    def next_number(self):
        return int(self.admin.execute('SELECT pg_current_xact_id()::text').fetchone()[0])

    def write(self, node_id):
        connection, host, assembly, tx = self.consumer()
        self.apply(self.graph(assembly), tx, self.put(node_id, ExpectAbsent()))
        number = int(connection.execute('SELECT pg_current_xact_id()::text').fetchone()[0])
        host.detach(); connection.commit()
        return number

    def poll(self, after):
        connection, host, assembly, tx = self.readonly()
        page = self.graph(assembly).read_feed_after(tx, after=after).value
        host.detach(); connection.rollback()
        return page, [[c.key[0].text for c in t.changes] for t in page.transactions]

    def test_a_read_only_feed_position_survives_a_crash(self):
        """@covers CONTRACT-016-AC8"""
        connection, host, _, _ = self.ready(graph_tests.add_node, document_ids=('adoc',))
        host.detach(); connection.rollback()
        # Leave the WAL writer idle, so numbers that commit nothing stay in memory until the crash.
        self.admin.execute("ALTER SYSTEM SET wal_writer_delay='10s'")
        self.admin.execute('SELECT pg_reload_conf()')
        self.write('before')
        spent = [self.next_number() for _ in range(8)][-1]
        page, seen = self.poll(None)
        self.assertEqual(seen, [['before']])

        self.crash()
        reissued = self.write('after')
        self.assertLess(reissued, spent, 'the crash did not reissue a number; the test proves nothing')
        while self.next_number() <= spent:  # the position is no longer ahead of the server
            pass
        self.assertEqual(self.poll(page.next)[1], [['after']])
