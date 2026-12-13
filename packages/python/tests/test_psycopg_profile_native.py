# SPDX-License-Identifier: MIT OR Apache-2.0
"""Current PG18.6 profile and timeout behavior on the ordinary native fixture."""
from unittest import mock
import psycopg
from truss import PsycopgProfile, adopt_psycopg_host, Ok, Error
from truss._server_profile import server_version_admitted
import test_psycopg_host_native as base

class CurrentPsycopgProfileTests(base.PsycopgHostNativeTests):
    selected_profile = PsycopgProfile(server=180006)
    for name in tuple(n for n in dir(base.PsycopgHostNativeTests) if n.startswith('test_')):
        locals()[name] = None

    def test_selected_profile_retained(self):
        self.assertIs(self.host.profile,self.selected_profile)
        self.assertTrue(server_version_admitted(self.connection.info.server_version))

    def test_wrong_profile_refuses_before_attachment(self):
        self.host.detach()
        for profile in (PsycopgProfile(server=160015),PsycopgProfile(server=180005),PsycopgProfile(libpq=170011,server=180006),None):
            with self.subTest(profile=profile),self.assertRaises(ValueError):adopt_psycopg_host(self.connection,profile=profile)
        self.host=adopt_psycopg_host(self.connection,profile=self.selected_profile)

    def _reported(self, number):
        # Report a different server_version for the same live 18.6 connection; the
        # tuple check reads only connection.info.server_version.
        info = mock.Mock(wraps=self.connection.info)
        info.server_version = number
        return mock.patch.object(psycopg.Connection, 'info', new_callable=mock.PropertyMock, return_value=info)

    def test_later_minor_of_the_same_major_is_admitted(self):
        self.host.detach()
        for number in (180006, 180007, 180099):
            with self.subTest(server=number), self._reported(number):
                host = adopt_psycopg_host(self.connection)
                self.assertEqual(host.profile, PsycopgProfile())
                host.detach()
        self.host = adopt_psycopg_host(self.connection, profile=self.selected_profile)

    def test_other_major_or_earlier_minor_is_refused(self):
        self.host.detach()
        for number in (170000, 170011, 180005, 180000, 190000, 190001):
            with self.subTest(server=number), self._reported(number):
                with self.assertRaisesRegex(ValueError, 'Selected psycopg/libpq/PostgreSQL tuple required'):
                    adopt_psycopg_host(self.connection)
        self.host = adopt_psycopg_host(self.connection, profile=self.selected_profile)

    def test_other_tuple_members_stay_exact_on_a_later_minor(self):
        self.host.detach()
        with self._reported(180007):
            for profile in (PsycopgProfile(psycopg='3.3.6'), PsycopgProfile(implementation='python'), PsycopgProfile(libpq=180008)):
                with self.subTest(profile=profile), self.assertRaises(ValueError):
                    adopt_psycopg_host(self.connection, profile=profile)
        self.host = adopt_psycopg_host(self.connection, profile=self.selected_profile)

    def test_transaction_timeout_terminates_and_quarantines(self):
        self.host.detach()
        self.host=adopt_psycopg_host(self.connection,profile=self.selected_profile,statement_timeout_ms=3000)
        self.connection.execute("SET transaction_timeout='1000ms'")
        transaction=self.begin()
        self.assertEqual(self.scalar(transaction,'SHOW transaction_timeout'),Ok('1s'))
        result=self.scalar(transaction,'SELECT pg_sleep(2)')
        self.assertIsInstance(result,Error)
        self.assertEqual(result.error.code,'transaction_unusable')
        self.assertEqual(result.error.sql_state,'25P04')
        self.assertEqual(self.host._custody.last_attempt.error.sqlstate,'25P04')
        self.assertTrue(self.connection.closed or self.connection.broken)
        self.assertTrue(self.host._custody.quarantined)
        self.assertIsNotNone(self.host._custody.last_attempt.error)
        self.assertIsInstance(self.host._run_operation(transaction,lambda cursor,observed:self.fail('Quarantined callback ran')),Error)
        with self.assertRaises(ValueError):adopt_psycopg_host(self.connection,profile=self.selected_profile)

