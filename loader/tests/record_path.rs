// SPDX-License-Identifier: MIT OR Apache-2.0
//! Slice L2 covering test: the record path over the invented docs fixture for two
//! catalog types. Everything database-side (catalog read, namespace computation,
//! COPY) is the host's job; this test pins what the loader itself owes: validated
//! records become object/guard/bucket COPY rows and every defect is a named refusal.
use serde_json::{json, Value as J};
use std::collections::HashMap;
use truss_bulk_loader::{RecordLoader, Row};

fn umf_root() -> String {
    format!("{}/../../../umf", env!("CARGO_MANIFEST_DIR"))
}

fn source_text() -> String {
    std::fs::read_to_string(format!("{}/../hosts/go/testdata/docs.umf.json", env!("CARGO_MANIFEST_DIR"))).unwrap()
}

fn context() -> J {
    json!({
        "rev": 3,
        "timestamp": "2026-02-14 09:00:00.000000+00",
        "bucket_id_base": 500,
        "types": [
            {"type_id": 1, "document_id": "docs", "module": "docs", "element": "Document",
             "namespace_hex": "0a0b0c",
             "key": {"key_id": "document-key", "key_num": 1, "prop_ids": [11, 12]},
             "props": [{"prop_id": 11, "element": "Document-project"}, {"prop_id": 12, "element": "Document-id"},
                       {"prop_id": 13, "element": "Document-title"}]},
            {"type_id": 2, "document_id": "docs", "module": "docs", "element": "Link",
             "namespace_hex": "0d0e0f",
             "key": {"key_id": "link-key", "key_num": 1, "prop_ids": [21]},
             "props": [{"prop_id": 21, "element": "Link-id"}, {"prop_id": 22, "element": "Link-kind"}]}
        ]
    })
}

fn loader() -> RecordLoader {
    let mut sources = HashMap::new();
    sources.insert("docs".to_string(), source_text());
    RecordLoader::open(&umf_root(), &context(), &sources).unwrap()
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

fn rows_of<'r>(rows: &'r [Row], table: &str) -> Vec<&'r str> {
    rows.iter().filter(|r| r.table() == table).map(Row::copy_text).collect()
}

