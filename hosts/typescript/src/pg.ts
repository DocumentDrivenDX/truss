// SPDX-License-Identifier: MIT OR Apache-2.0
/** CONTRACT-015 driver adapter for node-postgres (`pg`). */
import type { ClientBase, DatabaseError } from "pg";
import { StatementError, type DriverAdapter, type TextResult } from "./index.ts";

const raw = { getTypeParser: () => (value: string) => value };

/**
 * Adapt a `pg` client that the caller has already placed in a transaction.
 * The adapter only creates, releases and rolls back its own savepoint.
 */
export function pgAdapter(client: ClientBase): DriverAdapter {
  return {
    async query(sql: string, params: string[]): Promise<TextResult> {
      try {
        const result = await client.query({ text: sql, values: params, rowMode: "array", types: raw });
        return {
          columnTypes: result.fields.map((field) => field.dataTypeID),
          rows: result.rows as (string | null)[][],
        };
      } catch (error) {
        const code = (error as DatabaseError).code;
        if (typeof code === "string" && /^[0-9A-Z]{5}$/.test(code)) throw new StatementError("native", code);
        throw new StatementError("transport_lost");
      }
    },
    savepoint: async (name) => void (await client.query(`SAVEPOINT ${name}`)),
    release: async (name) => void (await client.query(`RELEASE SAVEPOINT ${name}`)),
    rollbackTo: async (name) => void (await client.query(`ROLLBACK TO SAVEPOINT ${name}`)),
  };
}
