// SPDX-License-Identifier: MIT OR Apache-2.0
//! Bulk-load slice L2: the loader record path. Validates each record with UMF's
//! prepared evaluator (slice U), derives the type's primary key tuple with UMF's
//! native encoder and renders `truss.object`, `truss.key_bucket_guard` and
//! `truss.object_key_bucket` rows as PostgreSQL COPY text for any catalog type.
//!
//! The host owns everything around this path: catalog and stored-document reads
//! with their digest check (slice L1), the NUL refusal and version pin (L3b) and
//! the COPY transport (T1/H1). Namespace bytes arrive through the context from
//! `truss.runtime_graph_copy_key_namespace`; nothing here re-derives them. Rows
//! follow the ApplyBatch/Replace write shape exactly: one object per record, one
//! guard per distinct (namespace, key) pair of the batch and one bucket row per
//! record carrying the `umf-key-tuple-v1:hex:` transport spelling.
//!
//! Context schema (host-built JSON): rev, timestamp, bucket_id_base and a types
//! list of `{type_id, document_id, module, element, namespace_hex,
//! key {key_id, key_num, prop_ids}, props [{prop_id, element}]}`. Each record is
//! `{"id": int, "module": str, "element": str, "values": [...]}` with UMF
//! dataset-value field-state entries. Carriers render as scalar cells for string,
//! integerToken, decimalToken, boolean and binaryHex; a present JSON null is the
//! explicit null cell. Any other family refuses `LOADER_CELL_FAMILY_UNSUPPORTED`
//! until a later slice adds it; the S1b differential gates full coverage.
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

/// No extension packages are loaded, so no extension validation is owed.
pub struct NoCaps;
impl Capabilities for NoCaps {
    fn validate_extension(&mut self, _: u64, _: &Value, _: &SemanticContext) -> Result<Vec<Diagnostic>, Utf16> {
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
    LoaderError { reason, detail: detail.into() }
}
impl std::fmt::Display for LoaderError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.reason, self.detail)
    }
}
impl std::error::Error for LoaderError {}

/// One rendered COPY text line, tagged with its destination table.
#[derive(Debug, Clone, PartialEq)]
pub enum Row {
    Object(String),
    Guard(String),
    Bucket(String),
}
impl Row {
    pub fn table(&self) -> &'static str {
        match self {
            Row::Object(_) => "truss.object",
            Row::Guard(_) => "truss.key_bucket_guard",
            Row::Bucket(_) => "truss.object_key_bucket",
        }
    }
    pub fn copy_text(&self) -> &str {
        match self {
            Row::Object(t) | Row::Guard(t) | Row::Bucket(t) => t,
        }
    }
}

/// Parse UMF JSON text; a malformed source is a named refusal, never a panic.
pub fn parse(text: &str) -> Result<Value, LoaderError> {
    read_json_value(&text.encode_utf16().collect::<Vec<_>>(), Format::Json, &mut Context::ordinary())
        .map_err(|e| refuse("LOADER_SOURCE_REFUSED", format!("{} {}", e.code, e.message.to_utf8().unwrap_or_default())))
}

/// Build the core engine from a UMF checkout root (the sibling `umf` repo); P1
/// replaces these resource reads with the pinned dependency's own resources.
pub fn core_engine(umf_root: &str) -> Result<Engine, LoaderError> {
    let read = |p: &str| {
        std::fs::read_to_string(format!("{umf_root}/{p}"))
            .map_err(|e| refuse("LOADER_CONTEXT_INVALID", format!("read {p}: {e}")))
            .and_then(|t| parse(&t))
    };
    Engine::new(
        ResourceSet::new(
            read("spec/core/schema.json")?,
            read("spec/core/semantic-type-reference.schema.json")?,
            read("spec/core/extension-package.schema.json")?,
            read("spec/metamodel/generated/core-constraints.json")?,
            read("spec/metamodel/generated/domain-policy.json")?,
        ),
        &mut Context::ordinary(),
    )
    .map_err(|e| refuse("LOADER_CONTEXT_INVALID", format!("engine: {} {}", e.code, e.message.to_utf8().unwrap_or_default())))
}

