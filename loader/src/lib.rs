// SPDX-License-Identifier: MIT OR Apache-2.0
//! Bulk-load slices L2, L3a and L3b: the loader record path. Validates each record
//! with UMF's prepared evaluator (slice U), derives the type's primary key tuple
//! with UMF's native encoder and renders `truss.object`,
//! `truss.key_bucket_guard` and `truss.object_key_bucket` rows for any catalog
//! type, plus the slice L3a feed rows: one `truss.graph_copy_item` text row per
//! record and one `truss.edge` row per link record, with typed link-end
//! resolution from an in-memory node map keyed on each record's native key-tuple
//! bytes, so decimal `1.0` and `1.00`, integer `0` and `-0` are one key.
//!
//! The host owns everything around this path: catalog and stored-document reads
//! with their digest check (slice L1) and the COPY transport (T1/H1). Slice L3b
//! adds the two load gates this crate owes (ADR-014 Part A items 4 and 5): the
//! NUL refusal (`LOADER_NUL_REFUSED`) before any record is evaluated, and the UMF
//! version pin against the installation marker, compared with the dependency
//! revision embedded at build time rather than any runtime checkout
//! (`LOADER_UMF_SKEW`), and the resource digests that prove the engine resources
//! read from `umf_root` belong to that pinned revision (`LOADER_UMF_RESOURCE_MISMATCH`). Namespace
//! bytes arrive through the context from `truss.runtime_graph_copy_key_namespace`;
//! nothing here re-derives them. Rows
//! follow the ApplyBatch/Replace write shape exactly: one object per record, one
//! guard per distinct (namespace, key) pair of the batch and one bucket row per
//! record carrying the `umf-key-tuple-v1:hex:` transport spelling; one copy-item
//! row per record whose text is `{kind:{type,key,values[,source,target],version}}`
//! in jsonb::text shape and one edge row per link in the Replace insert order.
//! Bucket storage row ids and edge ids allocate monotonically across every batch
//! of one load run from the context bases; a refused batch leaves neither the node
//! map nor the id allocation advanced, and `batch_report` returns the rows plus
//! the id high-water marks the driver must reserve against `truss.id_seq` and
//! `truss.key_storage_row_seq` before ordinary writes continue.
//! Node records must reach the loader before links that end at them; ends resolve
//! against keys seen so far and a missing, duplicated or wrong-type end refuses.
//!
//! Context schema (host-built JSON): rev, timestamp, xid-free batch parameter,
//! bucket_id_base, edge_id_base, a `umf_marker` of `{commit}` pinning the UMF
//! revision the release was qualified against, and a types list of `{type_id,
//! document_id, module, element, namespace_hex, key {key_id, key_num, prop_ids},
//! props [{prop_id, element, name}]}` plus a rels list of `{rel_type_id,
//! document_id, module, element, assoc {module, element}, endpoints [{source
//! {module, element}, target {module, element}}]}` (or the legacy single-pair
//! source/target members). Each record is `{"id": int, "module": str, "element":
//! str, "values": [...], "source"?: [carriers], "target"?: [carriers]}` with
//! UMF dataset-value field-state entries; a link record carries its two ends as
//! key-carrier arrays in the endpoint types' primary key order. Carriers render
//! as scalar cells for string, integerToken, decimalToken, boolean and binaryHex;
//! a present JSON null is the explicit null cell. Any other family refuses
//! `LOADER_CELL_FAMILY_UNSUPPORTED` until a later slice adds it; the S1b
//! differential gates full coverage.
use serde_json::{json, Map, Value as J};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use umf_core::{
    core_key_tuple::PreparedCoreKeyTuples,
    engine::{Capabilities, Engine, ResourceSet, SemanticContext},
    error::Diagnostic,
    record_values::PreparedCoreRecordValues,
    registry::Registry,
    serialization::{read_json_value, Format},
    Context, Utf16, Value,
};

// G2r: the wazero-compatible guest ABI over this record path. Compiles under the
// explicit `go-guest` feature (release cdylib) and under `cfg(test)` so the crate's
// own suite exercises the ABI without a special flag; ordinary builds never see it.
#[cfg(any(feature = "go-guest", test))]
mod wasm;

/// No extension packages are loaded, so no extension validation is owed.
pub struct NoCaps;
impl Capabilities for NoCaps {
    fn validate_extension(
        &mut self,
        _: u64,
        _: &Value,
        _: &SemanticContext,
    ) -> Result<Vec<Diagnostic>, Utf16> {
        Ok(vec![])
    }
}

/// A named refusal (ADR-014): the reason is a stable token, the detail explains it.
#[derive(Debug)]
pub struct LoaderError {
    pub reason: &'static str,
    pub detail: String,
}
fn refuse(reason: &'static str, detail: impl Into<String>) -> LoaderError {
    LoaderError {
        reason,
        detail: detail.into(),
    }
}
impl std::fmt::Display for LoaderError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.reason, self.detail)
    }
}
impl std::error::Error for LoaderError {}

/// One rendered COPY text line, tagged with its destination table. The tag is the
/// bare table name the transport's `LOAD_COLUMNS` keys expect (`object`,
/// `key_bucket_guard`, `object_key_bucket`, `graph_copy_item`, `edge`); the driver
/// qualifies the schema when it builds the `COPY truss.<table>` statement.
#[derive(Debug, Clone, PartialEq)]
pub enum Row {
    Object(String),
    Guard(String),
    Bucket(String),
    Item(String),
    Edge(String),
}
impl Row {
    pub fn table(&self) -> &'static str {
        match self {
            Row::Object(_) => "object",
            Row::Guard(_) => "key_bucket_guard",
            Row::Bucket(_) => "object_key_bucket",
            Row::Item(_) => "graph_copy_item",
            Row::Edge(_) => "edge",
        }
    }
    pub fn copy_text(&self) -> &str {
        match self {
            Row::Object(t) | Row::Guard(t) | Row::Bucket(t) | Row::Item(t) | Row::Edge(t) => t,
        }
    }
    /// The row as one COPY-text line: the rendered cells plus the LF terminator.
    /// The transport streams chunks verbatim and counts rows by their newlines, so
    /// every delivered line must end with LF (slice T1/H1).
    pub fn copy_line(&self) -> String {
        format!("{}\n", self.copy_text())
    }
}

/// Frame tags of the loader's stdout framing (see `loader/README.md`).
pub const FRAME_SEGMENT: u8 = b'S';
pub const FRAME_REPORT: u8 = b'R';

/// One frame: a COPY segment carrying `(table, chunk)` bytes, or the final JSON
/// report. Segment chunks are COPY text with no NUL (the loader refuses NUL at
/// every gate); the report frame always closes the stream.
#[derive(Debug, Clone, PartialEq)]
pub enum Frame {
    Segment { table: String, chunk: Vec<u8> },
    Report(J),
}

/// Encode one segment frame: `S`, a 1-byte table-name length, the name, then the
/// chunk bytes; the caller prepends the 4-byte big-endian total body length.
pub fn encode_segment_body(table: &str, chunk: &[u8]) -> Vec<u8> {
    let mut body = Vec::with_capacity(2 + table.len() + chunk.len());
    body.push(FRAME_SEGMENT);
    body.push(table.len() as u8);
    body.extend_from_slice(table.as_bytes());
    body.extend_from_slice(chunk);
    body
}

/// Encode one report frame: `R` then the report JSON terminated by LF.
pub fn encode_report_body(report: &J) -> Vec<u8> {
    let mut body = serde_json::to_vec(report).expect("report renders to JSON");
    body.push(b'\n');
    let mut out = Vec::with_capacity(body.len() + 1);
    out.push(FRAME_REPORT);
    out.extend_from_slice(&body);
    out
}

