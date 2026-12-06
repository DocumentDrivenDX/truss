// SPDX-License-Identifier: MIT OR Apache-2.0
//! `truss` command-line host (CONTRACT-015 §CLI).
//!
//! Exit codes: 0 ok, 1 error, 2 refused, 3 configuration or usage error.

use serde_json::{json, Value};
use std::process::ExitCode;

const USAGE: &str = "usage: truss <operation> [--database-url URL] [--input JSON]\n\
operations: inspect-installation\n\
Without --database-url, the standard PGHOST/PGPORT/PGUSER/PGDATABASE/PGPASSWORD variables are used.";

fn print(outcome: &Value) {
    println!("{outcome}");
}

fn config_from_env() -> Option<tokio_postgres::Config> {
    let host = std::env::var("PGHOST").ok()?;
    let mut config = tokio_postgres::Config::new();
    config.host(&host);
    if let Ok(port) = std::env::var("PGPORT") {
        config.port(port.parse().ok()?);
    }
    config.user(&std::env::var("PGUSER").unwrap_or_else(|_| "postgres".into()));
    if let Ok(database) = std::env::var("PGDATABASE") {
        config.dbname(&database);
    }
    if let Ok(password) = std::env::var("PGPASSWORD") {
        config.password(password);
    }
    Some(config)
}

fn usage_error(message: &str) -> ExitCode {
    eprintln!("{message}\n{USAGE}");
    ExitCode::from(3)
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mut operation = None;
    let mut url = None;
    let mut input = String::from("{}");
    let mut iter = args.iter();
    while let Some(arg) = iter.next() {
        match arg.as_str() {
            "--database-url" => match iter.next() {
                Some(value) => url = Some(value.clone()),
                None => return usage_error("--database-url requires a value"),
            },
            "--input" => match iter.next() {
                Some(value) => input = value.clone(),
                None => return usage_error("--input requires a value"),
            },
            "-h" | "--help" => {
                println!("{USAGE}");
                return ExitCode::SUCCESS;
            }
            name if operation.is_none() && !name.starts_with('-') => operation = Some(name.to_owned()),
            other => return usage_error(&format!("unexpected argument: {other}")),
        }
    }
    let operation = match operation.as_deref() {
        Some("inspect-installation") => "installation.inspect",
        Some(other) => return usage_error(&format!("unknown operation: {other}")),
        None => return usage_error("an operation is required"),
    };
    let input: Value = match serde_json::from_str(&input) {
        Ok(value) => value,
        Err(_) => return usage_error("--input must be JSON"),
    };
    let config = match url {
        Some(url) => match url.parse::<tokio_postgres::Config>() {
            Ok(config) => config,
            Err(_) => return usage_error("invalid --database-url"),
        },
        None => match config_from_env() {
            Some(config) => config,
            None => return usage_error("no database configured"),
        },
    };

    let (mut client, connection) = match config.connect(tokio_postgres::NoTls).await {
        Ok(pair) => pair,
        Err(_) => {
            print(&json!({"outcome": "error", "class": "connection_failed",
                          "message": "Could not connect to the database"}));
            return ExitCode::from(1);
        }
    };
    let driver = tokio::spawn(connection);
    let outcome = match client.transaction().await {
        Ok(mut tx) => {
            let outcome = truss::run_operation(&mut tx, operation, input).await;
            let settled = if outcome["outcome"] == "ok" { tx.commit().await } else { tx.rollback().await };
            if settled.is_err() {
                json!({"outcome": "error", "class": "transport_lost", "message": "Transaction settlement unknown"})
            } else {
                outcome
            }
        }
        Err(_) => json!({"outcome": "error", "class": "transport_lost", "message": "Could not begin a transaction"}),
    };
    drop(client);
    let _ = driver.await;
    print(&outcome);
    match outcome["outcome"].as_str() {
        Some("ok") => ExitCode::SUCCESS,
        Some("refused") => ExitCode::from(2),
        _ => ExitCode::from(1),
    }
}
