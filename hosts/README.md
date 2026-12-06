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

`scripts/with-host-test-cluster.py -- CMD` starts an owned PostgreSQL cluster on
a Unix socket only, exports `TRUSS_TEST_DATABASE_URL`, runs CMD and removes the
cluster. It uses pgserver when importable, otherwise `initdb`/`pg_ctl` from
`TRUSS_PG_BIN`. Host integration tests fail rather than skip without the URL.
Acceptance IDs are CONTRACT-015-AC1 to AC7.

```bash
cargo test -p weft-runtime truss_host        # in the Weft checkout
python3 scripts/check-host-thinness.py
python3 scripts/with-host-test-cluster.py -- sh -c '
  cargo test --release --manifest-path hosts/rust/Cargo.toml
  (cd hosts/go && go test -count=1 ./...)
  (cd hosts/typescript && bun test)
  (cd packages/python/tests && python -m unittest test_installation_weft)
  python scripts/check-host-parity.py --cli truss=hosts/rust/target/release/truss \
    --cli truss-py=truss-py --cli "truss-ts=bun hosts/typescript/bin/truss-ts.ts" --cli truss-go=truss-go'
```

`check-host-parity.py` drives all four CLIs over empty, partial,
namespace-only and decoy databases and the CLI error cases, and requires
identical canonical outcomes and exit codes.