/// Parse a framed stdout stream: repeat `[u32 BE body length][body]` until EOF.
/// A truncated frame, a bad tag, a NUL-bearing chunk or a missing final report is
/// a named refusal, never a panic.
pub fn decode_frames(stream: &[u8]) -> Result<Vec<Frame>, LoaderError> {
    let bad = |d: String| refuse("LOADER_FRAME_INVALID", d);
    let mut frames = Vec::new();
    let mut rest = stream;
    let mut saw_report = false;
    while !rest.is_empty() {
        if rest.len() < 4 {
            return Err(bad(format!(
                "truncated frame header: {} trailing bytes",
                rest.len()
            )));
        }
        let len = u32::from_be_bytes(rest[..4].try_into().unwrap()) as usize;
        rest = &rest[4..];
        if rest.len() < len {
            return Err(bad(format!(
                "truncated frame body: declared {len}, {} present",
                rest.len()
            )));
        }
        let (body, tail) = rest.split_at(len);
        rest = tail;
        let (tag, payload) = body
            .split_first()
            .ok_or_else(|| bad("empty frame body".into()))?;
        match *tag {
            FRAME_SEGMENT => {
                if payload.len() < 1 {
                    return Err(bad("segment frame without a table-name length".into()));
                }
                let name_len = payload[0] as usize;
                if payload.len() < 1 + name_len {
                    return Err(bad("segment frame shorter than its table name".into()));
                }
                let table = std::str::from_utf8(&payload[1..1 + name_len])
                    .map_err(|e| bad(format!("segment table name is not UTF-8: {e}")))?;
                let chunk = &payload[1 + name_len..];
                if chunk.contains(&0) {
                    return Err(bad("segment chunk carries NUL".into()));
                }
                frames.push(Frame::Segment {
                    table: table.to_string(),
                    chunk: chunk.to_vec(),
                });
            }
            FRAME_REPORT => {
                if saw_report {
                    return Err(bad("two report frames".into()));
                }
                let text = std::str::from_utf8(payload)
                    .map_err(|e| bad(format!("report frame is not UTF-8: {e}")))?;
                let report: J = serde_json::from_str(text.trim_end())
                    .map_err(|e| bad(format!("report frame is not JSON: {e}")))?;
                if !text.ends_with('\n') {
                    return Err(bad("report frame is not LF-terminated".into()));
                }
                saw_report = true;
                frames.push(Frame::Report(report));
            }
            other => return Err(bad(format!("unknown frame tag {:#x}", other))),
        }
    }
    if !saw_report {
        return Err(bad("stream ended without a report frame".into()));
    }
    Ok(frames)
}

/// The umf-core git revision this build compiled against, embedded from Cargo.toml
/// by build.rs. Slice L3b (ADR-014 Part A item 4) compares the installation marker
/// with this pin: the crate links that revision no matter which sibling checkout
/// sits on disk, so a runtime HEAD would qualify the wrong dependency.
pub const PINNED_UMF_REV: &str = env!("TRUSS_LOADER_UMF_PINNED_REV");

/// The five engine resources `core_engine` reads from `umf_root`, in `ResourceSet::new`
/// order. Their SHA-256 digests at the pinned revision are embedded concatenated
/// (64 hex characters each, in this order) by build.rs, which digests cargo's own git
/// checkout of the pinned revision.
pub const ENGINE_RESOURCES: [&str; 5] = [
    "spec/core/schema.json",
    "spec/core/semantic-type-reference.schema.json",
    "spec/core/extension-package.schema.json",
    "spec/metamodel/generated/core-constraints.json",
    "spec/metamodel/generated/domain-policy.json",
];

/// Concatenated per-resource SHA-256 digests (hex) of the pinned revision's spec
/// resources, embedded at build time. Runtime reads of `umf_root` must match them.
pub const PINNED_RESOURCE_DIGESTS: &str = env!("TRUSS_LOADER_UMF_RESOURCE_DIGESTS");

/// One batch's rendered rows plus the sequence reservations they consume, so the
/// host can advance `truss.id_seq` past `id_high_water` and
/// `truss.key_storage_row_seq` past `key_storage_high_water` before ordinary
/// writes draw from either sequence. Both marks are high-water ids over the whole
/// load run, never per batch; 0 means nothing stored yet.
#[derive(Debug, Clone)]
pub struct LoadReport {
    pub rows: Vec<Row>,
    /// Highest stored id from the `truss.id_seq` domain (object record ids and
    /// edge ids share that sequence).
    pub id_high_water: i64,
    /// Highest stored `truss.object_key_bucket.storage_row_id`.
    pub key_storage_high_water: i64,
}

impl LoadReport {
    /// Group rendered rows into one COPY chunk per table in the fixed transport
    /// order. Rows stay in record order within each table; table groups let hosts
    /// start COPY before later batches have finished rendering.
    pub fn segments(&self) -> Vec<(&'static str, Vec<u8>)> {
        const TABLES: [&str; 5] = ["object", "edge", "key_bucket_guard", "object_key_bucket", "graph_copy_item"];
        let mut chunks: [Vec<u8>; 5] = std::array::from_fn(|_| Vec::new());
        for row in &self.rows {
            let index = match row.table() {
                "object" => 0,
                "edge" => 1,
                "key_bucket_guard" => 2,
                "object_key_bucket" => 3,
                "graph_copy_item" => 4,
                _ => unreachable!("loader rows use only the five COPY tables"),
            };
            chunks[index].extend_from_slice(row.copy_text().as_bytes());
            chunks[index].push(b'\n');
        }
        TABLES.into_iter().zip(chunks).filter(|(_, chunk)| !chunk.is_empty()).collect()
    }

    /// The JSON report body the framing closes its stream with: per-table row counts
    /// plus the two sequence high-water marks the driver reserves against.
    pub fn report(&self) -> J {
        let mut counts: HashMap<&'static str, i64> = HashMap::new();
        for row in &self.rows {
            *counts.entry(row.table()).or_default() += 1;
        }
        let mut tables = Map::new();
        for (table, count) in counts {
            tables.insert(table.to_string(), json!(count));
        }
        json!({"rows": self.rows.len(), "id_high_water": self.id_high_water,
               "key_storage_high_water": self.key_storage_high_water, "tables": tables})
    }
}

/// Parse UMF JSON text; a malformed source is a named refusal, never a panic.
pub fn parse(text: &str) -> Result<Value, LoaderError> {
    // UTF-16 never has more units than UTF-8 has bytes: one allocation, no regrowth.
    let mut units = Vec::with_capacity(text.len());
    units.extend(text.encode_utf16());
    read_json_value(
        &units,
        Format::Json,
        &mut Context::ordinary(),
    )
    .map_err(|e| {
        refuse(
            "LOADER_SOURCE_REFUSED",
            format!("{} {}", e.code, e.message.to_utf8().unwrap_or_default()),
        )
    })
}

/// Build the core engine from a UMF checkout root (the sibling `umf` repo). Every
/// resource is digest-checked against the pinned revision's digest embedded at build
/// time, so a dirty or different tree that happens to carry a matching installation
/// marker refuses with `LOADER_UMF_RESOURCE_MISMATCH` instead of evaluating records
/// against other resources (review P1, /tmp/truss-loader-review-2.md).
pub fn core_engine(umf_root: &str) -> Result<Engine, LoaderError> {
    let mismatch = |p: &str, actual: &str, expected: &str| {
        refuse(
            "LOADER_UMF_RESOURCE_MISMATCH",
            format!(
                "{p}: sha256 {actual} is not the pinned revision {PINNED_UMF_REV}'s {expected}; \
                 the resources under {umf_root} do not belong to the compiled dependency"
            ),
        )
    };
    let read = |i: usize| -> Result<Value, LoaderError> {
        let p = ENGINE_RESOURCES[i];
        let expected = PINNED_RESOURCE_DIGESTS
            .get(i * 64..(i + 1) * 64)
            .ok_or_else(|| {
                refuse(
                    "LOADER_CONTEXT_INVALID",
                    "build.rs embedded no complete resource digest set",
                )
            })?;
        let bytes = std::fs::read(format!("{umf_root}/{p}"))
            .map_err(|e| refuse("LOADER_CONTEXT_INVALID", format!("read {p}: {e}")))?;
        let actual = sha(&bytes);
        if actual != expected {
            return Err(mismatch(p, &actual, expected));
        }
        let text = std::str::from_utf8(&bytes)
            .map_err(|e| refuse("LOADER_CONTEXT_INVALID", format!("{p} is not UTF-8: {e}")))?;
        parse(text)
    };
    Engine::new(
        ResourceSet::new(read(0)?, read(1)?, read(2)?, read(3)?, read(4)?),
        &mut Context::ordinary(),
    )
    .map_err(|e| {
        refuse(
            "LOADER_CONTEXT_INVALID",
            format!(
                "engine: {} {}",
                e.code,
                e.message.to_utf8().unwrap_or_default()
            ),
        )
    })
}

