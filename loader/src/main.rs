// SPDX-License-Identifier: MIT OR Apache-2.0
//! `truss-bulk-loader`: the loader's command-line entry point (slice T1/H1). Reads a
//! JSON load request on stdin and writes framed output on stdout: a length-prefixed
//! sequence of `(table, byte chunk)` COPY segments plus one final JSON report frame.
//! The frame format is defined in `loader/README.md`; the Python driver parses it with
//! the same layout (`_bulk_load_transport` consumes the segment chunks verbatim).
//!
//! Request (one JSON object on stdin):
//!   {"umf_root": str,            // UMF checkout root for the engine resources
//!    "context": {...},           // the RecordLoader context schema (lib.rs docs)
//!    "sources": {doc_id: text},  // stored UMF documents, digest-checked upstream
//!    "batches": [{"xid": str, "records": [...]}, ...]}
//!
//! On refusal the process writes nothing to stdout and prints one JSON line
//! {"error": reason, "detail": detail} on stderr, exiting non-zero; a refused batch
//! leaves no state (lib.rs), so the whole run is retryable.
use serde_json::{json, Value as J};
use std::collections::HashMap;
use std::io::{Read, Write};
use truss_bulk_loader::{encode_report_body, encode_segment_body, RecordLoader};

fn fail(reason: &str, detail: impl Into<String>) -> ! {
    eprintln!("{}", json!({"error": reason, "detail": detail.into()}));
    std::process::exit(1);
}

/// Render every batch through one loader run and emit the framed stream: one segment
/// frame per contiguous table run of each batch, then a single report frame carrying
/// the whole-run row counts and id high-water marks.
fn run(request: &J) -> Result<Vec<u8>, (&'static str, String)> {
    let bad = |d: &str| ("LOADER_REQUEST_INVALID", d.to_string());
    let umf_root = request.get("umf_root").and_then(J::as_str).unwrap_or("../umf");
    let context = request.get("context").ok_or_else(|| bad("context must be present"))?;
    let mut sources: HashMap<String, String> = HashMap::new();
    if let Some(map) = request.get("sources").and_then(J::as_object) {
        for (id, text) in map {
            let text = text.as_str().ok_or_else(|| bad(&format!("source {id} must be text")))?;
            sources.insert(id.clone(), text.to_string());
        }
    }
    let batches = request.get("batches").and_then(J::as_array).ok_or_else(|| bad("batches must be an array"))?;
    let mut loader = RecordLoader::open(umf_root, context, &sources).map_err(|e| (e.reason, e.detail.clone()))?;
    let mut out: Vec<u8> = Vec::new();
    let mut total_rows = 0usize;
    let mut id_high_water = 0i64;
    let mut key_storage_high_water = 0i64;
    for (index, batch) in batches.iter().enumerate() {
        let xid = batch.get("xid").and_then(J::as_str).ok_or_else(|| bad(&format!("batch {index} xid must be a string")))?;
        let records = batch.get("records").and_then(J::as_array).ok_or_else(|| bad(&format!("batch {index} records must be an array")))?;
        let report = loader.batch_report(xid, records).map_err(|e| (e.reason, e.detail.clone()))?;
        total_rows += report.rows.len();
        id_high_water = id_high_water.max(report.id_high_water);
        key_storage_high_water = key_storage_high_water.max(report.key_storage_high_water);
        for (table, chunk) in report.segments() {
            let body = encode_segment_body(table, &chunk);
            out.extend_from_slice(&(body.len() as u32).to_be_bytes());
            out.extend_from_slice(&body);
        }
    }
    let body = encode_report_body(&json!({"rows": total_rows, "id_high_water": id_high_water,
        "key_storage_high_water": key_storage_high_water}));
    out.extend_from_slice(&(body.len() as u32).to_be_bytes());
    out.extend_from_slice(&body);
    Ok(out)
}

fn main() {
    let mut request_text = String::new();
    std::io::stdin().read_to_string(&mut request_text).unwrap_or_else(|e| fail("LOADER_REQUEST_REFUSED", format!("read stdin: {e}")));
    let request: J = serde_json::from_str(&request_text).unwrap_or_else(|e| fail("LOADER_REQUEST_REFUSED", format!("stdin is not one JSON object: {e}")));
    let out = match run(&request) {
        Ok(out) => out,
        Err((reason, detail)) => fail(reason, detail),
    };
    std::io::stdout().write_all(&out).unwrap_or_else(|e| fail("LOADER_OUTPUT_REFUSED", format!("write stdout: {e}")));
}