# SPDX-License-Identifier: MIT OR Apache-2.0
"""Native tests for the F2 fast-load controls (ADR-014 Part A2 fast mode).

Covers runtime_graph_bulk_begin/_end/_abort plus their common guard helpers:
atomic begin under rollback, the generation fence and liveness refusals, the
session-wide writer lock held across the begin commit, owner-private controls
with no grants to existing module roles, reserved publishing xid proven through
the committed feed boundary, exact server-side surface restore on end and
abort, item/xid agreement, and orphan takeover recovery.
"""

from contextlib import contextmanager, suppress

import psycopg
import pytest

from test_graph_copy_store_native import database, install_copy_store, login, postgres

WRITER_LOCK_KEY = '(1953658227, 1735549296)'
FAST_CONTROLS = ['runtime_graph_bulk_abort', 'runtime_graph_bulk_begin', 'runtime_graph_bulk_end']
INITIAL_TABLES = ('object', 'edge', 'key_bucket_guard', 'object_key_bucket', 'graph_copy_item')


def surface(connection):
    """The full prior write surface, observed outside truss: constraints, triggers, indexes."""
    constraints = connection.execute("""
        SELECT c.conrelid::regclass::text, c.conname, c.contype
        FROM pg_catalog.pg_constraint c
        JOIN pg_catalog.pg_class t ON t.oid=c.conrelid AND t.relnamespace='truss'::regnamespace
        WHERE c.contype IN ('p','u','f') ORDER BY 1,2""").fetchall()
    triggers = connection.execute("""
        SELECT g.tgrelid::regclass::text, g.tgname, g.tgenabled
        FROM pg_catalog.pg_trigger g
        JOIN pg_catalog.pg_class t ON t.oid=g.tgrelid AND t.relnamespace='truss'::regnamespace
        WHERE NOT g.tgisinternal ORDER BY 1,2""").fetchall()
    indexes = connection.execute("""
        SELECT i.indexrelid::regclass::text
        FROM pg_catalog.pg_index i
        JOIN pg_catalog.pg_class t ON t.oid=i.indrelid AND t.relnamespace='truss'::regnamespace
        WHERE NOT EXISTS(SELECT 1 FROM pg_catalog.pg_constraint pc WHERE pc.conindid=i.indexrelid)
        ORDER BY 1""").fetchall()
    return constraints, triggers, indexes


def bulk_row(connection):
    return connection.execute("""
        SELECT state, generation, owner_pid, publishing_xid
        FROM truss.graph_bulk_load WHERE singleton_id=1""").fetchone()


def initial_table_counts(connection):
    return tuple(connection.execute(
        'SELECT count(*) FROM truss.' + name).fetchone()[0] for name in INITIAL_TABLES)


@contextmanager
def other_connection(database):
    with psycopg.connect(database.info.dsn, autocommit=True) as connection:
        yield connection


def insert_item(connection, xid_text, key):
    connection.execute("""
        INSERT INTO truss.graph_copy_item(kind, type_id, key_bytes, live, version, xid, item)
        VALUES('node', 1, %s, true, 1, %s::xid8, '{}')""", (key, xid_text))


def test_begin_is_atomic_under_rollback(database):
    """A begin that never commits leaves neither state nor surface changed; the
    session writer lock survives the rollback until the controlling session
    releases it through the quiet abort path."""
    install_copy_store(database)
    before = surface(database)
    counts_before = initial_table_counts(database)
    with suppress(psycopg.Rollback):
        with database.transaction():
            assert database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone() == (1,)
            assert bulk_row(database)[0] == 'loading'
            raise psycopg.Rollback()
    assert surface(database) == before
    assert initial_table_counts(database) == counts_before
    assert bulk_row(database) is None
    # The rolled-back begin still holds its session lock: another writer refuses.
    with other_connection(database) as other:
        with pytest.raises(psycopg.Error, match='BULK_WRITER_BUSY'):
            other.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    # The quiet abort path releases the controlling session's leaked lock.
    database.execute('SELECT truss.runtime_graph_bulk_abort(1)')
    with other_connection(database) as other:
        assert other.execute('SELECT pg_try_advisory_xact_lock' + WRITER_LOCK_KEY).fetchone() == (True,)


def test_begin_generation_fence(database):
    """With no recorded load only generation 0 may begin; any other expectation
    refuses by name without changing anything."""
    install_copy_store(database)
    before = surface(database)
    with pytest.raises(psycopg.Error, match='BULK_STALE_GENERATION'):
        database.execute('SELECT truss.runtime_graph_bulk_begin(1)')
    assert surface(database) == before
    assert bulk_row(database) is None
    assert database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone() == (1,)
    # A second begin must quote the recorded generation; quoting zero refuses.
    with pytest.raises(psycopg.Error, match='BULK_STALE_GENERATION'):
        database.execute('SELECT truss.runtime_graph_bulk_begin(0)')