/// Slice L3b (ADR-014 Part A item 5): UMF accepts U+0000 inside strings but
/// PostgreSQL cannot store it in jsonb or COPY text, so the loader refuses any input
/// carrying a NUL before doing any work. Recurses through arrays and objects; object
/// keys carry NUL too.
fn ensure_no_nul(value: &J, at: &str) -> Result<(), LoaderError> {
    match value {
        J::String(s) => {
            if s.contains('\u{0}') {
                return Err(refuse(
                    "LOADER_NUL_REFUSED",
                    format!("{at}: string contains U+0000"),
                ));
            }
        }
        J::Array(items) => {
            for (i, item) in items.iter().enumerate() {
                ensure_no_nul(item, &format!("{at}[{i}]"))?;
            }
        }
        J::Object(map) => {
            for (key, v) in map {
                if key.contains('\u{0}') {
                    return Err(refuse(
                        "LOADER_NUL_REFUSED",
                        format!("{at}: object key contains U+0000"),
                    ));
                }
                ensure_no_nul(v, &format!("{at}.{key}"))?;
            }
        }
        _ => {}
    }
    Ok(())
}

/// Validate the transaction id and scan a logical batch before rendering any of it.
pub fn validate_batch_input(xid: &str, records: &[J]) -> Result<(), LoaderError> {
    if xid.is_empty() {
        return Err(refuse("LOADER_CONTEXT_INVALID", "xid must be non-empty text"));
    }
    // UMF accepts NUL in strings, but PostgreSQL cannot store it in jsonb or COPY text.
    if xid.contains('\u{0}') {
        return Err(refuse("LOADER_NUL_REFUSED", "xid contains U+0000"));
    }
    for (index, record) in records.iter().enumerate() {
        ensure_no_nul(record, &format!("record {index}"))?;
    }
    Ok(())
}

fn hex(b: &[u8]) -> String {
    const DIGITS: &[u8; 16] = b"0123456789abcdef";
    let mut output = String::with_capacity(b.len() * 2);
    for &byte in b {
        output.push(char::from(DIGITS[usize::from(byte >> 4)]));
        output.push(char::from(DIGITS[usize::from(byte & 0x0f)]));
    }
    output
}
fn unhex(s: &str) -> Option<Vec<u8>> {
    if s.len() % 2 != 0 {
        return None;
    }
    (0..s.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&s[i..i + 2], 16).ok())
        .collect()
}
fn sha(b: &[u8]) -> String {
    hex(&Sha256::digest(b))
}
/// The end-key cache key: the record type by name, never by catalog id, and the
/// exact carriers.
fn end_key(ty: &(String, String), carriers: &[J]) -> String {
    serde_json::to_string(&(ty, carriers)).expect("carriers render to JSON")
}
const B64: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
fn b64(data: &[u8]) -> String {
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for c in data.chunks(3) {
        let n = ((c[0] as u32) << 16)
            | ((c.get(1).copied().unwrap_or(0) as u32) << 8)
            | c.get(2).copied().unwrap_or(0) as u32;
        out.push(B64[((n >> 18) & 63) as usize] as char);
        out.push(B64[((n >> 12) & 63) as usize] as char);
        if c.len() > 1 {
            out.push(B64[((n >> 6) & 63) as usize] as char);
        }
        if c.len() > 2 {
            out.push(B64[(n & 63) as usize] as char);
        }
        match c.len() {
            1 => out += "==",
            2 => out += "=",
            _ => {}
        }
    }
    out
}

/// PostgreSQL jsonb::text: object keys ordered by (length, bytes), ", " and ": ".
fn jb(v: &J) -> String {
    match v {
        J::Object(m) => {
            let mut k: Vec<_> = m.iter().collect();
            k.sort_by(|a, b| (a.0.len(), a.0.as_bytes()).cmp(&(b.0.len(), b.0.as_bytes())));
            format!(
                "{{{}}}",
                k.iter()
                    .map(|(k, v)| format!("{}: {}", serde_json::to_string(k).unwrap(), jb(v)))
                    .collect::<Vec<_>>()
                    .join(", ")
            )
        }
        J::Array(a) => format!("[{}]", a.iter().map(jb).collect::<Vec<_>>().join(", ")),
        o => serde_json::to_string(o).unwrap(),
    }
}

/// PostgreSQL COPY text escaping: the short sequences plus octal for every other
/// control character, so no byte ever changes meaning on the way in.
fn esc(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for ch in s.chars() {
        match ch {
            '\\' => out += "\\\\",
            '\t' => out += "\\t",
            '\n' => out += "\\n",
            '\r' => out += "\\r",
            '\u{8}' => out += "\\b",
            '\u{c}' => out += "\\f",
            '\u{b}' => out += "\\v",
            c if (c as u32) < 0x20 => out += &format!("\\{:03o}", c as u32),
            c => out.push(c),
        }
    }
    out
}

#[derive(Clone)]
struct KeyDef {
    key_id: String,
    key_num: i64,
    prop_ids: Vec<i64>,
}
#[derive(Clone)]
struct TypeDef {
    type_id: i64,
    document_id: String,
    module: String,
    element: String,
    ns: Vec<u8>,
    key: KeyDef,
    by_element: HashMap<String, i64>,
    names: HashMap<i64, String>,
}
/// One catalog relationship (slice L3a): an association record type whose admitted
/// `rel_endpoint` pairs each link a source and a target type. The link path picks the
/// pair by resolving both ends against the node map; ends never resolve against ids
/// the loader invents.
#[derive(Clone)]
struct RelDef {
    rel_type_id: i64,
    document_id: String,
    module: String,
    element: String,
    /// Admitted (source, target) endpoint type pairs, in catalog order.
    pairs: Vec<((String, String), (String, String))>,
}
/// One resolved node end: its stored id, catalog type and the stored key cell
/// spelling every rendered view of that end reports (CONTRACT-016).
#[derive(Clone)]
struct NodeEnd {
    id: i64,
    ty: (String, String),
    key_cells: Vec<J>,
}
/// What one rendered record still owes the link path: its id, derived key hex,
/// canonical key cells and named non-key values for the item text.
struct KeyedRecord {
    id: i64,
    key_hex: String,
    key_carriers: Vec<J>,
    key_cells: Vec<J>,
    named: Map<String, J>,
}
struct DocPrep {
    values: PreparedCoreRecordValues,
    keys: PreparedCoreKeyTuples,
}

/// The record path over one prepared catalog. Open once per load thread; feed
/// records as batches and hand the rows to the COPY transport (T1/H1).
pub struct RecordLoader {
    engine: Engine,
    registry: Registry,
    rev: i64,
    timestamp: String,
    /// Bucket storage row ids and edge ids allocate monotonically across every
    /// batch of one load run, starting at the context bases; a refused batch
    /// leaves them untouched.
    next_bucket_id: i64,
    next_edge_id: i64,
    /// Highest stored id from each sequence domain this run has reserved: object
    /// record ids and edge ids draw from `truss.id_seq`, bucket storage row ids
    /// from `truss.key_storage_row_seq`. The host advances both sequences past
    /// these marks before ordinary writes continue.
    id_high_water: i64,
    key_storage_high_water: i64,
    profile: Vec<u8>,
    types: HashMap<(String, String), TypeDef>,
    /// Association record types this loader resolves link records against.
    rels_by_assoc: HashMap<(String, String), RelDef>,
    docs: HashMap<String, DocPrep>,
    /// Native key-tuple bytes (the UMF encoder hex) to every node seen so far,
    /// across batches. Key equality follows ApplyBatch and CONTRACT-016: the two
    /// spellings `1.0` and `1.00`, or `0` and `-0`, derive the same bytes and so are
    /// one key, whatever cells the ends render. A key claimed more than once stays in
    /// the map; an end resolving to more than one candidate refuses instead of guessing
    /// which object it means.
    nodes: HashMap<String, Vec<NodeEnd>>,
    /// Record types some relationship admits as an end.
    end_types: HashSet<(String, String)>,
    /// Key-tuple hex already derived for a loaded node of an end type, by
    /// [`end_key`], so a link end spelled like its node is not encoded again.
    /// Another spelling misses and goes through the encoder. At most one entry per
    /// such node; it commits and rolls back with `nodes`.
    end_keys: HashMap<String, String>,
}

