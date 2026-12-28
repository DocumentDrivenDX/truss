# SPDX-License-Identifier: MIT OR Apache-2.0
"""Action provider for UMF's database harness: maps truss actions onto the Python host's public API."""
from truss import (
    CatalogRuntimeConfiguration, Ok,
    adopt_psycopg_host, create_reference_assembly, inspect_installation_in_transaction,
)


def _success(result):
    if not isinstance(result, Ok):
        raise RuntimeError(f'Truss operation failed: {result!r}')
    return result.value


def _install(host, tx):
    assembly = _success(create_reference_assembly(CatalogRuntimeConfiguration(), host))
    pending = _success(assembly.install_in_transaction(tx))
    return {'rows': [{'installed': True, 'installation_id_present': bool(pending.installation_id)}]}


def _status(host, tx):
    assembly = _success(create_reference_assembly(CatalogRuntimeConfiguration(), host))
    status = _success(assembly.status_in_transaction(tx))
    return {'rows': [{'installed': status.installed}]}


def _inspect(host, tx):
    observation = _success(inspect_installation_in_transaction(host, tx))
    return {'rows': [{'namespace_present': observation.namespace_present,
                      'has_relations': any(r.kind is not None for r in observation.relations),
                      'readiness': observation.readiness}]}


OPERATIONS = {'installation.install': _install, 'installation.status': _status,
              'installation.inspect': _inspect}


def run(action, connection):
    if action.get('name') != 'truss' or action.get('operation') not in OPERATIONS:
        raise ValueError(f'unsupported action: {action!r}')
    host = adopt_psycopg_host(connection, statement_timeout_ms=20000, operation_timeout_ms=30000)
    try:
        tx = _success(host.adopt_transaction())
        return OPERATIONS[action['operation']](host, tx)
    finally:
        host.detach()
