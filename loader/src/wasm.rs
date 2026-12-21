// SPDX-License-Identifier: MIT OR Apache-2.0
//! G2r: a wazero-compatible raw ABI over `RecordLoader`, so a Go host reuses the
//! loader's typed ends, allocation and rendering without a second implementation.
//! The calling convention follows the G1a prepared guest (`umf.prepared-abi/1`):
//! plain C signatures over linear-memory spans, i32 status returns, JSON envelopes
//! of shape `{"profile", "status", ...}`, a monotonic handle table, and the same
//! status code table (0 OK, 1 BAD_ARGUMENT, 2 DIGEST_MISMATCH, 3 OUT_OF_SPACE,
//! 4 ENGINE_ERROR, 5 INVALID_HANDLE). One guest instance is single-threaded by
//! design; hosts should serialize calls per instance.
//!
//! Exports:
//!   `loader_guest_revisions(out, out_cap)` — what this guest compiled: its ABI
//!     profile, the convention it follows, the umf-core revision and the five
//!     resource digests embedded at build time, so a host binds its installation
//!     record to what actually ran.
//!   `loader_guest_open(context_ptr, context_len, resources_ptr, resources_len,
//!     sources_ptr, sources_len, out, out_cap)` — opens a loader run. `resources`
//!     is one JSON object carrying the five engine resources as the exact text of
//!     each pinned-revision file, keyed by `RESOURCE_MEMBERS`; every text is
//!     SHA-256 checked against the build-time pin before the engine builds, the
//!     same gate the native file path owes. Returns `{"handle": <u64>}`.
//!   `loader_guest_batch(handle, xid_ptr, xid_len, records_ptr, records_len,
//!     out, out_cap)` — renders one batch through the open loader and returns the
//!     existing row segments plus the library report as a bounded typed response:
//!     `{"segments": [{"table", "chunk"}], "report": {...}}`. The report member is
//!     the library's per-batch report body verbatim; the whole-run report frame
//!     (per-table totals, high-water maxima, the dependency members) stays the
//!     host's composition from these batches plus `loader_guest_revisions`, exactly
//!     as `main.rs` composes it. Chunks are NUL-free COPY text; node-before-link,
//!     stable ids and every named refusal of `batch_report` carry over unchanged.
//!   `loader_guest_close(handle)` — drops the run; unknown or closed handles refuse
//!     `LOADER_ABI_HANDLE` with status INVALID_HANDLE.
//!
//! Errors write a named envelope `{"profile", "status": "error", "code", "detail"}`
//! into the output span and map to their status: span and request-shape defects
//! BAD_ARGUMENT, `LOADER_UMF_RESOURCE_MISMATCH` DIGEST_MISMATCH, unknown or dropped
//! handles INVALID_HANDLE, everything else — including every existing loader
//! refusal token, which travels verbatim in `code` — ENGINE_ERROR. An output span
//! too small for the response is OUT_OF_SPACE and nothing is written.
use serde_json::{json, Value as J};
use std::collections::HashMap;
use std::sync::{
    atomic::{AtomicU64, Ordering},
    Arc, Mutex, OnceLock,
};

use crate::{LoaderError, RecordLoader, ENGINE_RESOURCES, PINNED_RESOURCE_DIGESTS, PINNED_UMF_REV};

/// This guest's ABI profile. Calls, statuses, envelopes and handles follow the G1a
/// prepared guest so one host binding drives both guests alike.
pub const PROFILE: &str = "truss.loader-abi/1";
/// The G1a ABI version whose conventions this guest implements.
pub const CONVENTION: &str = "umf.prepared-abi/1";

pub const STATUS_OK: i32 = 0;
pub const STATUS_BAD_ARGUMENT: i32 = 1;
pub const STATUS_DIGEST_MISMATCH: i32 = 2;
pub const STATUS_OUT_OF_SPACE: i32 = 3;
pub const STATUS_ENGINE_ERROR: i32 = 4;
pub const STATUS_INVALID_HANDLE: i32 = 5;

const CODE_ARGUMENT: &str = "LOADER_ABI_ARGUMENT";
const CODE_HANDLE: &str = "LOADER_ABI_HANDLE";
const CODE_REQUEST: &str = "LOADER_REQUEST_INVALID";
const CODE_INTERNAL: &str = "LOADER_ABI_INTERNAL";

/// Largest input span one call may carry, mirroring the G1a guest's cap. Batch
/// size in practice is bounded further by guest linear memory and by the host's
/// chosen output capacity: a response that does not fit is OUT_OF_SPACE, never a
/// partial write.
pub const MAX_SPAN_BYTES: usize = 32 * 1024 * 1024;