/// State changed by one successful batch, retained briefly by the guest until
/// its bounded ABI response has been delivered.
#[cfg(any(feature = "go-guest", test))]
pub(crate) struct BatchCheckpoint {
    next_bucket_id: i64,
    next_edge_id: i64,
    id_high_water: i64,
    key_storage_high_water: i64,
    nodes: HashMap<String, Vec<NodeEnd>>,
    end_keys: HashMap<String, String>,
}

/// The five engine resources' member names on the guest open path, in
/// `ENGINE_RESOURCES` order. They name the same payloads the truss Python
/// resource set and the G1a prepared guest carry, so one host binding names
/// both guests' resources alike.
pub const RESOURCE_MEMBERS: [&str; 5] = [
    "coreSchema",
    "referenceSchema",
    "packageSchema",
    "constraints",
    "domainPolicy",
];

/// Pull the five engine-resource texts out of a guest `resources` object: exactly
/// the five `RESOURCE_MEMBERS`, each the exact text of the pinned revision's file
/// at the matching `ENGINE_RESOURCES` path. Anything else is a named refusal;
/// the digest gate then proves the texts belong to the compiled dependency.
fn resource_texts(resources: &J) -> Result<[&str; 5], LoaderError> {
    let bad = |d: String| refuse("LOADER_RESOURCES_INVALID", d);
    let J::Object(map) = resources else {
        return Err(bad("resources must be one JSON object".into()));
    };
    if map.len() != RESOURCE_MEMBERS.len() {
        return Err(bad(format!(
            "resources must carry exactly the {} members {}, found {}",
            RESOURCE_MEMBERS.len(),
            RESOURCE_MEMBERS.join(", "),
            map.len()
        )));
    }
    let mut texts = [""; 5];
    for (i, name) in RESOURCE_MEMBERS.iter().enumerate() {
        let value = map
            .get(*name)
            .ok_or_else(|| bad(format!("resources missing member {name}")))?;
        texts[i] = value.as_str().ok_or_else(|| {
            bad(format!(
                "resources member {name} must be the exact text of {}",
                ENGINE_RESOURCES[i]
            ))
        })?;
    }
    for key in map.keys() {
        if !RESOURCE_MEMBERS.contains(&key.as_str()) {
            return Err(bad(format!("resources carries unknown member {key}")));
        }
    }
    Ok(texts)
}

/// Build the core engine from caller-supplied resource texts (G2r guest open).
/// Every text is SHA-256 checked against the pinned revision's embedded digest
/// before it parses, exactly as `core_engine` checks the bytes it reads from
/// disk, so the in-memory path keeps the same `LOADER_UMF_RESOURCE_MISMATCH`
/// gate while the native file path stays untouched.
pub fn core_engine_from_texts(texts: [&str; 5]) -> Result<Engine, LoaderError> {
    let mismatch = |member: &str, actual: &str, expected: &str| {
        refuse(
            "LOADER_UMF_RESOURCE_MISMATCH",
            format!(
                "{member}: sha256 {actual} is not the pinned revision {PINNED_UMF_REV}'s {expected}; \
                 the supplied resources do not belong to the compiled dependency"
            ),
        )
    };
    let read = |i: usize| -> Result<Value, LoaderError> {
        let expected = PINNED_RESOURCE_DIGESTS
            .get(i * 64..(i + 1) * 64)
            .ok_or_else(|| {
                refuse(
                    "LOADER_CONTEXT_INVALID",
                    "build.rs embedded no complete resource digest set",
                )
            })?;
        let text = texts[i];
        let actual = sha(text.as_bytes());
        if actual != expected {
            return Err(mismatch(RESOURCE_MEMBERS[i], &actual, expected));
        }
        parse(text)
    };
    Engine::new(
        ResourceSet::new(read(0)?, read(1)?, read(2)?, read(3)?, read(4)?),
        &mut Context::ordinary(),
    )
    .map_err(|e| {
        refuse(
            "LOADER_CONTEXT_INVALID",
            format!(
                "engine: {} {}",
                e.code,
                e.message.to_utf8().unwrap_or_default()
            ),
        )
    })
}

