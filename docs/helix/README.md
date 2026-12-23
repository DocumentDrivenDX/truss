# Truss design documents

The documents that govern the code. Start at the [repository README](../../README.md).

- [Product vision](00-discover/product-vision.md) and [PRD](01-frame/prd.md)
- Features: [FEAT-001 to FEAT-009](01-frame/features/)
- Architecture: [architecture](02-design/architecture.md)
- Decisions: [ADR-001 to ADR-015](02-design/adr/) (ADR-009 is withdrawn; ADR-013, ADR-014 and ADR-015 are proposed)
- Proposed: [plan for clean-room implementations over UMF and Weft](02-design/clean-room-implementations-plan.md) (ADR-015)
- Contracts: [CONTRACT-001 to CONTRACT-016](02-design/contracts/); the storage, journal, catalog,
  mutation, embedding, Weft handoff, host interface and graph interface boundaries. `contracts/bindings/` is TypeScript source used by
  `packages/postgresql`; `contracts/*.json` and `models/` are schemas and UMF models read by code.

Technical designs, user stories, test plans, spikes, handoff audits and run evidence were removed
from the tree; they remain in git history. Operational runbooks sit under `docs/` (including the
[PostgreSQL security release runbook](../postgresql-security-release.md)). What is built is in
[CHANGELOG](../../CHANGELOG.md); what is not is in [ROADMAP](../../ROADMAP.md).