fn hex(b: &[u8]) -> String {
    b.iter().map(|x| format!("{x:02x}")).collect()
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
const B64: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
fn b64(data: &[u8]) -> String {
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for c in data.chunks(3) {
        let n = ((c[0] as u32) << 16) | ((c.get(1).copied().unwrap_or(0) as u32) << 8) | c.get(2).copied().unwrap_or(0) as u32;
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
            format!("{{{}}}", k.iter().map(|(k, v)| format!("{}: {}", serde_json::to_string(k).unwrap(), jb(v))).collect::<Vec<_>>().join(", "))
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

struct KeyDef {
    key_id: String,
    key_num: i64,
    prop_ids: Vec<i64>,
}
struct TypeDef {
    type_id: i64,
    document_id: String,
    ns: Vec<u8>,
    key: KeyDef,
    by_element: HashMap<String, i64>,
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
    bucket_base: i64,
    profile: Vec<u8>,
    types: HashMap<(String, String), TypeDef>,
    docs: HashMap<String, DocPrep>,
}

impl RecordLoader {
    /// `sources` maps each context `document_id` to its stored UMF document text
    /// (already digest-checked by the host, slice L1). Every document is prepared
    /// once here; records then cost one evaluation and one key encoding each.
    pub fn open(umf_root: &str, context: &J, sources: &HashMap<String, String>) -> Result<Self, LoaderError> {
        let bad = |d: String| refuse("LOADER_CONTEXT_INVALID", d);
        let rev = context.get("rev").and_then(J::as_i64).ok_or_else(|| bad("rev must be an integer".into()))?;
        let timestamp = context.get("timestamp").and_then(J::as_str).filter(|s| !s.is_empty()).ok_or_else(|| bad("timestamp must be a non-empty timestamptz text".into()))?.to_string();
        let bucket_base = context.get("bucket_id_base").and_then(J::as_i64).filter(|b| *b >= 1).ok_or_else(|| bad("bucket_id_base must be at least 1".into()))?;
        let types = context.get("types").and_then(J::as_array).ok_or_else(|| bad("types must be an array".into()))?;
        let engine = core_engine(umf_root)?;
        let registry = Registry::new();
        let mut caps = NoCaps;
        let mut prepared_docs: HashMap<String, DocPrep> = HashMap::new();
        let mut seen_docs: HashSet<String> = HashSet::new();
        let mut by_type: HashMap<(String, String), TypeDef> = HashMap::new();
        for t in types {
            let type_id = t.get("type_id").and_then(J::as_i64).ok_or_else(|| bad("type_id must be an integer".into()))?;
            let document_id = t.get("document_id").and_then(J::as_str).ok_or_else(|| bad("document_id must be a string".into()))?;
            let module = t.get("module").and_then(J::as_str).ok_or_else(|| bad("module must be a string".into()))?;
            let element = t.get("element").and_then(J::as_str).ok_or_else(|| bad("element must be a string".into()))?;
            let ns = t.get("namespace_hex").and_then(J::as_str).and_then(unhex).filter(|b| !b.is_empty()).ok_or_else(|| bad("namespace_hex must be non-empty even-length hex".into()))?;
            let key = t.get("key").ok_or_else(|| bad("type missing key".to_string()))?;
            let key_id = key.get("key_id").and_then(J::as_str).ok_or_else(|| bad("key_id must be a string".into()))?;
            let key_num = key.get("key_num").and_then(J::as_i64).ok_or_else(|| bad("key_num must be an integer".into()))?;
            let prop_ids = key.get("prop_ids").and_then(J::as_array).ok_or_else(|| bad("key prop_ids must be an array".into()))?;
            let prop_ids = prop_ids.iter().map(|p| p.as_i64().ok_or_else(|| bad("key prop ids must be integers".into()))).collect::<Result<Vec<_>, _>>()?;
            if prop_ids.is_empty() || prop_ids.iter().any(|p| *p < 1) {
                return Err(bad("key prop_ids must be non-empty positive integers".into()));
            }
            let props = t.get("props").and_then(J::as_array).ok_or_else(|| bad("props must be an array".to_string()))?;
            let mut by_element = HashMap::new();
            let mut by_prop = HashMap::new();
            for p in props {
                let prop_id = p.get("prop_id").and_then(J::as_i64).ok_or_else(|| bad("prop_id must be an integer".into()))?;
                let p_element = p.get("element").and_then(J::as_str).ok_or_else(|| bad("prop element must be a string".into()))?;
                if by_element.insert(p_element.to_string(), prop_id).is_some() || by_prop.insert(prop_id, p_element.to_string()).is_some() {
                    return Err(bad("duplicate prop id or element".into()));
                }
            }
            if prop_ids.iter().any(|p| !by_prop.contains_key(p)) {
                return Err(bad("key prop ids must name declared properties".into()));
            }
            if by_type.insert((module.to_string(), element.to_string()), TypeDef { type_id, document_id: document_id.to_string(), ns, key: KeyDef { key_id: key_id.to_string(), key_num, prop_ids }, by_element }).is_some() {
                return Err(bad(format!("duplicate type {module}.{element}")));
            }
            if !seen_docs.contains(document_id) {
                seen_docs.insert(document_id.to_string());
                let text = sources.get(document_id).ok_or_else(|| bad(format!("no stored document supplied for {document_id}")))?;
                let src = parse(text)?;
                let ctx = &mut Context::ordinary();
                let values = PreparedCoreRecordValues::prepare(&engine, src.clone(), ctx).map_err(|e| refuse("LOADER_SOURCE_REFUSED", format!("{document_id}: {} {}", e.code, e.message.to_utf8().unwrap_or_default())))?;
                let keys = umf_core::core_key_tuple::prepare_core_key_tuples(&src, &engine, &registry, &mut caps, &mut Context::ordinary()).map_err(|e| refuse("LOADER_SOURCE_REFUSED", format!("{document_id}: {} {}", e.code, e.message.to_utf8().unwrap_or_default())))?;
                prepared_docs.insert(document_id.to_string(), DocPrep { values, keys });
            }
        }
        Ok(Self { engine, registry, rev, timestamp, bucket_base, profile: br#"{"profile":"truss-graph-copy-key/0.1"}"#.to_vec(), types: by_type, docs: prepared_docs })
    }

    /// Render every record of one batch: object rows in order, one guard row per
    /// distinct (namespace, key) pair and one bucket row per record. Bucket rows
    /// take consecutive storage row ids from the context base. The first refusal
    /// aborts the whole batch; the host loads nothing unless every record passes.
    pub fn batch_rows(&self, records: &[J]) -> Result<Vec<Row>, LoaderError> {
        let mut caps = NoCaps;
        let mut seen: HashSet<(String, String)> = HashSet::new();
        let mut out: Vec<Row> = Vec::with_capacity(records.len() * 3);
        let mut bucket_id = self.bucket_base;
        for record in records {
            let module = record.get("module").and_then(J::as_str).ok_or_else(|| refuse("LOADER_RECORD_INVALID", "record module must be a string"))?;
            let element = record.get("element").and_then(J::as_str).ok_or_else(|| refuse("LOADER_RECORD_INVALID", "record element must be a string"))?;
            let t = self.types.get(&(module.to_string(), element.to_string())).ok_or_else(|| refuse("LOADER_UNKNOWN_TYPE", format!("{module}.{element}")))?;
            let doc = &self.docs[&t.document_id];
            out.extend(self.record_rows(t, doc, record, bucket_id, &mut seen, &mut caps)?);
            bucket_id += 1;
        }
        Ok(out)
    }

    fn record_rows(&self, t: &TypeDef, doc: &DocPrep, record: &J, bucket_id: i64, seen: &mut HashSet<(String, String)>, caps: &mut dyn Capabilities) -> Result<Vec<Row>, LoaderError> {
        let invalid = |d: &str| refuse("LOADER_RECORD_INVALID", d.to_string());
        let id = record.get("id").and_then(J::as_i64).ok_or_else(|| invalid("record id must be an integer"))?;
        let module = record["module"].as_str().unwrap_or_default();
        let element = record["element"].as_str().unwrap_or_default();
        let values = record.get("values").and_then(J::as_array).ok_or_else(|| invalid("record values must be an array"))?;
        let identity = parse(&json!({"module": module, "element": element}).to_string())?;
        let tree = parse(&J::Array(values.clone()).to_string())?;
        let result = doc.values.evaluate(&self.engine, &identity, &tree, &mut Context::ordinary()).map_err(|e| refuse("LOADER_RECORD_REFUSED", format!("{} {}", e.code, e.message.to_utf8().unwrap_or_default())))?;
        let valid = umf_get(&result, "validation").and_then(|v| umf_get(v, "valid")) == Some(&Value::Bool(true));
        if !valid {
            return Err(refuse("LOADER_RECORD_REFUSED", "the UMF evaluator rejected the record".to_string()));
        }
        // Render cells for every present field and collect the key carriers in
        // the key's property order; absent fields stay missing from props.
        let mut props = Map::new();
        let mut carriers: HashMap<i64, J> = HashMap::new();
        for entry in values {
            let Some(elem) = entry.get("field").and_then(|f| f.get("element")).and_then(J::as_str) else {
                return Err(invalid("field state without field element"));
            };
            let Some(pid) = t.by_element.get(elem) else { return Err(refuse("LOADER_UNKNOWN_FIELD", elem.to_string())); };
            match entry.get("state").and_then(J::as_str) {
                Some("present") => {
                    let cell = cell_of(entry.get("value"))?;
                    carriers.insert(*pid, entry.get("value").cloned().unwrap_or(J::Null));
                    props.insert(pid.to_string(), cell);
                }
                Some("absent") => {}
                _ => return Err(invalid("field state must be present or absent")),
            }
        }
        let key_carriers = t.key.prop_ids.iter().map(|p| carriers.get(p).cloned().ok_or_else(|| refuse("LOADER_KEY_VALUE_REFUSED", format!("key component {} absent or unsupported", p)))).collect::<Result<Vec<_>, _>>()?;
        let key_id = parse(&json!({"module": module, "element": element, "key": t.key.key_id}).to_string())?;
        let encoded = doc.keys.encode_hex(&key_id, &parse(&J::Array(key_carriers).to_string())?, &self.engine, &self.registry, caps, &mut Context::ordinary()).map_err(|e| refuse("LOADER_KEY_VALUE_REFUSED", format!("{} {}", e.code, e.message.to_utf8().unwrap_or_default())))?;
        let Value::String(key_hex) = encoded else { return Err(refuse("LOADER_KEY_VALUE_REFUSED", "the encoder returned no hex")); };
        let Ok(key_hex) = key_hex.to_utf8() else { return Err(refuse("LOADER_KEY_VALUE_REFUSED", "the encoder returned non-text bytes")); };
        if unhex(&key_hex).is_none() {
            return Err(refuse("LOADER_KEY_VALUE_REFUSED", "the encoder returned non-hex bytes".to_string()));
        }
        let transport = format!("umf-key-tuple-v1:hex:{key_hex}");
        let (ns_sha, key_sha) = (sha(&t.ns), sha(transport.as_bytes()));
        let mut rows = vec![Row::Object(format!(
            "{id}\t{}\t{}\t\\N\t\\N\t\\N\t{}\t1\t{}\t{}",
            t.type_id, esc(&jb(&J::Object(props))), self.rev, self.timestamp, self.timestamp
        ))];
        if seen.insert((ns_sha.clone(), key_sha.clone())) {
            rows.push(Row::Guard(format!("\\\\x{ns_sha}\t\\\\x{key_sha}\t0")));
        }
        rows.push(Row::Bucket(format!(
            "{bucket_id}\t{}\t{}\t{id}\t\\\\x{}\t\\\\x{}\t\\\\x{}",
            t.type_id, t.key.key_num, hex(&t.ns), hex(transport.as_bytes()), hex(&self.profile)
        )));
        Ok(rows)
    }
}

/// Read one named member of an evaluation result object.
fn umf_get<'a>(v: &'a Value, name: &str) -> Option<&'a Value> {
    match v {
        Value::Object(members) => members.iter().find(|(k, _)| k == &Utf16::from(name)).map(|(_, v)| v),
        _ => None,
    }
}

/// One UMF value carrier rendered as the truss scalar cell shape that
/// `truss.valid_scalar_cell` admits; JSON null is the explicit null cell.
fn cell_of(value: Option<&J>) -> Result<J, LoaderError> {
    let invalid = |d: &str| refuse("LOADER_RECORD_INVALID", d.to_string());
    let Some(v) = value else { return Err(invalid("present field without a value")); };
    if v.is_null() {
        return Ok(json!({"kind": "null"}));
    }
    let mut entries = v.as_object().ok_or_else(|| invalid("value is not a typed carrier"))?.iter();
    let (name, payload) = match (entries.next(), entries.next()) {
        (Some(pair), None) => pair,
        _ => return Err(invalid("carrier must hold exactly one typed value")),
    };
    let text = |what: &str| payload.as_str().ok_or_else(|| invalid(what));
    let cell = match name.as_str() {
        "string" => json!({"kind": "string", "text": text("string carrier")?}),
        "integerToken" => json!({"kind": "integer", "text": text("integerToken carrier")?}),
        "decimalToken" => json!({"kind": "decimal", "text": text("decimalToken carrier")?}),
        "boolean" => json!({"kind": "boolean", "value": payload.as_bool().ok_or_else(|| invalid("boolean carrier"))?}),
        "binaryHex" => json!({"kind": "binary", "text": b64(&unhex(text("binaryHex carrier")?).ok_or_else(|| invalid("binaryHex carrier must be even-length hex"))?)}),
        other => return Err(refuse("LOADER_CELL_FAMILY_UNSUPPORTED", other.to_string())),
    };
    Ok(cell)
}