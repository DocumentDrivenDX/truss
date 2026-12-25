# SPDX-License-Identifier: MIT OR Apache-2.0
from __future__ import annotations

from typing import Any

STORAGE_FACTS_SPEC = 'weft-storage-facts/0.1'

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

MAX_COMPANION_EXAMPLES = 8

_OBJECT_ID_DIGEST = "encode(sha256(convert_to(o.id::text, 'UTF8')), 'hex')"
_EDGE_ID_DIGEST = "encode(sha256(convert_to(e.id::text, 'UTF8')), 'hex')"


_COMPANION_QUERIES: dict[str, tuple[str, str]] = {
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

_GUARD_MATCHES_BUCKET = (
    'EXISTS (SELECT 1 FROM truss.object_key_bucket b '
    'WHERE g.namespace_sha256 = sha256(b.namespace_bytes) '
    'AND g.key_sha256 = sha256(b.key_bytes))'
)

_GUARD_HASH_MISMATCH_QUERY = (
    f'SELECT count(*) FROM truss.key_bucket_guard g WHERE NOT {_GUARD_MATCHES_BUCKET}'
)

_OBJECT_COLUMNS_QUERY = (
    'SELECT count(*) FROM truss.object o WHERE o.ver <> 1 '
    'OR o.retained IS NOT NULL OR o.root_id IS NOT NULL OR o.root_type IS NOT NULL '
    'OR o.created_at <> o.updated_at '
    'OR o.rev <> (SELECT rev FROM truss.schema_head)'
)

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

_KEY_SPELLINGS_QUERY = (
    'SELECT count(*) FROM truss.graph_copy_item i JOIN truss.object_key_bucket b '
    'ON b.object_id = i.object_id WHERE b.key_bytes <> convert_to('
    "'umf-key-tuple-v1:hex:' || encode(i.key_bytes, 'hex'), 'UTF8')"
)

_EDGE_END_TYPES_QUERY = (
    'SELECT count(*) FROM truss.edge e JOIN truss.object s ON s.id = e.source_id '
    'JOIN truss.object t ON t.id = e.target_id '
    'WHERE s.type_id <> e.source_type OR t.type_id <> e.target_type'
)


def project_storage_facts(cursor: Any, *, receipt_expected: dict | None) -> dict:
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