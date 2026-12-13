"""Private current-query original-source storage; no query or Subject permit.

Installation requires the direct trusted administrator and administrative DDL
quiescence. Capture requires a trusted private executor holding the native cuts;
raw archive access is never granted to an ordinary person by this module.
"""
from dataclasses import dataclass
from hashlib import sha256
from importlib.resources import files
import json
import struct
from ._current_query_pipe import _envelope
from ._installation_privileges import installation_administrator_with_cursor, require_empty_managed_grants_with_cursor
from ._security_catalog_assessment import capture_accepted_catalog
from ._security_graph_source import acquire_graph_source_catalog_cut
from ._security_catalog_subject_installation import _text_rows
from .catalog_runtime import _pin_cursor, _release
from .execution import Error, ExecutionFailure
from .psycopg_host import PsycopgHost
from ._current_query_originals import CurrentQueryOriginals, check_query_originals
from ._current_disclosure_originals import CurrentDisclosureOriginals, check_disclosure_originals
from ._server_profile import server_version_admitted

_PROFILE = 'truss-current-query-sources/0.1-candidate'
_QUERY_PROFILE = 'truss-current-query-sources/0.2-candidate'
_DISCLOSURE_PROFILE = 'truss-current-disclosure-sources/0.1-candidate'
_NAMES = ('current-query:accepted-assessment', 'current-query:accepted-request',
          'current-query:initialize', 'current-query:release')
_EXTRA_NAMES = ('current-query:consumer', 'current-query:opaque-sources')


@dataclass(frozen=True, slots=True)
class CurrentQuerySourceRegistration:
    installation_id: str
    source_receipt: str
    accepted_revision: str
    status: str = 'pending_commit'


@dataclass(frozen=True, slots=True)
class CurrentQuerySourceCapture:
    installation_id: str
    source_receipt: str
    accepted_revision: str
    initialize_bytes: bytes
    accepted_request_bytes: bytes
    accepted_assessment_bytes: bytes
    source_profile: str
    inventory_digest: str
    query_originals: CurrentQueryOriginals | CurrentDisclosureOriginals | None


def _initialize(raw):
    if type(raw) is not bytes or not 1 <= len(raw) <= 4 * 1024 * 1024:
        raise ValueError('Bounded original initialize body required')
    envelope = _envelope(raw)
    if set(envelope) != {'kind', 'requestId', 'sources'} or envelope['kind'] != 'initialize':
        raise ValueError('Closed original initialize envelope required')
    sources = envelope['sources']
    if type(sources) is not dict or set(sources) != {
            'policy', 'catalog', 'closure', 'ontology', 'associationBindings', 'extensionSelection'}:
        raise ValueError('Closed original initialize sources required')
    # Only transport structure is inspected here. The original UMF producer
    # must still admit all semantic content before any protected computation.
    return sha256(struct.pack('>I', len(raw)) + raw).hexdigest()


