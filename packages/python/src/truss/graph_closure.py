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
- the given roles have no CREATE on the schema and no table or sequence
  privilege in it.

The routine set is the static call closure of the release's own definitions
(references of the form ``truss.<name>(``), taken over every overload of each
referenced name, starting from the entry wrappers and from every routine the
release's triggers, indexes, constraints, column defaults, policies and rules
name (writes run those without a call). It qualifies the graph interface's write path only: not the
full protected-admission profile, other mutation entry points or accepted
publication. Run it with a connection that can read
``truss.catalog_runtime_installation`` (the installation owner or an
administrator).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

# Person wrappers the graph interface's operations call (truss.graph and the
# assembly operations it composes). Every overload of each name is included.
GRAPH_ENTRY_ROUTINES = (
    'person_apply_group', 'person_apply_group_prepared', 'person_prepare_group', 'person_recover_group_request',
    'person_group_context', 'person_group_type_reference', 'person_group_relationship_reference', 'person_catalog_revision',
    'person_reader_catalog', 'person_lookup_string_key', 'read_history',
    'person_graph_original_request', 'person_graph_read_after', 'person_graph_edge_by_key', 'person_graph_incident_edges',
    'person_graph_association_partner', 'person_graph_entity_events',
)

_REFERENCE = re.compile(r'truss\.([A-Za-z_][A-Za-z0-9_]*)\s*\(')
_PINNED = ('search_path=pg_catalog, pg_temp', 'search_path="pg_catalog", "pg_temp"')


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


def release_closure(entries=GRAPH_ENTRY_ROUTINES, profile=None):
    """Routine signatures reachable from the entry names in the packaged release's definitions."""
    profile = _baseline() if profile is None else profile
    by_name = {}
    for name, arguments, definition in profile['inventory']['routines']:
        by_name.setdefault(name, []).append((name, arguments, definition))
    # Writes also run trigger functions and the expressions of indexes, constraints and
    # column defaults; every routine those name is reachable from any write.
    table_code = json.dumps([profile['inventory'].get(section, []) for section in ('triggers', 'indexes', 'constraints', 'columns', 'policies', 'rules')])
    implicit = sorted(set(_REFERENCE.findall(table_code)) | set(re.findall(r'EXECUTE FUNCTION truss\.([A-Za-z_][A-Za-z0-9_]*)', table_code)))
    seen, pending = {}, [r for name in (*entries, *implicit) for r in by_name.get(name, ())]
    missing = tuple(sorted(name for name in entries if name not in by_name))
    while pending:
        name, arguments, definition = pending.pop()
        if (name, arguments) in seen:
            continue
        seen[(name, arguments)] = definition
        for referenced in set(_REFERENCE.findall(definition)):
            pending.extend(by_name.get(referenced, ()))
    return seen, missing


def _rows(cursor, query, parameters=()):
    cursor.execute(query, parameters)
    return cursor.fetchall()


def inspect_graph_closure(connection, *, reader_roles: tuple[str, ...], writer_roles: tuple[str, ...],
                          caller_roles: tuple[str, ...] = (), entries=GRAPH_ENTRY_ROUTINES) -> GraphClosureReport:
    """Run the D8 closure check; the caller owns the transaction and nothing is written."""
    profile = _baseline()
    closure, missing = release_closure(entries, profile)
    problems = [f'entry routine {name} is not in the release' for name in missing]
    acl = {category: {entry[1] for entry in grants if entry[0] == 'routine' and entry[2] == 'EXECUTE'}
           for category, grants in profile['acl'].items()}
    cursor = connection.cursor()
    owner_oid = _rows(cursor, 'SELECT owner_oid FROM truss.catalog_runtime_installation')[0][0]
    roles = {name: oid for name, oid in _rows(cursor, 'SELECT rolname, oid FROM pg_catalog.pg_roles WHERE rolname = ANY(%s)',
                                                   (list(reader_roles) + list(writer_roles) + list(caller_roles),))}
    for name in (*reader_roles, *writer_roles, *caller_roles):
        if name not in roles:
            problems.append(f'role {name} does not exist')
    installed = {}
    for name, arguments, signature, definition, owner, configuration, grants in _rows(cursor, """
        SELECT p.proname, pg_catalog.pg_get_function_identity_arguments(p.oid),
               p.proname || '(' || coalesce((SELECT string_agg(pg_catalog.format_type(t, NULL), ', ' ORDER BY i)
                                             FROM unnest(p.proargtypes::oid[]) WITH ORDINALITY a(t, i)), '') || ')',
               pg_catalog.pg_get_functiondef(p.oid), p.proowner, p.proconfig,
               (SELECT coalesce(jsonb_agg(jsonb_build_array(g.grantee::bigint, g.privilege_type, CASE WHEN g.grantee = 0 THEN 'PUBLIC' ELSE g.grantee::regrole::text END, g.is_grantable)), '[]')
                FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) g)
        FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'truss' AND p.proname = ANY(%s)""", (sorted({name for name, _ in closure}),)):
        installed[(name, arguments)] = (signature, definition, owner, configuration or [], grants)
    reader_oids = {roles[r] for r in reader_roles if r in roles}
    writer_oids = {roles[r] for r in writer_roles if r in roles}
    for (name, arguments), expected in sorted(closure.items()):
        label = f'{name}({arguments})'
        if (name, arguments) not in installed:
            problems.append(f'{label}: not installed')
            continue
        signature, definition, owner, configuration, grants = installed[(name, arguments)]
        if definition != expected:
            problems.append(f'{label}: definition differs from the release')
        if owner != owner_oid:
            problems.append(f'{label}: not owned by the installation owner')
        if not any(setting in configuration for setting in _PINNED):
            problems.append(f'{label}: search_path not pinned')
        holders = {grantee for grantee, privilege, _, _ in grants if privilege == 'EXECUTE'}
        names = {grantee: name for grantee, _, name, _ in grants}
        for grantee, privilege, grantee_name, grantable in grants:
            if privilege == 'EXECUTE' and grantable and grantee != owner_oid:
                problems.append(f'{label}: EXECUTE granted to {grantee_name} WITH GRANT OPTION')
        if 0 in holders and signature not in acl.get('public', ()):
            problems.append(f'{label}: EXECUTE granted to PUBLIC')
        if 0 not in holders and signature in acl.get('public', ()):
            problems.append(f'{label}: release grants PUBLIC EXECUTE, installation does not')
        for oid in holders - {0, owner_oid}:
            allowed = (oid in reader_oids and signature in acl.get('reader', ())
                       or oid in writer_oids and signature in acl.get('writer', ()))
            if not allowed:
                problems.append(f'{label}: EXECUTE held by {names[oid]} outside the release grants')
        for category, oids in (('reader', reader_oids), ('writer', writer_oids)):
            if signature in acl.get(category, ()):
                for oid in oids - holders:
                    problems.append(f'{label}: module {category} role oid {oid} lacks the release grant')
    for name in (*reader_roles, *writer_roles, *caller_roles):
        if name not in roles:
            continue
        if _rows(cursor, "SELECT pg_catalog.has_schema_privilege(%s, 'truss', 'CREATE')", (name,))[0][0]:
            problems.append(f'role {name} can CREATE in schema truss')
        for relation, kind in _rows(cursor, """
            SELECT c.relname, c.relkind FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'truss' AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
              AND (c.relkind = 'S' AND pg_catalog.has_sequence_privilege(%s, c.oid, 'USAGE, SELECT, UPDATE')
                OR c.relkind <> 'S' AND pg_catalog.has_table_privilege(%s, c.oid, 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER'))
            ORDER BY c.relname""", (name, name)):
            problems.append(f'role {name} holds a privilege on {"sequence" if kind == "S" else "relation"} truss.{relation}')
    return GraphClosureReport(entries=tuple(entries), routines=tuple(f'{n}({a})' for n, a in sorted(closure)), problems=tuple(problems))
