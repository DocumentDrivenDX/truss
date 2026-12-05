// SPDX-License-Identifier: MIT OR Apache-2.0
/**
 * Truss TypeScript host (ADR-010, CONTRACT-015).
 *
 * Runs the statements Weft emits, inside an operation savepoint on the
 * caller's transaction, through an injected driver adapter, and returns Weft's
 * outcome. Holds no SQL, planning or decoding of its own, and never commits
 * or rolls back the caller's transaction.
 */
import { weftCall } from "./weft.ts";

export const PROTOCOL = "truss-host/0.1";
const TEXT_OID = 25;
const KNOWN_OBLIGATIONS = new Set(["text_results", "operation_savepoint"]);

/** A CONTRACT-015 statement error class. */
export type StatementErrorClass = "native" | "transport_lost" | "cancelled" | "deadline";

/** Thrown by an adapter when a statement fails. */
export class StatementError extends Error {
  constructor(readonly errorClass: StatementErrorClass, readonly sqlstate?: string) {
    super(`statement failed: ${errorClass}${sqlstate ? ` ${sqlstate}` : ""}`);
  }
}

/** Text-only query result: one OID per column, every cell text or null. */
export interface TextResult {
  columnTypes: number[];
  rows: (string | null)[][];
}

/** CONTRACT-015 driver adapter, bound to the caller's open transaction. */
export interface DriverAdapter {
  query(sql: string, params: string[]): Promise<TextResult>;
  savepoint(name: string): Promise<void>;
  release(name: string): Promise<void>;
  rollbackTo(name: string): Promise<void>;
}

export type Outcome =
  | { outcome: "ok"; value: unknown }
  | { outcome: "refused"; code: string; detail?: unknown }
  | { outcome: "error"; class: string; message?: string; sqlstate?: string };

interface Program {
  obligations: string[];
  statements: { sql: string; params: { family: string; value: string }[]; columns: number }[];
}

const obligationError = (message: string): Outcome => ({ outcome: "error", class: "execution_obligation", message });

async function execute(adapter: DriverAdapter, program: Program): Promise<{ statements: unknown[] } | Outcome> {
  if (!Array.isArray(program.obligations) || program.obligations.some((o) => !KNOWN_OBLIGATIONS.has(o))) {
    return obligationError("Unknown program obligation");
  }
  const savepoint = "truss_operation";
  try {
    await adapter.savepoint(savepoint);
  } catch {
    return { outcome: "error", class: "transport_lost", message: "Operation savepoint failed" };
  }
  const results: unknown[] = [];
  for (const statement of program.statements) {
    let result: TextResult;
    try {
      result = await adapter.query(statement.sql, statement.params.map((p) => p.value));
    } catch (error) {
      const failure = error instanceof StatementError ? error : new StatementError("transport_lost");
      results.push({ error: { class: failure.errorClass, ...(failure.sqlstate ? { sqlstate: failure.sqlstate } : {}) } });
      await adapter.rollbackTo(savepoint).catch(() => undefined);
      return { statements: results };
    }
    if (result.columnTypes.length !== statement.columns || result.columnTypes.some((oid) => oid !== TEXT_OID)) {
      await adapter.rollbackTo(savepoint).catch(() => undefined);
      return obligationError("Result columns differ from the program");
    }
    results.push({ rows: result.rows });
  }
  try {
    await adapter.release(savepoint);
  } catch {
    return { outcome: "error", class: "transport_lost", message: "Savepoint release failed" };
  }
  return { statements: results };
}

/** Run one CONTRACT-015 operation on the adapter's transaction. */
export async function runOperation(adapter: DriverAdapter, operation: string, input: unknown = {}): Promise<Outcome> {
  const stem = operation.replaceAll(".", "_");
  let response: { program?: Program } & Partial<Outcome>;
  try {
    response = JSON.parse(weftCall(`compile_truss_${stem}_json`, JSON.stringify({ protocol: PROTOCOL, operation, input })));
    while (response.program) {
      const results = await execute(adapter, response.program);
      if ("outcome" in results) return results;
      response = JSON.parse(
        weftCall(`check_truss_${stem}_json`, JSON.stringify(response.program), JSON.stringify(results)),
      );
    }
  } catch (error) {
    if (error instanceof SyntaxError) return obligationError("Weft returned invalid JSON");
    throw error;
  }
  return response as Outcome;
}

export interface InstallationObservation {
  namespace_present: boolean;
  relations: { name: string; kind: string | null }[];
  readiness: "unverified";
  scope: "current_snapshot_catalog_footprint";
}

/** installation.inspect (CONTRACT-015 slice 1). */
export async function inspectInstallation(
  adapter: DriverAdapter,
): Promise<Outcome & ({ outcome: "ok"; value: InstallationObservation } | { outcome: "refused" | "error" })> {
  return (await runOperation(adapter, "installation.inspect")) as never;
}
