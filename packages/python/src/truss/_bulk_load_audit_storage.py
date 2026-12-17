# SPDX-License-Identifier: MIT OR Apache-2.0
"""Physical-store projection for the bulk-load audit's structural half (slice A1s).

``records.read`` pages out what the engine serves; this module reads what the engine
cannot see: raw physical rows of the five PR 99 written tables. It projects them into
one closed ``weft-storage-facts/0.1`` document -- fixed, read-only, bounded aggregates
and anti-joins over the audit's own REPEATABLE READ snapshot -- and returns the
document for Weft's W3s checker (``weft.check_storage_facts``), which owns every
invariant on top of the facts. Backend-specific SQL stays here at the adapter boundary;
the checker stays generic and pure.

Every check mirrors a documented source:

* the ten companion relations and their canonical order come from
  ``scripts/measure-bulk-load/audit-checks.sql`` (``orphan_*`` lines) and
  Weft's ``record_check::COMPANION_RELATIONS``; the edge-endpoint anti-joins are
  stricter than the prototype's id-only ``orphan_edge_end_missing``: an endpoint
  counts as missing unless the object row's ``type_id`` also agrees with the edge's
  stored endpoint type;
* the duplicate-key groups come from ``duplicate_bucket_key`` / ``duplicate_item_key``;
* ``guards.hashMismatched`` uses the same digest-pair predicate as
  ``orphan_guard_without_bucket`` (a guard row whose stored digests match no bucket);
* ``metadata.objectColumns`` comes from ``column_values_unexpected`` plus the loader's
  object-row render (``loader/src/lib.rs`` ``Row::Object`` writes ``\\N`` for retained,
  root_id and root_type, ``ver`` 1, and equal created/updated timestamps, at the load's
  ``schema_head`` revision);
* ``metadata.itemColumns`` comes from ``item_columns_unexpected`` plus the loader's
  item-row render (``Row::Item`` writes ``live`` true, ``version`` 1, a null ``edge_id``
  for nodes and the edge id for links, and the load xid); the xid disjunct is evaluated
  only when a receipt supplies it -- without a receipt there is no independent expected
  xid, a documented coverage gap;
* ``metadata.keySpellings`` comes from ``item_key_ne_bucket_key``;
* ``metadata.edgeEndTypes`` comes from ``edge_end_type_differs`` (an edge's endpoint
  types must agree with the object rows at its ends).

No live filter is applied anywhere: the receipt and the prototype's ``rows_*`` counts
are whole-table totals, and a non-live row is a loader-written-column defect surfaced
through ``metadata.itemColumns``, never an exclusion. Nothing here writes, creates a
catalog object, installs a routine or adds a write-time check; every statement is a
fixed read-only aggregate inside the caller's snapshot.
"""
from __future__ import annotations

from typing import Any

#: The wire-spec token of the closed normalized document W3s checks.
STORAGE_FACTS_SPEC = 'weft-storage-facts/0.1'

#: The ten companion relations in Weft's canonical finding order
#: (``record_check::COMPANION_RELATIONS``); every document enumerates each once.
STORAGE_FACT_COMPANIONS = (
    'item_without_object',
    'object_without_item',
    'object_without_bucket',
    'bucket_without_object',
    'bucket_without_guard',
    'guard_without_bucket',
    'edge_source_missing',
    'edge_target_missing',
    'link_item_without_edge',
    'edge_without_link_item',
)

#: The bounded number of identity digests one companion group may name.
MAX_COMPANION_EXAMPLES = 8

# Id-only examples: the digest names the affected row without carrying key bytes,
# documents or any other store payload out of the store.
_OBJECT_ID_DIGEST = "encode(sha256(convert_to(o.id::text, 'UTF8')), 'hex')"
_EDGE_ID_DIGEST = "encode(sha256(convert_to(e.id::text, 'UTF8')), 'hex')"


