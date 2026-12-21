// SPDX-License-Identifier: MIT OR Apache-2.0
//! Slice L2+L3a covering test: the record path over the invented docs fixture for
//! two catalog types and their association relationship. Everything database-side
//! (catalog read, namespace computation, COPY) is the host's job; this test pins
//! what the loader itself owes: validated records become object/guard/bucket/item
//! COPY rows, link records resolve typed ends against the node map and add edge
//! rows, and every defect is a named refusal.
use serde_json::{json, Value as J};
use std::collections::HashMap;
use std::io::Write;
use std::process::{Command, Output, Stdio};
use truss_bulk_loader::{RecordLoader, Row};

fn umf_root() -> String {
    // The runtime spec-resource location is configurable so the wheel/sdist payload's
    // bundled tests run against whatever checkout CI points them at (the cargo git
    // checkout of the pinned revision); a repo development checkout keeps the sibling
    // fallback.
    std::env::var("TRUSS_BULK_LOADER_UMF_ROOT")
        .unwrap_or_else(|_| format!("{}/../../../umf", env!("CARGO_MANIFEST_DIR")))
}

fn source_text() -> String {
    // A self-contained copy of hosts/go/testdata/docs.umf.json shipped inside the crate
    // (loader/tests/fixtures), so the wheel/sdist payload carries its own fixture instead
    // of referring to a repo-only path outside the payload.
    std::fs::read_to_string(format!("{}/tests/fixtures/docs.umf.json", env!("CARGO_MANIFEST_DIR"))).unwrap()
}

fn context() -> J {
    context_with(&[])
}

fn context_with(extra_types: &[J]) -> J {
    let mut types = vec![
        json!({"type_id": 1, "document_id": "docs", "module": "docs", "element": "Document",
             "namespace_hex": "0a0b0c",
             "key": {"key_id": "document-key", "key_num": 1, "prop_ids": [11, 12]},
             "props": [{"prop_id": 11, "element": "Document-project", "name": "project"},
                       {"prop_id": 12, "element": "Document-id", "name": "id"},
                       {"prop_id": 13, "element": "Document-title", "name": "title"}]}),
        json!({"type_id": 2, "document_id": "docs", "module": "docs", "element": "Link",
             "namespace_hex": "0d0e0f",
             "key": {"key_id": "link-key", "key_num": 1, "prop_ids": [21]},
             "props": [{"prop_id": 21, "element": "Link-id", "name": "id"},
                       {"prop_id": 22, "element": "Link-kind", "name": "kind"}]}),
    ];
    types.extend_from_slice(extra_types);
    json!({
        "rev": 3,
        "timestamp": "2026-02-14 09:00:00.000000+00",
        "bucket_id_base": 500,
        "edge_id_base": 900,
        "umf_marker": {"commit": truss_bulk_loader::PINNED_UMF_REV.to_string()},
        "types": types,
        "rels": [
            {"rel_type_id": 3, "document_id": "docs", "module": "docs", "element": "links",
             "assoc": {"module": "docs", "element": "Link"},
             "source": {"module": "docs", "element": "Document"},
             "target": {"module": "docs", "element": "Document"}}
        ]
    })
}

fn new_loader() -> RecordLoader {
    open_with(&source_text(), &context())
}

fn open_result(source: &str, context: &J) -> Result<RecordLoader, truss_bulk_loader::LoaderError> {
    let mut sources = HashMap::new();
    sources.insert("docs".to_string(), source.to_string());
    RecordLoader::open(&umf_root(), context, &sources)
}

fn open_with(source: &str, context: &J) -> RecordLoader {
    open_result(source, context).unwrap()
}

/// unwrap_err without needing RecordLoader: Debug.
fn refuse_of(result: Result<RecordLoader, truss_bulk_loader::LoaderError>) -> truss_bulk_loader::LoaderError {
    match result {
        Ok(_) => panic!("the loader must refuse this context"),
        Err(err) => err,
    }
}

fn doc(id: i64, project: &str, number: &str, title: Option<&str>) -> J {
    let mut values = vec![
        json!({"field": {"module": "docs", "element": "Document-project"}, "state": "present", "value": {"string": project}}),
        json!({"field": {"module": "docs", "element": "Document-id"}, "state": "present", "value": {"string": number}}),
    ];
    if let Some(title) = title {
        values.push(json!({"field": {"module": "docs", "element": "Document-title"}, "state": "present", "value": {"string": title}}));
    }
    json!({"id": id, "module": "docs", "element": "Document", "values": values})
}

fn link(id: i64, name: &str, source: [&str; 2], target: [&str; 2]) -> J {
    json!({"id": id, "module": "docs", "element": "Link",
        "values": [{"field": {"module": "docs", "element": "Link-id"}, "state": "present", "value": {"string": name}},
                   {"field": {"module": "docs", "element": "Link-kind"}, "state": "absent"}],
        "source": source.iter().map(|s| json!({"string": s})).collect::<Vec<_>>(),
        "target": target.iter().map(|s| json!({"string": s})).collect::<Vec<_>>()})
}

/// A second node type over the same key values as Document, added to the shared
/// fixture in memory only so the wrong-type end fixture has something to resolve
/// against without touching the host fixtures.
fn note_context() -> J {
    context_with(&[json!({"type_id": 4, "document_id": "docs", "module": "docs", "element": "Note",
        "namespace_hex": "101112",
        "key": {"key_id": "note-key", "key_num": 1, "prop_ids": [41, 42]},
        "props": [{"prop_id": 41, "element": "Note-project", "name": "project"},
                  {"prop_id": 42, "element": "Note-id", "name": "id"}]})])
}