/// One ABI-level defect: the status it maps to and the named code + detail its
/// error envelope carries. Loader refusals keep their own reason tokens.
struct AbiError {
    status: i32,
    code: &'static str,
    detail: String,
}
impl AbiError {
    fn argument(detail: impl Into<String>) -> Self {
        AbiError {
            status: STATUS_BAD_ARGUMENT,
            code: CODE_ARGUMENT,
            detail: detail.into(),
        }
    }
    fn request(detail: impl Into<String>) -> Self {
        AbiError {
            status: STATUS_BAD_ARGUMENT,
            code: CODE_REQUEST,
            detail: detail.into(),
        }
    }
    fn handle(detail: impl Into<String>) -> Self {
        AbiError {
            status: STATUS_INVALID_HANDLE,
            code: CODE_HANDLE,
            detail: detail.into(),
        }
    }
    fn internal(detail: impl Into<String>) -> Self {
        AbiError {
            status: STATUS_ENGINE_ERROR,
            code: CODE_INTERNAL,
            detail: detail.into(),
        }
    }
    /// Maps a loader refusal onto the status table: the resource-digest gate keeps
    /// its DIGEST_MISMATCH meaning from the G1a convention; every other named
    /// refusal is an engine error whose code is the refusal token itself, so no
    /// existing `LOADER_*` name is lost or renamed crossing the boundary.
    fn from_loader(error: LoaderError) -> Self {
        let status = if error.reason == "LOADER_UMF_RESOURCE_MISMATCH" {
            STATUS_DIGEST_MISMATCH
        } else {
            STATUS_ENGINE_ERROR
        };
        AbiError {
            status,
            code: error.reason,
            detail: error.detail,
        }
    }
}

/// One open loader run behind a handle. The mutex hands out exclusive access to
/// one caller at a time; guests are single-threaded by contract, so contention
/// never arises in practice.
struct Entry {
    loader: Mutex<RecordLoader>,
}

static TABLE: OnceLock<Mutex<HashMap<u64, Arc<Entry>>>> = OnceLock::new();
static NEXT_HANDLE: AtomicU64 = AtomicU64::new(1);

fn lock_table() -> std::sync::MutexGuard<'static, HashMap<u64, Arc<Entry>>> {
    TABLE
        .get_or_init(Default::default)
        .lock()
        .unwrap_or_else(|p| p.into_inner())
}

fn lookup(handle: u64) -> Result<Arc<Entry>, AbiError> {
    if handle == 0 {
        return Err(AbiError::handle("handle 0 is never valid"));
    }
    lock_table()
        .get(&handle)
        .cloned()
        .ok_or_else(|| AbiError::handle("loader handle is unknown or closed"))
}

/// Reads one input span all-or-nothing: non-empty, within the span cap, valid
/// UTF-8. A null pointer or zero length is a bad argument, never an empty read.
fn read_span(ptr: *const u8, len: u32, name: &str) -> Result<String, AbiError> {
    if ptr.is_null() || len == 0 {
        return Err(AbiError::argument(format!(
            "{name} span must be a non-empty readable byte span"
        )));
    }
    if len as usize > MAX_SPAN_BYTES {
        return Err(AbiError::argument(format!(
            "{name} span of {len} bytes exceeds the {MAX_SPAN_BYTES}-byte cap"
        )));
    }
    // SAFETY: the caller contract guarantees `len` readable bytes at `ptr` for the
    // duration of the call.
    let bytes = unsafe { std::slice::from_raw_parts(ptr, len as usize) };
    std::str::from_utf8(bytes)
        .map(|s| s.to_owned())
        .map_err(|e| AbiError::argument(format!("{name} span is not UTF-8: {e}")))
}

fn parse_json(text: &str, name: &str) -> Result<J, AbiError> {
    serde_json::from_str(text)
        .map_err(|e| AbiError::request(format!("{name} is not valid JSON: {e}")))
}

/// Validates the output span: a capacity above zero requires a live pointer.
fn output_span_valid(out: *mut u8, out_cap: u32) -> bool {
    out_cap == 0 || !out.is_null()
}

/// Writes `bytes` into the output span all-or-nothing; false when they do not fit
/// or no writable destination exists, leaving the span untouched.
fn write_output(out: *mut u8, out_cap: u32, bytes: &[u8]) -> bool {
    if bytes.len() > out_cap as usize {
        return false;
    }
    if bytes.is_empty() {
        return true;
    }
    if out.is_null() {
        return false;
    }
    // SAFETY: the caller contract guarantees `out_cap` writable bytes at `out` for
    // the duration of the call, and `bytes.len() <= out_cap`.
    unsafe {
        std::ptr::copy_nonoverlapping(bytes.as_ptr(), out, bytes.len());
    }
    true
}

/// Finishes a call: writes the success envelope or the named error envelope into
/// the output span and maps the outcome to its status. Span validation applies to
/// every branch, so a null destination is never reported as a successful write.
fn finish(result: Result<J, AbiError>, out: *mut u8, out_cap: u32) -> i32 {
    if !output_span_valid(out, out_cap) {
        return STATUS_BAD_ARGUMENT;
    }
    let body = match result {
        Ok(value) => {
            let envelope = json!({"profile": PROFILE, "status": "ok", "result": value});
            serde_json::to_string(&envelope).expect("envelope renders to JSON")
        }
        Err(error) => {
            let envelope = json!({"profile": PROFILE, "status": "error", "code": error.code, "path": "", "message": error.detail});
            match serde_json::to_string(&envelope) {
                Ok(text) if write_output(out, out_cap, text.as_bytes()) => return error.status,
                _ => return STATUS_OUT_OF_SPACE,
            }
        }
    };
    if write_output(out, out_cap, body.as_bytes()) {
        STATUS_OK
    } else {
        STATUS_OUT_OF_SPACE
    }
}