def _inventory_digest(archives):
    # Bind every original artifact, not merely the accepted-catalog assessment.
    inventory = [{'role':role, 'identity':name, 'sha256':sha256(raw).hexdigest(),
                  'bytes':len(raw)} for role,name,raw in sorted(archives, key=lambda row:row[1])]
    return sha256(json.dumps(inventory, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _runtime(cursor):
    manifest, digest, _ = _release()
    release = files('truss').joinpath('_catalog_runtime', 'manifest.json').read_bytes()
    if sha256(release).hexdigest() != digest:
        raise ValueError('Original installed release bytes required')
    rows = _text_rows(cursor, 'SELECT installation_id::pg_catalog.text,release_id::pg_catalog.text,release_sha256::pg_catalog.text FROM truss.runtime_current_installation()', limit=1)
    if len(rows) != 1 or rows[0][1:] != (manifest['releaseId'], digest):
        raise ValueError('Original current-query runtime release required')
    return rows[0][0], manifest, digest, release


def _target(cursor):
    rows = _text_rows(cursor, "SELECT d.oid::pg_catalog.text,d.datname::pg_catalog.text,n.oid::pg_catalog.text FROM pg_catalog.pg_database d CROSS JOIN pg_catalog.pg_namespace n WHERE d.datname OPERATOR(pg_catalog.=) pg_catalog.current_database() AND n.nspname OPERATOR(pg_catalog.=) 'truss'", limit=1)
    if len(rows) != 1:
        raise ValueError('Original current-query database and namespace required')
    return json.dumps({'databaseOid':rows[0][0], 'databaseName':rows[0][1],
                       'schemaOid':rows[0][2]}, sort_keys=True, separators=(',', ':'))


def _capture_current_query_sources(cursor):
    """Read stored originals on a private cursor, never authenticate a caller.

    Table cuts remain held until the host settles its outer transaction. This
    component does not install epoch/Subject/fact or final release admission.
    """
    cursor.execute('LOCK TABLE ONLY truss.source_epoch_current,truss.source_epoch_registry IN SHARE MODE NOWAIT', prepare=False)
    cursor.execute('LOCK TABLE ONLY truss.installation_marker IN SHARE MODE NOWAIT', prepare=False)
    acquire_graph_source_catalog_cut(cursor)
    cursor.execute('LOCK TABLE ONLY truss.installation_archive IN SHARE MODE NOWAIT', prepare=False)
    cursor.execute('SELECT (SELECT count(*) FROM truss.source_epoch_current),(SELECT count(*) FROM truss.source_epoch_registry)', prepare=False)
    if cursor.fetchmany(2) != [(0,0)]:
        raise ValueError('Current-query epoch issuer is not composed by source-only capture')
    identity, manifest, digest, release = _runtime(cursor)
    markers = _text_rows(cursor, "SELECT marker_interface_version::pg_catalog.text,installation_id::pg_catalog.text,layout_version::pg_catalog.text,pg_catalog.encode(bundle_sha256,'hex'),inventory_profile::pg_catalog.text,pg_catalog.encode(inventory_sha256,'hex'),database_identity::pg_catalog.text,schema_name::pg_catalog.text FROM ONLY truss.installation_marker WHERE singleton_id OPERATOR(pg_catalog.=) 1", limit=1)
    if (len(markers) != 1 or markers[0][:4] != ('truss-bootstrap-marker/0.1.0', identity, manifest['releaseId'], digest)
            or markers[0][4] not in (_PROFILE,_QUERY_PROFILE,_DISCLOSURE_PROFILE) or markers[0][6:] != (_target(cursor), 'truss')):
        raise ValueError('Original current-query source marker required')
    profile=markers[0][4]
    names=tuple(sorted(_NAMES+(_EXTRA_NAMES if profile in (_QUERY_PROFILE,_DISCLOSURE_PROFILE) else ())))
    # Bound the complete physical census before retrieving bytea payloads.
    cursor.execute('SELECT count(*),coalesce(sum(octet_length(artifact_bytes)),0)::bigint FROM ONLY truss.installation_archive', prepare=False)
    if cursor.description is None or tuple(d.type_code for d in cursor.description) != (20,20):
        raise ValueError('Exact source census descriptors required')
    counts = cursor.fetchmany(2)
    if len(counts) != 1 or any(type(v) is not int for v in counts[0]) or counts[0][0] != len(names) or not 1 <= counts[0][1] <= 32 * 1024 * 1024:
        raise ValueError('Bounded complete current-query archive required')
    cursor.execute('SELECT artifact_role,artifact_identity,artifact_bytes,artifact_sha256,artifact_identity_sha256,installation_id FROM ONLY truss.installation_archive ORDER BY artifact_identity COLLATE pg_catalog."C"', prepare=False, binary=False)
    if cursor.description is None or tuple(d.type_code for d in cursor.description) != (25,25,17,17,17,25):
        raise ValueError('Exact original source archive descriptors required')
    rows = cursor.fetchmany(len(names)+1)
    if len(rows) != len(names) or tuple(row[1] for row in rows) != names:
        raise ValueError('Complete original current-query source inventory required')
    for role, name, raw, content_hash, name_hash, installed in rows:
        if (type(raw) is not bytes or type(content_hash) is not bytes or type(name_hash) is not bytes
                or not 1 <= len(raw) <= 16 * 1024 * 1024
                or sha256(raw).digest() != content_hash or sha256(name.encode()).digest() != name_hash
                or installed != identity or role != ('bundle' if name.endswith(':release') else 'expected_inventory' if name.endswith(':accepted-assessment') else 'input')):
            raise ValueError('Original current-query source bytes required')
    originals={row[1]:row[2] for row in rows}
    assessment, request, initialize, stored_release = (originals[name] for name in _NAMES)
    if stored_release != release or _inventory_digest([(row[0],row[1],row[2]) for row in rows]) != markers[0][5]:
        raise ValueError('Original current-query release and assessment required')
    receipt = _initialize(initialize)
    query_originals=None
    if profile==_QUERY_PROFILE:
        query_originals=check_query_originals(CurrentQueryOriginals(
            originals['current-query:opaque-sources'],originals['current-query:consumer']),initialize,request)
    elif profile==_DISCLOSURE_PROFILE:
        query_originals=check_disclosure_originals(CurrentDisclosureOriginals(
            originals['current-query:opaque-sources'],originals['current-query:consumer']),initialize,request)
    if capture_accepted_catalog(cursor, request, existing_source_cut=True) != assessment:
        raise ValueError('Current-query accepted catalog changed; re-registration required')
    # Revision is read natively, never taken from a caller's assessment field.
    revision = _text_rows(cursor, 'SELECT rev::pg_catalog.text FROM truss.schema_head WHERE id=1', limit=1)
    if len(revision) != 1:
        raise ValueError('Original current-query catalog head required')
    return CurrentQuerySourceCapture(identity, receipt, revision[0][0], initialize, request, assessment,
                                     profile,markers[0][5],query_originals)


def capture_current_query_sources_with_cursor(cursor):
    """Capture originals under native cuts; preserve the caller search path."""
    _pin_cursor(cursor)
    state = _text_rows(cursor, "SELECT pg_catalog.current_setting('server_version_num')::pg_catalog.text,pg_catalog.current_setting('transaction_isolation')::pg_catalog.text,pg_catalog.current_setting('transaction_read_only')::pg_catalog.text", limit=1)
    if len(state) != 1 or not server_version_admitted(state[0][0]) or state[0][1:] != ('read committed', 'off'):
        raise ValueError('Current-query capture requires PG18.6+ read-write READ COMMITTED')
    prior = _text_rows(cursor, "SELECT pg_catalog.current_setting('search_path')::pg_catalog.text", limit=1)
    if len(prior) != 1:
        raise ValueError('Original source capture search path required')
    cursor.execute("SELECT pg_catalog.set_config('search_path','pg_catalog, pg_temp',true)", prepare=False)
    captured = _capture_current_query_sources(cursor)
    cursor.execute("SELECT pg_catalog.set_config('search_path',%s,true)", (prior[0][0],), prepare=False)
    if cursor.fetchmany(2) != prior:
        raise ValueError('Original source capture search path restoration required')
    return captured


def _register_sources(host, transaction, *, initialize_bytes, accepted_request_bytes, query_originals=None, disclosure_originals=None):
    """Fresh installer-only original-byte retention; caller owns commit/rollback."""
    if type(host) is not PsycopgHost:
        return Error(ExecutionFailure('execution_obligation', 'Original current-query installation host required'))
    try:
        _initialize(initialize_bytes)
        if type(accepted_request_bytes) is not bytes or not 1 <= len(accepted_request_bytes) <= 4_000_000:
            raise ValueError('Bounded original accepted source request required')
        if query_originals is not None and disclosure_originals is not None:
            raise ValueError('Distinct source registrations cannot be combined')
        if query_originals is not None:
            check_query_originals(query_originals,initialize_bytes,accepted_request_bytes)
        if disclosure_originals is not None:
            check_disclosure_originals(disclosure_originals,initialize_bytes,accepted_request_bytes)
    except (ValueError, TypeError, KeyError, UnicodeError):
        return Error(ExecutionFailure('execution_obligation', 'Original bounded current-query source inputs required'))
    def install(cursor, observed):
        require_empty_managed_grants_with_cursor(cursor,'Current query source archive')
        if observed[0][2:] != ('read_committed', 'read_write'):
            raise ValueError('Current-query registration requires a read-write READ COMMITTED transaction')
        _pin_cursor(cursor)
        prior = _text_rows(cursor, "SELECT pg_catalog.current_setting('search_path')::pg_catalog.text", limit=1)
        if len(prior) != 1:
            raise ValueError('Original source registration search path required')
        cursor.execute("SELECT pg_catalog.set_config('search_path','pg_catalog, pg_temp',true)", prepare=False)
        identity, manifest, digest, release = _runtime(cursor)
        installation_administrator_with_cursor(cursor)
        cursor.execute('LOCK TABLE ONLY truss.source_epoch_current,truss.source_epoch_registry IN SHARE ROW EXCLUSIVE MODE NOWAIT', prepare=False)
        cursor.execute('LOCK TABLE ONLY truss.installation_marker IN SHARE ROW EXCLUSIVE MODE NOWAIT', prepare=False)
        cursor.execute('SELECT owner_oid FROM truss.catalog_runtime_installation WHERE singleton FOR SHARE NOWAIT', prepare=False)
        owner = cursor.fetchone()
        if owner is None:
            raise ValueError('Original current-query installation required')
        installation_administrator_with_cursor(cursor, owner[0])
        cursor.execute('SELECT rev FROM truss.schema_head WHERE id=1 FOR UPDATE NOWAIT', prepare=False)
        cursor.fetchmany(2)
        acquire_graph_source_catalog_cut(cursor)
        cursor.execute('LOCK TABLE ONLY truss.installation_archive IN SHARE ROW EXCLUSIVE MODE NOWAIT', prepare=False)
        cursor.execute('SELECT (SELECT count(*) FROM truss.installation_marker),(SELECT count(*) FROM truss.installation_archive),(SELECT count(*) FROM truss.source_epoch_current),(SELECT count(*) FROM truss.source_epoch_registry)', prepare=False)
        if cursor.fetchmany(2) != [(0,0,0,0)]:
            raise ValueError('Existing source registration requires explicit migration')
        assessment = capture_accepted_catalog(cursor, accepted_request_bytes, existing_source_cut=True)
        archives = (('expected_inventory',_NAMES[0],assessment),('input',_NAMES[1],accepted_request_bytes),('input',_NAMES[2],initialize_bytes),('bundle',_NAMES[3],release))
        profile=_PROFILE
        if query_originals is not None:
            profile=_QUERY_PROFILE
            archives+=(('input','current-query:consumer',query_originals.consumer_bytes),
                       ('input','current-query:opaque-sources',query_originals.opaque_sources_bytes))
        elif disclosure_originals is not None:
            profile=_DISCLOSURE_PROFILE
            archives+=(('input','current-query:consumer',disclosure_originals.consumer_bytes),
                       ('input','current-query:opaque-sources',disclosure_originals.opaque_sources_bytes))
        inventory_digest = _inventory_digest(archives)
        cursor.execute("SELECT pg_catalog.clock_timestamp()::pg_catalog.text", prepare=False)
        clock = cursor.fetchone()[0]
        cursor.execute("INSERT INTO truss.installation_marker VALUES(1,'truss-bootstrap-marker/0.1.0',%s,%s,%s,%s,%s,%s,'truss',%s::timestamptz,%s)", (identity,manifest['releaseId'],bytes.fromhex(digest),profile,bytes.fromhex(inventory_digest),_target(cursor),clock,clock), prepare=False)
        for role, name, raw in archives:
            cursor.execute('INSERT INTO truss.installation_archive(installation_id,artifact_role,artifact_identity,artifact_bytes,artifact_identity_sha256) VALUES(%s,%s,%s,%s,%s)', (identity,role,name,raw,sha256(name.encode()).digest()), prepare=False)
        captured = capture_current_query_sources_with_cursor(cursor)
        cursor.execute("SELECT pg_catalog.set_config('search_path',%s,true)", (prior[0][0],), prepare=False)
        if cursor.fetchmany(2) != prior:
            raise ValueError('Original registration search path restoration required')
        return CurrentQuerySourceRegistration(identity, captured.source_receipt, captured.accepted_revision)
    return host._run_operation(transaction, install)


def register_current_query_sources_in_transaction(host,transaction,*,initialize_bytes,accepted_request_bytes,query_originals=None):
    """Existing profiles stay explicit; new disclosure originals are refused."""
    return _register_sources(host,transaction,initialize_bytes=initialize_bytes,
        accepted_request_bytes=accepted_request_bytes,query_originals=query_originals)


def register_current_disclosure_sources_in_transaction(host,transaction,*,initialize_bytes,accepted_request_bytes,disclosure_originals):
    """Distinct reviewed presence cohort; no implicit migration from ABI2."""
    if type(disclosure_originals) is not CurrentDisclosureOriginals:
        return Error(ExecutionFailure('execution_obligation','Distinct original disclosure sources required'))
    return _register_sources(host,transaction,initialize_bytes=initialize_bytes,
        accepted_request_bytes=accepted_request_bytes,disclosure_originals=disclosure_originals)
