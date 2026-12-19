# SPDX-License-Identifier: MIT OR Apache-2.0
"""Scoped closure check for the graph interface's write path (ADR-011 D8).

Inspects, on an installed database, every routine the graph interface's
operations can reach from their entry wrappers, and the module roles that call
them:

- each routine's definition (body, SECURITY DEFINER setting, settings) equals
  the packaged release baseline, its owner is the installation owner and its
  ``search_path`` is pinned;
- EXECUTE is held only by the owner, PUBLIC on the person wrappers the release
  grants to PUBLIC, and the configured module roles where the release grants
  them; the given module roles hold every grant the release gives their class;
- the given roles have no create privilege on the schema and no table or sequence
  privilege in it.

The routine set is the static call closure of the release's own definitions
(references of the form ``truss.<name>(``), taken over every overload of each
referenced name, starting from the entry wrappers and from every routine the
release's triggers, indexes, constraints, column defaults, policies and rules
name (writes run those without a call). Weft's ``graph.closure.inspect`` pair (CONTRACT-020 section 13) runs
the check; this module supplies the release baseline and decodes the report. It qualifies the graph interface's write path only: not the
full protected-admission profile, other mutation entry points or accepted
publication. Run it with a connection that can read
``truss.catalog_runtime_installation`` (the installation owner or an
administrator).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from hashlib import sha256

from .host_operations import run_operation
from ._graph_copy_boundary import copy_write_boundary_problems

# Person wrappers the graph interface's operations call (truss.graph and the
# assembly operations it composes). Every overload of each name is included.
_ORDINARY_GRAPH_ENTRIES = (
    'person_apply_group', 'person_apply_group_prepared', 'person_prepare_group', 'person_recover_group_request',
    'person_group_context', 'person_group_type_reference', 'person_group_relationship_reference', 'person_catalog_revision',
    'person_reader_catalog', 'person_lookup_string_key', 'read_history',
    'person_graph_original_request', 'person_graph_read_after', 'person_graph_edge_by_key', 'person_graph_incident_edges',
    'person_graph_association_partner', 'person_graph_entity_events',
    # The F3v reader closure: every supported reader route of the COPY surface
    # takes the gate after admission and before any retained row is read, so the
    # installed closure qualifies each one and a changed route or gate body fails
    # the check.
    'person_get_object', 'person_page_objects', 'person_get_edge', 'person_page_edges',
    'person_traverse_objects', 'person_query_objects', 'person_query_edges',
    'read_feed', 'reread_feed', 'acknowledge_feed', 'person_lookup_import_source',
    # The audit-mode mutation-group page materializes each candidate's retained
    # transition journal, so it takes the gate after store-kind history admission
    # and auditor enrollment like every other retained-row route.
    'person_page_mutation_group_audit',
    # The query choke point behind every person_query_* route, its export/seek/
    # selective/page wrappers and the entity-load/entity-times routes, the temporal
    # value and temporal-query wrappers, and the condition-preview truth snapshot:
    # each reaches a gated routine, so removing a gate call anywhere in their call
    # graph changes a qualified definition and fails the closure.
    'person_preview_group_conditions',
    'person_query_scope', 'person_query_export_objects', 'person_query_export_edges',
    'person_query_export_page_objects', 'person_query_seek_objects', 'person_query_selected_objects',
    'person_query_page_objects', 'person_query_object_attribution', 'person_query_object_load_id',
    'person_query_object_times',
    'person_get_temporal_object', 'person_page_temporal_objects', 'person_lookup_temporal_key',
    'person_query_temporal_binding', 'person_query_temporal_objects', 'person_query_temporal_page_objects',
)

_RESET_ENTRY = 'person_graph_reset_positions'
_CHANGES_ENTRY = 'person_graph_changes'
_BATCH_ENTRY = 'person_graph_apply_batch'
GRAPH_ENTRY_ROUTINES = (*_ORDINARY_GRAPH_ENTRIES, 'person_graph_replace', _BATCH_ENTRY, _CHANGES_ENTRY, _RESET_ENTRY)

# CONTRACT-016 admission. These values are independent of the generated
# baseline. The digests are for pg_get_functiondef under pg_catalog, pg_temp.
_FIXED_BODY = {
    'routine': 'graph_changes_answer',
    'digests': [
        {'signature': 'graph_changes(text, text, text)',
         'sha256': '3baa670969f0419f4161270737cd14044a86f5f181d6c9c058ae66ceec9c6e99'},
        {'signature': 'graph_changes_answer(text, oid)',
         'sha256': 'ecd212295b162220f01327714b32a524a61c0251f031b22f3a1254c7ce9d961a'},
    ],
    'relations': [
        'pg_catalog.pg_auth_members', 'pg_catalog.pg_roles',
        'truss.catalog_runtime_installation', 'truss.graph_copy_item',
        'truss.graph_copy_state', 'truss.module_access',
    ],
    'functions': [
        'pg_catalog.count()', 'pg_catalog.count("any")',
        'pg_catalog.int4gt(integer, integer)', 'pg_catalog.int4le(integer, integer)',
        'pg_catalog.int84div(bigint, integer)', 'pg_catalog.int84mi(bigint, integer)',
        'pg_catalog.json_build_object("any")', 'pg_catalog.jsonb_array_elements(jsonb)',
        'pg_catalog.jsonb_object_field_text(jsonb, text)', 'pg_catalog.min(bigint)',
        'pg_catalog.numeric(integer)', 'pg_catalog.numeric_add(numeric, numeric)',
        'pg_catalog.numeric_gt(numeric, numeric)', 'pg_catalog.octet_length(text)',
        'pg_catalog.oideq(oid, oid)', 'pg_catalog.pg_current_snapshot()',
        'pg_catalog.pg_snapshot_xmin(pg_snapshot)', 'pg_catalog.regexp_match(text, text)',
        'pg_catalog.row_number()', 'pg_catalog.string_agg(text, text)',
        'pg_catalog.sum(bigint)', 'pg_catalog.sum(integer)', 'pg_catalog.text(name)',
        'pg_catalog.textcat(text, text)', 'pg_catalog.texteq(text, text)', 'pg_catalog.textne(text, text)',
        'pg_catalog.xid8ge(xid8, xid8)', 'pg_catalog.xid8gt(xid8, xid8)',
    ],
    'operators': [
        'pg_catalog.+(numeric, numeric)', 'pg_catalog.-(bigint, integer)',
        'pg_catalog.->>(jsonb, text)', 'pg_catalog./(bigint, integer)',
        'pg_catalog.<(bigint, bigint)', 'pg_catalog.<(oid, oid)', 'pg_catalog.<(text, text)',
        'pg_catalog.<=(integer, integer)', 'pg_catalog.<>(text, text)',
        'pg_catalog.=(bigint, bigint)', 'pg_catalog.=(oid, oid)', 'pg_catalog.=(text, text)',
        'pg_catalog.>(integer, integer)', 'pg_catalog.>(numeric, numeric)', 'pg_catalog.>(xid8, xid8)',
        'pg_catalog.>=(xid8, xid8)', 'pg_catalog.||(text, text)',
    ],
}

_REFERENCE = re.compile(r'truss\.([A-Za-z_][A-Za-z0-9_]*)\s*\(')

# CONTRACT-016 reader-gate qualification independent of the generated migration
# baseline: regenerating the baseline must never re-qualify a changed gate body,
# so the shared gate carries its own fixed digest pin checked host-side. The
# digest is pg_get_functiondef under search_path pg_catalog, pg_temp.
_GATE_BODY_PIN = {
    'routine': 'runtime_bulk_reader_admit',
    'signature': 'runtime_bulk_reader_admit()',
    'sha256': 'dc9f6b19cabd7c31c2e659cc946fd7aac1d9a86e6d8aa980547dbdca5ae7bfe0',
}


def _gate_body_problems(connection):
    """Compare the installed reader-gate body against the fixed pin.

    Runs inside a savepoint so the canonical search path never leaks into the
    caller's transaction.
    """
    try:
        with connection.transaction():
            connection.execute("SELECT set_config('search_path', 'pg_catalog, pg_temp', true)")
            row = connection.execute(
                "SELECT pg_get_functiondef('truss.runtime_bulk_reader_admit()'::regprocedure)").fetchone()
    except Exception as exc:  # missing routine or driver error: the pin cannot run
        return [f'reader gate body unavailable for pin check: {exc}']
    if row is None or row[0] is None:
        return ['reader gate body unavailable for pin check: no function definition']
    digest = sha256(row[0].encode('utf8')).hexdigest()
    if digest != _GATE_BODY_PIN['sha256']:
        return [f'reader gate body differs from release pin: '
                f'{_GATE_BODY_PIN["signature"]} observed {digest}']
    return []


@dataclass(frozen=True, slots=True)
class GraphClosureReport:
    entries: tuple[str, ...]
    routines: tuple[str, ...]
    problems: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return not self.problems


def _baseline():
    from ._migration_recipe import load_recipe
    manifest, artifacts, _ = load_recipe()
    return json.loads(artifacts[manifest['target'] + '.json'])


def _implicit(profile):
    table_code = json.dumps([profile['inventory'].get(section, []) for section in ('triggers', 'indexes', 'constraints', 'columns', 'policies', 'rules')])
    return sorted(set(_REFERENCE.findall(table_code)) | set(re.findall(r'EXECUTE FUNCTION truss\.([A-Za-z_][A-Za-z0-9_]*)', table_code)))


def _baseline_input(profile):
    """The CONTRACT-020 section 13 baseline: the packaged release's routines, implicit names and grants."""
    inventory = profile['inventory']
    routines = [{'name': name, 'arguments': arguments, 'sha256': sha256(definition.encode('utf8')).hexdigest(),
                 'references': sorted(set(_REFERENCE.findall(definition)))} for name, arguments, definition in inventory['routines']]
    acl = {category: sorted(entry[1] for entry in grants if entry[0] == 'routine' and entry[2] == 'EXECUTE')
           for category, grants in profile['acl'].items() if category in ('public', 'reader', 'writer')}
    return {'routines': routines, 'implicit': _implicit(profile), 'acl': acl}


