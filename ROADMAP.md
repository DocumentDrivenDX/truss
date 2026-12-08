# Roadmap

Unbuilt work, in no committed order. Nothing here is supported today.

- **Typed SDK**: `truss.access` needs umf-access 0.10.11 (not yet published); the `typed-sdk` extra
  stays out of the default install until then.
- **PyPI-only install**: drop the pgserver `--find-links` line once `pgserver-pg18` is on PyPI.
- **Temporal values and bulk job control**: shipped as experimental; native coverage is partial.
- **Protected admission**: ordinary-person admission and the complete installed security profile
  (the former security prototype was removed; its design record is in git history).
- **Other PostgreSQL versions**: only 18.6 is supported.
- **Packaging**: move `docs/helix/02-design/contracts/bindings` (TypeScript source) into a package.
- **Managed services** (hosted PostgreSQL such as Lakebase) are not qualified.
- **Thin hosts, later slices** (ADR-010): `object.read`, `catalog.view`, `catalog.accept`,
  `group.apply`/`import.apply` (only after installed-closure qualification) and `feed.*`/`history.*`, each
  as a Weft operation pair first and then on all four hosts. After `catalog.accept`, remove Python's
  embedded V8 owners and `mini-racer`. Publishing channels for the Go, TypeScript and Rust hosts are
  undecided.
- **Graph interface over UMF, target 0.0.57** (ADR-011 accepted, FEAT-009, CONTRACT-016): association
  relationships as edges with ids, key-addressed put and delete in groups, reads by key, incident-edge
  listing, decoded history and a feed read after a position, for Batten's `graph.Backend`. Needs the
  Weft operation pairs (expected umf-weft 0.4.59) and the scoped closure check before the write path is
  exposed. Python host first,
  qualified on pgserver 18.6; Lakebase not claimed.
