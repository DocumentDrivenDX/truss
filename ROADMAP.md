# Roadmap

Unbuilt work, in no committed order. Nothing here is supported today.

- **Typed SDK**: `truss.access` needs umf-access 0.10.11 (not yet published); the `typed-sdk` extra
  stays out of the default install until then.
- **PyPI-only install**: drop the pgserver `--find-links` line once `pgserver-pg18` is on PyPI.
- **Temporal values and bulk job control**: shipped as experimental; native coverage is partial.
- **Protected admission**: ordinary-person admission and the complete installed security profile
  (the former security prototype was removed; its design record is in git history).
- **Other PostgreSQL versions**: only PostgreSQL 18 (18.6+, ADR-012; 18.6 tested) is supported; other major versions are not.
- **Packaging**: move `docs/helix/02-design/contracts/bindings` (TypeScript source) into a package.
- **Managed services** (hosted PostgreSQL such as Lakebase) are not qualified.
- **Thin hosts, later slices** (ADR-010): `object.read`, `catalog.view`, `catalog.accept`,
  `group.apply`/`import.apply` (only after installed-closure qualification) and `feed.*`/`history.*`, each
  as a Weft operation pair first and then on all four hosts. After `catalog.accept`, remove Python's
  embedded V8 owners and `mini-racer`. Publishing channels for the Go, TypeScript and Rust hosts are
  undecided.
- **Graph interface, later steps** (ADR-011, CONTRACT-016; Python host shipped in 0.0.57 over Weft's
  graph pairs): the Rust, TypeScript and Go hosts; pair an edge's two halves without relying on retained
  creation history; qualify on Lakebase.
- **Embedded Go library** (ADR-013, proposed): Weft as WebAssembly, project replacement, change
  copies for a browser, and an optional private PostgreSQL. ADR-013 describes the design and release checks.
