COPY (SELECT i.kind, i.type_id, encode(i.key_bytes,'hex'), o.props::text, i.item, encode(b.key_bytes,'hex'),
  coalesce(encode(sn.key_bytes,'hex'),''), coalesce(encode(tn.key_bytes,'hex'),'')
 FROM truss.graph_copy_item i JOIN truss.object o ON o.id = i.object_id
 JOIN truss.object_key_bucket b ON b.object_id = o.id
 LEFT JOIN truss.edge e ON e.id = i.edge_id
 LEFT JOIN truss.graph_copy_item sn ON sn.object_id = e.source_id AND sn.kind='node'
 LEFT JOIN truss.graph_copy_item tn ON tn.object_id = e.target_id AND tn.kind='node') TO '/tmp/ub/audit.tsv';