/// What this guest compiled and the convention it follows. Hosts bind their
/// installation record to these members rather than to a pin copied from a
/// manifest, exactly as the CLI report frame does for the binary path.
#[no_mangle]
pub extern "C" fn loader_guest_revisions(out: *mut u8, out_cap: u32) -> i32 {
    let result = || -> Result<J, AbiError> {
        let mut digests = Vec::with_capacity(ENGINE_RESOURCES.len());
        for i in 0..ENGINE_RESOURCES.len() {
            let digest = PINNED_RESOURCE_DIGESTS
                .get(i * 64..(i + 1) * 64)
                .ok_or_else(|| {
                    AbiError::internal("build.rs embedded no complete resource digest set")
                })?;
            digests.push(json!(digest));
        }
        Ok(json!({
            "guest": "truss-bulk-loader",
            "guestVersion": env!("CARGO_PKG_VERSION"),
            "abiProfile": PROFILE,
            "convention": CONVENTION,
            "umfRev": PINNED_UMF_REV,
            "resourceDigests": digests,
            "engineResources": ENGINE_RESOURCES,
        }))
    };
    finish(result(), out, out_cap)
}

/// Opens one loader run from in-memory, digest-checked resources. Mirrors the CLI
/// load request's context and sources members; see the module docs for the
/// `resources` object and `lib.rs` for the context schema. Everything after the
/// engine build is the code path `RecordLoader::open` runs unchanged.
#[no_mangle]
pub extern "C" fn loader_guest_open(
    context_ptr: *const u8,
    context_len: u32,
    resources_ptr: *const u8,
    resources_len: u32,
    sources_ptr: *const u8,
    sources_len: u32,
    out: *mut u8,
    out_cap: u32,
) -> i32 {
    let result = || -> Result<(u64, RecordLoader), AbiError> {
        let context_text = read_span(context_ptr, context_len, "context")?;
        let resources_text = read_span(resources_ptr, resources_len, "resources")?;
        let sources_text = read_span(sources_ptr, sources_len, "sources")?;
        let context = parse_json(&context_text, "context")?;
        let resources = parse_json(&resources_text, "resources")?;
        let source_map = parse_json(&sources_text, "sources")?;
        let J::Object(map) = source_map else {
            return Err(AbiError::request("sources must be one JSON object"));
        };
        let mut sources: HashMap<String, String> = HashMap::with_capacity(map.len());
        for (id, text) in map {
            let text = text
                .as_str()
                .ok_or_else(|| AbiError::request(format!("source {id} must be text")))?;
            sources.insert(id.clone(), text.to_string());
        }
        let loader = RecordLoader::open_with_resources(&resources, &context, &sources)
            .map_err(AbiError::from_loader)?;
        let handle = NEXT_HANDLE.fetch_add(1, Ordering::Relaxed);
        Ok((handle, loader))
    };
    let result = result();
    let (handle, loader) = match result {
        Ok(opened) => opened,
        Err(error) => return finish(Err(error), out, out_cap),
    };
    if !output_span_valid(out, out_cap) {
        return STATUS_BAD_ARGUMENT;
    }
    let envelope = json!({"profile": PROFILE, "status": "ok", "result": {"handle": handle}});
    let bytes = serde_json::to_vec(&envelope).expect("envelope renders to JSON");
    if !write_output(out, out_cap, &bytes) {
        return STATUS_OUT_OF_SPACE;
    }
    lock_table().insert(
        handle,
        Arc::new(Entry {
            loader: Mutex::new(loader),
        }),
    );
    STATUS_OK
}