/// Where `RecordLoader::open`'s engine resources come from: the native path
/// digests files read from a UMF checkout root; the G2r guest path takes the
/// exact resource texts the host supplies at open and digest-checks them the
/// same way in memory (`open_with_resources`).
enum ResourceSource<'a> {
    Root(&'a str),
    Texts([&'a str; 5]),
}

impl RecordLoader {
    #[cfg(any(feature = "go-guest", test))]
    pub(crate) fn batch_checkpoint(&self) -> BatchCheckpoint {
        BatchCheckpoint {
            next_bucket_id: self.next_bucket_id,
            next_edge_id: self.next_edge_id,
            id_high_water: self.id_high_water,
            key_storage_high_water: self.key_storage_high_water,
            nodes: self.nodes.clone(),
            end_keys: self.end_keys.clone(),
        }
    }

    #[cfg(any(feature = "go-guest", test))]
    pub(crate) fn rollback_batch(&mut self, checkpoint: BatchCheckpoint) {
        self.next_bucket_id = checkpoint.next_bucket_id;
        self.next_edge_id = checkpoint.next_edge_id;
        self.id_high_water = checkpoint.id_high_water;
        self.key_storage_high_water = checkpoint.key_storage_high_water;
        self.nodes = checkpoint.nodes;
        self.end_keys = checkpoint.end_keys;
    }

    /// `sources` maps each context `document_id` to its stored UMF document text
    /// (already digest-checked by the host, slice L1). Every document is prepared
    /// once here; records then cost one evaluation and one key encoding each.
    pub fn open(
        umf_root: &str,
        context: &J,
        sources: &HashMap<String, String>,
    ) -> Result<Self, LoaderError> {
        Self::open_with(ResourceSource::Root(umf_root), context, sources)
    }

    /// G2r in-memory open for guest hosts: `resources` carries the five engine
    /// resources as the exact text of each pinned-revision file, keyed by
    /// `RESOURCE_MEMBERS`. Each text is digest-checked against the digests
    /// embedded at build time before the engine builds, so the gate is the same
    /// `LOADER_UMF_RESOURCE_MISMATCH` the file path owes; everything after the
    /// engine build — context validation, prepared documents, relationships — is
    /// the code path `open` runs unchanged.
    pub fn open_with_resources(
        resources: &J,
        context: &J,
        sources: &HashMap<String, String>,
    ) -> Result<Self, LoaderError> {
        let texts = resource_texts(resources)?;
        Self::open_with(ResourceSource::Texts(texts), context, sources)
    }

    fn open_with(
        source: ResourceSource<'_>,
        context: &J,
        sources: &HashMap<String, String>,
    ) -> Result<Self, LoaderError> {
        let bad = |d: String| refuse("LOADER_CONTEXT_INVALID", d);
        // Slice L3b gate two first (ADR-014 Part A item 5): context strings reach
        // rendered data (timestamps, type names, namespace bytes' hex), so a NUL
        // anywhere in the context refuses before any work happens.
        ensure_no_nul(context, "context")?;
        // Slice L3b gate one (ADR-014 Part A item 4): the installation marker
        // records the UMF commit this release was qualified against; compare it with
        // the revision embedded at build time, which is what this crate actually
        // compiled. A runtime checkout HEAD would qualify the wrong dependency, so
        // it is never consulted; a mismatch refuses with LOADER_UMF_SKEW.
        let marker = context
            .get("umf_marker")
            .ok_or_else(|| bad("umf_marker must be present".into()))?;
        let pinned = marker
            .get("commit")
            .and_then(J::as_str)
            .ok_or_else(|| bad("umf_marker.commit must be a string".into()))?
            .to_string();
        if pinned != PINNED_UMF_REV {
            return Err(refuse(
                "LOADER_UMF_SKEW",
                format!("compiled UMF {PINNED_UMF_REV}, installation marker pins {pinned}"),
            ));
        }
        let rev = context
            .get("rev")
            .and_then(J::as_i64)
            .ok_or_else(|| bad("rev must be an integer".into()))?;
        let timestamp = context
            .get("timestamp")
            .and_then(J::as_str)
            .filter(|s| !s.is_empty())
            .ok_or_else(|| bad("timestamp must be a non-empty timestamptz text".into()))?
            .to_string();
        let bucket_base = context
            .get("bucket_id_base")
            .and_then(J::as_i64)
            .filter(|b| *b >= 1)
            .ok_or_else(|| bad("bucket_id_base must be at least 1".into()))?;
        let edge_base = context
            .get("edge_id_base")
            .and_then(J::as_i64)
            .filter(|b| *b >= 1)
            .ok_or_else(|| bad("edge_id_base must be at least 1".into()))?;
        let types = context
            .get("types")
            .and_then(J::as_array)
            .ok_or_else(|| bad("types must be an array".into()))?;
        let engine = match source {
            ResourceSource::Root(root) => core_engine(root)?,
            ResourceSource::Texts(texts) => core_engine_from_texts(texts)?,
        };
        let registry = Registry::new();
        let mut caps = NoCaps;
        let mut prepared_docs: HashMap<String, DocPrep> = HashMap::new();
        let mut seen_docs: HashSet<String> = HashSet::new();
        let mut by_type: HashMap<(String, String), TypeDef> = HashMap::new();
        for t in types {
            let type_id = t
                .get("type_id")
                .and_then(J::as_i64)
                .ok_or_else(|| bad("type_id must be an integer".into()))?;
            let document_id = t
                .get("document_id")
                .and_then(J::as_str)
                .ok_or_else(|| bad("document_id must be a string".into()))?;
            let module = t
                .get("module")
                .and_then(J::as_str)
                .ok_or_else(|| bad("module must be a string".into()))?;
            let element = t
                .get("element")
                .and_then(J::as_str)
                .ok_or_else(|| bad("element must be a string".into()))?;
            let ns = t
                .get("namespace_hex")
                .and_then(J::as_str)
                .and_then(unhex)
                .filter(|b| !b.is_empty())
                .ok_or_else(|| bad("namespace_hex must be non-empty even-length hex".into()))?;
            let key = t
                .get("key")
                .ok_or_else(|| bad("type missing key".to_string()))?;
            let key_id = key
                .get("key_id")
                .and_then(J::as_str)
                .ok_or_else(|| bad("key_id must be a string".into()))?;
            let key_num = key
                .get("key_num")
                .and_then(J::as_i64)
                .ok_or_else(|| bad("key_num must be an integer".into()))?;
            let prop_ids = key
                .get("prop_ids")
                .and_then(J::as_array)
                .ok_or_else(|| bad("key prop_ids must be an array".into()))?;
            let prop_ids = prop_ids
                .iter()
                .map(|p| {
                    p.as_i64()
                        .ok_or_else(|| bad("key prop ids must be integers".into()))
                })
                .collect::<Result<Vec<_>, _>>()?;
            if prop_ids.is_empty() || prop_ids.iter().any(|p| *p < 1) {
                return Err(bad(
                    "key prop_ids must be non-empty positive integers".into()
                ));
            }
            let props = t
                .get("props")
                .and_then(J::as_array)
                .ok_or_else(|| bad("props must be an array".to_string()))?;
            let mut by_element = HashMap::new();
            let mut by_prop = HashMap::new();
            let mut names: HashMap<i64, String> = HashMap::new();
            for p in props {
                let prop_id = p
                    .get("prop_id")
                    .and_then(J::as_i64)
                    .ok_or_else(|| bad("prop_id must be an integer".into()))?;
                let p_element = p
                    .get("element")
                    .and_then(J::as_str)
                    .ok_or_else(|| bad("prop element must be a string".into()))?;
                let p_name = p
                    .get("name")
                    .and_then(J::as_str)
                    .ok_or_else(|| bad("prop name must be a string".into()))?;
                if by_element.insert(p_element.to_string(), prop_id).is_some()
                    || by_prop.insert(prop_id, p_element.to_string()).is_some()
                    || names.insert(prop_id, p_name.to_string()).is_some()
                {
                    return Err(bad("duplicate prop id, element or name".into()));
                }
            }
            if prop_ids.iter().any(|p| !by_prop.contains_key(p)) {
                return Err(bad("key prop ids must name declared properties".into()));
            }
            if by_type
                .insert(
                    (module.to_string(), element.to_string()),
                    TypeDef {
                        type_id,
                        document_id: document_id.to_string(),
                        module: module.to_string(),
                        element: element.to_string(),
                        ns,
                        key: KeyDef {
                            key_id: key_id.to_string(),
                            key_num,
                            prop_ids,
                        },
                        by_element,
                        names,
                    },
                )
                .is_some()
            {
                return Err(bad(format!("duplicate type {module}.{element}")));
            }
            if !seen_docs.contains(document_id) {
                seen_docs.insert(document_id.to_string());
                let text = sources
                    .get(document_id)
                    .ok_or_else(|| bad(format!("no stored document supplied for {document_id}")))?;
                // Stored documents feed the evaluator and key encoding whose results
                // render into COPY rows, so they get the same NUL gate as records.
                if text.contains('\u{0}') {
                    return Err(refuse(
                        "LOADER_NUL_REFUSED",
                        format!("stored document {document_id} contains U+0000"),
                    ));
                }
                let src = parse(text)?;
                let ctx = &mut Context::ordinary();
                let values =
                    PreparedCoreRecordValues::prepare(&engine, src.clone(), ctx).map_err(|e| {
                        refuse(
                            "LOADER_SOURCE_REFUSED",
                            format!(
                                "{document_id}: {} {}",
                                e.code,
                                e.message.to_utf8().unwrap_or_default()
                            ),
                        )
                    })?;
                let keys = umf_core::core_key_tuple::prepare_core_key_tuples(
                    &src,
                    &engine,
                    &registry,
                    &mut caps,
                    &mut Context::ordinary(),
                )
                .map_err(|e| {
                    refuse(
                        "LOADER_SOURCE_REFUSED",
                        format!(
                            "{document_id}: {} {}",
                            e.code,
                            e.message.to_utf8().unwrap_or_default()
                        ),
                    )
                })?;
                prepared_docs.insert(document_id.to_string(), DocPrep { values, keys });
            }
        }
        let mut rels_by_assoc: HashMap<(String, String), RelDef> = HashMap::new();
        let mut seen_rel: HashSet<(String, String)> = HashSet::new();
        let rels = context
            .get("rels")
            .and_then(J::as_array)
            .ok_or_else(|| bad("rels must be an array".into()))?;
        for r in rels {
            let rel_type_id = r
                .get("rel_type_id")
                .and_then(J::as_i64)
                .filter(|x| *x >= 1)
                .ok_or_else(|| bad("rel_type_id must be a positive integer".into()))?;
            let document_id = r
                .get("document_id")
                .and_then(J::as_str)
                .ok_or_else(|| bad("rel document_id must be a string".into()))?;
            let module = r
                .get("module")
                .and_then(J::as_str)
                .ok_or_else(|| bad("rel module must be a string".into()))?;
            let element = r
                .get("element")
                .and_then(J::as_str)
                .ok_or_else(|| bad("rel element must be a string".into()))?;
            let end = |side: &str| -> Result<(String, String), LoaderError> {
                let e = r.get(side).ok_or_else(|| {
                    bad(format!("rel {module}.{element} missing {side} endpoint"))
                })?;
                let m = e.get("module").and_then(J::as_str).ok_or_else(|| {
                    bad(format!(
                        "rel {module}.{element} {side} module must be a string"
                    ))
                })?;
                let el = e.get("element").and_then(J::as_str).ok_or_else(|| {
                    bad(format!(
                        "rel {module}.{element} {side} element must be a string"
                    ))
                })?;
                Ok((m.to_string(), el.to_string()))
            };
            let assoc = end("assoc")?;
            let endpoints: Vec<((String, String), (String, String))> = match r.get("endpoints") {
                Some(J::Array(list)) if !list.is_empty() => {
                    let mut pairs = Vec::with_capacity(list.len());
                    for e in list {
                        let side = |name: &str| -> Result<(String, String), LoaderError> {
                            let s = e.get(name).ok_or_else(|| {
                                bad(format!("rel {module}.{element} endpoint missing {name}"))
                            })?;
                            let m = s.get("module").and_then(J::as_str).ok_or_else(|| bad(format!("rel {module}.{element} endpoint {name} module must be a string")))?;
                            let el = s.get("element").and_then(J::as_str).ok_or_else(|| bad(format!("rel {module}.{element} endpoint {name} element must be a string")))?;
                            Ok((m.to_string(), el.to_string()))
                        };
                        pairs.push((side("source")?, side("target")?));
                    }
                    pairs
                }
                // Legacy single-pair shape: source and target members beside assoc.
                _ => vec![(end("source")?, end("target")?)],
            };
            if !by_type.contains_key(&assoc) {
                return Err(bad(format!(
                    "rel {module}.{element} assoc {}.{} is not a catalog type",
                    assoc.0, assoc.1
                )));
            }
            for (s, t) in &endpoints {
                for (what, e) in [("source", s), ("target", t)] {
                    if !by_type.contains_key(e) {
                        return Err(bad(format!(
                            "rel {module}.{element} {what} {}.{} is not a catalog type",
                            e.0, e.1
                        )));
                    }
                }
            }
            if !seen_rel.insert((module.to_string(), element.to_string())) {
                return Err(bad(format!("duplicate relationship {module}.{element}")));
            }
            if rels_by_assoc
                .insert(
                    assoc.clone(),
                    RelDef {
                        rel_type_id,
                        document_id: document_id.to_string(),
                        module: module.to_string(),
                        element: element.to_string(),
                        pairs: endpoints,
                    },
                )
                .is_some()
            {
                return Err(bad(format!(
                    "association {}.{:?} already has a relationship",
                    assoc.0, assoc.1
                )));
            }
        }
        let end_types = rels_by_assoc
            .values()
            .flat_map(|rel| rel.pairs.iter())
            .flat_map(|(source, target)| [source.clone(), target.clone()])
            .collect();
        Ok(Self {
            engine,
            registry,
            rev,
            timestamp,
            next_bucket_id: bucket_base,
            next_edge_id: edge_base,
            id_high_water: 0,
            key_storage_high_water: 0,
            profile: br#"{"profile":"truss-graph-copy-key/0.1"}"#.to_vec(),
            types: by_type,
            rels_by_assoc,
            docs: prepared_docs,
            nodes: HashMap::new(),
            end_types,
            end_keys: HashMap::new(),
        })
    }

    /// Render every record of one batch: object rows in order, one guard row per
    /// distinct (namespace, key) pair, one bucket row and one copy-item text row
    /// per record, plus one edge row per link record whose ends resolve against
    /// the node map. Bucket rows take consecutive storage row ids and edge rows
    /// consecutive ids, allocated monotonically across every batch of this load
    /// run from the context bases; `xid` tags the item rows with the writer
    /// transaction. Records within a batch render in order, so a link may only end
    /// at nodes earlier in the batch or in an earlier one. Every record is scanned
    /// for U+0000 before anything is evaluated or rendered (`LOADER_NUL_REFUSED`);
    /// the first refusal aborts the whole batch: no rows escape, no node entry is
    /// kept and no id allocation advances, so a refused batch can simply be retried.
    pub fn batch_report(&mut self, xid: &str, records: &[J]) -> Result<LoadReport, LoaderError> {
        validate_batch_input(xid, records)?;
        let mut caps = NoCaps;
        let mut seen: HashSet<(String, String)> = HashSet::new();
        let mut out: Vec<Row> = Vec::with_capacity(records.len() * 5);
        // Allocation and resolver state commit only when every record passes: work
        // against local copies and a per-batch overlay over the committed node map.
        let mut overlay: HashMap<String, Vec<NodeEnd>> = HashMap::new();
        let mut end_keys: HashMap<String, String> = HashMap::new();
        let mut bucket_id = self.next_bucket_id;
        let mut edge_id = self.next_edge_id;
        let mut id_high_water = self.id_high_water;
        let mut key_storage_high_water = self.key_storage_high_water;
        for record in records {
            let module = record
                .get("module")
                .and_then(J::as_str)
                .ok_or_else(|| refuse("LOADER_RECORD_INVALID", "record module must be a string"))?;
            let element = record.get("element").and_then(J::as_str).ok_or_else(|| {
                refuse("LOADER_RECORD_INVALID", "record element must be a string")
            })?;
            let t = self
                .types
                .get(&(module.to_string(), element.to_string()))
                .ok_or_else(|| refuse("LOADER_UNKNOWN_TYPE", format!("{module}.{element}")))?;
            let doc = &self.docs[&t.document_id];
            let (rows, keyed) =
                self.record_rows(t, doc, record, bucket_id, &mut seen, &mut caps)?;
            let ty = (t.module.clone(), t.element.clone());
            if self.end_types.contains(&ty) {
                end_keys.insert(end_key(&ty, &keyed.key_carriers), keyed.key_hex.clone());
            }
            overlay
                .entry(keyed.key_hex.clone())
                .or_default()
                .push(NodeEnd {
                    id: keyed.id,
                    ty: (t.module.clone(), t.element.clone()),
                    key_cells: keyed.key_cells.clone(),
                });
            id_high_water = id_high_water.max(keyed.id);
            let rel = self
                .rels_by_assoc
                .get(&(t.module.clone(), t.element.clone()));
            out.extend(rows);
            let is_link = rel.is_some();
            out.extend(self.item_rows(t, keyed, xid, record, rel, &mut edge_id, &overlay, &end_keys)?);
            if is_link {
                id_high_water = id_high_water.max(edge_id - 1);
            }
            key_storage_high_water = key_storage_high_water.max(bucket_id);
            bucket_id += 1;
        }
        self.next_bucket_id = bucket_id;
        self.next_edge_id = edge_id;
        self.id_high_water = id_high_water;
        self.key_storage_high_water = key_storage_high_water;
        self.end_keys.extend(end_keys);
        for (map_key, entries) in overlay {
            self.nodes.entry(map_key).or_default().extend(entries);
        }
        Ok(LoadReport {
            rows: out,
            id_high_water,
            key_storage_high_water,
        })
    }

    /// One batch without its reservation report; see `batch_report`.
    pub fn batch_rows(&mut self, xid: &str, records: &[J]) -> Result<Vec<Row>, LoaderError> {
        Ok(self.batch_report(xid, records)?.rows)
    }

    /// Canary (ADR-014 Part A item 3; review P1): derive the native key-tuple bytes
    /// of one type's key carriers through exactly the encoder that writes the rows'
    /// key bytes (`encode_hex` on the type's prepared document), so a host preflight
    /// can compare its own derivation against the value the loader would store for
    /// that key. Renders nothing and reserves nothing; every record-path gate that
    /// applies to the carriers applies here too.
    pub fn canary_key_hex(
        &self,
        module: &str,
        element: &str,
        carriers: &[J],
    ) -> Result<String, LoaderError> {
        let t = self
            .types
            .get(&(module.to_string(), element.to_string()))
            .ok_or_else(|| refuse("LOADER_UNKNOWN_TYPE", format!("{module}.{element}")))?;
        if carriers.len() != t.key.prop_ids.len() {
            return Err(refuse(
                "LOADER_RECORD_INVALID",
                format!(
                    "key arity {} for {}.{}; the type declares {}",
                    carriers.len(),
                    module,
                    element,
                    t.key.prop_ids.len()
                ),
            ));
        }
        ensure_no_nul(&J::Array(carriers.to_vec()), "canary key values")?;
        let doc = &self.docs[&t.document_id];
        let key_id =
            parse(&json!({"module": module, "element": element, "key": t.key.key_id}).to_string())?;
        let tree = parse(&J::Array(carriers.to_vec()).to_string())?;
        let mut caps = NoCaps;
        let encoded = doc
            .keys
            .encode_hex(
                &key_id,
                &tree,
                &self.engine,
                &self.registry,
                &mut caps,
                &mut Context::ordinary(),
            )
            .map_err(|e| {
                refuse(
                    "LOADER_KEY_VALUE_REFUSED",
                    format!("{} {}", e.code, e.message.to_utf8().unwrap_or_default()),
                )
            })?;
        let Value::String(key_hex) = encoded else {
            return Err(refuse(
                "LOADER_KEY_VALUE_REFUSED",
                "the encoder returned no hex",
            ));
        };
        let Ok(key_hex) = key_hex.to_utf8() else {
            return Err(refuse(
                "LOADER_KEY_VALUE_REFUSED",
                "the encoder returned non-text bytes",
            ));
        };
        if unhex(&key_hex).is_none() {
            return Err(refuse(
                "LOADER_KEY_VALUE_REFUSED",
                "the encoder returned non-hex bytes",
            ));
        }
        Ok(key_hex)
    }

    /// One copy-item text row per record, plus the `truss.edge` row for links.
    /// Node items carry `{type,key,values}`; link items add resolved
    /// `{source,target}` objects. The jsonb::text shape orders keys by (length,
    /// bytes) and separates pairs with `, ` and `: `, matching PostgreSQL's
    /// jsonb output so COPY round-trips through jsonb unchanged.
    fn item_rows(
        &self,
        t: &TypeDef,
        keyed: KeyedRecord,
        xid: &str,
        record: &J,
        rel: Option<&RelDef>,
        edge_id: &mut i64,
        overlay: &HashMap<String, Vec<NodeEnd>>,
        end_keys: &HashMap<String, String>,
    ) -> Result<Vec<Row>, LoaderError> {
        let invalid = |d: &str| refuse("LOADER_RECORD_INVALID", d.to_string());
        let Some(rel) = rel else {
            let content = json!({"node": {"type": [t.document_id, t.module, t.element], "key": J::Array(keyed.key_cells), "values": J::Object(keyed.named), "version": "1"}});
            return Ok(vec![Row::Item(format!(
                "node\t{}\t\\\\x{}\tt\t{}\t\\N\t1\t{}\t{}",
                t.type_id,
                keyed.key_hex,
                keyed.id,
                xid,
                esc(&jb(&content))
            ))]);
        };
        // A link record: pick the admitted endpoint pair whose ends resolve against
        // the node map by the end types actually present, then render the link item
        // and the edge row in the Replace insert order. Zero matching pairs refuse;
        // two or more refuse as ambiguous rather than guessing which pair applies.
        let end_carriers = |side: &str| -> Result<Vec<J>, LoaderError> {
            record
                .get(side)
                .and_then(J::as_array)
                .cloned()
                .ok_or_else(|| invalid(format!("link record without {side} end carriers").as_str()))
        };
        let src_end = end_carriers("source")?;
        let tgt_end = end_carriers("target")?;
        let mut hits: Vec<((String, String), (String, String), NodeEnd, NodeEnd)> = Vec::new();
        let mut misses: Vec<String> = Vec::new();
        for (src_side, tgt_side) in &rel.pairs {
            match (
                self.resolve_end(src_side, &src_end, overlay, end_keys),
                self.resolve_end(tgt_side, &tgt_end, overlay, end_keys),
            ) {
                (Ok(src), Ok(tgt)) => hits.push((src_side.clone(), tgt_side.clone(), src, tgt)),
                (Err(e), _) | (_, Err(e)) => misses.push(format!(
                    "{}.{}->{}.{}: {}",
                    src_side.0, src_side.1, tgt_side.0, tgt_side.1, e
                )),
            }
        }
        let end_refused = |d: String| refuse("LOADER_LINK_END_REFUSED", d);
        if hits.is_empty() {
            return Err(end_refused(format!(
                "no admitted endpoint pair resolves this link: {}",
                misses.join("; ")
            )));
        }
        if hits.len() > 1 {
            return Err(end_refused(format!(
                "ambiguous endpoint pair: {} admitted pairs resolve both ends",
                hits.len()
            )));
        }
        let ((_, _), (_, _), src, tgt) = hits.swap_remove(0);
        let st = &self.types[&(src.ty.clone())];
        let tt = &self.types[&(tgt.ty.clone())];
        let src_cells = src.key_cells;
        let tgt_cells = tgt.key_cells;
        let order_key = match keyed.key_cells.first() {
            Some(cell) if cell.get("kind").and_then(J::as_str) == Some("string") => cell
                .get("text")
                .and_then(J::as_str)
                .unwrap_or_default()
                .to_string(),
            _ => {
                return Err(invalid(
                    "the first key component must be a string for the edge order key",
                ))
            }
        };
        let id = *edge_id;
        *edge_id += 1;
        let content = json!({"link": {"type": [rel.document_id, rel.module, rel.element], "key": J::Array(keyed.key_cells), "values": J::Object(keyed.named),
            "source": {"type": [st.document_id, st.module, st.element], "key": J::Array(src_cells)},
            "target": {"type": [tt.document_id, tt.module, tt.element], "key": J::Array(tgt_cells)},
            "version": "1"}});
        Ok(vec![
            Row::Item(format!(
                "link\t{}\t\\\\x{}\tt\t{}\t{}\t1\t{}\t{}",
                rel.rel_type_id,
                keyed.key_hex,
                keyed.id,
                id,
                xid,
                esc(&jb(&content))
            )),
            Row::Edge(format!(
                "{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}",
                id,
                rel.rel_type_id,
                src.id,
                st.type_id,
                tgt.id,
                tt.type_id,
                esc(&order_key),
                self.rev
            )),
        ])
    }

    /// Resolve one typed end: encode its carriers with the endpoint type's
    /// document-qualified key definition through the UMF native encoder, so the
    /// lookup runs on key-tuple bytes exactly as ApplyBatch derives them. Two
    /// spellings that derive the same bytes — decimal `1.0` and `1.00`, integer `0`
    /// and `-0` — are one key. Missing, duplicated or wrong-type ends each refuse
    /// with their own reason; the loader never guesses which object an end means,
    /// and reports the resolved node's stored key spelling, never the end's own.
    fn resolve_end(
        &self,
        side: &(String, String),
        carriers: &[J],
        overlay: &HashMap<String, Vec<NodeEnd>>,
        end_keys: &HashMap<String, String>,
    ) -> Result<NodeEnd, LoaderError> {
        let st = self.types.get(side).ok_or_else(|| {
            refuse(
                "LOADER_CONTEXT_INVALID",
                format!("endpoint {}.{} is not a catalog type", side.0, side.1),
            )
        })?;
        if carriers.len() != st.key.prop_ids.len() {
            return Err(refuse(
                "LOADER_RECORD_INVALID",
                format!("end key arity {} for {}.{}", carriers.len(), side.0, side.1),
            ));
        }
        let end_refused = |d: String| refuse("LOADER_LINK_END_REFUSED", d);
        let cache_key = end_key(side, carriers);
        let cached = end_keys
            .get(&cache_key)
            .or_else(|| self.end_keys.get(&cache_key));
        let end_hex = if let Some(known) = cached {
            known.clone()
        } else {
            let doc = &self.docs[&st.document_id];
            let key_id =
                parse(&json!({"module": side.0, "element": side.1, "key": st.key.key_id}).to_string())?;
            let tree = parse(&J::Array(carriers.to_vec()).to_string())?;
            let mut caps = NoCaps;
            let encoded = doc
                .keys
                .encode_hex(
                    &key_id,
                    &tree,
                    &self.engine,
                    &self.registry,
                    &mut caps,
                    &mut Context::ordinary(),
                )
                .map_err(|e| {
                    end_refused(format!(
                        "end {}.{} key refused: {} {}",
                        side.0,
                        side.1,
                        e.code,
                        e.message.to_utf8().unwrap_or_default()
                    ))
                })?;
            let Value::String(end_hex) = encoded else {
                return Err(end_refused(format!(
                    "the encoder returned no hex for end {}.{}",
                    side.0, side.1
                )));
            };
            let Ok(end_hex) = end_hex.to_utf8() else {
                return Err(end_refused(format!(
                    "the encoder returned non-text bytes for end {}.{}",
                    side.0, side.1
                )));
            };
            if unhex(&end_hex).is_none() {
                return Err(end_refused(format!(
                    "the encoder returned non-hex bytes for end {}.{}",
                    side.0, side.1
                )));
            }
            end_hex
        };
        let cands: Vec<&NodeEnd> = self
            .nodes
            .get(&end_hex)
            .into_iter()
            .flatten()
            .chain(overlay.get(&end_hex).into_iter().flatten())
            .collect();
        if cands.is_empty() {
            return Err(end_refused(format!("missing end {}.{}", side.0, side.1)));
        }
        let matching: Vec<&&NodeEnd> = cands.iter().filter(|n| n.ty == *side).collect();
        match matching.len() {
            1 => Ok((**matching[0]).clone()),
            0 => Err(end_refused(format!(
                "wrong end type: {}.{} resolved to {}.{}",
                side.0, side.1, cands[0].ty.0, cands[0].ty.1
            ))),
            _ => Err(end_refused(format!(
                "duplicate end {}.{} claimed by records {:?}",
                side.0,
                side.1,
                matching.iter().map(|n| n.id).collect::<Vec<_>>()
            ))),
        }
    }

    fn record_rows(
        &self,
        t: &TypeDef,
        doc: &DocPrep,
        record: &J,
        bucket_id: i64,
        seen: &mut HashSet<(String, String)>,
        caps: &mut dyn Capabilities,
    ) -> Result<(Vec<Row>, KeyedRecord), LoaderError> {
        let invalid = |d: &str| refuse("LOADER_RECORD_INVALID", d.to_string());
        let id = record
            .get("id")
            .and_then(J::as_i64)
            .ok_or_else(|| invalid("record id must be an integer"))?;
        let module = record["module"].as_str().unwrap_or_default();
        let element = record["element"].as_str().unwrap_or_default();
        let values = record
            .get("values")
            .and_then(J::as_array)
            .ok_or_else(|| invalid("record values must be an array"))?;
        let identity = parse(&json!({"module": module, "element": element}).to_string())?;
        let tree = parse(&J::Array(values.clone()).to_string())?;
        let result = doc
            .values
            .evaluate(&self.engine, &identity, &tree, &mut Context::ordinary())
            .map_err(|e| {
                refuse(
                    "LOADER_RECORD_REFUSED",
                    format!("{} {}", e.code, e.message.to_utf8().unwrap_or_default()),
                )
            })?;
        let valid = umf_get(&result, "validation").and_then(|v| umf_get(v, "valid"))
            == Some(&Value::Bool(true));
        if !valid {
            return Err(refuse(
                "LOADER_RECORD_REFUSED",
                "the UMF evaluator rejected the record".to_string(),
            ));
        }
        // Render cells for every present field and collect the key carriers in
        // the key's property order; absent fields stay missing from props.
        let mut props = Map::new();
        let mut carriers: HashMap<i64, J> = HashMap::new();
        let mut present: Vec<(i64, J)> = Vec::new();
        for entry in values {
            let Some(elem) = entry
                .get("field")
                .and_then(|f| f.get("element"))
                .and_then(J::as_str)
            else {
                return Err(invalid("field state without field element"));
            };
            let Some(pid) = t.by_element.get(elem) else {
                return Err(refuse("LOADER_UNKNOWN_FIELD", elem.to_string()));
            };
            match entry.get("state").and_then(J::as_str) {
                Some("present") => {
                    let cell = cell_of(entry.get("value"))?;
                    carriers.insert(*pid, entry.get("value").cloned().unwrap_or(J::Null));
                    present.push((*pid, cell.clone()));
                    props.insert(pid.to_string(), cell);
                }
                Some("absent") => {}
                _ => return Err(invalid("field state must be present or absent")),
            }
        }
        let key_carriers = t
            .key
            .prop_ids
            .iter()
            .map(|p| {
                carriers.get(p).cloned().ok_or_else(|| {
                    refuse(
                        "LOADER_KEY_VALUE_REFUSED",
                        format!("key component {} absent or unsupported", p),
                    )
                })
            })
            .collect::<Result<Vec<_>, _>>()?;
        let key_cells = key_carriers
            .iter()
            .map(|c| cell_of(Some(c)))
            .collect::<Result<Vec<_>, _>>()?;
        let key_id =
            parse(&json!({"module": module, "element": element, "key": t.key.key_id}).to_string())?;
        let encoded = doc
            .keys
            .encode_hex(
                &key_id,
                &parse(&J::Array(key_carriers.clone()).to_string())?,
                &self.engine,
                &self.registry,
                caps,
                &mut Context::ordinary(),
            )
            .map_err(|e| {
                refuse(
                    "LOADER_KEY_VALUE_REFUSED",
                    format!("{} {}", e.code, e.message.to_utf8().unwrap_or_default()),
                )
            })?;
        let Value::String(key_hex) = encoded else {
            return Err(refuse(
                "LOADER_KEY_VALUE_REFUSED",
                "the encoder returned no hex",
            ));
        };
        let Ok(key_hex) = key_hex.to_utf8() else {
            return Err(refuse(
                "LOADER_KEY_VALUE_REFUSED",
                "the encoder returned non-text bytes",
            ));
        };
        if unhex(&key_hex).is_none() {
            return Err(refuse(
                "LOADER_KEY_VALUE_REFUSED",
                "the encoder returned non-hex bytes".to_string(),
            ));
        }
        let key_props: HashSet<i64> = t.key.prop_ids.iter().copied().collect();
        let named = present
            .into_iter()
            .filter(|(pid, _)| !key_props.contains(pid))
            .filter_map(|(pid, cell)| t.names.get(&pid).map(|name| (name.clone(), cell)))
            .collect::<Map<String, J>>();
        let keyed = KeyedRecord {
            id,
            key_hex: key_hex.clone(),
            key_carriers,
            key_cells,
            named,
        };
        let transport = format!("umf-key-tuple-v1:hex:{key_hex}");
        let (ns_sha, key_sha) = (sha(&t.ns), sha(transport.as_bytes()));
        let mut rows = vec![Row::Object(format!(
            "{id}\t{}\t{}\t\\N\t\\N\t\\N\t{}\t1\t{}\t{}",
            t.type_id,
            esc(&jb(&J::Object(props))),
            self.rev,
            self.timestamp,
            self.timestamp
        ))];
        if seen.insert((ns_sha.clone(), key_sha.clone())) {
            rows.push(Row::Guard(format!("\\\\x{ns_sha}\t\\\\x{key_sha}\t0")));
        }
        rows.push(Row::Bucket(format!(
            "{bucket_id}\t{}\t{}\t{id}\t\\\\x{}\t\\\\x{}\t\\\\x{}",
            t.type_id,
            t.key.key_num,
            hex(&t.ns),
            hex(transport.as_bytes()),
            hex(&self.profile)
        )));
        Ok((rows, keyed))
    }
}

/// Read one named member of an evaluation result object.
fn umf_get<'a>(v: &'a Value, name: &str) -> Option<&'a Value> {
    match v {
        Value::Object(members) => members
            .iter()
            .find(|(k, _)| k == &Utf16::from(name))
            .map(|(_, v)| v),
        _ => None,
    }
}