_COMPANION_QUERIES: dict[str, tuple[str, str]] = {
    # (count query, bounded example query naming affected row identities)
    'item_without_object': (
        'SELECT count(*) FROM truss.graph_copy_item i WHERE NOT EXISTS '
        '(SELECT 1 FROM truss.object o WHERE o.id = i.object_id)',
        "SELECT encode(i.key_sha256, 'hex') AS digest FROM truss.graph_copy_item i "
        'WHERE NOT EXISTS (SELECT 1 FROM truss.object o WHERE o.id = i.object_id) '
        'ORDER BY digest LIMIT 8'),
    'object_without_item': (
        'SELECT count(*) FROM truss.object o WHERE NOT EXISTS '
        '(SELECT 1 FROM truss.graph_copy_item i WHERE i.object_id = o.id)',
        f"SELECT {_OBJECT_ID_DIGEST} AS digest FROM truss.object o WHERE NOT EXISTS "
        '(SELECT 1 FROM truss.graph_copy_item i WHERE i.object_id = o.id) '
        'ORDER BY digest LIMIT 8'),
    'object_without_bucket': (
        'SELECT count(*) FROM truss.object o WHERE NOT EXISTS '
        '(SELECT 1 FROM truss.object_key_bucket b WHERE b.object_id = o.id)',
        f"SELECT {_OBJECT_ID_DIGEST} AS digest FROM truss.object o WHERE NOT EXISTS "
        '(SELECT 1 FROM truss.object_key_bucket b WHERE b.object_id = o.id) '
        'ORDER BY digest LIMIT 8'),
    'bucket_without_object': (
        'SELECT count(*) FROM truss.object_key_bucket b WHERE NOT EXISTS '
        '(SELECT 1 FROM truss.object o WHERE o.id = b.object_id)',
        "SELECT encode(sha256(b.namespace_bytes || b.key_bytes), 'hex') AS digest "
        'FROM truss.object_key_bucket b WHERE NOT EXISTS '
        '(SELECT 1 FROM truss.object o WHERE o.id = b.object_id) '
        'ORDER BY digest LIMIT 8'),
    'bucket_without_guard': (
        'SELECT count(*) FROM truss.object_key_bucket b WHERE NOT EXISTS '
        '(SELECT 1 FROM truss.key_bucket_guard g WHERE g.namespace_sha256 = sha256(b.namespace_bytes) '
        'AND g.key_sha256 = sha256(b.key_bytes))',
        "SELECT encode(sha256(b.namespace_bytes || b.key_bytes), 'hex') AS digest "
        'FROM truss.object_key_bucket b WHERE NOT EXISTS '
        '(SELECT 1 FROM truss.key_bucket_guard g WHERE g.namespace_sha256 = sha256(b.namespace_bytes) '
        'AND g.key_sha256 = sha256(b.key_bytes)) ORDER BY digest LIMIT 8'),
    'guard_without_bucket': (
        'SELECT count(*) FROM truss.key_bucket_guard g WHERE NOT EXISTS '
        '(SELECT 1 FROM truss.object_key_bucket b WHERE g.namespace_sha256 = sha256(b.namespace_bytes) '
        'AND g.key_sha256 = sha256(b.key_bytes))',
        "SELECT encode(sha256(g.namespace_sha256 || g.key_sha256), 'hex') AS digest "
        'FROM truss.key_bucket_guard g WHERE NOT EXISTS '
        '(SELECT 1 FROM truss.object_key_bucket b WHERE g.namespace_sha256 = sha256(b.namespace_bytes) '
        'AND g.key_sha256 = sha256(b.key_bytes)) ORDER BY digest LIMIT 8'),
    'edge_source_missing': (
        'SELECT count(*) FROM truss.edge e WHERE NOT EXISTS '
        '(SELECT 1 FROM truss.object s WHERE s.id = e.source_id AND s.type_id = e.source_type)',
        f"SELECT {_EDGE_ID_DIGEST} AS digest FROM truss.edge e WHERE NOT EXISTS "
        '(SELECT 1 FROM truss.object s WHERE s.id = e.source_id AND s.type_id = e.source_type) '
        'ORDER BY digest LIMIT 8'),
    'edge_target_missing': (
        'SELECT count(*) FROM truss.edge e WHERE NOT EXISTS '
        '(SELECT 1 FROM truss.object t WHERE t.id = e.target_id AND t.type_id = e.target_type)',
        f"SELECT {_EDGE_ID_DIGEST} AS digest FROM truss.edge e WHERE NOT EXISTS "
        '(SELECT 1 FROM truss.object t WHERE t.id = e.target_id AND t.type_id = e.target_type) '
        'ORDER BY digest LIMIT 8'),
    'link_item_without_edge': (
        'SELECT count(*) FROM truss.graph_copy_item i WHERE i.kind = \'link\' AND NOT EXISTS '
        '(SELECT 1 FROM truss.edge e WHERE e.id = i.edge_id)',
        "SELECT encode(i.key_sha256, 'hex') AS digest FROM truss.graph_copy_item i "
        "WHERE i.kind = 'link' AND NOT EXISTS "
        '(SELECT 1 FROM truss.edge e WHERE e.id = i.edge_id) ORDER BY digest LIMIT 8'),
    'edge_without_link_item': (
        'SELECT count(*) FROM truss.edge e WHERE NOT EXISTS '
        '(SELECT 1 FROM truss.graph_copy_item i WHERE i.kind = \'link\' AND i.edge_id = e.id)',
        f"SELECT {_EDGE_ID_DIGEST} AS digest FROM truss.edge e WHERE NOT EXISTS "
        "(SELECT 1 FROM truss.graph_copy_item i WHERE i.kind = 'link' AND i.edge_id = e.id) "
        'ORDER BY digest LIMIT 8'),
}