fn note_source() -> String {
    let mut doc: J = serde_json::from_str(&source_text()).unwrap();
    let elements = doc["modules"][0]["elements"].as_array_mut().unwrap();
    elements.push(json!({"id": "Note", "name": "Note", "kind": "record",
        "members": [{"module": "docs", "element": "Note-project"}, {"module": "docs", "element": "Note-id"}],
        "keys": [{"id": "note-key", "name": "key", "primary": true,
                  "fields": [{"module": "docs", "element": "Note-project"}, {"module": "docs", "element": "Note-id"}]}],
        "extensions": {}}));
    for element in ["Note-project", "Note-id"] {
        elements.push(json!({"id": element, "name": element.rsplit('-').next().unwrap(), "kind": "field",
            "scalarType": "string", "nullability": "required", "cardinality": "one", "extensions": {}}));
    }
    doc.to_string()
}

fn note(id: i64, project: &str, number: &str) -> J {
    json!({"id": id, "module": "docs", "element": "Note",
        "values": [{"field": {"module": "docs", "element": "Note-project"}, "state": "present", "value": {"string": project}},
                   {"field": {"module": "docs", "element": "Note-id"}, "state": "present", "value": {"string": number}}]})
}

fn rows_of<'r>(rows: &'r [Row], table: &str) -> Vec<&'r str> {
    rows.iter().filter(|r| r.table() == table).map(Row::copy_text).collect()
}