/// Renders one batch through the open loader: the node-before-link contract,
/// monotonic id allocation across batches of one run and every named refusal of
/// `batch_report` carry over unchanged, because this call runs exactly that code.
/// The response carries the batch's segments (each the `(table, chunk)` pair the
/// transport streams verbatim) plus the library's per-batch report body; the host
/// composes the whole-run report frame the same way `main.rs` does.
#[no_mangle]
pub extern "C" fn loader_guest_batch(
    handle: u64,
    xid_ptr: *const u8,
    xid_len: u32,
    records_ptr: *const u8,
    records_len: u32,
    out: *mut u8,
    out_cap: u32,
) -> i32 {
    let mut rollback = None;
    let mut result = || -> Result<J, AbiError> {
        let entry = lookup(handle)?;
        let xid = read_span(xid_ptr, xid_len, "xid")?;
        let records_text = read_span(records_ptr, records_len, "records")?;
        let records = parse_json(&records_text, "records")?;
        let J::Array(records) = records else {
            return Err(AbiError::request("records span must be one JSON array"));
        };
        let report = {
            // The mutex serializes access to this run's state; the reservation
            // advances live here, exactly as the CLI driver drives it per batch.
            let mut loader = entry.loader.lock().unwrap_or_else(|p| p.into_inner());
            let checkpoint = loader.batch_checkpoint();
            let report = loader
                .batch_report(&xid, &records[..])
                .map_err(AbiError::from_loader)?;
            rollback = Some((entry.clone(), checkpoint));
            report
        };
        let mut segments = Vec::with_capacity(5);
        for (table, chunk) in report.segments() {
            // Chunk bytes are COPY text rendered from UTF-8 strings with control
            // bytes escaped and NUL refused at every gate, so they are always valid
            // UTF-8; the check keeps that invariant honest across the boundary.
            let text = std::str::from_utf8(&chunk)
                .map_err(|e| AbiError::internal(format!("segment chunk is not UTF-8: {e}")))?;
            segments.push(json!({"table": table, "chunk": text}));
        }
        Ok(json!({"segments": segments, "report": report.report()}))
    };
    let status = finish(result(), out, out_cap);
    if status != STATUS_OK {
        if let Some((entry, checkpoint)) = rollback {
            entry
                .loader
                .lock()
                .unwrap_or_else(|p| p.into_inner())
                .rollback_batch(checkpoint);
        }
    }
    status
}

