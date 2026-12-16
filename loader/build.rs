// SPDX-License-Identifier: MIT OR Apache-2.0
//! Embed the umf-core git revision pinned in Cargo.toml at build time as
//! `TRUSS_LOADER_UMF_PINNED_REV`. The L3b skew gate compares the installation
//! marker against this compiled-dependency pin, never against a runtime resource
//! checkout's git HEAD: the crate links the pinned revision regardless of which
//! sibling checkout sits on disk (review L3b, /tmp/truss-loader-review-1.md).
use std::path::Path;

fn main() {
    println!("cargo:rerun-if-changed=Cargo.toml");
    let manifest = std::fs::read_to_string(Path::new(env!("CARGO_MANIFEST_DIR")).join("Cargo.toml"))
        .expect("build.rs must read Cargo.toml to embed the pinned UMF revision");
    let line = manifest
        .lines()
        .map(str::trim)
        .find(|l| l.starts_with("umf-core") && l.contains("rev ="))
        .unwrap_or_else(|| panic!("Cargo.toml must pin umf-core with a git rev"));
    let (_, rest) = line.split_once("rev = \"").unwrap();
    let rev = rest.split('"').next().unwrap_or("");
    if rev.len() != 40 || !rev.chars().all(|c| c.is_ascii_hexdigit()) {
        panic!("the umf-core pin in Cargo.toml is not a 40-character hex revision: {rev:?}");
    }
    println!("cargo:rustc-env=TRUSS_LOADER_UMF_PINNED_REV={rev}");
}