# SPDX-License-Identifier: MIT OR Apache-2.0
"""Installation admission refuses known preconditions before publishing DDL."""
import json
from copy import deepcopy
from unittest.mock import patch

import psycopg

from truss import (CatalogRuntimeConfiguration, InstallRefused, Ok,
                   adopt_psycopg_host, create_reference_assembly)
from truss.catalog_runtime import _release
from truss.cli import _InstallRefusalError, _required
import test_catalog_runtime_native as catalog_tests


class InstallPreflightNativeTests(catalog_tests.PublicCatalogRuntimeTests):
    for _name in tuple(n for n in dir(catalog_tests.PublicCatalogRuntimeTests)
                       if n.startswith('test_')):
        locals()[_name] = None

    def test_busy_install_is_retryable_after_holder_rolls_back(self):
        holder = psycopg.connect(
            **psycopg.conninfo.conninfo_to_dict(self.info.connection_uri),
            autocommit=True)
        self.addCleanup(holder.close)
        holder.execute('BEGIN')
        holder.execute('SELECT pg_catalog.pg_advisory_xact_lock(1953658227,1735549296)')

        blocked = self.assembly.install_in_transaction(self.tx)
        self.assertEqual(blocked, Ok(InstallRefused(code='busy')))
        self.assertEqual(self.admin.execute('SELECT 42').fetchone(), (42,))
        self.assertEqual(self.admin.execute(
            "SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname='truss')"
        ).fetchone(), (False,))

        holder.rollback()
        installed = self.assembly.install_in_transaction(self.tx)
        self.assertIsInstance(installed, Ok, repr(installed))
        self.assertNotIsInstance(installed.value, InstallRefused)
        self.installation = installed.value
        self.host.detach()
        self.admin.commit()

    def test_known_preflight_refusals_leave_schema_absent(self):
        self.assertEqual(
            self.assembly.install_in_transaction(
                self.tx, owner_role='pg_reserved', registrar_role='valid_role'),
            Ok(InstallRefused(code='invalid_roles')))
        manifest, digest, sources = _release()
        wrong_version = deepcopy(manifest)
        wrong_version['postgresVersion'] = '0'
        with patch('truss.catalog_runtime._release',
                   return_value=(wrong_version, digest, sources)):
            unsupported = self.assembly.install_in_transaction(self.tx)
        self.assertEqual(unsupported, Ok(InstallRefused(code='unsupported_postgres')))
        self.assertEqual(self.admin.execute(
            "SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname='truss')"
        ).fetchone(), (False,))
        self.assertEqual(self.admin.execute(
            "SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_roles WHERE rolname LIKE 'truss_owner_%')"
        ).fetchone(), (False,))

    def test_existing_role_name_and_foreign_schema_are_typed_and_untouched(self):
        self.admin.execute('CREATE ROLE truss_owner_collision NOLOGIN')
        self.addCleanup(self.admin.execute, 'DROP ROLE IF EXISTS truss_owner_collision')
        role_collision = self.assembly.install_in_transaction(
            self.tx, owner_role='truss_owner_collision', registrar_role='truss_client_collision')
        self.assertEqual(role_collision, Ok(InstallRefused(code='role_exists')))
        self.assertEqual(self.admin.execute(
            "SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_roles WHERE rolname='truss_client_collision')"
        ).fetchone(), (False,))
        self.assertEqual(self.admin.execute(
            "SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname='truss')"
        ).fetchone(), (False,))

        self.admin.execute('CREATE SCHEMA truss')
        incompatible = self.assembly.install_in_transaction(self.tx)
        self.assertEqual(incompatible, Ok(InstallRefused(code='incompatible',object_class='relation',
            object_name='truss.catalog_runtime_installation')))
        with self.assertRaises(_InstallRefusalError) as caught:
            _required(incompatible, install_result=True)
        self.assertEqual(caught.exception.payload(), {
            'outcome': 'refused', 'code': 'incompatible',
            'object_class': 'relation', 'object_name': 'truss.catalog_runtime_installation',
        })
        self.assertEqual(self.admin.execute(
            "SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='truss'"
        ).fetchone(), (0,))

    def test_marker_inspection_is_passive_and_requires_plain_builtin_table(self):
        def refuse_incompatible(object_class):
            result=self.assembly.install_in_transaction(self.tx)
            self.assertEqual(result,Ok(InstallRefused(code='incompatible',object_class=object_class,
                object_name='truss.catalog_runtime_installation')))

        self.admin.execute('CREATE TABLE public.install_marker_probe(executed boolean)')
        self.admin.execute("CREATE FUNCTION public.install_marker_probe() RETURNS text LANGUAGE plpgsql VOLATILE AS $$BEGIN INSERT INTO public.install_marker_probe VALUES(true); RETURN 'foreign'; END$$")
        self.admin.execute('CREATE SCHEMA truss')
        self.admin.execute('''CREATE VIEW truss.catalog_runtime_installation AS
            SELECT true::pg_catalog.bool AS singleton,public.install_marker_probe()::pg_catalog.text AS release_id,
              'foreign'::pg_catalog.text AS release_sha256,'{}'::pg_catalog.jsonb AS layout_profile''')
        refuse_incompatible('relation')
        self.assertEqual(self.admin.execute('SELECT count(*) FROM public.install_marker_probe').fetchone(),(0,))
        self.admin.execute('DROP SCHEMA truss CASCADE')

        self.admin.execute('CREATE SCHEMA truss')
        self.admin.execute('''CREATE TABLE truss.catalog_runtime_installation(
            singleton pg_catalog.bool,release_id pg_catalog.text,release_sha256 pg_catalog.text,
            layout_profile pg_catalog.jsonb)''')
        self.admin.execute('ALTER TABLE truss.catalog_runtime_installation ENABLE ROW LEVEL SECURITY')
        refuse_incompatible('relation')
        self.admin.execute('DROP SCHEMA truss CASCADE')

        self.admin.execute('CREATE SCHEMA truss')
        self.admin.execute('''CREATE TABLE truss.catalog_runtime_installation(
            singleton pg_catalog.bool,release_id pg_catalog.text GENERATED ALWAYS AS ('foreign'::pg_catalog.text) STORED,
            release_sha256 pg_catalog.text,layout_profile pg_catalog.jsonb)''')
        refuse_incompatible('column')
        self.admin.execute('DROP SCHEMA truss CASCADE')

        self.admin.execute('CREATE SCHEMA truss')
        self.admin.execute('''CREATE TABLE truss.catalog_runtime_installation(
            singleton pg_catalog.text,release_id pg_catalog.text,release_sha256 pg_catalog.text,
            layout_profile pg_catalog.jsonb)''')
        refuse_incompatible('column')
        self.admin.execute('DROP SCHEMA truss CASCADE')

    def test_foreign_table_marker_is_refused_before_read(self):
        # A handlerless test FDW allows foreign-table DDL but cannot execute a
        # scan. The installer must reject by relkind before attempting one.
        self.admin.execute('CREATE FOREIGN DATA WRAPPER truss_marker_fdw')
        self.admin.execute('CREATE SERVER truss_marker_server FOREIGN DATA WRAPPER truss_marker_fdw')
        self.addCleanup(self.admin.execute,'DROP SERVER IF EXISTS truss_marker_server CASCADE')
        self.addCleanup(self.admin.execute,'DROP FOREIGN DATA WRAPPER IF EXISTS truss_marker_fdw CASCADE')
        self.admin.execute('CREATE SCHEMA truss')
        self.admin.execute('''CREATE FOREIGN TABLE truss.catalog_runtime_installation(
            singleton pg_catalog.bool,release_id pg_catalog.text,release_sha256 pg_catalog.text,
            layout_profile pg_catalog.jsonb) SERVER truss_marker_server OPTIONS (schema_name 'public',table_name 'catalog_runtime_installation')''')
        result=self.assembly.install_in_transaction(self.tx)
        self.assertEqual(result,Ok(InstallRefused(code='incompatible',object_class='relation',
            object_name='truss.catalog_runtime_installation')))

    def test_unauthorized_and_read_only_installers_are_typed_without_ddl(self):
        self.admin.execute('CREATE ROLE truss_unprivileged_installer LOGIN')
        self.addCleanup(self.admin.execute, 'DROP ROLE IF EXISTS truss_unprivileged_installer')
        self.host.detach()
        self.admin.commit()

        parameters = psycopg.conninfo.conninfo_to_dict(self.info.connection_uri)
        parameters['user'] = 'truss_unprivileged_installer'
        ordinary = psycopg.connect(**parameters, autocommit=True,
                                   options='-c statement_timeout=10000')
        self.addCleanup(ordinary.close)
        ordinary.execute('BEGIN')
        ordinary_host = adopt_psycopg_host(ordinary, statement_timeout_ms=10000,
                                           operation_timeout_ms=30000)
        self.addCleanup(ordinary_host.detach)
        ordinary_assembly = create_reference_assembly(
            CatalogRuntimeConfiguration(), ordinary_host).value
        ordinary_tx = ordinary_host.adopt_transaction()
        self.assertIsInstance(ordinary_tx, Ok, repr(ordinary_tx))
        refused = ordinary_assembly.install_in_transaction(
            ordinary_tx.value)
        self.assertEqual(refused, Ok(InstallRefused(code='unauthorized')))
        self.assertEqual(ordinary.execute('SELECT 42').fetchone(), (42,))
        ordinary_host.detach()
        ordinary.rollback()

        readonly = psycopg.connect(
            **psycopg.conninfo.conninfo_to_dict(self.info.connection_uri),
            autocommit=True, options='-c statement_timeout=10000')
        self.addCleanup(readonly.close)
        readonly.execute('BEGIN READ ONLY')
        readonly_host = adopt_psycopg_host(readonly, statement_timeout_ms=10000,
                                           operation_timeout_ms=30000)
        self.addCleanup(readonly_host.detach)
        readonly_assembly = create_reference_assembly(
            CatalogRuntimeConfiguration(), readonly_host).value
        readonly_tx = readonly_host.adopt_transaction(access_mode='read_only')
        self.assertIsInstance(readonly_tx, Ok, repr(readonly_tx))
        read_only_result = readonly_assembly.install_in_transaction(readonly_tx.value)
        self.assertEqual(read_only_result, Ok(InstallRefused(code='read_only')))
        self.assertEqual(readonly.execute('SELECT 42').fetchone(), (42,))
        self.assertEqual(self.admin.execute(
            "SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname='truss')"
        ).fetchone(), (False,))
        readonly_host.detach()
        readonly.rollback()

    def test_compatible_installation_is_reported_without_reset(self):
        installed = self.assembly.install_in_transaction(self.tx)
        self.assertIsInstance(installed, Ok, repr(installed))
        self.installation = installed.value
        self.host.detach()
        self.admin.commit()
        before = self.admin.execute(
            'SELECT installation_id,owner_oid,registrar_oid,release_id,release_sha256 '
            'FROM truss.catalog_runtime_installation WHERE singleton').fetchone()

        self.admin.execute('BEGIN')
        host = adopt_psycopg_host(self.admin, statement_timeout_ms=10000,
                                  operation_timeout_ms=30000)
        self.addCleanup(host.detach)
        assembly = create_reference_assembly(CatalogRuntimeConfiguration(), host).value
        tx = host.adopt_transaction().value
        result = assembly.install_in_transaction(tx)
        self.assertEqual(result, Ok(InstallRefused(code='already_installed')))
        self.assertEqual(self.admin.execute(
            'SELECT installation_id,owner_oid,registrar_oid,release_id,release_sha256 '
            'FROM truss.catalog_runtime_installation WHERE singleton').fetchone(), before)
        host.detach()
        self.admin.rollback()

    def test_database_moved_forward_by_a_newer_release_is_refused_as_incompatible(self):
        installed = self.assembly.install_in_transaction(self.tx)
        self.assertIsInstance(installed, Ok, repr(installed))
        self.installation = installed.value
        self.host.detach()
        self.admin.commit()
        before = self.admin.execute(
            'SELECT installation_id,owner_oid,registrar_oid,release_id,release_sha256 '
            'FROM truss.catalog_runtime_installation WHERE singleton').fetchone()
        # Invented receipt: a release this build does not run moved the
        # database forward.
        self.admin.execute("""
            INSERT INTO truss.runtime_migration_receipt(
                attempt_id,request_bytes,request_sha256,source_sha256,target_sha256,
                target_release,target_layout_profile,target_configuration,
                recipe_sha256,recipe_bytes,source_inventory_bytes,target_inventory_bytes,
                step_evidence_bytes,preservation_bytes)
            SELECT pg_catalog.gen_random_uuid(),
                pg_catalog.decode('00','hex'),
                encode(pg_catalog.sha256(pg_catalog.decode('00','hex')),'hex'),
                pg_catalog.repeat('a',64),pg_catalog.repeat('b',64),
                'truss-catalog-runtime/99.0-invented',
                '{}'::pg_catalog.jsonb,'{}'::pg_catalog.jsonb,
                pg_catalog.repeat('c',64),pg_catalog.decode('01','hex'),
                pg_catalog.decode('02','hex'),pg_catalog.decode('03','hex'),
                pg_catalog.decode('04','hex'),pg_catalog.decode('05','hex')
        """)
        self.assertEqual(self.admin.execute(
            'SELECT count(*) FROM truss.runtime_migration_receipt').fetchone(), (1,))

        self.admin.execute('BEGIN')
        host = adopt_psycopg_host(self.admin, statement_timeout_ms=10000,
                                  operation_timeout_ms=30000)
        self.addCleanup(host.detach)
        assembly = create_reference_assembly(CatalogRuntimeConfiguration(), host).value
        tx = host.adopt_transaction().value
        result = assembly.install_in_transaction(tx)
        self.assertEqual(result, Ok(InstallRefused(code='incompatible',
            object_class='relation',object_name='truss.runtime_migration_receipt')))
        host.detach()
        self.admin.rollback()
        self.assertEqual(self.admin.execute(
            'SELECT installation_id,owner_oid,registrar_oid,release_id,release_sha256 '
            'FROM truss.catalog_runtime_installation WHERE singleton').fetchone(), before)


    def _install_on(self, connection):
        connection.execute('BEGIN')
        host = adopt_psycopg_host(connection, statement_timeout_ms=10000,
                                  operation_timeout_ms=30000)
        try:
            assembly = create_reference_assembly(CatalogRuntimeConfiguration(), host).value
            tx = host.adopt_transaction().value
            result = assembly.install_in_transaction(tx)
            alive = connection.execute('SELECT 42').fetchone()
            return result, alive
        finally:
            host.detach()
            connection.rollback()

    def _insert_receipt(self, *, target_release, target_sha256, target_layout_profile):
        self.admin.execute("""
            INSERT INTO truss.runtime_migration_receipt(
                attempt_id,request_bytes,request_sha256,source_sha256,target_sha256,
                target_release,target_layout_profile,target_configuration,
                recipe_sha256,recipe_bytes,source_inventory_bytes,target_inventory_bytes,
                step_evidence_bytes,preservation_bytes)
            SELECT pg_catalog.gen_random_uuid(),
                pg_catalog.decode('00','hex'),
                encode(pg_catalog.sha256(pg_catalog.decode('00','hex')),'hex'),
                pg_catalog.repeat('a',64),%s,
                %s,
                %s::pg_catalog.jsonb,'{}'::pg_catalog.jsonb,
                pg_catalog.repeat('c',64),pg_catalog.decode('01','hex'),
                pg_catalog.decode('02','hex'),pg_catalog.decode('03','hex'),
                pg_catalog.decode('04','hex'),pg_catalog.decode('05','hex')
        """, (target_sha256, target_release, json.dumps(target_layout_profile)))

    def test_receipt_with_same_release_id_but_different_digest_or_layout_is_incompatible(self):
        installed = self.assembly.install_in_transaction(self.tx)
        self.assertIsInstance(installed, Ok, repr(installed))
        self.installation = installed.value
        self.host.detach()
        self.admin.commit()
        manifest, digest, _ = _release()

        self._insert_receipt(
            target_release=manifest['releaseId'],
            target_sha256='b' * 64,
            target_layout_profile=manifest['layoutProfile'],
        )
        result, _ = self._install_on(self.admin)
        self.assertEqual(result, Ok(InstallRefused(code='incompatible',
            object_class='relation', object_name='truss.runtime_migration_receipt')))

        self._insert_receipt(
            target_release=manifest['releaseId'],
            target_sha256=digest,
            target_layout_profile={'identity': 'truss-layout', 'version': '2.0', 'sha256': 'f' * 64},
        )
        result, _ = self._install_on(self.admin)
        self.assertEqual(result, Ok(InstallRefused(code='incompatible',
            object_class='relation', object_name='truss.runtime_migration_receipt')))

    def test_migrated_installation_matching_running_release_is_already_installed(self):
        installed = self.assembly.install_in_transaction(self.tx)
        self.assertIsInstance(installed, Ok, repr(installed))
        self.installation = installed.value
        self.host.detach()
        self.admin.commit()
        manifest, digest, _ = _release()

        # Simulate an older immutable genesis row followed by an intermediate
        # receipt and a latest receipt matching the running release.
        self.admin.execute('ALTER TABLE truss.catalog_runtime_installation DISABLE TRIGGER ALL')
        self.admin.execute(
            'UPDATE truss.catalog_runtime_installation SET release_id=%s, release_sha256=%s',
            ('truss-catalog-runtime/0.75-candidate', '0' * 64),
        )
        self.admin.execute('ALTER TABLE truss.catalog_runtime_installation ENABLE TRIGGER ALL')
        self._insert_receipt(
            target_release='truss-catalog-runtime/0.75-mid',
            target_sha256='1' * 64,
            target_layout_profile=manifest['layoutProfile'],
        )
        self._insert_receipt(
            target_release=manifest['releaseId'],
            target_sha256=digest,
            target_layout_profile=manifest['layoutProfile'],
        )
        self.assertEqual(self.admin.execute(
            'SELECT release_id, release_sha256, layout_profile FROM truss.runtime_current_installation()'
        ).fetchone(), (manifest['releaseId'], digest, manifest['layoutProfile']))

        result, _ = self._install_on(self.admin)
        self.assertEqual(result, Ok(InstallRefused(code='already_installed')))

    def test_unreadable_receipt_table_is_refused_as_incompatible(self):
        installed = self.assembly.install_in_transaction(self.tx)
        self.assertIsInstance(installed, Ok, repr(installed))
        self.installation = installed.value
        self.host.detach()
        self.admin.commit()

        database = self.admin.execute('SELECT current_database()').fetchone()[0]
        self.admin.execute('CREATE ROLE truss_receipt_unreadable_admin LOGIN CREATEROLE')
        self.addCleanup(self.admin.execute, 'DROP ROLE IF EXISTS truss_receipt_unreadable_admin')
        self.addCleanup(self.admin.execute, psycopg.sql.SQL(
            'REVOKE ALL ON DATABASE {} FROM truss_receipt_unreadable_admin').format(
                psycopg.sql.Identifier(database)))
        self.admin.execute(psycopg.sql.SQL(
            'GRANT CREATE ON DATABASE {} TO truss_receipt_unreadable_admin WITH GRANT OPTION').format(
                psycopg.sql.Identifier(database)))
        self.admin.execute(
            'GRANT SELECT ON truss.catalog_runtime_installation TO truss_receipt_unreadable_admin')

        parameters = psycopg.conninfo.conninfo_to_dict(self.info.connection_uri)
        parameters['user'] = 'truss_receipt_unreadable_admin'
        limited = psycopg.connect(**parameters, autocommit=True,
                                  options='-c statement_timeout=10000')
        self.addCleanup(limited.close)
        result, alive = self._install_on(limited)
        self.assertEqual(result, Ok(InstallRefused(code='incompatible',
            object_class='relation', object_name='truss.runtime_migration_receipt')))
        self.assertEqual(alive, (42,))

    def test_receipt_inspection_is_passive_and_requires_plain_builtin_table(self):
        installed = self.assembly.install_in_transaction(self.tx)
        self.assertIsInstance(installed, Ok, repr(installed))
        self.installation = installed.value
        self.host.detach()
        self.admin.commit()
        manifest, digest, _ = _release()

        self.admin.execute('CREATE TABLE public.receipt_marker_probe(executed boolean)')
        self.admin.execute(
            "CREATE FUNCTION public.receipt_marker_probe() RETURNS text LANGUAGE plpgsql VOLATILE AS "
            "$$BEGIN INSERT INTO public.receipt_marker_probe VALUES(true); RETURN 'foreign'; END$$"
        )
        self.addCleanup(self.admin.execute, 'DROP TABLE IF EXISTS public.receipt_marker_probe')
        self.addCleanup(self.admin.execute, 'DROP FUNCTION IF EXISTS public.receipt_marker_probe() CASCADE')

        self.admin.execute('DROP TABLE truss.runtime_migration_receipt')
        self.admin.execute('''CREATE VIEW truss.runtime_migration_receipt AS
            SELECT public.receipt_marker_probe()::pg_catalog.text AS target_release,
              'b'::pg_catalog.text AS target_sha256,
              '{}'::pg_catalog.jsonb AS target_layout_profile,
              pg_catalog.pg_current_xact_id() AS writer_xid''')
        self.admin.execute('BEGIN')
        host = adopt_psycopg_host(self.admin, statement_timeout_ms=10000,
                                  operation_timeout_ms=30000)
        assembly = create_reference_assembly(CatalogRuntimeConfiguration(), host).value
        tx = host.adopt_transaction().value
        result = assembly.install_in_transaction(tx)
        host.detach()
        probed = self.admin.execute('SELECT count(*) FROM public.receipt_marker_probe').fetchone()
        self.admin.rollback()
        self.assertEqual(result, Ok(InstallRefused(code='incompatible',
            object_class='relation', object_name='truss.runtime_migration_receipt')))
        self.assertEqual(probed, (0,))
        self.admin.execute('DROP VIEW truss.runtime_migration_receipt')

        self.admin.execute('CREATE FOREIGN DATA WRAPPER truss_receipt_fdw')
        self.admin.execute('CREATE SERVER truss_receipt_server FOREIGN DATA WRAPPER truss_receipt_fdw')
        self.addCleanup(self.admin.execute, 'DROP SERVER IF EXISTS truss_receipt_server CASCADE')
        self.addCleanup(self.admin.execute, 'DROP FOREIGN DATA WRAPPER IF EXISTS truss_receipt_fdw CASCADE')
        self.admin.execute('''CREATE FOREIGN TABLE truss.runtime_migration_receipt(
            target_release pg_catalog.text, target_sha256 pg_catalog.text,
            target_layout_profile pg_catalog.jsonb, writer_xid pg_catalog.xid8)
            SERVER truss_receipt_server''')
        result, _ = self._install_on(self.admin)
        self.assertEqual(result, Ok(InstallRefused(code='incompatible',
            object_class='relation', object_name='truss.runtime_migration_receipt')))
        self.admin.execute('DROP FOREIGN TABLE truss.runtime_migration_receipt')

        self.admin.execute('CREATE TABLE truss.runtime_migration_receipt(id int)')
        result, _ = self._install_on(self.admin)
        self.assertEqual(result, Ok(InstallRefused(code='incompatible',
            object_class='column', object_name='truss.runtime_migration_receipt')))
        self.admin.execute('DROP TABLE truss.runtime_migration_receipt')

        self.admin.execute('''CREATE TABLE truss.runtime_migration_receipt(
            target_release pg_catalog.text, target_sha256 pg_catalog.text,
            target_layout_profile pg_catalog.jsonb, writer_xid pg_catalog.xid8)''')
        self.admin.execute(
            'INSERT INTO truss.runtime_migration_receipt VALUES (NULL, %s, %s::pg_catalog.jsonb, pg_catalog.pg_current_xact_id())',
            (digest, json.dumps(manifest['layoutProfile'])),
        )
        result, _ = self._install_on(self.admin)
        self.assertEqual(result, Ok(InstallRefused(code='incompatible',
            object_class='relation', object_name='truss.runtime_migration_receipt')))


if __name__ == '__main__':
    import unittest
    unittest.main()
