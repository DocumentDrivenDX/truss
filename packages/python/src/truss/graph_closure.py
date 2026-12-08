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


def inspect_graph_closure(connection, *, reader_roles: tuple[str, ...], writer_roles: tuple[str, ...],
                          caller_roles: tuple[str, ...] = (), entries=GRAPH_ENTRY_ROUTINES) -> GraphClosureReport:
    """Run the D8 closure check; the caller owns the transaction and nothing is written."""
    from .graph import _release
    outcome = run_operation(connection, 'graph.closure.inspect', {
        'release': _release(), 'baseline': _baseline_input(_baseline()), 'entries': list(entries),
        'reader_roles': list(reader_roles), 'writer_roles': list(writer_roles), 'caller_roles': list(caller_roles)})
    if outcome.get('outcome') != 'ok':
        raise RuntimeError(f'graph.closure.inspect: {outcome}')
    report = outcome['value']
    return GraphClosureReport(entries=tuple(report['entries']), routines=tuple(report['routines']), problems=tuple(report['problems']))