def _inspect(connection, payload):
    outcome = run_operation(connection, 'graph.closure.inspect', payload)
    if outcome.get('outcome') != 'ok':
        raise RuntimeError(f'graph.closure.inspect: {outcome}')
    return outcome['value']


def inspect_graph_closure(connection, *, reader_roles: tuple[str, ...], writer_roles: tuple[str, ...],
                          caller_roles: tuple[str, ...] = (), registrar_role: str | None = None,
                          entries=None) -> GraphClosureReport:
    """Inspect the graph closure in the caller's transaction.

    A copy store requires its installed registrar role. Without a registrar role,
    the default scope on an ordinary store is its ordinary graph interface.
    """
    from .graph import _release

    if registrar_role is None:
        with connection.cursor() as cursor:
            cursor.execute("""SELECT EXISTS (
                SELECT FROM truss.setting WHERE key='key_reuse' AND value='"allow"'::jsonb
            )""")
            if cursor.fetchone()[0]:
                raise ValueError('registrar_role is required to inspect a copy store')

    if entries is None:
        entries = GRAPH_ENTRY_ROUTINES if registrar_role is not None else _ORDINARY_GRAPH_ENTRIES
    entries = tuple(entries)
    reset = _RESET_ENTRY in entries
    if reset and registrar_role is None:
        raise ValueError('registrar_role is required for the reset entry')

    profile = _baseline()
    baseline = _baseline_input(profile)
    payload = {
        'release': _release(), 'baseline': baseline,
        'entries': [entry for entry in entries if entry != _RESET_ENTRY],
        'reader_roles': list(reader_roles), 'writer_roles': list(writer_roles), 'caller_roles': list(caller_roles),
    }
    if _CHANGES_ENTRY in entries:
        payload['fixed_body'] = _FIXED_BODY
    report = _inspect(connection, payload)
    routines, problems = set(report['routines']), list(report['problems'])
    problems.extend(_gate_body_problems(connection))

    if _BATCH_ENTRY in entries:
        problems.extend(copy_write_boundary_problems(connection, profile['inventory']))

    if reset:
        # Weft has two role slots. Reuse one to check the registrar ACL for
        # reset's explicit calls. The first inspection already checked the implicit routines.
        registrar_acl = sorted(name for kind, name, privilege, _ in profile['acl']['registrar']
                               if kind == 'routine' and privilege == 'EXECUTE')
        reset_report = _inspect(connection, {
            'release': payload['release'], 'entries': [_RESET_ENTRY],
            'baseline': {**baseline, 'implicit': [], 'acl': {'public': baseline['acl']['public'], 'reader': registrar_acl}},
            'reader_roles': [registrar_role], 'writer_roles': [],
        })
        routines.update(reset_report['routines'])
        problems.extend(reset_report['problems'])
    return GraphClosureReport(entries=entries, routines=tuple(sorted(routines)), problems=tuple(dict.fromkeys(problems)))
