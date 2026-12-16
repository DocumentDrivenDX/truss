// SPDX-License-Identifier: MIT OR Apache-2.0
//! Throughput probe: validate a corpus with UMF's native dataset-value validator
//! (record values, key tuples) on T threads; no database involved.
//! usage: umf-loader UMF_REPO DOC.json CORPUS_DIR THREADS BATCH [compact]
use std::{fs, io::BufRead, sync::Arc, time::Instant};
use umf_core::{
    core_key_tuple::prepare_core_key_tuples,
    dataset_values::{CoreDatasetValueCompactValidator, CoreDatasetValueValidator},
    engine::{Capabilities, Engine, ResourceSet, SemanticContext},
    error::Diagnostic,
    registry::Registry,
    serialization::{read_json_value, Format},
    Context, Utf16, Value,
};

pub struct NoCaps;
impl Capabilities for NoCaps {
    fn validate_extension(&mut self, _: u64, _: &Value, _: &SemanticContext) -> Result<Vec<Diagnostic>, Utf16> {
        Ok(vec![])
    }
}
pub fn parse(text: &str) -> Value {
    read_json_value(&text.encode_utf16().collect::<Vec<_>>(), Format::Json, &mut Context::ordinary()).unwrap()
}
pub fn engine(repo: &str) -> Engine {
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
    )
    .unwrap()
}
pub fn get<'a>(v: &'a Value, n: &str) -> Option<&'a Value> {
    match v {
        Value::Object(m) => m.iter().find(|(k, _)| k == &Utf16::from(n)).map(|(_, v)| v),
        _ => None,
    }
}
fn record(r: &serde_json::Value) -> serde_json::Value {
    use serde_json::json;
    let kind = r["k"].as_str().unwrap();
    let (el, fields): (&str, Vec<(&str, Option<&str>)>) = match kind {
        "doc" => ("Document", vec![("project", r["p"].as_str()), ("id", r["i"].as_str()), ("title", r["t"].as_str()), ("note", r["n"].as_str())]),
        _ => ("Folder", vec![("project", r["p"].as_str()), ("id", r["i"].as_str()), ("name", r["t"].as_str())]),
    };
    let values: Vec<_> = fields
        .into_iter()
        .filter_map(|(n, v)| v.map(|v| json!({"field": {"module": "docs", "element": format!("{el}-{n}")}, "state": "present", "value": {"string": v}})))
        .collect();
    json!({"instanceId": format!("{kind}/{}", r["s"]), "identity": {"module": "docs", "element": el}, "values": values})
}
fn key_input(r: &serde_json::Value) -> (&'static str, &'static str, serde_json::Value) {
    let el = if r["k"] == "doc" { "Document" } else { "Folder" };
    let key = if r["k"] == "doc" { "document-key" } else { "folder-key" };
    (el, key, serde_json::json!([{"string": r["p"]}, {"string": r["i"]}]))
}
mod rows;
mod audit;
fn main() {
    let a: Vec<String> = std::env::args().collect();
    let (repo, doc, dir, threads, batch) = (&a[1], &a[2], &a[3], a[4].parse::<usize>().unwrap(), a[5].parse::<usize>().unwrap());
    let mode = a.get(6).cloned().unwrap_or_default();
    #[cfg(feature = "patched")]
    if mode == "values" {
        // usage: umf-loader UMF_REPO DOC.json CASES.jsonl 1 1 values   (each line: {"field": "Document-title", "value": <UMF value carrier>})
        let e = engine(repo);
        let r = Registry::new();
        let mut c = NoCaps;
        let src = parse(&fs::read_to_string(doc).unwrap());
        let dv = e.validate_document(&src, &r, &mut c, &mut Context::ordinary()).unwrap();
        for l in std::io::BufReader::new(fs::File::open(dir).unwrap()).lines() {
            let case: serde_json::Value = serde_json::from_str(&l.unwrap()).unwrap();
            let mut fields = vec![serde_json::json!({"field": {"module": "docs", "element": "Document-project"}, "state": "present", "value": {"string": "p"}}),
                                  serde_json::json!({"field": {"module": "docs", "element": "Document-id"}, "state": "present", "value": {"string": "i"}})];
            if case["field"] != serde_json::Value::Null { fields.push(serde_json::json!({"field": {"module": "docs", "element": case["field"]}, "state": case.get("state").cloned().unwrap_or("present".into()), "value": case["value"]})); }
            let id = parse(&serde_json::json!({"module": "docs", "element": "Document"}).to_string());
            let v = parse(&serde_json::Value::Array(fields).to_string());
            let ok = match umf_core::record_values::evaluate_core_record_values_body(&e, &src, &id, &v, &dv, &mut Context::ordinary(), true) {
                Ok(b) => get(&b, "validation").and_then(|v| get(v, "valid")) == Some(&Value::Bool(true)),
                Err(_) => false };
            println!("{}", if ok { "valid" } else { "invalid" });
        }
        return;
    }
    if mode == "audit" {
        // usage: umf-loader UMF_REPO DOC.json _ THREADS _ audit CONTEXT.json DUMP.tsv SAMPLE_EVERY
        return audit::run(repo, doc, &a[7], &a[8], threads, a[9].parse().unwrap());
    }
    if mode == "rows" {
        // usage: umf-loader UMF_REPO DOC.json CORPUS_DIR THREADS BATCH rows CONTEXT.json OUT_DIR XID [novalidate]
        return rows::run(repo, doc, dir, threads, &a[7], &a[8], &a[9], a.get(10).map(|s| s == "novalidate").unwrap_or(false));
    }
    let compact = mode == "compact";
    let keys_only = mode == "keys";
    if mode == "probe" {
        let e = engine(repo);
        let r = Registry::new();
        let mut c = NoCaps;
        let src = parse(&fs::read_to_string(doc).unwrap());
        let t = Instant::now();
        for _ in 0..5 { e.validate_document(&src, &r, &mut c, &mut Context::ordinary()).unwrap(); }
        println!("validate_document: {:.1} ms per call", t.elapsed().as_secs_f64() * 200.0);
        let rec = record(&serde_json::json!({"k":"doc","s":1,"p":"scope-00","i":"000001","t":"x","n":"y"}));
        let t = Instant::now();
        for _ in 0..5 {
            umf_core::record_values::validate_core_record_values(&e, &src, &parse(&rec["identity"].to_string()), &parse(&rec["values"].to_string()), &mut Context::ordinary()).unwrap();
        }
        println!("validate_core_record_values: {:.1} ms per call", t.elapsed().as_secs_f64() * 200.0);
        return;
    }
    #[cfg(feature = "patched")]
    if mode == "prepared" {
        // Source validated once; per-record evaluation through the (locally exposed) record-value evaluator.
        let e = engine(repo);
        let r = Registry::new();
        let mut c = NoCaps;
        let src = parse(&fs::read_to_string(doc).unwrap());
        let dv = e.validate_document(&src, &r, &mut c, &mut Context::ordinary()).unwrap();
        let rec = record(&serde_json::json!({"k":"doc","s":1,"p":"scope-00","i":"000001","t":"x","n":"y"}));
        let id = parse(&rec["identity"].to_string());
        let vals = parse(&rec["values"].to_string());
        let n = 2000;
        let t = Instant::now();
        for _ in 0..n {
            umf_core::record_values::evaluate_core_record_values_body(&e, &src, &id, &vals, &dv, &mut Context::ordinary(), true).unwrap();
        }
        println!("evaluate_core_record_values_body (source prepared once): {:.3} ms per record", t.elapsed().as_secs_f64() * 1000.0 / n as f64);
        return;
    }
    let t_read = Instant::now();
    let mut recs: Vec<serde_json::Value> = vec![];
    for e in fs::read_dir(dir).unwrap() {
        let p = e.unwrap().path();
        let n = p.file_name().unwrap().to_str().unwrap().to_string();
        if n.starts_with("docs.") || n == "folders.jsonl" {
            for l in std::io::BufReader::new(fs::File::open(&p).unwrap()).lines() {
                recs.push(serde_json::from_str(&l.unwrap()).unwrap());
            }
        }
    }
    let source = Arc::new(fs::read_to_string(doc).unwrap());
    eprintln!("read {} records in {:.2}s", recs.len(), t_read.elapsed().as_secs_f64());
    let recs = Arc::new(recs);
    let t0 = Instant::now();
    let chunks: Vec<(usize, usize)> = (0..recs.len()).step_by(batch).map(|s| (s, (s + batch).min(recs.len()))).collect();
    let chunks = Arc::new(chunks);
    let next = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let hs: Vec<_> = (0..threads)
        .map(|_| {
            let (recs, chunks, next, source, repo) = (recs.clone(), chunks.clone(), next.clone(), source.clone(), repo.clone());
            std::thread::spawn(move || {
                let e = engine(&repo);
                let r = Registry::new();
                let mut c = NoCaps;
                let src = parse(&source);
                let full = CoreDatasetValueValidator::new(&e, &mut Context::ordinary()).unwrap();
                let prepared = prepare_core_key_tuples(&src, &e, &r, &mut c, &mut Context::ordinary()).unwrap();
                let comp = CoreDatasetValueCompactValidator::new(&e, &mut Context::ordinary()).unwrap();
                let (mut n, mut bad, mut keys, mut bytes) = (0usize, 0usize, 0usize, 0usize);
                loop {
                    let i = next.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                    if i >= chunks.len() { break; }
                    let (s, t) = chunks[i];
                    if keys_only {
                        for rec in &recs[s..t] {
                            let (el, key, vals) = key_input(rec);
                            let identity = parse(&serde_json::json!({"module":"docs","element":el,"key":key}).to_string());
                            let values = parse(&vals.to_string());
                            match prepared.encode_hex(&identity, &values, &e, &r, &mut c, &mut Context::ordinary()) {
                                Ok(h) => { n += 1; if let Value::String(x) = &h { bytes += x.len(); } keys += 1; }
                                Err(er) => { eprintln!("refused: {} {}", er.code, er.message.to_utf8().unwrap_or_default()); bad += 1; }
                            }
                        }
                        continue;
                    }
                    let rs: Vec<_> = recs[s..t].iter().map(record).collect();
                    let input = serde_json::json!({"scope": {"id": "bulk", "closure": "supplied-dataset-only"}, "context": {}, "records": rs, "relationships": []});
                    let input = parse(&input.to_string());
                    let out = if compact { comp.validate(&src, &input, &e, &r, &mut c, &mut Context::ordinary()) } else { full.validate(&src, &input, &e, &r, &mut c, &mut Context::ordinary()) };
                    match out {
                        Ok(v) => {
                            n += t - s;
                            if let Some(Value::Array(k)) = get(&v, "keys") { keys += k.len(); }
                            if let Some(dv) = get(&v, "datasetValidation") { if get(dv, "valid") != Some(&Value::Bool(true)) { bad += 1; } }
                            bytes += 1;
                        }
                        Err(er) => { eprintln!("refused: {} {} {}", er.code, er.message.to_utf8().unwrap_or_default(), er.path.to_utf8().unwrap_or_default()); bad += 1; break; }
                    }
                }
                (n, bad, keys, bytes)
            })
        })
        .collect();
    let (mut n, mut bad, mut keys) = (0, 0, 0);
    for h in hs { let (a, b, c, _) = h.join().unwrap(); n += a; bad += b; keys += c; }
    let t = t0.elapsed().as_secs_f64();
    println!("threads={threads} batch={batch} compact={compact} records={n} bad_batches={bad} keys={keys} seconds={t:.2} records_per_s={:.0} per_core_per_s={:.0}", n as f64 / t, n as f64 / t / threads as f64);
}