/// One UMF value carrier rendered as the truss scalar cell shape that
/// `truss.valid_scalar_cell` admits; JSON null is the explicit null cell.
fn cell_of(value: Option<&J>) -> Result<J, LoaderError> {
    let invalid = |d: &str| refuse("LOADER_RECORD_INVALID", d.to_string());
    let Some(v) = value else {
        return Err(invalid("present field without a value"));
    };
    if v.is_null() {
        return Ok(json!({"kind": "null"}));
    }
    let mut entries = v
        .as_object()
        .ok_or_else(|| invalid("value is not a typed carrier"))?
        .iter();
    let (name, payload) = match (entries.next(), entries.next()) {
        (Some(pair), None) => pair,
        _ => return Err(invalid("carrier must hold exactly one typed value")),
    };
    let text = |what: &str| payload.as_str().ok_or_else(|| invalid(what));
    let cell = match name.as_str() {
        "string" => json!({"kind": "string", "text": text("string carrier")?}),
        "integerToken" => json!({"kind": "integer", "text": text("integerToken carrier")?}),
        "decimalToken" => json!({"kind": "decimal", "text": text("decimalToken carrier")?}),
        "boolean" => {
            json!({"kind": "boolean", "value": payload.as_bool().ok_or_else(|| invalid("boolean carrier"))?})
        }
        "binaryHex" => {
            json!({"kind": "binary", "text": b64(&unhex(text("binaryHex carrier")?).ok_or_else(|| invalid("binaryHex carrier must be even-length hex"))?)})
        }
        other => return Err(refuse("LOADER_CELL_FAMILY_UNSUPPORTED", other.to_string())),
    };
    Ok(cell)
}
