// SPDX-License-Identifier: MIT OR Apache-2.0
//! Back-check of stored rows against the contract (the audit the design proposes to write in Weft). Reads a TSV dump of the
//! stored rows (kind, type_id, item key hex, object props, item text, bucket key hex, source key hex, target key hex), re-validates
//! every record with UMF's evaluator, recomputes key tuples and props, and compares. No database access.
use crate::{engine, get, parse, NoCaps};
use serde_json::{json, Value as J};
use std::{collections::HashMap, fs, io::{BufRead, BufReader}, sync::{atomic::{AtomicUsize, Ordering}, Arc}, time::Instant};
use umf_core::{core_key_tuple::prepare_core_key_tuples, registry::Registry, Context, Value};

fn hex(b: &[u8]) -> String { b.iter().map(|x| format!("{x:02x}")).collect() }
fn carrier(c: &J) -> J {
    let t = c["text"].clone();
    match c["kind"].as_str() { Some("string") => json!({"string": t}), Some("integer") => json!({"integerToken": t}), Some("decimal") => json!({"decimalToken": t}),
        Some("boolean") => json!({"boolean": t == "true"}), _ => json!({"unknownCarrier": t}) }
}
fn unesc(s: &str) -> String {
    let mut o = String::with_capacity(s.len());
    let mut it = s.chars();
    while let Some(c) = it.next() {
        if c != '\\' { o.push(c); continue; }
        match it.next() { Some('t') => o.push('\t'), Some('n') => o.push('\n'), Some('r') => o.push('\r'), Some('\\') => o.push('\\'), Some(x) => { o.push('\\'); o.push(x) } None => {} }
    }
    o
}

