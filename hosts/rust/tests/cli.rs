// SPDX-License-Identifier: MIT OR Apache-2.0
//! CONTRACT-015 integration tests for the Rust host. Requires TRUSS_TEST_DATABASE_URL
//! (see scripts/with-host-test-cluster.py).

use serde_json::Value;
use std::process::Command;

fn admin_url() -> String {
    std::env::var("TRUSS_TEST_DATABASE_URL")
        .expect("TRUSS_TEST_DATABASE_URL is required; run under scripts/with-host-test-cluster.py")
}

/// Replace the database name in a pgserver URL (postgresql://user:@/db?host=...).
fn database_url(name: &str) -> String {
    let admin = admin_url();
    let (prefix, rest) = admin.split_once(":@/").expect("pgserver socket URL");
    let query = rest.split_once('?').map(|(_, q)| q).unwrap_or("");
    format!("{prefix}:@/{name}?{query}")
}

async fn exec(url: &str, sql: &str) {
    let (client, connection) = tokio_postgres::connect(url, tokio_postgres::NoTls).await.unwrap();
    let driver = tokio::spawn(connection);
    client.batch_execute(sql).await.unwrap();
    drop(client);
    driver.await.unwrap().unwrap();
}

/// Create a fresh database with optional setup SQL; returns its URL.
async fn fresh_database(name: &str, setup: &str) -> String {
    let admin = admin_url();
    exec(&admin, &format!("DROP DATABASE IF EXISTS {name}")).await;
    exec(&admin, &format!("CREATE DATABASE {name}")).await;
    let url = database_url(name);
    if !setup.is_empty() {
        exec(&url, setup).await;
    }
    url
}

fn run_cli(args: &[&str]) -> (i32, Value, String) {
    let output = Command::new(env!("CARGO_BIN_EXE_truss"))
        .args(args)
        .env_remove("PGHOST")
        .output()
        .unwrap();
    let stdout = String::from_utf8(output.stdout).unwrap();
    let stderr = String::from_utf8(output.stderr).unwrap();
    let value = serde_json::from_str(stdout.trim()).unwrap_or(Value::Null);
    (output.status.code().unwrap(), value, stdout + &stderr)
}

fn kinds(outcome: &Value) -> Vec<Value> {
    outcome["value"]["relations"].as_array().unwrap().iter().map(|r| r["kind"].clone()).collect()
}

// @covers CONTRACT-015-AC1
#[tokio::test]
async fn inspect_empty_database() {
    for (name, setup) in [
        ("rust_empty", ""),
        ("rust_decoy", "CREATE SCHEMA other; CREATE TABLE other.schema_head ()"),
    ] {
        let url = fresh_database(name, setup).await;
        let (code, outcome, _) = run_cli(&["inspect-installation", "--database-url", &url]);
        assert_eq!(code, 0, "{outcome}");
        assert_eq!(outcome["outcome"], "ok");
        assert_eq!(outcome["value"]["namespace_present"], false);
        assert!(kinds(&outcome).iter().all(Value::is_null));
    }
}

// @covers CONTRACT-015-AC2
#[tokio::test]
async fn inspect_partial_installation() {
    let url = fresh_database(
        "rust_partial",
        "CREATE SCHEMA truss; CREATE TABLE truss.schema_head (); CREATE VIEW truss.object AS SELECT 1 AS x",
    )
    .await;
    let (code, outcome, _) = run_cli(&["inspect-installation", "--database-url", &url]);
    assert_eq!(code, 0);
    assert_eq!(outcome["value"]["namespace_present"], true);
    let kinds = kinds(&outcome);
    assert_eq!(kinds[0], "r");
    assert_eq!(kinds[5], "v");
    assert!(kinds[1..5].iter().all(Value::is_null));
}

// @covers CONTRACT-015-AC6
#[tokio::test]
async fn cli_exit_codes() {
    let url = fresh_database("rust_cli", "").await;
    let with_password = url.replacen(":@/", ":s3cret-pw@/", 1);
    let (code, outcome, all) = run_cli(&["inspect-installation", "--database-url", &with_password]);
    assert_eq!((code, outcome["outcome"].as_str()), (0, Some("ok")));
    assert!(!all.contains("s3cret-pw"));

    let unreachable = "postgresql://postgres:s3cret-pw@/postgres?host=/nonexistent-truss-socket";
    let (code, outcome, all) = run_cli(&["inspect-installation", "--database-url", unreachable]);
    assert_eq!(code, 1);
    assert_eq!(outcome["class"], "connection_failed");
    assert!(!all.contains("s3cret-pw"));

    let (code, _, _) = run_cli(&["inspect-installation"]);
    assert_eq!(code, 3);
    let (code, _, _) = run_cli(&["no-such-operation", "--database-url", &url]);
    assert_eq!(code, 3);
}

// @covers CONTRACT-015-AC5
#[tokio::test]
async fn library_preserves_caller_transaction() {
    let url = fresh_database("rust_custody", "").await;
    let (mut client, connection) = tokio_postgres::connect(&url, tokio_postgres::NoTls).await.unwrap();
    let driver = tokio::spawn(connection);
    {
        let mut tx = client.transaction().await.unwrap();
        tx.batch_execute("CREATE TEMP TABLE prior (x int); INSERT INTO prior VALUES (7)").await.unwrap();
        let before: i64 = tx.query_one("SELECT txid_current()", &[]).await.unwrap().get(0);
        let outcome = truss::inspect_installation(&mut tx).await;
        assert_eq!(outcome["outcome"], "ok");
        let after: i64 = tx.query_one("SELECT txid_current()", &[]).await.unwrap().get(0);
        assert_eq!(before, after, "same open transaction");
        let x: i32 = tx.query_one("SELECT x FROM prior", &[]).await.unwrap().get(0);
        assert_eq!(x, 7);
        tx.rollback().await.unwrap();
    }
    let gone = client.query("SELECT 1 FROM pg_class WHERE relname = 'prior' AND relpersistence = 't'", &[]).await.unwrap();
    assert!(gone.is_empty());
    drop(client);
    driver.await.unwrap().unwrap();
}