def test_begin_active_and_stale_after_committed_generation(database):
    """While a generation loads, a begin quoting the recorded generation refuses
    against the live owner; after the load completes the next generation advances
    the fence and the old generation becomes stale."""
    install_copy_store(database)
    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    assert generation == 1
    # A second session cannot begin while the owner holds the graph lock.
    with other_connection(database) as other:
        with pytest.raises(psycopg.Error, match='BULK_WRITER_BUSY'):
            other.execute('SELECT truss.runtime_graph_bulk_begin(1)')
    with database.transaction():
        reserved = database.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone()[0]
        assert reserved is not None
        assert database.execute('SELECT truss.runtime_graph_bulk_end(%s)', (generation,)).fetchone()[0] == reserved
    assert bulk_row(database)[:2] == ('loaded', 1)
    # Zero no longer quotes the recorded fence once a generation completed.
    with pytest.raises(psycopg.Error, match='BULK_STALE_GENERATION'):
        database.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    # Quoting the recorded generation starts the next one from the completed state.
    assert database.execute('SELECT truss.runtime_graph_bulk_begin(1)').fetchone() == (2,)


def test_fast_end_surface_and_reserved_xid(database):
    """End restores the exact prior surface inside the still-open publication
    transaction, publishes the feed boundary at the single coordinator xid, keeps
    the loaded items, and leaves the journal untouched (fast mode writes none)."""
    install_copy_store(database)
    before = surface(database)
    journal_before = database.execute('SELECT count(*) FROM truss.journal').fetchone()[0]
    written = ['truss.object', 'truss.edge', 'truss.key_bucket_guard',
               'truss.object_key_bucket', 'truss.graph_copy_item']
    referencing = {r[0] for r in database.execute(
        """SELECT c.conname FROM pg_catalog.pg_constraint c
            WHERE c.contype='f' AND c.confrelid::regclass::text = ANY(%s)""",
        (written,)).fetchall()}
    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    assert generation == 1
    row = bulk_row(database)
    owner_pid = database.execute('SELECT pg_backend_pid()').fetchone()[0]
    assert row[0] == 'loading' and row[1] == 1 and row[2] == owner_pid and row[3] is None
    # The p/u/f constraints touching the written tables are gone and the
    # selected guards are disabled; unrelated schema constraints stay.
    dropped_expected = {name for rel, name, _ in before[0] if rel in written} | referencing
    remaining = {name for _, name, _ in surface(database)[0]}
    assert not dropped_expected & remaining
    assert database.execute(
        "SELECT count(*) FROM pg_catalog.pg_trigger WHERE NOT tgisinternal AND tgenabled='D'").fetchone()[0] >= 5

    with database.transaction():
        reserved = database.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone()[0]
        assert reserved is not None
        insert_item(database, str(reserved), b'\x01')
        insert_item(database, str(reserved), b'\x02')
        # Nothing is visible before the publication commit.
        assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)
        published = database.execute('SELECT truss.runtime_graph_bulk_end(%s)', (generation,)).fetchone()[0]
        assert str(published) == str(reserved)
    # Committed: the feed boundary moved to the reserved xid and writing closed.
    assert database.execute(
        'SELECT last_replace_xid::text, writing FROM truss.graph_copy_state').fetchone() == (str(published), False)
    assert bulk_row(database)[:2] == ('loaded', 1)
    # The exact prior surface is back: constraints, triggers (enablement included) and indexes.
    assert surface(database) == before
    # Loaded items survive the end; the journal gained nothing (fast mode writes none).
    assert initial_table_counts(database)[-1] == 2
    assert database.execute('SELECT count(*) FROM truss.journal').fetchone()[0] == journal_before


def test_fast_end_requires_reserved_publishing_xid(database):
    """End without a reserved publishing xid refuses by name and keeps the session
    writer lock held so no writer reaches a half-restored schema; the owning
    session then retries cleanly through reserve and end."""
    install_copy_store(database)
    before = surface(database)
    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    with pytest.raises(psycopg.Error, match='BULK_PUBLISHING_REQUIRED'):
        database.execute('SELECT truss.runtime_graph_bulk_end(%s)', (generation,))
    assert bulk_row(database)[:2] == ('loading', generation)
    with other_connection(database) as other:
        with pytest.raises(psycopg.Error, match='BULK_OWNER_ALIVE'):
            other.execute('SELECT truss.runtime_graph_bulk_abort(%s)' % generation)
    # Retry from the owning session works: reserve, then end.
    with database.transaction():
        reserved = database.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone()[0]
        assert database.execute('SELECT truss.runtime_graph_bulk_end(%s)', (generation,)).fetchone()[0] == reserved
    assert bulk_row(database)[:2] == ('loaded', generation)
    assert surface(database) == before


