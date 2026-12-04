# Truss hosts

Thin per-platform hosts over Weft (ADR-010, CONTRACT-015). A host passes a
request to Weft's compile, runs the returned statements on its platform's
native PostgreSQL driver inside an operation savepoint with text results, and
passes the rows to Weft's check. Hosts hold no SQL, planning or decoding;
`scripts/check-host-thinness.py` enforces that.

| Host | Directory | Driver | Weft binding | CLI |
|---|---|---|---|---|
| Rust | `hosts/rust` | `tokio-postgres` | `weft-runtime` crate | `truss` |
| Go | `hosts/go` | `pgx` v5 | `weft-ffi` static library through cgo | `truss-go` |
| TypeScript | `hosts/typescript` | `pg` | `weft-wasm` (`wasm-bindgen --target nodejs`) | `truss-ts` |
| Python | `packages/python` | psycopg 3 (pg8000 legacy path) | `weft-sql` wheel | `truss-py` |

Every CLI has the same interface (CONTRACT-015 §Host CLI):

```
<cli> <operation> [--database-url URL] [--input JSON]
```

Exit codes: 0 ok, 1 error, 2 refused, 3 configuration or usage error.

## Weft checkout

Hosts build against a Weft checkout linked at `.weft` in the repository root
(ignored by git):

```bash
ln -s /path/to/weft .weft
```

It must carry the `truss_host` operations and the `weft-ffi` crate (Weft branch
`truss-host-ops` until merged and released). CI checks out the revision named
by `WEFT_REF` in `.github/workflows/hosts.yml`.

- Go: `(cd .weft && cargo build --release -p weft-ffi)` before `go build`.
- TypeScript: `sh hosts/typescript/scripts/build-weft.sh` (wasm-bindgen-cli
  0.2.105; set `WASM_BINDGEN` to its path).
- Python: install a `umf-weft` wheel built from the checkout
  (`maturin build` in `crates/weft-python`).

## Tests

```bash
python3 scripts/with-host-test-cluster.py -- sh -c '...'
```

starts an owned PostgreSQL cluster on a Unix socket only and exports
`TRUSS_TEST_DATABASE_URL`. See STP-050 for the full command set, including
`scripts/check-host-parity.py`, which drives all four CLIs and compares their
outcomes and exit codes.
