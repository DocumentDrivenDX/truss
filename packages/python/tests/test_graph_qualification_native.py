# SPDX-License-Identifier: MIT OR Apache-2.0
"""The graph qualification run (CONTRACT-016 "Qualifying a server") on a database shaped like Lakebase.

The fixture reproduces the managed-service shape recorded in CONTRACT-008 (observed on Lakebase,
2026-12-10): the installer is not a superuser, and superuser-owned ``ddl_command_end`` event
triggers grant platform roles access to every object the installer creates. A second case runs
the same harness against a real server when ``TRUSS_QUALIFY_ADMIN_URI`` is set.
"""
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

import psycopg
from psycopg import sql

from truss import LocalPostgres
import graph_qualification

PLATFORM_TRIGGER = '''
CREATE FUNCTION public.platform_grants() RETURNS event_trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE item record; suffix text := (SELECT oid::text FROM pg_database WHERE datname = current_database());
BEGIN
  FOR item IN SELECT * FROM pg_event_trigger_ddl_commands() LOOP
    IF item.object_type = 'schema' THEN
      EXECUTE format('GRANT USAGE ON SCHEMA %s TO platform_gateway', item.object_identity);
      EXECUTE format('GRANT ALL ON SCHEMA %s TO platform_superuser WITH GRANT OPTION', item.object_identity);
      EXECUTE format('GRANT USAGE ON SCHEMA %s TO %I', item.object_identity, 'platform_reader_' || suffix);
      EXECUTE format('GRANT USAGE, CREATE ON SCHEMA %s TO %I', item.object_identity, 'platform_writer_' || suffix);
    ELSIF item.object_type IN ('table', 'view', 'materialized view') THEN
      EXECUTE format('GRANT SELECT ON %s TO platform_gateway', item.object_identity);
      EXECUTE format('GRANT ALL ON %s TO platform_superuser WITH GRANT OPTION', item.object_identity);
      EXECUTE format('GRANT SELECT ON %s TO %I', item.object_identity, 'platform_reader_' || suffix);
    ELSIF item.object_type = 'sequence' THEN
      EXECUTE format('GRANT USAGE, SELECT, UPDATE ON SEQUENCE %s TO platform_superuser WITH GRANT OPTION', item.object_identity);
    END IF;
  END LOOP;
END $$;
CREATE EVENT TRIGGER platform_grants ON ddl_command_end EXECUTE FUNCTION public.platform_grants();
'''


class GraphQualificationNativeTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix='truss-graph-qualification-'))
        cls.addClassCleanup(shutil.rmtree, cls.root, True)
        cls.runtime = LocalPostgres(cls.root / 'data')
        cls.runtime.__enter__()
        cls.addClassCleanup(cls.runtime.__exit__, None, None, None)
        cls.params = psycopg.conninfo.conninfo_to_dict(cls.runtime.info.connection_uri)

    def connect(self, **overrides):
        connection = psycopg.connect(**{**self.params, **overrides}, autocommit=True, options=graph_qualification.OPTIONS)
        self.addCleanup(connection.close)
        return connection

    def lakebase_shaped_database(self):
        """A fresh database whose installer is a CREATEROLE non-superuser under platform grant triggers."""
        superuser = self.connect()
        for statement in ('CREATE ROLE platform_installer LOGIN CREATEROLE', 'CREATE ROLE qualify_person LOGIN',
                          'CREATE ROLE platform_gateway NOLOGIN', 'CREATE ROLE platform_superuser NOLOGIN',
                          'CREATE DATABASE qualify OWNER platform_installer'):
            superuser.execute(statement)
        target = self.connect(dbname='qualify')
        oid = target.execute('SELECT oid::text FROM pg_database WHERE datname = current_database()').fetchone()[0]
        for role in ('platform_reader_' + oid, 'platform_writer_' + oid):
            superuser.execute(sql.SQL('CREATE ROLE {} NOLOGIN').format(sql.Identifier(role)))
        target.execute(PLATFORM_TRIGGER)
        return ('platform_gateway', 'platform_reader_' + oid, 'platform_superuser', 'platform_writer_' + oid)

    def test_graph_qualification_passes_on_a_lakebase_shaped_database(self):
        """@covers CONTRACT-016-AC21 CONTRACT-016-AC22"""
        grantees = self.lakebase_shaped_database()
        admin = self.connect(dbname='qualify', user='platform_installer')
        person = self.connect(dbname='qualify', user='qualify_person')
        receipt = graph_qualification.qualify(admin, person, tolerated_grantees=grantees)
        self.assertTrue(receipt['passed'], json.dumps(receipt, indent=2))
        self.assertEqual([s['step'] for s in receipt['steps']],
                         ['server', 'install', 'roles', 'catalog', 'module_access', 'closure', 'write', 'replay',
                          'reads', 'string_limit', 'after_limit'])
        self.assertFalse(receipt['server']['installerSuperuser'])
        self.assertEqual([t[0] for t in receipt['server']['eventTriggers']], ['platform_grants'])
        reader_oid = grantees[1]
        self.assertTrue(admin.execute("SELECT has_table_privilege(%s, 'truss.object', 'SELECT')", (reader_oid,)).fetchone()[0])

    def test_install_without_the_platform_grantees_is_refused_and_reported(self):
        """@covers CONTRACT-016-AC21"""
        self.lakebase_shaped_database()
        admin = self.connect(dbname='qualify', user='platform_installer')
        person = self.connect(dbname='qualify', user='qualify_person')
        receipt = graph_qualification.qualify(admin, person)
        self.assertFalse(receipt['passed'])
        self.assertEqual([(s['step'], s['outcome']) for s in receipt['steps']], [('server', 'passed'), ('install', 'failed')])
        self.assertIn('third_party_grant', receipt['steps'][-1]['detail'])

    def tearDown(self):
        superuser = psycopg.connect(**self.params, autocommit=True)
        try:
            superuser.execute('DROP DATABASE IF EXISTS qualify WITH (FORCE)')
            roles = [r[0] for r in superuser.execute(
                "SELECT rolname FROM pg_roles WHERE rolname LIKE 'platform\\_%' OR rolname LIKE 'truss\\_qualify\\_%' "
                "OR rolname = 'qualify_person' OR rolname LIKE 'truss\\_%'").fetchall()]
            for role in roles:
                superuser.execute(sql.SQL('DROP OWNED BY {} CASCADE').format(sql.Identifier(role)))
            for role in roles:
                superuser.execute(sql.SQL('DROP ROLE IF EXISTS {}').format(sql.Identifier(role)))
        finally:
            superuser.close()


@unittest.skipUnless(os.environ.get('TRUSS_QUALIFY_ADMIN_URI') and os.environ.get('TRUSS_QUALIFY_PERSON_URI'),
                     'set TRUSS_QUALIFY_ADMIN_URI and TRUSS_QUALIFY_PERSON_URI to qualify a host-supplied server')
class HostSuppliedServerQualification(unittest.TestCase):
    def test_graph_qualification_on_the_supplied_server(self):
        """@covers CONTRACT-016-AC21 CONTRACT-016-AC22"""
        grantees = tuple(filter(None, os.environ.get('TRUSS_QUALIFY_TOLERATED_GRANTEES', '').split(',')))
        with psycopg.connect(os.environ['TRUSS_QUALIFY_ADMIN_URI'], autocommit=True, options=graph_qualification.OPTIONS) as admin, \
                psycopg.connect(os.environ['TRUSS_QUALIFY_PERSON_URI'], autocommit=True, options=graph_qualification.OPTIONS) as person:
            receipt = graph_qualification.qualify(admin, person, tolerated_grantees=grantees)
        self.assertTrue(receipt['passed'], json.dumps(receipt, indent=2))
