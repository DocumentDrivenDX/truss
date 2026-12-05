#!/usr/bin/env bun
// SPDX-License-Identifier: MIT OR Apache-2.0
// truss-ts: the TypeScript host's CONTRACT-015 command-line program.
//
//   truss-ts <operation> [--database-url URL] [--input JSON]
//
// Runs one operation in its own transaction, commits on ok and rolls back
// otherwise, and prints the outcome envelope as one JSON line. Exit codes: 0
// ok, 1 error, 2 refused, 3 configuration or usage error.
import pg from "pg";
import { runOperation, type Outcome } from "../src/index.ts";
import { pgAdapter } from "../src/pg.ts";

const USAGE = `usage: truss-ts <operation> [--database-url URL] [--input JSON]
operations: inspect-installation
Without --database-url, the standard PG* environment variables are used.`;
const OPERATIONS: Record<string, string> = { "inspect-installation": "installation.inspect" };

function usageError(message: string): number {
  console.error(`${message}\n${USAGE}`);
  return 3;
}

function emit(outcome: Outcome): number {
  console.log(JSON.stringify(outcome));
  return outcome.outcome === "ok" ? 0 : outcome.outcome === "refused" ? 2 : 1;
}

async function run(args: string[]): Promise<number> {
  let operation: string | undefined;
  let url: string | undefined;
  let rawInput = "{}";
  for (let i = 0; i < args.length; i++) {
    const arg = args[i]!;
    if (arg === "-h" || arg === "--help") {
      console.log(USAGE);
      return 0;
    } else if (arg === "--database-url" || arg === "--input") {
      const value = args[++i];
      if (value === undefined) return usageError(`${arg} requires a value`);
      if (arg === "--database-url") url = value;
      else rawInput = value;
    } else if (operation === undefined && !arg.startsWith("-")) {
      operation = arg;
    } else {
      return usageError(`unexpected argument: ${arg}`);
    }
  }
  if (operation === undefined) return usageError("an operation is required");
  const name = Object.hasOwn(OPERATIONS, operation) ? OPERATIONS[operation] : undefined;
  if (name === undefined) return usageError(`unknown operation: ${operation}`);
  let input: unknown;
  try {
    input = JSON.parse(rawInput);
  } catch {
    return usageError("--input must be JSON");
  }
  if (url === undefined && !process.env.PGHOST) return usageError("no database configured");

  const client = new pg.Client(url === undefined ? {} : { connectionString: url });
  client.on("error", () => {});
  try {
    await client.connect();
  } catch {
    return emit({ outcome: "error", class: "connection_failed", message: "Could not connect to the database" });
  }
  try {
    let outcome: Outcome;
    try {
      await client.query("BEGIN");
      outcome = await runOperation(pgAdapter(client), name, input);
      await client.query(outcome.outcome === "ok" ? "COMMIT" : "ROLLBACK");
    } catch {
      outcome = { outcome: "error", class: "transport_lost", message: "Transaction settlement unknown" };
    }
    return emit(outcome);
  } finally {
    await client.end().catch(() => {});
  }
}

process.exitCode = await run(process.argv.slice(2));
