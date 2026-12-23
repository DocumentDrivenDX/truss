// SPDX-License-Identifier: MIT OR Apache-2.0
//! `truss-bulk-loader` CLI: reads one JSON load request on stdin and writes length-prefixed
//! COPY segment frames plus a final JSON report frame on stdout; see `loader/README.md`.
use serde_json::{json, Map, Value as J};
use std::collections::{HashMap, HashSet};
use std::io::{Read, Write};
use truss_bulk_loader::{encode_report_body, encode_segment_body, validate_batch_input, RecordLoader,
                        Row, PINNED_RESOURCE_DIGESTS, PINNED_UMF_REV};

fn fail(reason: &str, detail: impl Into<String>) -> ! {
    eprintln!("{}", json!({"error": reason, "detail": detail.into()}));
    std::process::exit(1);
}

fn common(request: &J) -> Result<(&str, &J, HashMap<String, String>), (&'static str, String)> {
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
    Ok((umf_root, context, sources))
}

fn write_frame(out: &mut impl Write, body: &[u8]) -> Result<(), (&'static str, String)> {
    let length = u32::try_from(body.len())
        .map_err(|_| ("LOADER_OUTPUT_REFUSED", "frame exceeds u32 length".to_string()))?;
    out.write_all(&length.to_be_bytes())
        .and_then(|_| out.write_all(body))
        .map_err(|e| ("LOADER_OUTPUT_REFUSED", format!("write stdout: {e}")))
}

fn run(request: &J, out: &mut impl Write) -> Result<(), (&'static str, String)> {
    let bad = |d: &str| ("LOADER_REQUEST_INVALID", d.to_string());
    let (umf_root, context, sources) = common(request)?;
    let batches = request.get("batches").and_then(J::as_array).ok_or_else(|| bad("batches must be an array"))?;
    let mut loader = RecordLoader::open(umf_root, context, &sources).map_err(|e| (e.reason, e.detail.clone()))?;
    let mut total_rows = 0usize;
    let mut table_rows: HashMap<&'static str, usize> = HashMap::new();
    let mut table_bytes: HashMap<&'static str, usize> = HashMap::new();
    let mut id_high_water = 0i64;
    let mut key_storage_high_water = 0i64;
    let mut render = |xid: &str, records: &[J], seen_guards: Option<&mut HashSet<String>>| -> Result<(), (&'static str, String)> {
        let mut report = loader.batch_report(xid, records).map_err(|e| (e.reason, e.detail.clone()))?;
        if let Some(seen_guards) = seen_guards {
            report.rows.retain(|row| match row {
                Row::Guard(line) => seen_guards.insert(line.clone()),
                _ => true,
            });
        }
        total_rows += report.rows.len();
        for row in &report.rows {
            *table_rows.entry(row.table()).or_default() += 1;
            *table_bytes.entry(row.table()).or_default() += row.copy_text().len() + 1;
        }
        id_high_water = id_high_water.max(report.id_high_water);
        key_storage_high_water = key_storage_high_water.max(report.key_storage_high_water);
        for (table, chunk) in report.segments() {
            let body = encode_segment_body(table, &chunk);
            write_frame(out, &body)?;
        }
        out.flush().map_err(|e| ("LOADER_OUTPUT_REFUSED", format!("flush stdout: {e}")))?;
        Ok(())
    };
    for (index, batch) in batches.iter().enumerate() {
        let xid = batch.get("xid").and_then(J::as_str).ok_or_else(|| bad(&format!("batch {index} xid must be a string")))?;
        let records = batch.get("records").and_then(J::as_array).ok_or_else(|| bad(&format!("batch {index} records must be an array")))?;
        if batch.get("render_chunks").and_then(J::as_bool) == Some(true) {
            validate_batch_input(xid, records).map_err(|e| (e.reason, e.detail.clone()))?;
            let mut seen_guards = HashSet::new();
            for chunk in records.chunks(5_000) {
                render(xid, chunk, Some(&mut seen_guards))?;
            }
        } else {
            render(xid, records, None)?;
        }
    }
    let mut tables = Map::new();
    for (table, rows) in table_rows {
        tables.insert(table.to_string(), json!({"rows": rows, "bytes": table_bytes[table]}));
    }
    let body = encode_report_body(&json!({"rows": total_rows, "id_high_water": id_high_water,
        "key_storage_high_water": key_storage_high_water, "tables": tables,
        "umf_rev": PINNED_UMF_REV, "resource_digests": PINNED_RESOURCE_DIGESTS}));
    write_frame(out, &body)?;
    out.flush().map_err(|e| ("LOADER_OUTPUT_REFUSED", format!("flush stdout: {e}")))?;
    Ok(())
}

fn run_canary(request: &J) -> Result<String, (&'static str, String)> {
    let bad = |d: &str| ("LOADER_REQUEST_INVALID", d.to_string());
    let (umf_root, context, sources) = common(request)?;
    let ty = request.get("type").ok_or_else(|| bad("canary type must be present"))?;
    let module = ty.get("module").and_then(J::as_str).ok_or_else(|| bad("canary type module must be a string"))?;
    let element = ty.get("element").and_then(J::as_str).ok_or_else(|| bad("canary type element must be a string"))?;
    let key_values = request.get("key_values").and_then(J::as_array).ok_or_else(|| bad("canary key_values must be an array"))?;
    let loader = RecordLoader::open(umf_root, context, &sources).map_err(|e| (e.reason, e.detail.clone()))?;
    let key_hex = loader.canary_key_hex(module, element, key_values).map_err(|e| (e.reason, e.detail.clone()))?;
    Ok(json!({"key_hex": key_hex}).to_string())
}

fn main() {
    let mut request_text = String::new();
    std::io::stdin().read_to_string(&mut request_text).unwrap_or_else(|e| fail("LOADER_REQUEST_REFUSED", format!("read stdin: {e}")));
    let request: J = serde_json::from_str(&request_text).unwrap_or_else(|e| fail("LOADER_REQUEST_REFUSED", format!("stdin is not one JSON object: {e}")));
    let stdout = std::io::stdout();
    let mut out = stdout.lock();
    match request.get("kind").and_then(J::as_str) {
        None | Some("load") => if let Err((reason, detail)) = run(&request, &mut out) { fail(reason, detail) },
        Some("canary") => match run_canary(&request) {
            Ok(mut line) => {
                line.push('\n');
                out.write_all(line.as_bytes()).unwrap_or_else(|e| fail("LOADER_OUTPUT_REFUSED", format!("write stdout: {e}")));
            }
            Err((reason, detail)) => fail(reason, detail),
        },
        Some(other) => fail("LOADER_REQUEST_INVALID", format!("unknown request kind {other:?}")),
    }
}