def test_fast_end_item_xid_mismatch_and_abort_recovery(database):
    """An item committed under a foreign xid refuses the end; the abort path
    truncates the loaded items, restores the surface and records the failure."""
    install_copy_store(database)
    before = surface(database)
    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    with database.transaction():
        reserved = database.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone()[0]
        foreign = '4242424242'
        assert foreign != str(reserved)
        insert_item(database, str(reserved), b'\x01')
        insert_item(database, foreign, b'\x02')
        with pytest.raises(psycopg.Error, match='BULK_ITEM_XID_MISMATCH'):
            database.execute('SELECT truss.runtime_graph_bulk_end(%s)', (generation,))
    assert bulk_row(database)[:2] == ('loading', generation)
    # The owning session aborts: items truncated, surface restored, failure recorded.
    database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))
    assert bulk_row(database)[:2] == ('failed', generation)
    assert initial_table_counts(database) == (0, 0, 0, 0, 0)
    assert surface(database) == before
    # Repeat aborts are quiet no-ops whatever generation they quote.
    database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))
    database.execute('SELECT truss.runtime_graph_bulk_abort(0)')
    assert bulk_row(database)[:2] == ('failed', generation)


def test_orphan_takeover_recovers(database):
    """A load whose controlling session died is reported as an orphan to the next
    begin and recovered by any session's takeover abort, which must hold the
    writer lock; the recovered store accepts the next generation."""
    install_copy_store(database)
    before = surface(database)
    # Control the load from a dedicated connection whose exit releases the session
    # writer lock, exactly like a controlling session dying mid-load.
    with psycopg.connect(database.info.dsn, autocommit=True) as owner:
        generation = owner.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
        with owner.transaction():
            owner.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone()
            insert_item(owner, '1', b'\x01')
    assert generation == 1
    # Simulate the controlling session's death beyond pid reuse: the recorded owner no longer exists.
    database.execute("""UPDATE truss.graph_bulk_load SET owner_pid=2000000,
        owner_backend_start='2000-01-01T00:00:00Z' WHERE singleton_id=1""")
    with other_connection(database) as other:
        with pytest.raises(psycopg.Error, match='BULK_LOAD_ORPHAN'):
            other.execute('SELECT truss.runtime_graph_bulk_begin(%s)' % generation)
        # Takeover abort: recovers the dead load and leaves the store reusable.
        other.execute('SELECT truss.runtime_graph_bulk_abort(%s)' % generation)
    assert bulk_row(database)[:2] == ('failed', generation)
    assert initial_table_counts(database) == (0, 0, 0, 0, 0)
    assert surface(database) == before
    # The writer lock was released by the takeover: the next generation begins.
    assert database.execute('SELECT truss.runtime_graph_bulk_begin(%s)' % generation).fetchone() == (generation + 1,)


def test_controls_are_owner_only_with_exactly_three_routines(database):
    """Exactly three routines exist under the runtime_graph_bulk family, all
    SECURITY DEFINER with a pinned search_path and owned by the installing role;
    PUBLIC and ordinary module roles gain no EXECUTE right and cannot call them."""
    installed = install_copy_store(database)
    names = sorted(row[0] for row in database.execute("""
        SELECT p.proname FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='truss' AND p.proname LIKE 'runtime_graph_bulk%%'""").fetchall())
    assert names == FAST_CONTROLS
    properties = database.execute("""
        SELECT p.proname, p.prosecdef, p.proconfig
        FROM pg_catalog.pg_proc p WHERE p.proname = ANY(%s)""", (FAST_CONTROLS,)).fetchall()
    for name, prosecdef, proconfig in properties:
        assert prosecdef, name
        assert 'search_path=pg_catalog, pg_temp' in (proconfig or []), name
    owners = database.execute("""
        SELECT DISTINCT r.rolname FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_roles r ON r.oid=p.proowner WHERE p.proname = ANY(%s)""",
        (FAST_CONTROLS,)).fetchall()
    assert [name for (name,) in owners] == [installed.owner_role]
    for principal in ('public', installed.registrar_role):
        for name in FAST_CONTROLS:
            assert database.execute(
                'SELECT pg_catalog.has_function_privilege(%s, %s, %s)',
                (principal, 'truss.' + name + '(bigint)', 'EXECUTE')).fetchone()[0] is False
    # An ordinary person role and a module-writer member both refuse by ACL.
    database.execute('CREATE ROLE truss_module_docs_writer NOLOGIN NOINHERIT')
    for memberships in ((), ('truss_module_docs_writer',)):
        with login(database, *memberships) as person:
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match='permission denied'):
                person.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    # The state home stays private even while a control exists: ordinary roles
    # cannot read the row and cannot call the control through the ACL.
    with login(database) as person:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            person.execute('SELECT count(*) FROM truss.graph_bulk_load')