#[test]
fn any_type_renders_object_guard_bucket_item_and_edge_rows() {
    let mut loader = new_loader();
    let rows = loader.batch_rows("71000", &[doc(101, "scope-a", "000001", Some("First")), doc(102, "scope-a", "000002", None), link(701, "l-1", ["scope-a", "000001"], ["scope-a", "000002"])]).unwrap();
    assert_eq!(rows.iter().map(Row::table).collect::<Vec<_>>(),
        ["object", "key_bucket_guard", "object_key_bucket", "graph_copy_item"].repeat(2)
            .into_iter().chain(["object", "key_bucket_guard", "object_key_bucket", "graph_copy_item", "edge"]).collect::<Vec<_>>());

    // The object row carries every present property keyed by catalog prop id.
    let object = rows_of(&rows, "object")[0].split('\t').collect::<Vec<_>>();
    assert_eq!(&object[..2], ["101", "1"]);
    assert!(object[2].contains("\"11\": {\"kind\": \"string\", \"text\": \"scope-a\"}"), "{}", object[2]);
    assert!(object[2].contains("\"13\": {\"kind\": \"string\", \"text\": \"First\"}"));
    assert_eq!(&object[3..8], ["\\N", "\\N", "\\N", "3", "1"]);
    assert_eq!(&object[8..], ["2026-02-14 09:00:00.000000+00", "2026-02-14 09:00:00.000000+00"]);

    // Guards hash the namespace bytes and the transport spelling; generation 0.
    let guard = rows_of(&rows, "key_bucket_guard")[0].split('\t').collect::<Vec<_>>();
    assert_eq!(guard.len(), 3);
    assert_eq!(guard[0], format!("\\\\x{}", sha256_hex(&unhex("0a0b0c").unwrap())));
    assert_eq!(guard[2], "0");

    // Bucket rows take consecutive ids from the base and carry the exact bytes;
    // every record gets one, link records included because their item rows
    // reference an object id.
    let bucket = rows_of(&rows, "object_key_bucket");
    assert_eq!(bucket.len(), 3);
    let first = bucket[0].split('\t').collect::<Vec<_>>();
    assert_eq!(&first[..4], ["500", "1", "1", "101"]);
    assert_eq!(first[4], "\\\\x0a0b0c");
    let exp = format!("\\\\x{}", hex(br#"{"profile":"truss-graph-copy-key/0.1"}"#));
    assert_eq!(first[6], exp);
    let second = bucket[1].split('\t').collect::<Vec<_>>();
    assert_eq!(&second[..4], ["501", "1", "1", "102"]);
    let third = bucket[2].split('\t').collect::<Vec<_>>();
    assert_eq!(&third[..4], ["502", "2", "1", "701"]);
    assert_eq!(third[4], "\\\\x0d0e0f");
    // Guards hash their own namespace bytes and the bucket's exact transport spelling.
    let doc_transport = String::from_utf8(unhex(first[5].trim_start_matches("\\\\x")).unwrap()).unwrap();
    assert!(doc_transport.starts_with("umf-key-tuple-v1:hex:"));
    let guards = rows_of(&rows, "key_bucket_guard");
    assert_eq!(guards.len(), 3);
    assert_eq!(guards[0], format!("\\\\x{}\t\\\\x{}\t0", sha256_hex(&unhex("0a0b0c").unwrap()), sha256_hex(doc_transport.as_bytes())));
    let link_transport = String::from_utf8(unhex(third[5].trim_start_matches("\\\\x")).unwrap()).unwrap();
    assert_eq!(guards[2], format!("\\\\x{}\t\\\\x{}\t0", sha256_hex(&unhex("0d0e0f").unwrap()), sha256_hex(link_transport.as_bytes())));

    // Item rows: one per record in jsonb::text shape; nodes carry no edge id.
    let items = rows_of(&rows, "graph_copy_item");
    assert_eq!(items.len(), 3);
    let node_item = items[0].split('\t').collect::<Vec<_>>();
    assert_eq!(node_item.len(), 9);
    assert_eq!(&node_item[..4], ["node", "1", node_item[2], "t"]);
    assert!(node_item[2].starts_with("\\\\x") && unhex(node_item[2].trim_start_matches("\\\\x")).is_some());
    assert_eq!(&node_item[4..8], ["101", "\\N", "1", "71000"]);
    // Key cells come first, then type, values without key props, version — the
    // order PostgreSQL's jsonb text output uses (keys by length, then bytes).
    assert!(node_item[8].starts_with("{\"node\": {\"key\": [{\"kind\": \"string\", \"text\": \"scope-a\"}, {\"kind\": \"string\", \"text\": \"000001\"}], \"type\": [\"docs\", \"docs\", \"Document\"], \"values\": {\"title\": {\"kind\": \"string\", \"text\": \"First\"}}, \"version\": \"1\"}}"), "{}", node_item[8]);

    // The link item adds resolved ends; its edge row follows the Replace insert
    // order: id, rel type, source id/type, target id/type, order key, version.
    let link_item = items[2].split('\t').collect::<Vec<_>>();
    assert_eq!(link_item[0], "link");
    assert_eq!(link_item[1], "3");
    assert_eq!(&link_item[4..7], ["701", "900", "1"]);
    assert_eq!(link_item[7], "71000");
    assert!(link_item[8].contains("\"key\": [{\"kind\": \"string\", \"text\": \"l-1\"}]"), "{}", link_item[8]);
    assert!(link_item[8].contains("\"source\": {\"key\": [{\"kind\": \"string\", \"text\": \"scope-a\"}, {\"kind\": \"string\", \"text\": \"000001\"}], \"type\": [\"docs\", \"docs\", \"Document\"]}"), "{}", link_item[8]);
    assert!(link_item[8].contains("\"target\": {\"key\": [{\"kind\": \"string\", \"text\": \"scope-a\"}, {\"kind\": \"string\", \"text\": \"000002\"}], \"type\": [\"docs\", \"docs\", \"Document\"]}"), "{}", link_item[8]);
    let edge = rows_of(&rows, "edge");
    assert_eq!(edge, ["900\t3\t101\t1\t102\t1\tl-1\t3"]);
}

#[test]
fn guards_dedup_within_a_batch_and_renders_are_exact() {
    let mut loader = new_loader();
    // Two records over one key are a corpus defect the database would refuse; the
    // loader still renders one guard for the pair, as Replace plans distinct pairs.
    let batch = [doc(1, "p", "1", None), doc(2, "p", "1", None)];
    let rows = loader.batch_rows("71001", &batch).unwrap();
    assert_eq!(rows_of(&rows, "key_bucket_guard").len(), 1);
    assert_eq!(rows_of(&rows, "object_key_bucket").len(), 2);
    assert_eq!(rows_of(&rows, "graph_copy_item").len(), 2);
    // Same input over two fresh loaders renders byte-identical rows...
    assert_eq!(new_loader().batch_rows("71001", &batch).unwrap(), rows);
    // ...while one load run allocates bucket ids monotonically across batches:
    // the next batch continues from where this one stopped, never repeats.
    let next = loader.batch_rows("71001", &[doc(3, "p", "3", None)]).unwrap();
    let bucket = rows_of(&next, "object_key_bucket");
    assert_eq!(bucket[0].split('\t').next(), Some("502"));
}

fn cli(payload: J) -> Output {
    let mut request = json!({
        "umf_root": umf_root(), "context": context(), "sources": {"docs": source_text()}
    });
    request.as_object_mut().unwrap().extend(payload.as_object().unwrap().clone());
    let mut child = Command::new(env!("CARGO_BIN_EXE_truss-bulk-loader"))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    child.stdin.take().unwrap().write_all(request.to_string().as_bytes()).unwrap();
    child.wait_with_output().unwrap()
}

#[test]
fn cli_preserves_refusal_precedence_for_explicit_and_logical_batches() {
    let unknown = json!({"module": "unknown", "element": "Bad"});
    let nul = json!({"values": ["later\u{0}nul"]});
    for later in [json!({"xid": "tx"}), json!({"xid": "tx", "records": [nul]})] {
        let output = cli(json!({"batches": [{"xid": "tx", "records": [unknown]}, later]}));
        assert!(!output.status.success());
        assert!(output.stdout.is_empty());
        let refusal: J = serde_json::from_slice(&output.stderr).unwrap();
        assert_eq!(refusal["error"], "LOADER_UNKNOWN_TYPE");
    }
    let mut records = vec![unknown; 5_000];
    records.push(nul);
    let output = cli(json!({"batches": [{"xid": "tx", "records": records, "render_chunks": true}]}));
    assert!(!output.status.success());
    assert!(output.stdout.is_empty());
    let refusal: J = serde_json::from_slice(&output.stderr).unwrap();
    assert_eq!(refusal["error"], "LOADER_NUL_REFUSED");
    assert_eq!(refusal["detail"], "record 5000.values[0]: string contains U+0000");
}

#[test]
fn cli_deduplicates_guards_across_chunks_of_one_logical_batch() {
    let records: Vec<_> = (1..=5_001).map(|id| doc(id, "p", "1", None)).collect();
    let output = cli(json!({"batches": [{"xid": "71001", "records": records, "render_chunks": true}]}));
    assert!(output.status.success(), "{}", String::from_utf8_lossy(&output.stderr));
    let frames = truss_bulk_loader::decode_frames(&output.stdout).unwrap();
    let Some(truss_bulk_loader::Frame::Report(report)) = frames.last() else {
        panic!("expected a final report");
    };
    assert_eq!(report["tables"]["key_bucket_guard"]["rows"], 1);
    assert_eq!(report["tables"]["object_key_bucket"]["rows"], 5_001);
}

#[test]
fn defects_are_named_refusals() {
    let mut loader = new_loader();
    let unknown = json!({"id": 1, "module": "docs", "element": "Missing", "values": []});
    assert_eq!(loader.batch_rows("71002", &[unknown.clone()]).unwrap_err().reason, "LOADER_UNKNOWN_TYPE");
    // A required key component left out fails validation before anything renders.
    let no_key = json!({"id": 2, "module": "docs", "element": "Document",
        "values": [{"field": {"module": "docs", "element": "Document-title"}, "state": "present", "value": {"string": "x"}}]});
    let err = loader.batch_rows("71002", &[no_key]).unwrap_err();
    assert!(err.reason == "LOADER_RECORD_REFUSED" || err.reason == "LOADER_KEY_VALUE_REFUSED", "{err}");
    // A field bound to no catalog property is refused, never dropped silently.
    let stray = json!({"id": 3, "module": "docs", "element": "Document",
        "values": [{"field": {"module": "docs", "element": "Document-project"}, "state": "present", "value": {"string": "p"}},
                   {"field": {"module": "docs", "element": "Document-id"}, "state": "present", "value": {"string": "1"}},
                   {"field": {"module": "docs", "element": "Document-note"}, "state": "present", "value": {"string": "x"}}]});
    let err = loader.batch_rows("71002", &[stray]).unwrap_err();
    assert!(err.reason == "LOADER_UNKNOWN_FIELD" || err.reason == "LOADER_RECORD_REFUSED", "{err}");
    // One bad record refuses the whole batch; nothing partial escapes.
    assert!(loader.batch_rows("71002", &[doc(4, "p", "4", None), unknown]).is_err());
}

#[test]
fn link_ends_resolve_typed_against_the_node_map() {
    // A missing end refuses: the key was never loaded.
    let mut loader = new_loader();
    let err = loader.batch_rows("71003", &[doc(101, "scope-a", "000001", None), link(701, "l-1", ["scope-a", "404"], ["scope-a", "000001"])]).unwrap_err();
    assert_eq!(err.reason, "LOADER_LINK_END_REFUSED");
    assert!(err.detail.contains("missing end"), "{err}");
    // A duplicated end refuses: two records claim the same key, so the loader
    // will not guess which object the end means.
    let mut loader = new_loader();
    let err = loader.batch_rows("71004", &[doc(1, "p", "1", None), doc(2, "p", "1", None), link(701, "l-1", ["p", "1"], ["p", "1"])]).unwrap_err();
    assert_eq!(err.reason, "LOADER_LINK_END_REFUSED");
    assert!(err.detail.contains("duplicate end"), "{err}");
    // A wrong-type end refuses: the key values exist but belong to another type
    // than any admitted endpoint pair, here a note where the relationship admits
    // documents. Resolution runs on native key-tuple bytes, so the note key does not
    // even reach the document pair.
    let mut loader = open_with(&note_source(), &note_context());
    loader.batch_rows("71005", &[note(201, "scope-a", "000001")]).unwrap();
    let err = loader.batch_rows("71005", &[link(701, "l-1", ["scope-a", "000001"], ["scope-a", "000001"])]).unwrap_err();
    assert_eq!(err.reason, "LOADER_LINK_END_REFUSED");
    assert!(err.detail.contains("missing end") || err.detail.contains("wrong end type"), "{err}");
    // Ends resolve across batches: the node map outlives one batch.
    let mut loader = new_loader();
    loader.batch_rows("71006", &[doc(101, "scope-a", "000001", None), doc(102, "scope-a", "000002", None)]).unwrap();
    let rows = loader.batch_rows("71007", &[link(703, "l-3", ["scope-a", "000001"], ["scope-a", "000002"])]).unwrap();
    assert_eq!(rows_of(&rows, "edge"), ["900\t3\t101\t1\t102\t1\tl-3\t3"]);
}

#[test]
fn decimal_and_integer_spellings_are_one_key_and_stored_spelling_renders() {
    // CONTRACT-016: the decimals 1.0 and 1.00, and the integers 0 and -0, derive the
    // same native key-tuple bytes, so they are one key. An end given in another
    // spelling resolves to the stored node and every rendered view reports the
    // stored key spelling, never the end's own.
    let mut loader = open_with(&amount_source(), &amount_context());
    loader.batch_rows("71300", &[amount(101, "m", "1.0", "0")]).unwrap();
    let rows = loader.batch_rows("71301", &[amount_link(701, "l-1", "1.00", "-0", "1.00", "-0")]).unwrap();
    let edges = rows_of(&rows, "edge");
    assert_eq!(edges, ["900\t6\t101\t5\t101\t5\tl-1\t3"]);
    let items = rows_of(&rows, "graph_copy_item");
    let item = items.last().unwrap();
    // The stored spellings 1.0 and 0 render; the end's 1.00 and -0 never appear.
    assert!(item.contains("\"text\": \"1.0\""), "{item}");
    assert!(item.contains("\"text\": \"0\""), "{item}");
    assert!(!item.contains("1.00") && !item.contains("-0"), "{item}");
    // The reverse direction resolves too: store 1.00/-0 first, end at 1.0/0.
    let mut loader = open_with(&amount_source(), &amount_context());
    loader.batch_rows("71302", &[amount(102, "m", "1.00", "-0")]).unwrap();
    let rows = loader.batch_rows("71303", &[amount_link(702, "l-2", "1.0", "0", "1.0", "0")]).unwrap();
    assert_eq!(rows_of(&rows, "edge"), ["900\t6\t102\t5\t102\t5\tl-2\t3"]);
    let item = rows_of(&rows, "graph_copy_item").pop().unwrap();
    assert!(item.contains("\"text\": \"1.00\"") && item.contains("\"text\": \"-0\""), "{item}");
}

#[test]
fn endpoint_pairs_select_by_present_types_and_ambiguity_refuses() {
    // One relationship admitting both (Document, Document) and (Note, Note): the
    // pair whose ends resolve wins when exactly one matches, two matching pairs are
    // ambiguous and refuse, and none matching refuses.
    let mut ctx = note_context();
    ctx["rels"] = json!([{"rel_type_id": 3, "document_id": "docs", "module": "docs", "element": "links",
        "assoc": {"module": "docs", "element": "Link"},
        "endpoints": [{"source": {"module": "docs", "element": "Document"}, "target": {"module": "docs", "element": "Document"}},
                      {"source": {"module": "docs", "element": "Note"}, "target": {"module": "docs", "element": "Note"}}]}]);
    // Only a note is loaded: the Note pair is the one that resolves.
    let mut loader = open_with(&note_source(), &ctx);
    loader.batch_rows("71400", &[note(201, "p", "1")]).unwrap();
    let rows = loader.batch_rows("71401", &[link(701, "l-1", ["p", "1"], ["p", "1"])]).unwrap();
    assert_eq!(rows_of(&rows, "edge"), ["900\t3\t201\t4\t201\t4\tl-1\t3"]);
    // Both types hold the key: two admitted pairs resolve, which is ambiguous.
    let mut loader = open_with(&note_source(), &ctx);
    loader.batch_rows("71402", &[doc(101, "p", "1", None), note(201, "p", "1")]).unwrap();
    let err = loader.batch_rows("71403", &[link(702, "l-2", ["p", "1"], ["p", "1"])]).unwrap_err();
    assert_eq!(err.reason, "LOADER_LINK_END_REFUSED");
    assert!(err.detail.contains("ambiguous endpoint pair"), "{err}");
    // Neither type holds the key: no admitted pair resolves.
    let mut loader = open_with(&note_source(), &ctx);
    let err = loader.batch_rows("71404", &[link(703, "l-3", ["gone", "1"], ["gone", "1"])]).unwrap_err();
    assert_eq!(err.reason, "LOADER_LINK_END_REFUSED");
    assert!(err.detail.contains("no admitted endpoint pair"), "{err}");
}

fn amount_source() -> String {
    let mut doc: J = serde_json::from_str(&source_text()).unwrap();
    let elements = doc["modules"][0]["elements"].as_array_mut().unwrap();
    elements.push(json!({"id": "Amount", "name": "Amount", "kind": "record",
        "members": [{"module": "docs", "element": "Amount-label"}, {"module": "docs", "element": "Amount-value"}, {"module": "docs", "element": "Amount-count"}],
        "keys": [{"id": "amount-key", "name": "key", "primary": true,
                  "fields": [{"module": "docs", "element": "Amount-label"}, {"module": "docs", "element": "Amount-value"}, {"module": "docs", "element": "Amount-count"}]}],
        "extensions": {}}));
    for (element, scalar, facets) in [("Amount-label", "string", json!({})), ("Amount-value", "decimal", json!({"precision": 18, "scale": 2})), ("Amount-count", "integer", json!({}))] {
        elements.push(json!({"id": element, "name": element.rsplit('-').next().unwrap(), "kind": "field",
            "scalarType": scalar, "nullability": "required", "cardinality": "one", "facets": facets, "extensions": {}}));
    }
    doc.to_string()
}

fn amount_context() -> J {
    let mut ctx = context_with(&[json!({"type_id": 5, "document_id": "docs", "module": "docs", "element": "Amount",
        "namespace_hex": "131415",
        "key": {"key_id": "amount-key", "key_num": 1, "prop_ids": [51, 52, 53]},
        "props": [{"prop_id": 51, "element": "Amount-label", "name": "label"},
                  {"prop_id": 52, "element": "Amount-value", "name": "value"},
                  {"prop_id": 53, "element": "Amount-count", "name": "count"}]})]);
    ctx["rels"] = json!([{"rel_type_id": 6, "document_id": "docs", "module": "docs", "element": "amount-links",
        "assoc": {"module": "docs", "element": "Link"},
        "endpoints": [{"source": {"module": "docs", "element": "Amount"}, "target": {"module": "docs", "element": "Amount"}}]}]);
    ctx
}

fn amount(id: i64, label: &str, value: &str, count: &str) -> J {
    json!({"id": id, "module": "docs", "element": "Amount",
        "values": [{"field": {"module": "docs", "element": "Amount-label"}, "state": "present", "value": {"string": label}},
                   {"field": {"module": "docs", "element": "Amount-value"}, "state": "present", "value": {"decimalToken": value}},
                   {"field": {"module": "docs", "element": "Amount-count"}, "state": "present", "value": {"integerToken": count}}]})
}

fn amount_link(id: i64, name: &str, sv: &str, sc: &str, tv: &str, tc: &str) -> J {
    let end = |v: &str, c: &str| json!([{"string": "m"}, {"decimalToken": v}, {"integerToken": c}]);
    json!({"id": id, "module": "docs", "element": "Link",
        "values": [{"field": {"module": "docs", "element": "Link-id"}, "state": "present", "value": {"string": name}},
                   {"field": {"module": "docs", "element": "Link-kind"}, "state": "absent"}],
        "source": end(sv, sc), "target": end(tv, tc)})
}

#[test]
fn nul_strings_refuse_before_any_work() {
    // A value carrier carrying U+0000 refuses the batch before anything is
    // evaluated or rendered: UMF accepts NUL but PostgreSQL cannot store it in
    // jsonb or COPY text (ADR-014 Part A item 5), so the loader refuses it up front.
    let mut loader = new_loader();
    let err = loader.batch_rows("71008", &[doc(1, "scope\u{0}-a", "000001", None)]).unwrap_err();
    assert_eq!(err.reason, "LOADER_NUL_REFUSED");
    assert!(err.detail.contains("U+0000"), "{err}");
    // Nothing partial escapes: the refusal happened before the node map was touched,
    // so a later clean batch still renders on its own.
    let rows = loader.batch_rows("71009", &[doc(2, "scope-a", "000002", None)]).unwrap();
    assert_eq!(rows_of(&rows, "object").len(), 1);
    // A NUL nested deep inside a carrier is caught too, and so is a NUL xid.
    let nested = json!({"id": 3, "module": "docs", "element": "Document",
        "values": [{"field": {"module": "docs", "element": "Document-project"}, "state": "present", "value": {"string": "p"}},
                   {"field": {"module": "docs", "element": "Document-id"}, "state": "present", "value": {"string": "\u{0}"}}]});
    assert_eq!(loader.batch_rows("71010", &[nested]).unwrap_err().reason, "LOADER_NUL_REFUSED");
    assert_eq!(loader.batch_rows("71\u{0}00", &[doc(4, "p", "4", None)]).unwrap_err().reason, "LOADER_NUL_REFUSED");
    // A NUL in an object key refuses as well.
    let keyed = json!({"id": 5, "module": "docs", "element": "Document", "values": [], "\u{0}k": 1});
    assert_eq!(loader.batch_rows("71011", &[keyed]).unwrap_err().reason, "LOADER_NUL_REFUSED");
}

#[test]
fn umf_version_skew_against_the_marker_refuses() {
    // The installation marker pins the UMF commit this release was qualified against;
    // open compares it with the dependency revision embedded at build time, which is
    // what this crate actually compiled. A runtime resource checkout HEAD is never
    // consulted, so a different checkout cannot qualify the wrong revision (L3b).
    let mut skewed = context();
    skewed["umf_marker"]["commit"] = json!("1111111111111111111111111111111111111111");
    let err = refuse_of(open_result(&source_text(), &skewed));
    assert_eq!(err.reason, "LOADER_UMF_SKEW");
    assert!(err.detail.contains("installation marker pins"), "{err}");
    assert!(err.detail.contains(truss_bulk_loader::PINNED_UMF_REV), "{err}");
    // The embedded pin is the Cargo.toml revision: a 40-character hex sha, and a
    // marker carrying it opens cleanly whatever the sibling checkout holds.
    let pinned = truss_bulk_loader::PINNED_UMF_REV;
    assert_eq!(pinned.len(), 40);
    assert!(pinned.chars().all(|c| c.is_ascii_hexdigit()));
    open_with(&source_text(), &context()); // must not panic: the marker matches
    // A missing or malformed marker is a context defect, not a silent pass.
    let mut bare = context();
    bare.as_object_mut().unwrap().remove("umf_marker");
    assert_eq!(refuse_of(open_result(&source_text(), &bare)).reason, "LOADER_CONTEXT_INVALID");
    let mut bad_marker = context();
    bad_marker["umf_marker"] = json!({"version": "0.10.0"});
    assert_eq!(refuse_of(open_result(&source_text(), &bad_marker)).reason, "LOADER_CONTEXT_INVALID");
}

#[test]
fn multi_batch_allocation_is_monotonic_and_the_report_reserves_sequences() {
    // Two nonempty batches over one load run: bucket storage row ids and edge ids
    // continue from where the previous batch stopped instead of repeating the base,
    // and each report carries the run's high-water marks for sequence reservation.
    let mut loader = new_loader();
    let first = loader.batch_report("71100", &[doc(101, "scope-a", "000001", None), doc(102, "scope-a", "000002", None)]).unwrap();
    assert_eq!(first.id_high_water, 102);
    assert_eq!(first.key_storage_high_water, 501);
    let second = loader.batch_report("71101", &[link(701, "l-1", ["scope-a", "000001"], ["scope-a", "000002"]), link(702, "l-2", ["scope-a", "000002"], ["scope-a", "000001"])]).unwrap();
    let edges = rows_of(&second.rows, "edge");
    assert_eq!(edges.len(), 2);
    assert!(edges[0].starts_with("900\t") && edges[1].starts_with("901\t"), "{edges:?}");
    let buckets = rows_of(&second.rows, "object_key_bucket");
    assert_eq!(buckets[0].split('\t').next(), Some("502"));
    assert_eq!(second.id_high_water, 901);
    assert_eq!(second.key_storage_high_water, 503);
    // An empty batch stores nothing and leaves every mark and allocation untouched.
    let empty = loader.batch_report("71102", &[]).unwrap();
    assert!(empty.rows.is_empty());
    assert_eq!(empty.id_high_water, 901);
    assert_eq!(empty.key_storage_high_water, 503);
}

#[test]
fn a_refused_batch_leaves_no_resolver_or_id_state_and_retry_works() {
    let mut loader = new_loader();
    loader.batch_rows("71200", &[doc(101, "scope-a", "000001", None), doc(102, "scope-a", "000002", None)]).unwrap();
    // The batch renders a node then refuses on an unknown type: nothing it touched
    // may survive — no node entry, no consumed bucket or edge id.
    let err = loader.batch_rows("71201", &[doc(999, "ghost", "000999", None), json!({"id": 1, "module": "docs", "element": "Missing", "values": []})]).unwrap_err();
    assert_eq!(err.reason, "LOADER_UNKNOWN_TYPE");
    // The ghost node did not stay in the resolver: an end pointing at it refuses.
    let err = loader.batch_rows("71202", &[link(701, "l-1", ["ghost", "000999"], ["scope-a", "000001"])]).unwrap_err();
    assert_eq!(err.reason, "LOADER_LINK_END_REFUSED");
    assert!(err.detail.contains("missing end"), "{err}");
    // Refusal then retry: the next good batch allocates as if the refused one never
    // ran, and ends still resolve against the committed nodes of earlier batches.
    let rows = loader.batch_rows("71203", &[link(702, "l-2", ["scope-a", "000001"], ["scope-a", "000002"])]).unwrap();
    assert_eq!(rows_of(&rows, "edge"), ["900\t3\t101\t1\t102\t1\tl-2\t3"]);
    let bucket = rows_of(&rows, "object_key_bucket");
    assert_eq!(bucket[0].split('\t').next(), Some("502"));
    let report = loader.batch_report("71204", &[]).unwrap();
    assert_eq!(report.id_high_water, 900);
    assert_eq!(report.key_storage_high_water, 502);
}

#[test]
fn nul_in_context_or_stored_document_refuses_at_open() {
    // Context strings reach rendered data (timestamps, module and element names,
    // namespace hex), so the open-time scan covers the whole context, not just the
    // record stream (L3b).
    let mut skewed = context();
    skewed["timestamp"] = json!("2026-02-14\u{0}09:00:00+00");
    let err = refuse_of(open_result(&source_text(), &skewed));
    assert_eq!(err.reason, "LOADER_NUL_REFUSED");
    assert!(err.detail.contains("U+0000"), "{err}");
    // A stored document carrying NUL refuses too: its evaluated results render into
    // COPY rows, so it gets the same gate as records.
    let poisoned = format!("{}\u{0}", source_text());
    let err = refuse_of(open_result(&poisoned, &context()));
    assert_eq!(err.reason, "LOADER_NUL_REFUSED");
}

fn sha256_hex(bytes: &[u8]) -> String {
    use sha2::{Digest, Sha256};
    hex(&Sha256::digest(bytes))
}
fn unhex(s: &str) -> Option<Vec<u8>> {
    (0..s.len()).step_by(2).map(|i| u8::from_str_radix(&s[i..i + 2], 16).ok()).collect()
}
fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}
// Slice T1/H1: the loader's output must match what `_bulk_load_transport` consumes —
// bare table names (its LOAD_COLUMNS keys), LF-terminated COPY lines, bytea in the
// doubled-backslash hex form its tests pin, and a framed stdout stream the driver can
// parse back into `(table, chunks)` segments plus one final JSON report.

#[test]
fn golden_load_output_is_transport_shaped_and_frames_round_trip() {
    let mut loader = new_loader();
    let report = loader
        .batch_report("71300", &[doc(101, "scope-a", "000001", Some("First")), doc(102, "scope-a", "000002", None), link(701, "l-1", ["scope-a", "000001"], ["scope-a", "000002"])])
        .unwrap();
    // One segment per non-empty table in the transport order, with each table's
    // rows in record order.
    let segs = report.segments();
    let expected_tables = ["object", "edge", "key_bucket_guard", "object_key_bucket", "graph_copy_item"];
    assert_eq!(segs.iter().map(|(t, _)| *t).collect::<Vec<_>>(), expected_tables);
    // Every chunk is whole LF-terminated COPY lines and never carries NUL.
    for (i, (table, chunk)) in segs.iter().enumerate() {
        assert!(chunk.ends_with(b"\n"), "segment {i} is not LF-terminated");
        assert!(!chunk.contains(&0), "segment {i} carries NUL");
        let expected = report.rows.iter().filter(|row| row.table() == *table)
            .map(|row| row.copy_line()).collect::<String>();
        assert_eq!(chunk, expected.as_bytes(), "segment {i} does not carry its table rows");
    }
    // Golden object row: prop-id-keyed jsonb::text, NULL roots, rev and timestamps.
    let object_golden = "101\t1\t{\"11\": {\"kind\": \"string\", \"text\": \"scope-a\"}, \"12\": {\"kind\": \"string\", \"text\": \"000001\"}, \"13\": {\"kind\": \"string\", \"text\": \"First\"}}\t\\N\t\\N\t\\N\t3\t1\t2026-02-14 09:00:00.000000+00\t2026-02-14 09:00:00.000000+00\n";
    assert!(segs[0].1.starts_with(object_golden.as_bytes()));
    // Golden edge row in Replace insert order.
    let edge_seg = segs.iter().find(|(t, _)| *t == "edge").unwrap();
    assert_eq!(edge_seg.1, b"900\t3\t101\t1\t102\t1\tl-1\t3\n");
    // Bytea columns carry the doubled-backslash hex form the transport test pins.
    let item = String::from_utf8(segs[4].1.clone()).unwrap();
    assert!(item.split('\t').nth(2).unwrap().starts_with("\\\\x"), "{}", item);
    // Frame round trip: encode the stream, decode it, and everything comes back.
    let mut stream: Vec<u8> = Vec::new();
    for (table, chunk) in &segs {
        let body = truss_bulk_loader::encode_segment_body(table, chunk);
        stream.extend_from_slice(&(body.len() as u32).to_be_bytes());
        stream.extend_from_slice(&body);
    }
    let body = truss_bulk_loader::encode_report_body(&report.report());
    stream.extend_from_slice(&(body.len() as u32).to_be_bytes());
    stream.extend_from_slice(&body);
    let frames = truss_bulk_loader::decode_frames(&stream).unwrap();
    assert_eq!(frames.len(), segs.len() + 1);
    for (frame, (table, chunk)) in frames.iter().zip(&segs) {
        match frame {
            truss_bulk_loader::Frame::Segment { table: t, chunk: c } => {
                assert_eq!(t, *table);
                assert_eq!(c, chunk);
            }
            other => panic!("expected a segment frame, got {other:?}"),
        }
    }
    assert_eq!(frames.last(), Some(&truss_bulk_loader::Frame::Report(json!({
        "rows": 13, "id_high_water": 900, "key_storage_high_water": 502,
        "tables": {"object": 3, "key_bucket_guard": 3, "object_key_bucket": 3, "graph_copy_item": 3, "edge": 1}
    }))));
}

#[test]
fn malformed_frames_refuse_namedly() {
    use truss_bulk_loader::decode_frames;
    let framed = |body: &[u8]| {
        let mut s = (body.len() as u32).to_be_bytes().to_vec();
        s.extend_from_slice(body);
        s
    };
    // Truncated header and truncated body refuse.
    assert_eq!(decode_frames(&[0, 0]).unwrap_err().reason, "LOADER_FRAME_INVALID");
    assert_eq!(decode_frames(&framed(b"SR")).unwrap_err().reason, "LOADER_FRAME_INVALID");
    // An unknown tag refuses.
    assert_eq!(decode_frames(&framed(b"X\x00object1\t2\n")).unwrap_err().reason, "LOADER_FRAME_INVALID");
    // A stream without a report frame refuses even when its segments parse.
    let seg = framed(&truss_bulk_loader::encode_segment_body("object", b"1\t2\n"));
    assert_eq!(decode_frames(&seg).unwrap_err().reason, "LOADER_FRAME_INVALID");
    // A NUL inside a chunk refuses: COPY text cannot carry it either way.
    let nul = framed(&truss_bulk_loader::encode_segment_body("object", b"a\0b\n"));
    assert_eq!(decode_frames(&nul).unwrap_err().reason, "LOADER_FRAME_INVALID");
}

#[test]
fn ends_of_types_sharing_a_type_id_are_encoded_by_their_own_key() {
    // Amount (scale 2) and Coarse (scale 1) carry one type_id. Each admitted pair must
    // still encode an end with its own key definition, whatever was loaded before.
    let mut source: J = serde_json::from_str(&amount_source()).unwrap();
    let elements = source["modules"][0]["elements"].as_array_mut().unwrap();
    elements.push(json!({"id": "Coarse", "name": "Coarse", "kind": "record",
        "members": [{"module": "docs", "element": "Coarse-label"}, {"module": "docs", "element": "Coarse-value"}, {"module": "docs", "element": "Coarse-count"}],
        "keys": [{"id": "coarse-key", "name": "key", "primary": true,
                  "fields": [{"module": "docs", "element": "Coarse-label"}, {"module": "docs", "element": "Coarse-value"}, {"module": "docs", "element": "Coarse-count"}]}],
        "extensions": {}}));
    for (element, scalar, facets) in [("Coarse-label", "string", json!({})), ("Coarse-value", "decimal", json!({"precision": 18, "scale": 1})), ("Coarse-count", "integer", json!({}))] {
        elements.push(json!({"id": element, "name": element.rsplit('-').next().unwrap(), "kind": "field",
            "scalarType": scalar, "nullability": "required", "cardinality": "one", "facets": facets, "extensions": {}}));
    }
    let source = source.to_string();
    let mut context = amount_context();
    context["types"].as_array_mut().unwrap().push(json!({"type_id": 5, "document_id": "docs", "module": "docs", "element": "Coarse",
        "namespace_hex": "161718",
        "key": {"key_id": "coarse-key", "key_num": 1, "prop_ids": [61, 62, 63]},
        "props": [{"prop_id": 61, "element": "Coarse-label", "name": "label"},
                  {"prop_id": 62, "element": "Coarse-value", "name": "value"},
                  {"prop_id": 63, "element": "Coarse-count", "name": "count"}]}));
    let pair = |element: &str| json!({"source": {"module": "docs", "element": element}, "target": {"module": "docs", "element": element}});
    context["rels"][0]["endpoints"] = json!([pair("Amount"), pair("Coarse")]);
    let coarse = |id: i64, value: &str| {
        let mut record = amount(id, "m", value, "0");
        record["element"] = json!("Coarse");
        for (entry, field) in record["values"].as_array_mut().unwrap().iter_mut().zip(["Coarse-label", "Coarse-value", "Coarse-count"]) {
            entry["field"]["element"] = json!(field);
        }
        record
    };
    // Both pairs resolve, so the link is ambiguous in either load order.
    for nodes in [[amount(101, "m", "1.0", "0"), coarse(201, "1.0")], [coarse(201, "1.0"), amount(101, "m", "1.0", "0")]] {
        let mut loader = open_with(&source, &context);
        loader.batch_rows("71500", &nodes).unwrap();
        let err = loader.batch_rows("71501", &[amount_link(701, "l-1", "1.0", "0", "1.0", "0")]).unwrap_err();
        assert!(err.detail.contains("ambiguous endpoint pair"), "{err}");
    }
    // An end Coarse cannot encode is refused by UMF even after Amount loaded that spelling.
    context["rels"][0]["endpoints"] = json!([pair("Coarse")]);
    let mut loader = open_with(&source, &context);
    loader.batch_rows("71502", &[amount(101, "m", "1.25", "0")]).unwrap();
    let err = loader.batch_rows("71503", &[amount_link(701, "l-1", "1.25", "0", "1.25", "0")]).unwrap_err();
    assert!(err.detail.contains("key refused"), "{err}");
}

#[test]
fn an_unused_types_oversized_key_id_does_not_refuse_at_open() {
    // The key id is UMF input only when a record or link end of that type needs it.
    let oversized = json!({"type_id": 9, "document_id": "docs", "module": "docs", "element": "Unused",
        "namespace_hex": "191a1b",
        "key": {"key_id": "k".repeat(20_000_000), "key_num": 1, "prop_ids": [91]},
        "props": [{"prop_id": 91, "element": "Unused-id", "name": "id"}]});
    let mut loader = open_with(&source_text(), &context_with(&[oversized]));
    let rows = loader.batch_rows("71600", &[doc(1, "p", "1", None)]).unwrap();
    assert_eq!(rows_of(&rows, "object").len(), 1);
}
