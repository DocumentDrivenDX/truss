# Truss Go host (experimental, held)

This module, `github.com/DocumentDrivenDX/truss/hosts/go`, is experimental and held. Do not build new
work on it.

- The tagged module, `hosts/go/v0.2.0`, is derived from `umf-truss` 0.2.0 and uses Weft
  `bindings/go` v0.4.62.
- The working tree on main is derived from `umf-truss` 0.3.0 and is not tagged for Go.

## Status

- **Held until UMF has a Go interface.** Go will reach the shared Truss logic through cgo over a C ABI
  to a static library (ADR-015 D11, D16). Until that exists, this host is kept as it is. When it
  exists, Go moves to it in one change that deletes `umf.go`, `weft.go`, wazero, the copy of the
  routines and the Python-prepared catalog.
- **Derived from `umf-truss` 0.2.0 (tag) or 0.3.0 (main).** Its installed routines are a copy of that Python release's
  `_catalog_runtime`, staged by `scripts/build-go-runtime.py` and present only on release commits.
- **CGO-free today.** It builds with `CGO_ENABLED=0`: Weft and the UMF prepared evaluator run as
  WebAssembly under wazero. The planned cgo move will need `CGO_ENABLED=1` and a C toolchain.
- **It keeps its own copy of the Python routines.** It does not follow Python past stage 3 L5, which
  removes in-database key derivation and value validation. After that release a database written by
  Go is not interchangeable with one written by Python. Treat a Go-written database as disposable.
- **The bulk path is experimental** (`bulk_load.go`, `bulk_guest.go`, `loader/`). It gets no new
  features and may be deleted rather than ported.

## No Go tag for 0.3.0

No `hosts/go/v0.3.0` tag was cut. The module stays at `hosts/go/v0.2.0`. Go is held, a new tag
would invite use, and the sources changed since `v0.2.0` (the bulk multiplicity gate, stream and
refusal-order fixes, a trimmed `umf.go`) have not been released as a Go version. If you are pinned
at `hosts/go v0.2.0`, nothing is wrong: that tag is still the latest Go release. Do not expect a
Go tag per Python release.

## Building

See [hosts/README.md](../README.md) for staging the runtime and running the tests.