#[test]
fn any_type_renders_object_guard_and_bucket_rows() {
    let loader = loader();
    let link = json!({"id": 701, "module": "docs", "element": "Link",
        "values": [{"field": {"module": "docs", "element": "Link-id"}, "state": "present", "value": {"string": "l-1"}},
                   {"field": {"module": "docs", "element": "Link-kind"}, "state": "absent"}]});
    let rows = loader.batch_rows(&[doc(101, "scope-a", "000001", Some("First")), link]).unwrap();
    assert_eq!(rows.iter().map(Row::table).collect::<Vec<_>>(),
        vec!["truss.object", "truss.key_bucket_guard", "truss.object_key_bucket",
             "truss.object", "truss.key_bucket_guard", "truss.object_key_bucket"]);

    // The object row carries every present property keyed by catalog prop id.
    let object = rows_of(&rows, "truss.object")[0].split('\t').collect::<Vec<_>>();
    assert_eq!(&object[..2], ["101", "1"]);
    assert!(object[2].contains("\"11\": {\"kind\": \"string\", \"text\": \"scope-a\"}"), "{}", object[2]);
    assert!(object[2].contains("\"13\": {\"kind\": \"string\", \"text\": \"First\"}"));
    assert_eq!(&object[3..8], ["\\N", "\\N", "\\N", "3", "1"]);
    assert_eq!(&object[8..], ["2026-02-14 09:00:00.000000+00", "2026-02-14 09:00:00.000000+00"]);

    // Guards hash the namespace bytes and the transport spelling; generation 0.
    let guard = rows_of(&rows, "truss.key_bucket_guard")[0].split('\t').collect::<Vec<_>>();
    assert_eq!(guard.len(), 3);
    assert_eq!(guard[0], format!("\\\\x{}", sha256_hex(&unhex("0a0b0c").unwrap())));
    assert_eq!(guard[2], "0");

    // Bucket rows take consecutive ids from the base and carry the exact bytes.
    let bucket = rows_of(&rows, "truss.object_key_bucket");
    let first = bucket[0].split('\t').collect::<Vec<_>>();
    assert_eq!(&first[..3], ["500", "1", "1"]);
    assert_eq!(first[3], "101");
    assert_eq!(first[4], "\\\\x0a0b0c");
    let exp = format!("\\\\x{}", hex(br#"{"profile":"truss-graph-copy-key/0.1"}"#));
    assert_eq!(first[6], exp);
    let second = bucket[1].split('\t').collect::<Vec<_>>();
    assert_eq!(&second[..4], ["501", "2", "1", "701"]);
    assert_eq!(second[4], "\\\\x0d0e0f");
    // Guards hash their own namespace bytes and the bucket's exact transport spelling.
    let doc_transport = String::from_utf8(unhex(first[5].trim_start_matches("\\\\x")).unwrap()).unwrap();
    assert!(doc_transport.starts_with("umf-key-tuple-v1:hex:"));
    assert_eq!(guard[1], format!("\\\\x{}", sha256_hex(doc_transport.as_bytes())));
    let g2 = rows_of(&rows, "truss.key_bucket_guard")[1].split('\t').collect::<Vec<_>>();
    assert_eq!(g2[0], format!("\\\\x{}", sha256_hex(&unhex("0d0e0f").unwrap())));
    let link_transport = String::from_utf8(unhex(second[5].trim_start_matches("\\\\x")).unwrap()).unwrap();
    assert_eq!(g2[1], format!("\\\\x{}", sha256_hex(link_transport.as_bytes())));
}

#[test]
fn guards_dedup_within_a_batch_and_reruns_are_exact() {
    let loader = loader();
    // Two records over one key are a corpus defect the database would refuse; the
    // loader still renders one guard for the pair, as Replace plans distinct pairs.
    let rows = loader.batch_rows(&[doc(1, "p", "1", None), doc(2, "p", "1", None)]).unwrap();
    assert_eq!(rows_of(&rows, "truss.key_bucket_guard").len(), 1);
    assert_eq!(rows_of(&rows, "truss.object_key_bucket").len(), 2);
    // Same input, same bytes: rows must be reproducible exactly.
    assert_eq!(loader.batch_rows(&[doc(1, "p", "1", None), doc(2, "p", "1", None)]).unwrap(), rows);
}

#[test]
fn defects_are_named_refusals() {
    let loader = loader();
    let unknown = json!({"id": 1, "module": "docs", "element": "Missing", "values": []});
    assert_eq!(loader.batch_rows(&[unknown.clone()]).unwrap_err().reason, "LOADER_UNKNOWN_TYPE");
    // A required key component left out fails validation before anything renders.
    let no_key = json!({"id": 2, "module": "docs", "element": "Document",
        "values": [{"field": {"module": "docs", "element": "Document-title"}, "state": "present", "value": {"string": "x"}}]});
    let err = loader.batch_rows(&[no_key]).unwrap_err();
    assert!(err.reason == "LOADER_RECORD_REFUSED" || err.reason == "LOADER_KEY_VALUE_REFUSED", "{err}");
    // A field bound to no catalog property is refused, never dropped silently.
    let stray = json!({"id": 3, "module": "docs", "element": "Document",
        "values": [{"field": {"module": "docs", "element": "Document-project"}, "state": "present", "value": {"string": "p"}},
                   {"field": {"module": "docs", "element": "Document-id"}, "state": "present", "value": {"string": "1"}},
                   {"field": {"module": "docs", "element": "Document-note"}, "state": "present", "value": {"string": "x"}}]});
    let err = loader.batch_rows(&[stray]).unwrap_err();
    assert!(err.reason == "LOADER_UNKNOWN_FIELD" || err.reason == "LOADER_RECORD_REFUSED", "{err}");
    // One bad record refuses the whole batch; nothing partial escapes.
    assert!(loader.batch_rows(&[doc(4, "p", "4", None), unknown]).is_err());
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