/// Drops one open run. A second close, or any use of a closed handle, refuses
/// `LOADER_ABI_HANDLE` with INVALID_HANDLE; nothing about a refused batch's state
/// leaks, because a refused `batch_report` leaves the run untouched (lib.rs).
#[no_mangle]
pub extern "C" fn loader_guest_close(handle: u64) -> i32 {
    match lookup(handle) {
        Ok(_) => {
            lock_table().remove(&handle);
            STATUS_OK
        }
        Err(error) => error.status,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{decode_frames, encode_report_body, encode_segment_body, Frame, RESOURCE_MEMBERS};

    fn umf_root() -> String {
        // Same resolution as tests/record_path.rs: CI and wheel-payload runs point
        // this at cargo's checkout of the pinned revision; a repo development
        // checkout keeps the sibling fallback.
        std::env::var("TRUSS_BULK_LOADER_UMF_ROOT")
            .unwrap_or_else(|_| format!("{}/../../../umf", env!("CARGO_MANIFEST_DIR")))
    }

    fn source_text() -> String {
        std::fs::read_to_string(format!(
            "{}/tests/fixtures/docs.umf.json",
            env!("CARGO_MANIFEST_DIR")
        ))
        .unwrap()
    }

    /// The five engine resources as the guest open path expects them: the exact
    /// text of each pinned-revision file under its `RESOURCE_MEMBERS` key.
    fn resources_object() -> J {
        let root = umf_root();
        let mut map = serde_json::Map::new();
        for (member, path) in RESOURCE_MEMBERS.iter().zip(ENGINE_RESOURCES.iter()) {
            let text = std::fs::read_to_string(format!("{root}/{path}"))
                .unwrap_or_else(|e| panic!("read pinned resource {path}: {e}"));
            map.insert(member.to_string(), json!(text));
        }
        J::Object(map)
    }

    fn context() -> J {
        json!({
            "rev": 3,
            "timestamp": "2026-02-14 09:00:00.000000+00",
            "bucket_id_base": 500,
            "edge_id_base": 900,
            "umf_marker": {"commit": PINNED_UMF_REV},
            "types": [
                {"type_id": 1, "document_id": "docs", "module": "docs", "element": "Document",
                 "namespace_hex": "0a0b0c",
                 "key": {"key_id": "document-key", "key_num": 1, "prop_ids": [11, 12]},
                 "props": [{"prop_id": 11, "element": "Document-project", "name": "project"},
                           {"prop_id": 12, "element": "Document-id", "name": "id"},
                           {"prop_id": 13, "element": "Document-title", "name": "title"}]},
                {"type_id": 2, "document_id": "docs", "module": "docs", "element": "Link",
                 "namespace_hex": "0d0e0f",
                 "key": {"key_id": "link-key", "key_num": 1, "prop_ids": [21]},
                 "props": [{"prop_id": 21, "element": "Link-id", "name": "id"},
                           {"prop_id": 22, "element": "Link-kind", "name": "kind"}]}
            ],
            "rels": [
                {"rel_type_id": 3, "document_id": "docs", "module": "docs", "element": "links",
                 "assoc": {"module": "docs", "element": "Link"},
                 "source": {"module": "docs", "element": "Document"},
                 "target": {"module": "docs", "element": "Document"}}
            ]
        })
    }

    fn sources() -> J {
        json!({"docs": source_text()})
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

    /// The parity batches: nodes first, then the link resolving both ends against
    /// them — the node-before-link contract one open run must hold across calls.
    fn batches() -> Vec<(&'static str, J)> {
        vec![
            (
                "tx-g2r-a",
                json!([
                    doc(1, "alpha", "A1", None),
                    doc(2, "alpha", "A2", Some("second"))
                ]),
            ),
            (
                "tx-g2r-b",
                json!([link(3, "l1", ["alpha", "A1"], ["alpha", "A2"])]),
            ),
        ]
    }

    /// Runs one open export and returns the status plus the parsed envelope; the
    /// output buffer is zero-padded, so the envelope reads up to the first NUL
    /// exactly as a host reading guest memory would.
    fn call_open(context: &J, resources: &J, sources: &J, cap: u32) -> (i32, J) {
        let ctx = serde_json::to_vec(context).unwrap();
        let res = serde_json::to_vec(resources).unwrap();
        let src = serde_json::to_vec(sources).unwrap();
        let mut buf = vec![0u8; cap.max(1) as usize];
        let status = loader_guest_open(
            ctx.as_ptr(),
            ctx.len() as u32,
            res.as_ptr(),
            res.len() as u32,
            src.as_ptr(),
            src.len() as u32,
            buf.as_mut_ptr(),
            cap,
        );
        let end = buf.iter().position(|b| *b == 0).unwrap_or(buf.len());
        let envelope = if end == 0 {
            J::Null
        } else {
            serde_json::from_slice(&buf[..end]).expect("envelope parses")
        };
        (status, envelope)
    }

    fn call_batch(handle: u64, xid: &str, records: &J, cap: u32) -> (i32, J) {
        let xid_bytes = xid.as_bytes();
        let rec = serde_json::to_vec(records).unwrap();
        let mut buf = vec![0u8; cap.max(1) as usize];
        let status = loader_guest_batch(
            handle,
            xid_bytes.as_ptr(),
            xid_bytes.len() as u32,
            rec.as_ptr(),
            rec.len() as u32,
            buf.as_mut_ptr(),
            cap,
        );
        let end = buf.iter().position(|b| *b == 0).unwrap_or(buf.len());
        let envelope = if end == 0 {
            J::Null
        } else {
            serde_json::from_slice(&buf[..end]).expect("envelope parses")
        };
        (status, envelope)
    }

    /// Rebuilds the framed segment stream from one batch envelope, the way a host
    /// consumer would: each `(table, chunk)` segment behind its big-endian length.
    fn frames_from_envelope(envelope: &J) -> Vec<u8> {
        let result = envelope["result"]
            .as_object()
            .expect("ok envelope carries a result");
        let mut out = Vec::new();
        for segment in result["segments"]
            .as_array()
            .expect("result carries segments")
        {
            let body = encode_segment_body(
                segment["table"].as_str().unwrap(),
                segment["chunk"].as_str().unwrap().as_bytes(),
            );
            out.extend_from_slice(&(body.len() as u32).to_be_bytes());
            out.extend_from_slice(&body);
        }
        out
    }

    #[test]
    fn end_key_cache_holds_end_nodes_only_and_rolls_back_with_them() {
        let sources = HashMap::from([("docs".to_string(), source_text())]);
        let mut loader = RecordLoader::open(&umf_root(), &context(), &sources).unwrap();
        let checkpoint = loader.batch_checkpoint();
        let records = [
            doc(1, "p", "1", None),
            doc(2, "p", "2", None),
            link(3, "l1", ["p", "1"], ["p", "2"]),
        ];
        loader.batch_rows("71700", &records).unwrap();
        // Two documents can be link ends; the link itself cannot.
        assert_eq!(loader.end_keys.len(), 2);
        loader
            .batch_rows("71701", &[doc(4, "p", "4", None), json!({})])
            .unwrap_err();
        assert_eq!(loader.end_keys.len(), 2);
        loader.rollback_batch(checkpoint);
        assert!(loader.end_keys.is_empty());
    }

    #[test]
    fn loader_guest_matches_native_frames() {
        let _serial = serial();
        // Native side: the library API driven exactly as `main.rs` drives it —
        // segment bodies then the report body per batch, over one open run.
        let mut sources_map = HashMap::new();
        sources_map.insert("docs".to_string(), source_text());
        let mut native = RecordLoader::open(&umf_root(), &context(), &sources_map).unwrap();
        let mut native_stream = Vec::new();
        let mut native_reports: Vec<J> = Vec::new();
        let mut total_rows = 0usize;
        let mut table_totals: HashMap<String, (usize, usize)> = HashMap::new();
        let (mut id_high_water, mut key_storage_high_water) = (0i64, 0i64);
        for (xid, records) in batches() {
            let report = native
                .batch_report(&xid, records.as_array().unwrap())
                .unwrap();
            total_rows += report.rows.len();
            id_high_water = id_high_water.max(report.id_high_water);
            key_storage_high_water = key_storage_high_water.max(report.key_storage_high_water);
            for row in &report.rows {
                let totals = table_totals.entry(row.table().to_string()).or_default();
                totals.0 += 1;
                totals.1 += row.copy_line().len();
            }
            for (table, chunk) in report.segments() {
                let body = encode_segment_body(table, &chunk);
                native_stream.extend_from_slice(&(body.len() as u32).to_be_bytes());
                native_stream.extend_from_slice(&body);
            }
            native_reports.push(report.report());
        }
        // The whole-run report frame comes last, composed from the run's totals.
        let tables: serde_json::Map<String, J> = table_totals
            .into_iter()
            .map(|(table, (rows, bytes))| (table, json!({"rows": rows, "bytes": bytes})))
            .collect();
        let whole_report = json!({"rows": total_rows, "id_high_water": id_high_water,
            "key_storage_high_water": key_storage_high_water, "tables": tables,
            "umf_rev": PINNED_UMF_REV, "resource_digests": PINNED_RESOURCE_DIGESTS});
        let body = encode_report_body(&whole_report);
        native_stream.extend_from_slice(&(body.len() as u32).to_be_bytes());
        native_stream.extend_from_slice(&body);

        // Guest side: the same batches through the ABI over one open run, then the
        // same framing rebuilt from the returned segments and report.
        let (status, envelope) = call_open(&context(), &resources_object(), &sources(), 1 << 20);
        assert_eq!(status, STATUS_OK, "{}", envelope);
        let handle = envelope["result"]["handle"].as_u64().unwrap();
        let mut guest_stream = Vec::new();
        let mut guest_reports: Vec<J> = Vec::new();
        for (xid, records) in batches() {
            let (status, envelope) = call_batch(handle, xid, &records, 1 << 22);
            assert_eq!(status, STATUS_OK, "{}", envelope);
            guest_reports.push(envelope["result"]["report"].clone());
            guest_stream.extend_from_slice(&frames_from_envelope(&envelope));
        }
        // The whole-run report frame comes last, composed from the run's totals —
        // exactly how main.rs composes it over an open run.
        let body = encode_report_body(&whole_report);
        guest_stream.extend_from_slice(&(body.len() as u32).to_be_bytes());
        guest_stream.extend_from_slice(&body);
        assert_eq!(loader_guest_close(handle), STATUS_OK);

        // Byte-identical streams and identical decoded frames: the guest reused the
        // native rendering, it did not reimplement it.
        assert_eq!(native_stream, guest_stream);
        assert_eq!(
            decode_frames(&native_stream).unwrap(),
            decode_frames(&guest_stream).unwrap()
        );
        assert_eq!(native_reports, guest_reports);
        assert!(matches!(
            decode_frames(&guest_stream).unwrap().last(),
            Some(Frame::Report(_))
        ));

        // Stable ids cross the boundary: reservations advance monotonically across
        // the two batches of the one open run.
        let (first, second) = (&guest_reports[0], &guest_reports[1]);
        assert!(
            second["id_high_water"].as_i64().unwrap() > first["id_high_water"].as_i64().unwrap()
        );
        assert!(
            second["key_storage_high_water"].as_i64().unwrap()
                >= first["key_storage_high_water"].as_i64().unwrap()
        );
    }

    /// The handle table above is process-wide and cargo test runs this module's
    /// tests as parallel threads by default, so every test here holds this lock
    /// for its duration: one test's live runs must not disturb another test's
    /// checks of table state (the original flake at 820668ac compared the table's
    /// size across a window in which a sibling test held a handle).
    static SERIAL: Mutex<()> = Mutex::new(());

    fn serial() -> std::sync::MutexGuard<'static, ()> {
        SERIAL.lock().unwrap_or_else(|p| p.into_inner())
    }

    /// Asserts no run was retained under any handle allocated in `[from, to)`.
    /// While `serial()` is held, those handles were necessarily drawn by this
    /// thread's own open calls, so checking exactly them names each undelivered
    /// run instead of comparing a total that concurrent tests could move.
    fn assert_not_retained(from: u64, to: u64) {
        let table = lock_table();
        for handle in from..to {
            assert!(
                !table.contains_key(&handle),
                "undelivered open must not retain a run (handle {handle} present)"
            );
        }
    }

    #[test]
    fn loader_guest_resources_required() {
        let _serial = serial();
        let ctx = context();
        let src = sources();

        // A missing member refuses by name before any digest work.
        let mut incomplete = resources_object();
        incomplete.as_object_mut().unwrap().remove("constraints");
        let (status, envelope) = call_open(&ctx, &incomplete, &src, 1 << 20);
        assert_eq!(status, STATUS_ENGINE_ERROR);
        assert_eq!(envelope["code"].as_str(), Some("LOADER_RESOURCES_INVALID"));

        // An unknown member refuses likewise.
        let mut extra = resources_object();
        extra
            .as_object_mut()
            .unwrap()
            .insert("notes".to_string(), json!("x"));
        let (status, envelope) = call_open(&ctx, &extra, &src, 1 << 20);
        assert_eq!(status, STATUS_ENGINE_ERROR);
        assert_eq!(envelope["code"].as_str(), Some("LOADER_RESOURCES_INVALID"));

        // A member that is not the exact file text refuses the digest gate with the
        // existing named token, mapped to DIGEST_MISMATCH like the G1a convention.
        let mut tampered = resources_object();
        let constraints = tampered
            .as_object_mut()
            .unwrap()
            .get_mut("constraints")
            .unwrap()
            .as_str()
            .unwrap()
            .to_string();
        tampered
            .as_object_mut()
            .unwrap()
            .insert("constraints".to_string(), json!(format!("{constraints}\n")));
        let (status, envelope) = call_open(&ctx, &tampered, &src, 1 << 20);
        assert_eq!(status, STATUS_DIGEST_MISMATCH);
        assert_eq!(
            envelope["code"].as_str(),
            Some("LOADER_UMF_RESOURCE_MISMATCH")
        );

        // A skewed installation marker refuses with the existing skew token before
        // any resource work, exactly as the native open does.
        let mut skewed = context();
        skewed["umf_marker"]["commit"] = json!("0000000000000000000000000000000000000000");
        let (status, envelope) = call_open(&skewed, &resources_object(), &src, 1 << 20);
        assert_eq!(status, STATUS_ENGINE_ERROR);
        assert_eq!(envelope["code"].as_str(), Some("LOADER_UMF_SKEW"));

        // Span defects refuse as bad arguments before any work.
        let nul_ctx = vec![b'{', 0, b'}'];
        let res = serde_json::to_vec(&resources_object()).unwrap();
        let src_bytes = serde_json::to_vec(&src).unwrap();
        let mut buf = vec![0u8; 4096];
        let status = loader_guest_open(
            nul_ctx.as_ptr(),
            nul_ctx.len() as u32,
            res.as_ptr(),
            res.len() as u32,
            src_bytes.as_ptr(),
            src_bytes.len() as u32,
            buf.as_mut_ptr(),
            buf.len() as u32,
        );
        assert_eq!(status, STATUS_BAD_ARGUMENT);

        // An output span too small for the receipt refuses OUT_OF_SPACE; a null
        // destination with capacity refuses BAD_ARGUMENT. Neither call may retain a
        // run: each check names the handles these very calls drew rather than the
        // table's size, because sibling tests run against the same process-wide
        // table in parallel threads and hold live handles of their own.
        let marks_before = NEXT_HANDLE.load(Ordering::SeqCst);
        let (status, _) = call_open(&ctx, &resources_object(), &src, 8);
        assert_eq!(status, STATUS_OUT_OF_SPACE);
        let (ctx_bytes, res_bytes, src_bytes) = (
            serde_json::to_vec(&ctx).unwrap(),
            serde_json::to_vec(&resources_object()).unwrap(),
            serde_json::to_vec(&src).unwrap(),
        );
        assert_eq!(
            loader_guest_open(
                ctx_bytes.as_ptr(),
                ctx_bytes.len() as u32,
                res_bytes.as_ptr(),
                res_bytes.len() as u32,
                src_bytes.as_ptr(),
                src_bytes.len() as u32,
                core::ptr::null_mut(),
                16
            ),
            STATUS_BAD_ARGUMENT
        );
        assert_not_retained(marks_before, NEXT_HANDLE.load(Ordering::SeqCst));
        let status = loader_guest_open(
            core::ptr::null(),
            1,
            core::ptr::null(),
            1,
            core::ptr::null(),
            1,
            core::ptr::null_mut(),
            16,
        );
        assert_eq!(status, STATUS_BAD_ARGUMENT);

        // Unknown and closed handles refuse INVALID_HANDLE; a NUL-bearing record
        // keeps its named refusal across the boundary verbatim.
        assert_eq!(loader_guest_close(999_999), STATUS_INVALID_HANDLE);
        let (status, envelope) = call_open(&ctx, &resources_object(), &src, 1 << 20);
        assert_eq!(status, STATUS_OK);
        let handle = envelope["result"]["handle"].as_u64().unwrap();
        let bad_records = json!([{"id": 9, "module": "docs", "element": "Document",
            "values": [{"field": {"module": "docs", "element": "Document-project"}, "state": "present",
                        "value": {"string": "al\u{0}pha"}}]}]);
        let (status, envelope) = call_batch(handle, "tx-g2r-nul", &bad_records, 1 << 20);
        assert_eq!(status, STATUS_ENGINE_ERROR);
        assert_eq!(envelope["code"].as_str(), Some("LOADER_NUL_REFUSED"));
        assert_eq!(loader_guest_close(handle), STATUS_OK);
        assert_eq!(loader_guest_close(handle), STATUS_INVALID_HANDLE);
    }

    #[test]
    fn loader_guest_native_path_unchanged() {
        let _serial = serial();
        // The file-rooted open keeps working exactly as before: same context, same
        // sources, same rendered rows as the guest path over identical inputs.
        let mut sources_map = HashMap::new();
        sources_map.insert("docs".to_string(), source_text());
        let mut native = RecordLoader::open(&umf_root(), &context(), &sources_map).unwrap();
        let (xid, records) = batches().into_iter().next().unwrap();
        let native_rows = native
            .batch_rows(&xid, records.as_array().unwrap())
            .unwrap();
        let expected: Vec<(String, String)> = native_rows
            .iter()
            .map(|row| (row.table().to_string(), row.copy_line()))
            .collect();

        // The guest path over the same inputs renders the same rows byte for byte.
        let (status, envelope) = call_open(&context(), &resources_object(), &sources(), 1 << 20);
        assert_eq!(status, STATUS_OK, "{}", envelope);
        let handle = envelope["result"]["handle"].as_u64().unwrap();
        let (status, envelope) = call_batch(handle, &xid, &records, 1 << 22);
        assert_eq!(status, STATUS_OK, "{}", envelope);
        let chunks: Vec<(String, Vec<u8>)> = envelope["result"]["segments"]
            .as_array()
            .unwrap()
            .iter()
            .map(|segment| {
                let table = segment["table"].as_str().unwrap().to_string();
                (
                    table,
                    segment["chunk"].as_str().unwrap().as_bytes().to_vec(),
                )
            })
            .collect();
        // Re-split the table-grouped segments into lines: every rendered row must
        // retain its within-table order and byte content.
        let guest_lines: Vec<(String, String)> = chunks
            .iter()
            .flat_map(|(table, chunk)| {
                std::str::from_utf8(chunk)
                    .unwrap()
                    .lines()
                    .map(move |line| (table.clone(), line.to_string()))
            })
            .collect();
        let table_order = ["object", "edge", "key_bucket_guard", "object_key_bucket", "graph_copy_item"];
        let expected_lines: Vec<(String, String)> = table_order
            .iter()
            .flat_map(|table| expected.iter().filter(move |(row_table, _)| row_table == table))
            .map(|(table, line)| (table.clone(), line.trim_end_matches('\n').to_string()))
            .collect();
        assert_eq!(expected_lines, guest_lines);
        assert_eq!(loader_guest_close(handle), STATUS_OK);

        // The revisions export names the compiled dependency: the same UMF revision
        // and digests the embedded constants carry, so a host binding checks what
        // actually ran rather than trusting a copied pin.
        let mut buf = vec![0u8; 1 << 16];
        let status = loader_guest_revisions(buf.as_mut_ptr(), buf.len() as u32);
        assert_eq!(status, STATUS_OK);
        let end = buf.iter().position(|b| *b == 0).unwrap_or(buf.len());
        let envelope: J = serde_json::from_slice(&buf[..end]).unwrap();
        assert_eq!(
            envelope["result"]["umfRev"].as_str(),
            Some("554679eb508367c4449ff989718ee335322b27f4")
        );
        assert_eq!(envelope["result"]["abiProfile"].as_str(), Some(PROFILE));
        assert_eq!(envelope["result"]["convention"].as_str(), Some(CONVENTION));
        let digests = envelope["result"]["resourceDigests"].as_array().unwrap();
        assert_eq!(digests.len(), ENGINE_RESOURCES.len());
        let expected = [
            "1bf29368c989485a1f36e723755c4c4114d8212344ca398f6d4acfb69df3d0b2",
            "6ca58a1eedef6d178cd7927d386821ace5db14b297373f9a9af02173cae14d1f",
            "27d354f712afe51238e99b004b25bef53d34b310a7dc9e05271031c82528a3c7",
            "e8d4b4e9a4c053d36cfaec365c3daceff70a7539fb04c13014dd643a5e297d64",
            "21cb8724b6e051a0ba0277486332a4bf03b7af7a07db08845b5dd066b26cda99",
        ];
        for (digest, expected) in digests.iter().zip(expected) {
            assert_eq!(digest.as_str(), Some(expected));
        }
    }

    #[test]
    fn loader_guest_batch_out_of_space_is_retryable() {
        let _serial = serial();
        let (xid, records) = batches().into_iter().next().unwrap();
        let (_, opened) = call_open(&context(), &resources_object(), &sources(), 1 << 20);
        let handle = opened["result"]["handle"].as_u64().unwrap();
        assert_eq!(call_batch(handle, xid, &records, 8).0, STATUS_OUT_OF_SPACE);
        let (status, retry) = call_batch(handle, xid, &records, 1 << 22);
        assert_eq!(status, STATUS_OK, "{}", retry);

        let (_, control_open) = call_open(&context(), &resources_object(), &sources(), 1 << 20);
        let control = control_open["result"]["handle"].as_u64().unwrap();
        let (control_status, expected) = call_batch(control, xid, &records, 1 << 22);
        assert_eq!(control_status, STATUS_OK, "{}", expected);
        assert_eq!(retry, expected);
        assert_eq!(loader_guest_close(handle), STATUS_OK);
        assert_eq!(loader_guest_close(control), STATUS_OK);
    }
}
