// SPDX-License-Identifier: MIT OR Apache-2.0
//! App-side row builder: validates, derives key tuples with UMF's native library and writes the five
//! tables' rows as COPY text files, ready for N concurrent COPY sessions. No database access.
use crate::{engine, get, parse, NoCaps};
use serde_json::{json, Value as J};
use sha2::{Digest, Sha256};
use std::{collections::HashMap, fs, io::{BufRead, BufWriter, Write}, sync::Arc, time::Instant};
use umf_core::{core_key_tuple::prepare_core_key_tuples, registry::Registry, Context, Value};

fn hex(b: &[u8]) -> String { b.iter().map(|x| format!("{x:02x}")).collect() }
fn unhex(s: &str) -> Vec<u8> { (0..s.len()).step_by(2).map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap()).collect() }
fn sha(b: &[u8]) -> String { hex(&Sha256::digest(b)) }
/// PostgreSQL jsonb::text: object keys ordered by (length, bytes); ", " and ": " separators.
pub fn jb(v: &J) -> String {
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
fn esc(s: &str) -> String { s.replace('\\', "\\\\").replace('\t', "\\t").replace('\n', "\\n").replace('\r', "\\r") }
fn cell(s: &str) -> J { json!({"kind": "string", "text": s}) }

struct Typ { type_id: i64, key_num: i64, doc: String, module: String, ns: String, key_props: Vec<i64>, props: HashMap<String, i64> }
struct Rel { rel_type: i64, assoc: i64, key_num: i64, doc: String, module: String, id: String, ns: String, key_prop: i64, src: String, tgt: String }

fn validate(e: &umf_core::Engine, src: &Value, id: &Value, vals: &Value, dv: &umf_core::Validation) -> bool {
    let _ = (e, src, id, vals, dv);
    #[cfg(feature = "patched")]
    {
        let body = umf_core::record_values::evaluate_core_record_values_body(e, src, id, vals, dv, &mut Context::ordinary(), false);  // compact=false: the body the public API wraps (no sourceRef)
        if std::env::var("UMF_DEBUG").is_ok() { match &body { Ok(b) => eprintln!("body: {}", umf_core::serialization::write_json_value(b, umf_core::serialization::Format::Json, &mut Context::ordinary()).map(|t| t.to_utf8().unwrap_or_default()).unwrap_or_default()), Err(er) => eprintln!("err {} {}", er.code, er.message.to_utf8().unwrap_or_default()) } }
        return match body { Ok(b) => get(&b, "validation").and_then(|v| get(v, "valid")) == Some(&Value::Bool(true)), Err(_) => false };
    }
    #[allow(unreachable_code)]
    true
}

pub fn run(repo: &str, docpath: &str, dir: &str, threads: usize, ctxpath: &str, out: &str, xid: &str, novalidate: bool) {
    let t0 = Instant::now();
    let ctx: J = serde_json::from_str(&fs::read_to_string(ctxpath).unwrap()).unwrap();
    let idbase = ctx["idbase"].as_i64().unwrap();
    let rev = ctx["rev"].as_i64().unwrap();
    let ts = ctx["ts"].as_str().unwrap().to_string();
    let mk = |v: &J| Typ { type_id: v["type_id"].as_i64().unwrap(), key_num: v["key_num"].as_i64().unwrap(), doc: v["doc"].as_str().unwrap().into(), module: v["module"].as_str().unwrap().into(), ns: v["ns"].as_str().unwrap().into(),
        key_props: v["key_props"].as_array().unwrap().iter().map(|x| x.as_i64().unwrap()).collect(), props: v["props"].as_object().unwrap().iter().map(|(k, v)| (k.clone(), v.as_i64().unwrap())).collect() };
    let types: HashMap<String, Typ> = ctx["types"].as_object().unwrap().iter().map(|(k, v)| (k.clone(), mk(v))).collect();
    let rels: HashMap<String, Rel> = ctx["rels"].as_object().unwrap().iter().map(|(k, v)| (k.clone(), Rel { rel_type: v["rel_type"].as_i64().unwrap(), assoc: v["assoc"].as_i64().unwrap(), key_num: v["key_num"].as_i64().unwrap(), doc: v["doc"].as_str().unwrap().into(), module: v["module"].as_str().unwrap().into(), id: k.clone(), ns: v["ns"].as_str().unwrap().into(), key_prop: v["key_prop"].as_i64().unwrap(), src: v["src"].as_str().unwrap().into(), tgt: v["tgt"].as_str().unwrap().into() })).collect();
    fs::create_dir_all(out).unwrap();
    // read every shard (file-parallel), then node map
    let mut files: Vec<String> = fs::read_dir(dir).unwrap().map(|e| e.unwrap().path().to_str().unwrap().to_string()).filter(|p| p.contains("/docs.") || p.contains("/folders.") || p.contains("/links.")).collect();
    files.sort();
    let files = Arc::new(files);
    let next = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let source = fs::read_to_string(docpath).unwrap();
    // Refuse NUL before any other work: UMF accepts U+0000 in a string, PostgreSQL jsonb and text cannot store it.
    for f in files.iter() {
        for (n, l) in std::io::BufReader::new(fs::File::open(f).unwrap()).lines().enumerate() {
            let l = l.unwrap();
            if l.contains("\\u0000") || l.contains('\0') {
                eprintln!("LOADER_NUL_REFUSED {f}:{}: a string contains U+0000, which the database cannot store; nothing was loaded", n + 1);
                std::process::exit(3);
            }
        }
    }
    // Pass 1: nodes -> id map (project,id,kind) -> (type element, oid)
    let mut node_ids: HashMap<(String, String, bool), (String, i64)> = HashMap::new();
    for f in files.iter().filter(|f| f.contains("/docs.") || f.contains("/folders.")) {
        for l in std::io::BufReader::new(fs::File::open(f).unwrap()).lines() {
            let r: J = serde_json::from_str(&l.unwrap()).unwrap();
            let doc = r["k"] == "doc";
            let seq = r["s"].as_i64().unwrap();
            node_ids.insert((r["p"].as_str().unwrap().into(), r["i"].as_str().unwrap().into(), doc), (if doc { "Document" } else { "Folder" }.into(), if doc { idbase + 1000 + seq } else { idbase + seq }));
        }
    }
    let node_ids = Arc::new(node_ids);
    eprintln!("pass1 {:.2}s nodes={}", t0.elapsed().as_secs_f64(), node_ids.len());
    let (types, rels) = (Arc::new(types), Arc::new(rels));
    let hs: Vec<_> = (0..threads).map(|tid| {
        let (files, next, node_ids, types, rels) = (files.clone(), next.clone(), node_ids.clone(), types.clone(), rels.clone());
        let (repo, source, out, xid, ts) = (repo.to_string(), source.clone(), out.to_string(), xid.to_string(), ts.clone());
        std::thread::spawn(move || {
            let e = engine(&repo);
            let r = Registry::new();
            let mut c = NoCaps;
            let src = parse(&source);
            let dv = e.validate_document(&src, &r, &mut c, &mut Context::ordinary()).unwrap();
            let prepared = prepare_core_key_tuples(&src, &e, &r, &mut c, &mut Context::ordinary()).unwrap();
            let ch: usize = std::env::var("UMF_CHUNK").ok().and_then(|v| v.parse().ok()).unwrap_or(usize::MAX);
            let mut k = 0usize;
            let w = |n: &str, k: usize| BufWriter::with_capacity(1 << 20, fs::File::create(format!("{out}/{n}.{tid}.{k}")).unwrap());
            let (mut wo, mut wg, mut wb, mut wi, mut we) = (w("object", k), w("guard", k), w("bucket", k), w("item", k), w("edge", k));
            let mut in_chunk = 0usize;
            let (mut n, mut bad) = (0usize, 0usize);
            let profile = hex(br#"{"profile":"truss-graph-copy-key/0.1"}"#);
            loop {
                let fi = next.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                if fi >= files.len() { break; }
                for l in std::io::BufReader::new(fs::File::open(&files[fi]).unwrap()).lines() {
                    let rec: J = serde_json::from_str(&l.unwrap()).unwrap();
                    let kind = rec["k"].as_str().unwrap();
                    let seq = rec["s"].as_i64().unwrap();
                    let (is_link, el_or_rel) = match kind { "doc" => (false, "Document"), "folder" => (false, "Folder"), k => (true, k) };
                    if !is_link {
                        let t = &types[el_or_rel];
                        let (kp, vals): (&[(&str, &str)], Vec<(&str, &str)>) = if kind == "doc" { (&[("project", "p"), ("id", "i")], vec![("title", "t"), ("note", "n")]) } else { (&[("project", "p"), ("id", "i")], vec![("name", "t")]) };
                        let key = json!([cell(rec[kp[0].1].as_str().unwrap()), cell(rec[kp[1].1].as_str().unwrap())]);
                        let keyid = json!({"module": "docs", "element": el_or_rel, "key": if kind == "doc" { "document-key" } else { "folder-key" }});
                        let kvals = json!([{"string": rec["p"]}, {"string": rec["i"]}]);
                        let hexv = prepared.encode_hex(&parse(&keyid.to_string()), &parse(&kvals.to_string()), &e, &r, &mut c, &mut Context::ordinary());
                        let Ok(Value::String(h)) = hexv else { bad += 1; continue };
                        let keybytes = unhex(&h.to_utf8().unwrap());
                        if !novalidate {
                            let present: Vec<J> = std::iter::once(("project", &rec["p"])).chain(std::iter::once(("id", &rec["i"]))).chain(vals.iter().map(|(n, k)| (*n, &rec[*k]))).filter(|(_, v)| v.is_string() || true).map(|(n, v)| json!({"field": {"module": "docs", "element": format!("{el_or_rel}-{n}")}, "state": "present", "value": {"string": v.as_str().unwrap_or("")}})).collect();
                            if !validate(&e, &src, &parse(&json!({"module": "docs", "element": el_or_rel}).to_string()), &parse(&J::Array(present).to_string()), &dv) { bad += 1; continue; }
                        }
                        let oid = if kind == "doc" { idbase + 1000 + seq } else { idbase + seq };
                        let mut props = serde_json::Map::new();
                        let mut named = serde_json::Map::new();
                        props.insert(t.key_props[0].to_string(), key[0].clone());
                        props.insert(t.key_props[1].to_string(), key[1].clone());
                        for (n, k) in &vals { let cl = cell(rec[*k].as_str().unwrap_or("")); props.insert(t.props[*n].to_string(), cl.clone()); named.insert(n.to_string(), cl); }
                        let item = jb(&json!({"node": {"type": [t.doc, t.module, el_or_rel], "key": key, "values": named, "version": "1"}}));
                        let transport = format!("umf-key-tuple-v1:hex:{}", hex(&keybytes));
                        writeln!(wo, "{oid}\t{}\t{}\t\\N\t\\N\t\\N\t{rev}\t1\t{ts}\t{ts}", t.type_id, esc(&jb(&J::Object(props)))).unwrap();
                        writeln!(wg, "\\\\x{}\t\\\\x{}\t0", sha(&unhex(&t.ns)), sha(transport.as_bytes())).unwrap();
                        writeln!(wb, "{oid}\t{}\t{}\t{oid}\t\\\\x{}\t\\\\x{}\t\\\\x{profile}", t.type_id, t.key_num, t.ns, hex(transport.as_bytes())).unwrap();
                        writeln!(wi, "node\t{}\t\\\\x{}\tt\t{oid}\t\\N\t1\t{xid}\t{}", t.type_id, hex(&keybytes), esc(&item)).unwrap();
                        n += 1; in_chunk += 1;
                    } else {
                        let rl = &rels[el_or_rel];
                        let (sk, tk) = ((rec["sp"].as_str().unwrap().to_string(), rec["si"].as_str().unwrap().to_string()), (rec["tp"].as_str().unwrap().to_string(), rec["ti"].as_str().unwrap().to_string()));
                        let s = node_ids.get(&(sk.0.clone(), sk.1.clone(), true));
                        let tg = node_ids.get(&(tk.0.clone(), tk.1.clone(), rl.tgt == "Document"));
                        let (Some(s), Some(tg)) = (s, tg) else { bad += 1; continue };
                        if s.0 != rl.src || tg.0 != rl.tgt { bad += 1; continue; }
                        let lkey = cell(rec["l"].as_str().unwrap());
                        let aelem = if el_or_rel == "links" { "Link" } else { "Membership" };
                        let keyid = json!({"module": "docs", "element": aelem, "key": if aelem == "Link" { "link-key" } else { "membership-key" }});
                        let hexv = prepared.encode_hex(&parse(&keyid.to_string()), &parse(&json!([{"string": rec["l"]}]).to_string()), &e, &r, &mut c, &mut Context::ordinary());
                        let Ok(Value::String(h)) = hexv else { bad += 1; continue };
                        let keybytes = unhex(&h.to_utf8().unwrap());
                        if !novalidate {
                            let present = json!([{"field": {"module": "docs", "element": format!("{aelem}-id")}, "state": "present", "value": {"string": rec["l"]}}]);
                            if !validate(&e, &src, &parse(&json!({"module": "docs", "element": aelem}).to_string()), &parse(&present.to_string()), &dv) { bad += 1; continue; }
                        }
                        let oid = idbase + 101000 + seq;
                        let eid = idbase + 600000 + seq;
                        let (stype, ttype) = (types[&rl.src].type_id, types[&rl.tgt].type_id);
                        let item = jb(&json!({"link": {"type": [rl.doc, rl.module, rl.id], "key": [lkey], "values": {},
                            "source": {"type": [types[&rl.src].doc, types[&rl.src].module, rl.src], "key": [cell(&sk.0), cell(&sk.1)]},
                            "target": {"type": [types[&rl.tgt].doc, types[&rl.tgt].module, rl.tgt], "key": [cell(&tk.0), cell(&tk.1)]}, "version": "1"}}));
                        let transport = format!("umf-key-tuple-v1:hex:{}", hex(&keybytes));
                        writeln!(wo, "{oid}\t{}\t{}\t\\N\t\\N\t\\N\t{rev}\t1\t{ts}\t{ts}", rl.assoc, esc(&jb(&json!({ rl.key_prop.to_string(): lkey })))).unwrap();
                        writeln!(wg, "\\\\x{}\t\\\\x{}\t0", sha(&unhex(&rl.ns)), sha(transport.as_bytes())).unwrap();
                        writeln!(wb, "{oid}\t{}\t{}\t{oid}\t\\\\x{}\t\\\\x{}\t\\\\x{profile}", rl.assoc, rl.key_num, rl.ns, hex(transport.as_bytes())).unwrap();
                        writeln!(we, "{eid}\t{}\t{}\t{stype}\t{}\t{ttype}\t{}\t{rev}", rl.rel_type, s.1, tg.1, rec["l"].as_str().unwrap()).unwrap();
                        in_chunk += 1;
                        writeln!(wi, "link\t{}\t\\\\x{}\tt\t{oid}\t{eid}\t1\t{xid}\t{}", rl.rel_type, hex(&keybytes), esc(&item)).unwrap();
                        n += 1;
                    }
                    if in_chunk >= ch {
                        for x in [&mut wo, &mut wg, &mut wb, &mut wi, &mut we] { x.flush().unwrap(); }
                        println!("CHUNK {tid}.{k}");
                        k += 1; in_chunk = 0;
                        wo = w("object", k); wg = w("guard", k); wb = w("bucket", k); wi = w("item", k); we = w("edge", k);
                    }
                }
            }
            for x in [&mut wo, &mut wg, &mut wb, &mut wi, &mut we] { x.flush().unwrap(); }
            println!("CHUNK {tid}.{k}");
            (n, bad)
        })
    }).collect();
    let (mut n, mut bad) = (0, 0);
    for h in hs { let (a, b) = h.join().unwrap(); n += a; bad += b; }
    println!("ROWS records={n} refused={bad} threads={threads} seconds={:.2}", t0.elapsed().as_secs_f64());
}