pub fn run(repo: &str, docpath: &str, ctxpath: &str, dump: &str, threads: usize, sample: usize) {
    let t0 = Instant::now();
    let ctx: J = serde_json::from_str(&fs::read_to_string(ctxpath).unwrap()).unwrap();
    let lines: Vec<String> = BufReader::new(fs::File::open(dump).unwrap()).lines().map(|l| l.unwrap()).enumerate().filter(|(i, _)| i % sample == 0).map(|(_, l)| l).collect();
    let lines = Arc::new(lines);
    let source = Arc::new(fs::read_to_string(docpath).unwrap());
    let ctx = Arc::new(ctx);
    let next = Arc::new(AtomicUsize::new(0));
    let hs: Vec<_> = (0..threads).map(|_| {
        let (lines, next, source, ctx, repo) = (lines.clone(), next.clone(), source.clone(), ctx.clone(), repo.to_string());
        std::thread::spawn(move || {
            let e = engine(&repo);
            let r = Registry::new();
            let mut c = NoCaps;
            let src = parse(&source);
            let dv = e.validate_document(&src, &r, &mut c, &mut Context::ordinary()).unwrap();
            let prepared = prepare_core_key_tuples(&src, &e, &r, &mut c, &mut Context::ordinary()).unwrap();
            let mut bad: HashMap<&'static str, usize> = HashMap::new();
            let mut n = 0usize;
            loop {
                let i = next.fetch_add(1, Ordering::Relaxed);
                if i >= lines.len() { break; }
                let f: Vec<String> = lines[i].split('\t').map(unesc).collect();
                let (kind, item_key_hex, props, item, bucket_key_hex, sk, tk) = (&f[0], &f[2], &f[3], &f[4], &f[5], &f[6], &f[7]);
                let it: J = match serde_json::from_str(item) { Ok(v) => v, Err(_) => { *bad.entry("item_unparsable").or_default() += 1; continue } };
                let body = &it[kind.as_str()];
                // element and key props from the item's own type triple
                let (el, key_id, kprops, pmap): (String, String, Vec<i64>, HashMap<String, i64>) = if kind == "node" {
                    let el = body["type"][2].as_str().unwrap_or("").to_string();
                    let Some(t) = ctx["types"].get(&el) else { *bad.entry("unknown_type").or_default() += 1; continue };
                    let kid = if el == "Document" { "document-key" } else { "folder-key" };
                    (el, kid.into(), t["key_props"].as_array().unwrap().iter().map(|x| x.as_i64().unwrap()).collect(), t["props"].as_object().unwrap().iter().map(|(k, v)| (k.clone(), v.as_i64().unwrap())).collect())
                } else {
                    let rid = body["type"][2].as_str().unwrap_or("").to_string();
                    let Some(rl) = ctx["rels"].get(&rid) else { *bad.entry("unknown_type").or_default() += 1; continue };
                    let el = if rid == "links" { "Link" } else { "Membership" };
                    (el.into(), if rid == "links" { "link-key" } else { "membership-key" }.into(), vec![rl["key_prop"].as_i64().unwrap()], HashMap::new())
                };
                let cells = body["key"].as_array().cloned().unwrap_or_default();
                let texts: Vec<J> = cells.iter().map(|c| json!({"string": c["text"]})).collect();
                // (A2) value validity by UMF's evaluator
                let mut fields: Vec<J> = vec![];
                let kn: &[&str] = if kind == "node" { &["project", "id"] } else { &["id"] };
                for (k, c) in kn.iter().zip(cells.iter()) { fields.push(json!({"field": {"module": "docs", "element": format!("{el}-{k}")}, "state": "present", "value": carrier(c)})); }
                if let Some(vs) = body["values"].as_object() { for (k, c) in vs { fields.push(json!({"field": {"module": "docs", "element": format!("{el}-{k}")}, "state": "present", "value": carrier(c)})); } }
                #[cfg(feature = "patched")]
                {
                    let ok = umf_core::record_values::evaluate_core_record_values_body(&e, &src, &parse(&json!({"module": "docs", "element": el}).to_string()), &parse(&J::Array(fields).to_string()), &dv, &mut Context::ordinary(), false)
                        .ok().and_then(|b| get(&b, "validation").and_then(|v| get(v, "valid")).cloned()) == Some(Value::Bool(true));
                    if !ok { *bad.entry("value_invalid").or_default() += 1; }
                }
                #[cfg(not(feature = "patched"))]
                { let _ = (&fields, &dv); }
                // (A3) key tuple recomputed
                let keyid = json!({"module": "docs", "element": el, "key": key_id});
                match prepared.encode_hex(&parse(&keyid.to_string()), &parse(&J::Array(texts).to_string()), &e, &r, &mut c, &mut Context::ordinary()) {
                    Ok(Value::String(h)) => {
                        let h = h.to_utf8().unwrap();
                        if &h != item_key_hex { *bad.entry("item_key_differs").or_default() += 1; }
                        if bucket_key_hex != &hex(format!("umf-key-tuple-v1:hex:{h}").as_bytes()) { *bad.entry("bucket_key_differs").or_default() += 1; }
                    }
                    _ => { *bad.entry("key_refused").or_default() += 1; }
                }
                // (A4) props map equals the one recomputed from the item
                let pj: J = serde_json::from_str(props).unwrap_or(J::Null);
                let mut want = serde_json::Map::new();
                if kind == "node" {
                    for (k, c) in kprops.iter().zip(cells.iter()) { want.insert(k.to_string(), c.clone()); }
                    if let Some(vs) = body["values"].as_object() { for (k, c) in vs { if let Some(id) = pmap.get(k) { want.insert(id.to_string(), c.clone()); } } }
                } else { want.insert(kprops[0].to_string(), cells[0].clone()); }
                if pj != J::Object(want) { *bad.entry("props_differ").or_default() += 1; }
                // (A5) link ends: edge endpoint keys equal the item's source and target keys
                if kind == "link" {
                    let ends = |side: &J| -> String { let a = side["key"].as_array().cloned().unwrap_or_default(); hex(&[]).to_string() + &a.len().to_string() };
                    let _ = ends;
                    let mut mk = |side: &J, el: &str| -> Option<String> {
                        let t: Vec<J> = side["key"].as_array()?.iter().map(|c| json!({"string": c["text"]})).collect();
                        let kid = if el == "Document" { "document-key" } else { "folder-key" };
                        match prepared.encode_hex(&parse(&json!({"module": "docs", "element": el, "key": kid}).to_string()), &parse(&J::Array(t).to_string()), &e, &r, &mut c, &mut Context::ordinary()) { Ok(Value::String(h)) => h.to_utf8().ok(), _ => None }
                    };
                    let rid = body["type"][2].as_str().unwrap_or("");
                    let (se, te) = (ctx["rels"][rid]["src"].as_str().unwrap_or(""), ctx["rels"][rid]["tgt"].as_str().unwrap_or(""));
                    if body["source"]["type"][2] != se || body["target"]["type"][2] != te { *bad.entry("endpoint_types").or_default() += 1; }
                    if mk(&body["source"], se).as_deref() != Some(sk.as_str()) { *bad.entry("edge_source_differs").or_default() += 1; }
                    if mk(&body["target"], te).as_deref() != Some(tk.as_str()) { *bad.entry("edge_target_differs").or_default() += 1; }
                }
                n += 1;
            }
            (n, bad)
        })
    }).collect();
    let mut total = 0; let mut all: HashMap<&'static str, usize> = HashMap::new();
    for h in hs { let (n, b) = h.join().unwrap(); total += n; for (k, v) in b { *all.entry(k).or_default() += v; } }
    let mut v: Vec<_> = all.into_iter().collect(); v.sort();
    println!("AUDIT records={total} sample=1/{sample} threads={threads} findings={:?} seconds={:.2}", v, t0.elapsed().as_secs_f64());
}
