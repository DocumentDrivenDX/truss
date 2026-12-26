# Truss hosts

Hosts are thin per-platform programs over Weft (CONTRACT-015). A host passes a request to Weft's
compile, runs the returned statements on its platform's native PostgreSQL driver inside an operation
savepoint with text results, and passes the rows to Weft's check.

`scripts/check-host-thinness.py` enforces today only that host sources hold no data or catalog SQL
and no catalog decoding, and that the Python graph surface does not plan or call installed routines.
It does not check validation, and it exempts `hosts/go/bulk_load.go`; `hosts/go/umf.go` still holds
logic.

ADR-015 sets the direction: hosts become minimal native I/O with all logic in shared Rust from UMF,
reached through one interface per language (Python native wheel, TypeScript WebAssembly, Go cgo over
a C ABI). Go is held until UMF has a Go interface (D16). CONTRACT-015 already reflects ADR-015
(re-scoped in Truss PR 168) and marks its target thinness scope not yet checked; only
`scripts/check-host-thinness.py` awaits re-scoping.

| Host | Directory | Driver | Weft binding | CLI |
|---|---|---|---|---|
| Rust | `hosts/rust` | `tokio-postgres` | `weft-runtime` crate | `truss` |
| Go | `hosts/go` | `pgx` v5 | embedded WebAssembly via wazero (experimental, held) | `truss-go` |
| TypeScript | `hosts/typescript` | `pg` | `weft-wasm` (`wasm-bindgen --target nodejs`) | `truss-ts` |
| Python | `packages/python` | psycopg 3 (pg8000 legacy path) | `weft-sql` wheel | `truss-py` |

Every CLI has the same interface (CONTRACT-015 §Host CLI):

```
<cli> <operation> [--database-url URL] [--input JSON]
```

Exit codes: 0 ok, 1 error, 2 refused, 3 configuration or usage error.

## Weft checkout

The Rust and TypeScript hosts build against a Weft checkout linked at `.weft` in the repository root
(ignored by git):

```bash
ln -s /path/to/weft .weft
```

Use the Weft release named in `pins.json` for the checked host operations. CI checks out that
release, and `scripts/check-pins.py` fails when the Python package, the Go modules, the loader
manifests or the workflows disagree with `pins.json`.

- Go downloads the published `github.com/DocumentDrivenDX/weft/bindings/go`
  version pinned in `go.mod` from the normal Go proxy.
- The experimental Go `local` package downloads the published
  `github.com/DocumentDrivenDX/pgserver/go` from the normal Go proxy.
  That module supplies its fork license and notice, the PostgreSQL license,
  and the bundled components' third-party notices.
- TypeScript: `sh hosts/typescript/scripts/build-weft.sh` (wasm-bindgen-cli
  0.2.105; set `WASM_BINDGEN` to its path).
- Python: install a `umf-weft` wheel built from the checkout
  (`maturin build` in `crates/weft-python`).

## Go runtime and catalog bundle (experimental)

The Go host is held and experimental until UMF has a Go interface (ADR-015 D11, D16). It is
derived from `umf-truss` 0.3.0 on main (the `hosts/go/v0.2.0` tag is derived from 0.2.0), builds with `CGO_ENABLED=0`, keeps its own copy of the Python
routines and will not follow Python past stage 3 L5. No Go tag was cut for 0.3.0; the latest is
`hosts/go/v0.2.0`. See [hosts/go/README.md](go/README.md).

From the repository root, use a Python 3.11+ environment with this checkout's
`packages/python` installed. Stage the runtime before building Go from source.
The second command verifies the manifest hashes and compares the staged files
without rewriting them. Only a release commit carries `hosts/go/release/`.

```bash
python3 scripts/build-go-runtime.py
python3 scripts/build-go-runtime.py --check
```

On a fresh checkout, one command does the staging, then runs `go vet`, `go build` and the
short tests on a private Unix-socket cluster. CI runs it with `--no-test`, which needs only Go and any Python 3. The tests need a Python 3.11 to 3.14 with
`pip install -e 'packages/python[local,native]'`, and refuses with that message when `truss`
or `pgserver` cannot be imported. Plain `go vet ./...` fails with `pattern all:release: no
matching files found` until the runtime is staged, because `release/` is untracked
(ADR-013 D3). Add `--with-local` to include `hosts/go/local`, which downloads a PostgreSQL
archive.

```bash
python scripts/check-go-host.py [--python PATH] [--with-local] [--no-test]
```

`scripts/release-go-host.py --dry-run` builds the release-only commit on top of that command and
smoke-tests `go get` of it; see [hosts/go/README.md](go/README.md#releases).

The application developer uses the matching `umf-truss` Python preparer once
per release or catalog change. Repeat `--document REVISION FILE` in source order.
The document supplies its own ID. The default acceptance settings come from
the runtime. An explicit `--configuration FILE` must match those settings.

```bash
python3 scripts/build-go-catalog.py -o catalog.bundle --document r1 hosts/go/testdata/docs.umf.json
```

Commit the bundle in the consuming application. Its Go code calls
`truss.OpenCatalog(bundle, truss.CatalogOptions{})` without Python or a database.
The Go tests need the matching Python package with `local,native` on `PATH`.
They run the developer tool twice and compare a fresh Go installation with
a separate Python installation. The experimental Go bootstrap creates
roles, installs the release, accepts the bundle and grants module access in
the caller's transaction. It is internal to the module.

Run the experimental private-server lifecycle tests as a normal user on a
Linux build target with `(cd hosts/go && go test -count=1 -v ./local)`. The
tests use the same Python preparer and keep their database directories in one
`/tmp/truss-tests-*` folder, removed when the run ends. PostgreSQL listens on private Unix sockets.

If the only client is killed with `SIGKILL`, PostgreSQL keeps running. A later
`Open` and `Close` for the same directory stops it, as does `local.Stop`.
Call `local.Stop` from your application's stop or cleanup command.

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

## Streaming a Go graph to the browser

[Fieldnotes](../examples/go-graph/) is a runnable Go HTTP handler and PGlite
receiver. Each JSON-encoded `truss.Change` is one Weft `copy.apply` item.

- Flush each change as one line. After the read succeeds, end with the
  position and item count. An empty answer still sends this line with count zero.
- For `StartOverError` before any row, return HTTP 409. Retry from an empty position.
- Abort after five seconds without a complete message.
- Check the final count against the number of items received and require EOF.
- Commit all batches and the position together. Roll back any failed or incomplete sync.
- Share one PGliteWorker database across tabs and lock each refresh through
  readback. With a separate instance per tab, lock from open to close even for reads.