_COUNT_QUERIES: dict[str, str] = {
    'objects': 'SELECT count(*) FROM truss.object',
    'items': 'SELECT count(*) FROM truss.graph_copy_item',
    'nodes': "SELECT count(*) FROM truss.graph_copy_item WHERE kind = 'node'",
    'links': "SELECT count(*) FROM truss.graph_copy_item WHERE kind = 'link'",
    'buckets': 'SELECT count(*) FROM truss.object_key_bucket',
    'guards': 'SELECT count(*) FROM truss.key_bucket_guard',
    'edges': 'SELECT count(*) FROM truss.edge',
}

_DUPLICATE_QUERIES: dict[str, str] = {
    'bucketKeys': 'SELECT count(*) FROM (SELECT 1 FROM truss.object_key_bucket '
                  'GROUP BY namespace_bytes, key_bytes HAVING count(*) > 1) d',
    'itemKeys': 'SELECT count(*) FROM (SELECT 1 FROM truss.graph_copy_item '
                'GROUP BY kind, type_id, key_bytes HAVING count(*) > 1) d',
}

# The digest-pair predicate of the loader-rendered guard rows: a guard matches a bucket
# exactly when both stored digests equal sha256() of the bucket's original bytes.
_GUARD_MATCHES_BUCKET = (
    'EXISTS (SELECT 1 FROM truss.object_key_bucket b '
    'WHERE g.namespace_sha256 = sha256(b.namespace_bytes) '
    'AND g.key_sha256 = sha256(b.key_bytes))'
)

_GUARD_HASH_MISMATCH_QUERY = (
    f'SELECT count(*) FROM truss.key_bucket_guard g WHERE NOT {_GUARD_MATCHES_BUCKET}'
)

# Object columns PR 99 always writes in a known shape: ver 1, NULL retained/root,
# equal created/updated timestamps, rev at the schema head.
_OBJECT_COLUMNS_QUERY = (
    'SELECT count(*) FROM truss.object o WHERE o.ver <> 1 '
    'OR o.retained IS NOT NULL OR o.root_id IS NOT NULL OR o.root_type IS NOT NULL '
    'OR o.created_at <> o.updated_at '
    'OR o.rev <> (SELECT rev FROM truss.schema_head)'
)

