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

The entry routines, the copy-store answer routine's fixed body lists and the
shared reader gate's fixed digest pin are declared in ``graph-closure.json``,
a hand-written runtime declaration the manifest digest-pins. Nothing generates
or regenerates it, so the pin stays independent of the regenerable migration
baseline; the host reads it and feeds Weft's existing inspection.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from hashlib import sha256

from .host_operations import run_operation
from ._graph_copy_boundary import copy_write_boundary_problems, reader_gate_definition

# CONTRACT-016 / CONTRACT-020 section 13 declarations: the release's entry
# routines, the fixed body lists of the copy-store answer routine and the fixed
# digest pin of the shared bulk reader gate, read from the integrity-pinned
# runtime declaration. Every overload of each entry name is included; see the
# declaration's notes for why each entry qualifies.
def _declaration():
    from ._migration_recipe import load_runtime_declaration
    declaration = load_runtime_declaration('graph-closure.json')
    if declaration['interfaceVersion'] != 'truss-graph-closure/0.1':
        raise ValueError('Selected graph closure profile required')
    return declaration


_DECLARATION = _declaration()
_ORDINARY_GRAPH_ENTRIES = tuple(_DECLARATION['entries'])
_FIXED_BODY = _DECLARATION['fixedBody']
_GATE_PIN = _DECLARATION['gatePin']

_RESET_ENTRY = 'person_graph_reset_positions'
_CHANGES_ENTRY = 'person_graph_changes'
_BATCH_ENTRY = 'person_graph_apply_batch'
GRAPH_ENTRY_ROUTINES = (*_ORDINARY_GRAPH_ENTRIES, 'person_graph_replace', _BATCH_ENTRY, _CHANGES_ENTRY, _RESET_ENTRY)

_REFERENCE = re.compile(r'truss\.([A-Za-z_][A-Za-z0-9_]*)\s*\(')


def _gate_body_problems(connection):
    """Compare the installed reader-gate body against the declaration's fixed pin.

    The pin is independent of the regenerable migration baseline: regenerating
    the baseline never re-qualifies a changed gate body. The helper reads the
    definition under the canonical search path inside a savepoint, so nothing
    leaks into the caller's transaction.
    """
    try:
        definition = reader_gate_definition(connection)
    except Exception as exc:  # missing routine or driver error: the pin cannot run
        return [f'reader gate body unavailable for pin check: {exc}']
    if definition is None:
        return ['reader gate body unavailable for pin check: no function definition']
    digest = sha256(definition.encode('utf8')).hexdigest()
    if digest != _GATE_PIN['sha256']:
        return [f'reader gate body differs from release pin: '
                f'{_GATE_PIN["signature"]} observed {digest}']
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
