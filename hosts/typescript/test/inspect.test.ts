// SPDX-License-Identifier: MIT OR Apache-2.0
// CONTRACT-015 integration tests. Requires TRUSS_TEST_DATABASE_URL
// (see scripts/with-host-test-cluster.py).
import { expect, test } from "bun:test";
import pg from "pg";
import { inspectInstallation, runOperation } from "../src/index.ts";
import { pgAdapter } from "../src/pg.ts";

const admin = process.env.TRUSS_TEST_DATABASE_URL;
if (!admin) throw new Error("TRUSS_TEST_DATABASE_URL is required; run under scripts/with-host-test-cluster.py");

async function freshDatabase(name: string, setup = ""): Promise<string> {
  const client = new pg.Client(admin);
  await client.connect();
  await client.query(`DROP DATABASE IF EXISTS ${name}`);
  await client.query(`CREATE DATABASE ${name}`);
  await client.end();
  const [prefix, rest] = admin!.split(":@/");
  const url = `${prefix}:@/${name}?${rest!.split("?")[1]}`;
  if (setup) {
    const db = new pg.Client(url);
    await db.connect();
    await db.query(setup);
    await db.end();
  }
  return url;
}

async function inTransaction<T>(url: string, body: (client: pg.Client) => Promise<T>): Promise<T> {
  const client = new pg.Client(url);
  await client.connect();
  try {
    await client.query("BEGIN");
    return await body(client);
  } finally {
    await client.query("ROLLBACK").catch(() => undefined);
    await client.end();
  }
}

// @covers CONTRACT-015-AC1
test("inspect empty and decoy databases", async () => {
  for (const [name, setup] of [
    ["ts_empty", ""],
    ["ts_decoy", "CREATE SCHEMA other; CREATE TABLE other.schema_head ()"],
  ] as const) {
    const outcome = await inTransaction(await freshDatabase(name, setup), (c) => inspectInstallation(pgAdapter(c)));
    expect(outcome.outcome).toBe("ok");
    if (outcome.outcome !== "ok") return;
    expect(outcome.value.namespace_present).toBe(false);
    expect(outcome.value.relations.every((r) => r.kind === null)).toBe(true);
  }
});

// @covers CONTRACT-015-AC2
test("inspect partial installation", async () => {
  const url = await freshDatabase(
    "ts_partial",
    "CREATE SCHEMA truss; CREATE TABLE truss.schema_head (); CREATE VIEW truss.object AS SELECT 1 AS x",
  );
  const outcome = await inTransaction(url, (c) => inspectInstallation(pgAdapter(c)));
  expect(outcome.outcome).toBe("ok");
  if (outcome.outcome !== "ok") return;
  const kinds = Object.fromEntries(outcome.value.relations.map((r) => [r.name, r.kind]));
  expect(kinds).toEqual({
    schema_head: "r", schema_rev: null, schema_doc: null,
    catalog_acceptance_report: null, installation_marker: null, object: "v",
  });
});

// @covers CONTRACT-015-AC5
test("inspect preserves the caller's transaction", async () => {
  const url = await freshDatabase("ts_custody");
  const client = new pg.Client(url);
  await client.connect();
  await client.query("BEGIN");
  await client.query("CREATE TEMP TABLE prior (x int); INSERT INTO prior VALUES (7)");
  const before = (await client.query("SELECT txid_current()::text AS t")).rows[0].t;
  const outcome = await inspectInstallation(pgAdapter(client));
  expect(outcome.outcome).toBe("ok");
  const after = (await client.query("SELECT txid_current()::text AS t")).rows[0].t;
  expect(after).toBe(before);
  expect((await client.query("SELECT x FROM prior")).rows[0].x).toBe(7);
  await client.query("ROLLBACK");
  const left = await client.query("SELECT 1 FROM pg_class WHERE relname = 'prior' AND relpersistence = 't'");
  expect(left.rowCount).toBe(0);
  await client.end();
});

test("unknown operation is refused before any statement", async () => {
  const adapter = {
    query: async () => { throw new Error("must not execute"); },
    savepoint: async () => {}, release: async () => {}, rollbackTo: async () => {},
  };
  const outcome = await runOperation(adapter, "no.such.operation");
  expect(outcome).toMatchObject({ outcome: "refused", code: "unknown_operation" });
});
