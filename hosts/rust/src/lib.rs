// SPDX-License-Identifier: MIT OR Apache-2.0
//! Truss Rust host (ADR-010, CONTRACT-015).
//!
//! This host only runs the statements Weft emits, inside an operation
//! savepoint on the caller's transaction, and returns Weft's outcome. It holds
//! no SQL, planning or decoding of its own.

use serde_json::{json, Value};
use tokio_postgres::types::Type;
use tokio_postgres::Transaction;
use weft_runtime::truss_host;

pub use truss_host::PROTOCOL;

/// Obligations this host enforces. Any other obligation is refused.
const KNOWN_OBLIGATIONS: &[&str] = &["text_results", "operation_savepoint"];

fn obligation_error(message: &str) -> Value {
    json!({"outcome": "error", "class": "execution_obligation", "message": message})
}

/// Classify a driver error as a CONTRACT-015 statement error.
fn statement_error(error: &tokio_postgres::Error) -> Value {
    match error.code() {
        Some(state) => json!({"error": {"class": "native", "sqlstate": state.code()}}),
        // No SQLSTATE: the statement's outcome is unknown, never success.
        None => json!({"error": {"class": "transport_lost"}}),
    }
}

/// Run the program's statements in order and collect text results.
async fn execute(tx: &mut Transaction<'_>, program: &Value) -> Result<Value, Value> {
    let obligations = program["obligations"].as_array().cloned().unwrap_or_default();
    for obligation in &obligations {
        if !obligation.as_str().is_some_and(|o| KNOWN_OBLIGATIONS.contains(&o)) {
            return Err(obligation_error("Unknown program obligation"));
        }
    }
    let statements = program["statements"]
        .as_array()
        .ok_or_else(|| obligation_error("Program statements required"))?;
    let savepoint = tx.savepoint("truss_operation").await.map_err(|e| {
        json!({"outcome": "error", "class": if e.code().is_some() {"native"} else {"transport_lost"},
               "message": "Operation savepoint failed"})
    })?;
    let mut results = Vec::with_capacity(statements.len());
    let mut failed = false;
    for statement in statements {
        let sql = statement["sql"].as_str().ok_or_else(|| obligation_error("Statement SQL required"))?;
        let params: Vec<String> = statement["params"]
            .as_array()
            .ok_or_else(|| obligation_error("Statement params required"))?
            .iter()
            .map(|p| p["value"].as_str().map(str::to_owned))
            .collect::<Option<_>>()
            .ok_or_else(|| obligation_error("Text parameter values required"))?;
        let typed: Vec<(&(dyn tokio_postgres::types::ToSql + Sync), Type)> =
            params.iter().map(|p| (p as &(dyn tokio_postgres::types::ToSql + Sync), Type::TEXT)).collect();
        match savepoint.query_typed(sql, &typed).await {
            Ok(rows) => {
                let expected = statement["columns"].as_u64().unwrap_or(u64::MAX) as usize;
                let mut out = Vec::with_capacity(rows.len());
                for row in &rows {
                    if row.len() != expected || row.columns().iter().any(|c| c.type_() != &Type::TEXT) {
                        return Err(obligation_error("Result columns differ from the program"));
                    }
                    let cells: Vec<Value> = (0..row.len())
                        .map(|i| row.get::<_, Option<String>>(i).map_or(Value::Null, Value::String))
                        .collect();
                    out.push(Value::Array(cells));
                }
                results.push(json!({"rows": out}));
            }
            Err(error) => {
                results.push(statement_error(&error));
                failed = true;
                break;
            }
        }
    }
    if failed {
        // Dropping the savepoint rolls back to it; the caller's transaction is untouched.
        drop(savepoint);
    } else {
        savepoint
            .commit()
            .await
            .map_err(|_| json!({"outcome": "error", "class": "transport_lost", "message": "Savepoint release failed"}))?;
    }
    Ok(json!({"statements": results}))
}

/// Run one CONTRACT-015 operation by name on the caller's transaction.
pub async fn run_operation(tx: &mut Transaction<'_>, operation: &str, input: Value) -> Value {
    let compile = format!("compile_truss_{}_json", operation.replace('.', "_"));
    let check = format!("check_truss_{}_json", operation.replace('.', "_"));
    let request = json!({"protocol": PROTOCOL, "operation": operation, "input": input});
    let mut response: Value = match serde_json::from_str(&truss_host::call_json(&compile, &request.to_string())) {
        Ok(value) => value,
        Err(_) => return obligation_error("Weft returned invalid JSON"),
    };
    loop {
        let Some(program) = response.get("program").cloned() else {
            return response;
        };
        let results = match execute(tx, &program).await {
            Ok(results) => results,
            Err(outcome) => return outcome,
        };
        let input = json!({"program": program, "results": results});
        response = match serde_json::from_str(&truss_host::call_json(&check, &input.to_string())) {
            Ok(value) => value,
            Err(_) => return obligation_error("Weft returned invalid JSON"),
        };
    }
}

/// `installation.inspect` (CONTRACT-015 slice 1).
pub async fn inspect_installation(tx: &mut Transaction<'_>) -> Value {
    run_operation(tx, "installation.inspect", json!({})).await
}