# Item columns PR 99 always writes in a known shape; the xid disjunct exists only when
# the receipt supplies the load transaction id (no receipt, no independent expectation).
_ITEM_COLUMNS_BASE = (
    'NOT i.live OR i.object_id IS NULL OR i.version IS DISTINCT FROM 1 '
    "OR (i.kind = 'node' AND i.edge_id IS NOT NULL) "
    "OR (i.kind = 'link' AND i.edge_id IS NULL)"
)
_ITEM_COLUMNS_WITHOUT_XID = f'SELECT count(*) FROM truss.graph_copy_item i WHERE {_ITEM_COLUMNS_BASE}'
_ITEM_COLUMNS_WITH_XID = (
    f'SELECT count(*) FROM truss.graph_copy_item i '
    f'WHERE {_ITEM_COLUMNS_BASE} OR i.xid <> %s::xid8'
)

# Every loaded item joins its bucket through the object row it names, so its spelling must
# equal the canonical umf-key-tuple-v1 form of its own key bytes.
_KEY_SPELLINGS_QUERY = (
    'SELECT count(*) FROM truss.graph_copy_item i JOIN truss.object_key_bucket b '
    'ON b.object_id = i.object_id WHERE b.key_bytes <> convert_to('
    "'umf-key-tuple-v1:hex:' || encode(i.key_bytes, 'hex'), 'UTF8')"
)

# An edge's endpoint types must agree with the object rows sitting at its ends.
_EDGE_END_TYPES_QUERY = (
    'SELECT count(*) FROM truss.edge e JOIN truss.object s ON s.id = e.source_id '
    'JOIN truss.object t ON t.id = e.target_id '
    'WHERE s.type_id <> e.source_type OR t.type_id <> e.target_type'
)


def project_storage_facts(cursor: Any, *, receipt_expected: dict | None) -> dict:
    """Project the physical store into one ``weft-storage-facts/0.1`` document.

    ``cursor`` runs inside the audit's REPEATABLE READ snapshot; every statement is a
    fixed read-only aggregate over whole tables (no live filter). ``receipt_expected``
    is the receipt the caller intends to compare against -- ``{'xid': ..., 'counts':
    {...}}`` -- or ``None`` when no receipt accompanies the run; without it the receipt
    member states ``absent`` and the xid column check is not evaluated, because nothing
    supplies an independent expected value.
    """
    def count(query: str, params: tuple = ()) -> str:
        return str(cursor.execute(query, params).fetchone()[0])

    counts = {name: count(query) for name, query in _COUNT_QUERIES.items()}

    companions = []
    for relation in STORAGE_FACT_COMPANIONS:
        count_query, example_query = _COMPANION_QUERIES[relation]
        rows = cursor.execute(count_query).fetchone()[0]
        group: dict[str, Any] = {'relation': relation, 'rows': str(rows)}
        if rows:
            group['examples'] = [row[0] for row in cursor.execute(example_query).fetchall()]
        companions.append(group)

    receipt_member = (
        {'state': 'present', 'recordCount': str(receipt_expected['counts']['graph_copy_item'])}
        if receipt_expected is not None else {'state': 'absent'}
    )
    item_columns = (
        count(_ITEM_COLUMNS_WITH_XID, (str(receipt_expected['xid']),))
        if receipt_expected is not None else count(_ITEM_COLUMNS_WITHOUT_XID)
    )

    return {
        'facts': STORAGE_FACTS_SPEC,
        'receipt': receipt_member,
        'counts': counts,
        'companions': companions,
        'duplicates': {name: count(query) for name, query in _DUPLICATE_QUERIES.items()},
        'guards': {'hashMismatched': count(_GUARD_HASH_MISMATCH_QUERY)},
        'metadata': {
            'objectColumns': count(_OBJECT_COLUMNS_QUERY),
            'itemColumns': item_columns,
            'keySpellings': count(_KEY_SPELLINGS_QUERY),
            'edgeEndTypes': count(_EDGE_END_TYPES_QUERY),
        },
    }