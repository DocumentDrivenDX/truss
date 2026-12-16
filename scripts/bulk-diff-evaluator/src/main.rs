// SPDX-License-Identifier: MIT OR Apache-2.0
//! Slice S1b differential harness (UMF side): runs UMF's public record-value evaluator
//! (PreparedCoreRecordValues' shared source gate included) over every S1a corpus case.
//! usage: bulk-diff-evaluator UMF_REPO CATALOG.json CASES.jsonl MODULE
//! Prints one JSON line per case: {"id", "umf": "valid"|"refused", "codes": [...], "error"?}.
//! Wire cells use the canonical _import_runtime._cell shapes; carriers map to UMF literal
//! keys per the installed domain policy (string, boolean, integerToken, decimalToken, date,
//! time, timestamp, binaryHex, array/map containers). Duplicate map keys refuse here with
//! WIRE_DUPLICATE_KEY, mirroring the truss wire parser, before any evaluator runs.
use std::{fs, io::BufRead};
use umf_core::{
    engine::{Capabilities, Engine, ResourceSet, SemanticContext},
    error::Diagnostic,
    registry::Registry,
    record_values::PreparedCoreRecordValues,
    serialization::{read_json_value, Format},
    Context, Utf16, Value,
};

pub struct NoCaps;
impl Capabilities for NoCaps {
    fn validate_extension(&mut self, _: u64, _: &Value, _: &SemanticContext) -> Result<Vec<Diagnostic>, Utf16> {
        Ok(vec![])
    }
}
fn parse(text: &str) -> Value {
    read_json_value(&text.encode_utf16().collect::<Vec<_>>(), Format::Json, &mut Context::ordinary()).unwrap()
}
fn engine(repo: &str) -> Engine {
    let f = |p: &str| parse(&fs::read_to_string(format!("{repo}/{p}")).unwrap());
    Engine::new(
        ResourceSet::new(
            f("spec/core/schema.json"),
            f("spec/core/semantic-type-reference.schema.json"),
            f("spec/core/extension-package.schema.json"),
            f("spec/metamodel/generated/core-constraints.json"),
            f("spec/metamodel/generated/domain-policy.json"),
        ),
        &mut Context::ordinary(),
    ).unwrap()
}
fn get<'a>(v: &'a Value, n: &str) -> Option<&'a Value> {
    match v {
        Value::Object(m) => m.iter().find(|(k, _)| k == &Utf16::from(n)).map(|(_, v)| v),
        _ => None,
    }
}
fn s(v: &Value) -> String {
    match v { Value::String(t) => t.to_utf8().unwrap_or_default(), _ => String::new() }
}
/// Collect error-severity diagnostic codes anywhere inside the evaluation body.
fn error_codes(body: &Value, out: &mut Vec<String>) {
    match body {
        Value::Object(entries) => {
            if get(body, "code").is_some() && get(body, "severity").map(|v| s(v) == "error").unwrap_or(false) {
                let path = get(body, "path").map(s).unwrap_or_default();
                let message = get(body, "message").map(s).unwrap_or_default();
                out.push(format!("{}@{} {}", s(get(body, "code").unwrap()), path, message));
            }
            for (_, child) in entries { error_codes(child, out); }
        }
        Value::Array(items) => { for item in items { error_codes(item, out); } }
        _ => {}
    }
}
const B64: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
fn decode_base64(text: &str) -> Option<Vec<u8>> {
    let mut acc = 0u32;
    let mut bits = 0;
    let mut out = Vec::new();
    for ch in text.bytes() {
        if ch == b'=' { break; }
        let idx = B64.iter().position(|&b| b == ch)? as u32;
        acc = (acc << 6) | idx;
        bits += 6;
        if bits >= 8 {
            bits -= 8;
            out.push((acc >> bits) as u8);
        }
    }
    Some(out)
}
fn to_hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}
/// One canonical wire cell to its UMF literal value; Err carries the refusal reason.
fn literal(cell: &serde_json::Value) -> Result<serde_json::Value, String> {
    let kind = cell["kind"].as_str().ok_or_else(|| "wire cell missing kind".to_string())?;
    let text = || cell["text"].as_str().map(str::to_string).ok_or_else(|| format!("{kind} carrier needs text"));
    Ok(match kind {
        "null" => serde_json::Value::Null,
        "boolean" => serde_json::json!({"boolean": cell["value"].as_bool().ok_or_else(|| "boolean carrier needs value".to_string())?}),
        "string" => serde_json::json!({"string": text()?}),
        "integer" => serde_json::json!({"integerToken": text()?}),
        "decimal" => serde_json::json!({"decimalToken": text()?}),
        "date" | "time" | "timestamp" => serde_json::json!({kind: text()?}),
        "binary" => {
            let bytes = decode_base64(&text()?).ok_or_else(|| "binary carrier needs base64 text".to_string())?;
            serde_json::json!({"binaryHex": to_hex(&bytes)})
        }
        "sequence" => {
            let items = cell["items"].as_array().ok_or_else(|| "sequence carrier needs items".to_string())?;
            serde_json::json!({"array": items.iter().map(literal).collect::<Result<Vec<_>, _>>()?})
        }
        "map" => {
            let entries = cell["entries"].as_array().ok_or_else(|| "map carrier needs entries".to_string())?;
            let mut map = serde_json::Map::new();
            for entry in entries {
                let key = entry["key"].as_str().ok_or_else(|| "map entry needs key".to_string())?;
                if map.contains_key(key) { return Err("WIRE_DUPLICATE_KEY".to_string()); }
                map.insert(key.to_string(), literal(&entry["value"])?);
            }
            serde_json::json!({"map": serde_json::Value::Object(map)})
        }
        other => return Err(format!("unknown wire kind {other}")),
    })
}
fn arr(v: Option<&Value>) -> &[Value] {
    match v { Some(Value::Array(items)) => items.as_slice(), _ => &[] }
}
fn member_ids(src: &Value, module: &str, record: &str) -> Vec<String> {
    let mut out = vec![];
    for m in arr(get(src, "modules")) {
        for el in arr(get(m, "elements")) {
            if get(el, "id").map(|v| s(v)) == Some(record.to_string()) && get(el, "kind").map(|v| s(v)) == Some("record".to_string()) {
                for member in arr(get(el, "members")) {
                    out.push(s(get(member, "element").unwrap()));
                }
            }
        }
    }
    out
}
/// Deterministic filler for a required member that the case does not probe, so both
/// evaluators see a complete record and the probed family is what gets measured.
fn filler_cell(src: &Value, member: &str) -> Option<serde_json::Value> {
    for m in arr(get(src, "modules")) {
        for el in arr(get(m, "elements")) {
            if get(el, "kind").map(|v| s(v)) != Some("field".to_string()) { continue; }
            if get(el, "name").map(|v| s(v)) != Some(member.to_string()) && get(el, "id").map(|v| s(v)) != Some(member.to_string()) { continue; }
            if get(el, "nullability").map(|v| s(v)) != Some("required".to_string()) { return None; }
            return Some(match get(el, "cardinality").map(|v| s(v)).as_deref() {
                Some("array") => serde_json::json!({"kind": "sequence", "items": []}),
                Some("map") => serde_json::json!({"kind": "map", "entries": []}),
                _ => match get(el, "scalarType").map(|v| s(v)).as_deref() {
                    Some("integer") | Some("decimal") => serde_json::json!({"kind": get(el, "scalarType").map(|v| s(v)).unwrap(), "text": "0"}),
                    _ => serde_json::json!({"kind": "string", "text": ""}),
                },
            });
        }
    }
    None
}
fn main() {
    let args: Vec<String> = std::env::args().collect();
    let (repo, catalog, cases, module) = (&args[1], &args[2], &args[3], &args[4]);
    let e = engine(repo);
    let src = parse(&fs::read_to_string(catalog).unwrap());
    let mut caps = NoCaps;
    let document_validation = e.validate_document(&src, &Registry::default(), &mut caps, &mut Context::ordinary()).unwrap();
    if !document_validation.valid {
        for d in document_validation.diagnostics.iter().take(5) {
            eprintln!("source diagnostic [{}] {}", d.code.to_utf8().unwrap_or_default(), d.message.to_utf8().unwrap_or_default());
        }
        std::process::exit(2);
    }
    let prepared = PreparedCoreRecordValues::prepare(&e, src.clone(), &mut Context::ordinary())
        .expect("catalog must prepare against UMF's evaluator");
    for line in std::io::BufReader::new(fs::File::open(cases).unwrap()).lines() {
        let text = line.unwrap();
        let case: serde_json::Value = match serde_json::from_str(&text) {
            Ok(value) => value,
            Err(error) => {
                // Wire-parse refusals happen before any evaluator runs (README probes).
                let id = {
                    let start = text.find("\"id\": \"").map(|i| i + 7).unwrap_or(0);
                    text[start..].find('\"').map(|end| text[start..start + end].to_string()).unwrap_or_default()
                };
                println!("{}", serde_json::json!({"id": id, "umf": "refused", "codes": [format!("WIRE_PARSE {error}")], "error": null}));
                continue;
            }
        };
        let field = case["field"].as_str().unwrap_or_default();
        let (record, _) = field.split_once('-').unwrap_or((field, ""));
        let identity = serde_json::json!({"module": module, "element": record});
        // Mirror runtime_graph_batch_values: uncovered members become explicit-null cells,
        // exactly as PL/pgSQL evaluates missing required properties (authored->name IS NULL).
        let mut entries = vec![serde_json::json!({"field": {"module": module, "element": field}, "state": "present", "value": serde_json::Value::Null})];
        entries[0]["value"] = match literal(&case["value"]) {
            Err(reason) => { println!("{}", serde_json::json!({"id": case["id"], "umf": "refused", "codes": [reason], "error": null})); continue; }
            Ok(value) => value,
        };
        for member in member_ids(&src, module, record) {
            if member != field { entries.push(serde_json::json!({"field": {"module": module, "element": member}, "state": "present", "value": serde_json::Value::Null})); }
        }
        // Required members the case does not probe receive deterministic fillers on both sides.
        for member in member_ids(&src, module, record) {
            if member != field {
                if let Some(cell) = filler_cell(&src, &member) {
                    for entry in entries.iter_mut() {
                        if entry["field"]["element"].as_str() == Some(member.as_str()) {
                            *entry = serde_json::json!({"field": {"module": module, "element": member}, "state": "present", "value": literal(&cell).unwrap_or(serde_json::Value::Null)});
                        }
                    }
                }
            }
        }
        let values = serde_json::Value::Array(entries);
        let outcome = match prepared.evaluate(&e, &parse(&identity.to_string()), &parse(&values.to_string()), &mut Context::ordinary()) {
            Ok(body) => {
                let valid = get(&body, "validation").and_then(|v| get(v, "valid")) == Some(&Value::Bool(true));
                let mut codes = vec![];
                error_codes(&body, &mut codes);
                codes.sort();
                codes.dedup();
                (valid, codes, None)
            }
            Err(error) => (false, vec![], Some(format!("{error:?}"))),
        };
        println!("{}", serde_json::json!({"id": case["id"], "umf": if outcome.0 {"valid"} else {"refused"}, "codes": outcome.1, "error": outcome.2}));
    }
}