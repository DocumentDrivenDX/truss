---
ddx:
  id: ADR-003
  type: adr
  activity: design
  status: accepted
  authoring:
    home: repo
  links:
    - id: ADR-001
      kind: informed_by
    - id: ADR-002
      kind: informed_by
    - id: CONTRACT-001
      kind: informed_by
    - id: CONTRACT-004
      kind: informed_by
---

# ADR-003: Other-language implementations conform to shared contracts and a corpus

## Accepted owner amendment — no JavaScript engine, 2026-12-23

This supersedes the 2026-10-17 amendment's acceptance of an embedded JavaScript
engine. No JavaScript engine is in the Truss dependency closure or its shipped
code: no `mini-racer` or other embedded engine, no `node`, `npx`, `bun` or
`deno` process, and no bundled `.js`/`.mjs` modules in the Python package.
Truss leans on UMF and Weft through their Rust-backed Python packages for domain
semantics; where neither offers an operation, Truss writes a clean-room
implementation from the UMF contract or reports the capability unavailable.
Browser JavaScript (`packages/browser`) is outside this rule.

In the Python package:

- Catalog preparation reads and validates documents with `umf-core`
  (`umf.read_json_value`, `umf.validate_document`); `umf.ddd` 0.1.0 documents are
  validated by UMF's Rust `inspectDdd` operation. The AcceptanceInput wire is
  unchanged. The installation's configured `validatorProfile` still carries the
  retired bundle's identifiers; preparation refuses any other profile with
  `invalid_input`, and `PreparationProvenance` names `umf-core` and a digest of
  its engine resources. Re-pinning the installed profile belongs to the next
  catalog runtime release.
- UMFK1 key tuples are encoded by a clean-room Python codec written from UMF
  CONTRACT-040 (`umf-key-tuple-v1`), the same encoding the installed SQL already
  derives. It matches UMF's design vectors and the retired bundle's receipts.
- Current-policy query and disclosure (`query_current_in_transaction`,
  `query_current_disclosure_in_transaction`) evaluated UMF security policy in
  JavaScript. UMF has no native evaluator for it, and reimplementing it would
  define UMF semantics in Truss, so both routes report
  `QueryUnavailable('compiler')` until UMF ships one.
- The experimental temporal catalog route inspects documents with the
  `umf-core` 0.10.8 binary enrolled in `_temporal_owner/manifest.json`, which
  the required 0.10.24 replaces. The route refuses with `producer_unavailable`;
  its tests are strict expected failures. Enrolling the 0.10.24 inspector is a
  catalog runtime release, because the installed catalog refuses its output.
- `umf-core` publishes wheels only for Linux x86_64/aarch64 (glibc 2.34+) and
  macOS arm64, fewer platforms than `mini-racer`; elsewhere it builds from
  source with a Rust toolchain, untested.

`tests/test_no_javascript_engine.py` enforces this in CI: no JavaScript or Wasm
engine in the declared dependencies, the installed closure or its files; no
engine import, `ctypes`/`cffi` load or dynamic lookup of process APIs in the
code; and no process start outside three listed sites (`pg_ctl`, the bulk
loader, compiler replay), resolved through import aliases.

## Amended by ADR-010 — 2026-12-03, then by ADR-015 — 2026-12-25

[ADR-015](ADR-015-shared-rust-logic-native-io-hosts.md) sets the direction for where
shared computation lives: pure Rust in UMF, not Weft, reached stage by stage
as the plan lands. The paragraph below is the ADR-010 text; it stays in force
until each stage moves its part.

[ADR-010](ADR-010-thin-hosts-over-weft.md) keeps this ADR's conformance
model and extends it to four hosts: Rust CLI, Python, TypeScript and Go. Hosts
are thin; shared computation moves to Weft instead of being reimplemented per
host. Python remains the first-release host, and its internals migrate into Weft
behind unchanged public names. The Bun-free deployment amendment is met through
UMF's Rust core reached via Weft, which removes the embedded V8 dependency as
operations migrate.

## Accepted owner amendment — Bun-free deployment, 2026-10-17

Amended by ADR-015 (2026-12-25): the Bun-free outcome is kept; it will be reached through UMF's Rust core in its Python wheel as the stages land.

Superseded on 2026-12-23 by the no-JavaScript-engine amendment above.

Python embedders must install and execute Truss without Bun, Node or an external
JavaScript process. The owner explicitly accepts an embedded Python JavaScript
engine. Preserve the pinned original UMF producer implementation and its semantic
ownership; the Python binding must not replace it with competing validators,
key codecs, query/security evaluators or SQL generators.

The selected delivery mechanism is an embedded V8 dependency with self-contained
packaged owner modules. Bun may produce build artifacts and historical comparison
outputs in development. It must not be looked up or invoked by deployed Python
operations. The deployment decision is accepted; complete bridge compatibility,
timeout/cleanup behavior and installed-wheel/native qualification remain to be
measured before release. No broader security or native-support claim follows
from changing the computation runtime.

## Accepted owner amendment — Python release scope, 2026-10-13

The owner selected Python as the first-release public interface, deferring a
second implementation, TypeScript implementation maintenance and real-time
bidirectional TypeScript/Python interchange qualification. Independent bidirectional interchange is not a Python release
gate. Earlier mandatory interchange language below is superseded for this
release; it remains a possible future compatibility exercise, not authorized
work to build another implementation. Reconsider its value when a real second
consumer or implementation exists.

Release work prioritizes a usable public Python API, basic real PostgreSQL
workflows, actual adopter integration, reproducible dependency installation,
and necessary migrations. Keep tests for real correctness/security failures;
do not expand formal proofs, performance campaigns, exhaustive conformance or
verification inventories merely to satisfy historical process gates. Add work
when a concrete adopter requirement, observed defect or advertised support
claim justifies it. Preserve existing evidence without rerunning it to enlarge
counts. Shared corpus examples can document behavior without implying complete
multi-engine or cross-language qualification.

## Accepted owner amendment — Python driver baseline, 2026-10-11

The owner selects maintained stock psycopg 3 as Truss's baseline Python driver, using supported APIs. Truss owns the choice and qualification; consumer driver preferences and pg8000 experimental receipts do not select it. Pin the tested psycopg implementation/libpq build, sync or async mode and server/deployment tuple before claiming support.

Practical resource limits and exact-value/transaction/authorization guarantees remain required. Strict preallocation and transport lifetime accounting are optional profile work and do not gate the first release. The [PRD proportionality and deficiency gate](../../01-frame/prd.md#owner-decision--proportional-resource-controls-2026-10-11) requires hard reproduced evidence and an owner-approved ADR before implementing custom PostgreSQL wire handling, depending on private parser hooks, forking a driver or replacing this baseline. This amendment selects design direction; it does not claim a callable executor or qualified Lakebase support.

| Field | Value |
|-------|-------|
| Status | **Accepted — owner decision 2026-10-09** |
| Date | Proposed 2026-10-04 |
| Decider | Project owner |
| Drafted by | Claude Code agent |
| Evidence | [ADR-001](ADR-001-language-and-portable-core.md) D2, D5, D6, [ADR-002](ADR-002-storage-strategy.md), [CONTRACT-001](../contracts/CONTRACT-001-storage-layout.md) to [CONTRACT-004](../contracts/CONTRACT-004-mutation-and-conformance.md) |

## Context

ADR-001 chose TypeScript first and named four triggers for a Rust core. Trigger T1 fires when "a named consumer needs truss inside a Python (or other non-JavaScript) process, and an out-of-process service does not meet that consumer's needs". A consumer now exists: an application-specific mutable sub-graph store that must run inside a Python 3.11 application deployed as one unit on a managed platform, and wants to share truss's tables rather than design its own. ADR-001 D6 requires that firing T1 be recorded with evidence in a new ADR, and D7 describes only one response: port the core to Rust and call it from the host. ADR-001's consequences also say there is no in-process Python use until a Rust core exists.

The out-of-process alternative does not meet this consumer's needs: the host is deployed as one unit, so a second runtime and service per deployment is a second application to build, deploy and secure, and the host's database connection, credentials and role model would have to cross a process boundary.

ADR-001 D5 already makes the conformance corpus language-neutral data with normative expected results and informative expected SQL, so that a Rust core could be verified against the same cases. The storage layout, the journal, the catalog revision steps and the mutation protocol are now written as contracts (CONTRACT-001 to CONTRACT-004), independent of any language.

## Decision

We will treat the contracts and the corpus as the interface to truss, and accept **a second implementation in another language when it passes the corpus**, as a response to T1 alongside the Rust-core route of ADR-001 D7. The first such implementation is a Python implementation for that consumer. It need not wait for, or become, a Rust core.

**Key Points**: A conforming implementation reads and writes the tables of CONTRACT-001 and follows CONTRACT-002 to CONTRACT-004 | It passes the corpus on each engine version it claims, and the interchange check against the TypeScript engine (CONTRACT-004) | It declares the layout version it was built against and refuses a different major version | It may add host-owned objects in its own schema and may add triggers on truss tables, under the extension rules of CONTRACT-001, and may not change truss's columns or constraints | It consumes pinned UMF owner APIs or a qualified shared callable interpretation boundary; Python orchestration does not define a competing UMF validator, key codec or SQL generator. The corpus checks owner interpretation correspondence, so ADR-001 D4's "UMF through its TypeScript library" applies to the TypeScript core only | The Rust route of ADR-001 D7 stays open and, when taken, is one more conforming implementation

## Selected first Python implementation boundary

The owner requested Python promptly and indicated that pure Python is suitable
if Weft and authorization supply the heavy computation. The proposed response
is Python host orchestration over shared protected PostgreSQL protocols, with
Weft's Rust compiler consumed through its Python bridge. It does not require a
Rust port of Truss and does not create a second ACL resolver or SQL compiler.
The active security workstream owns authorization semantics and its shared
invocation boundary. See the Python integration design
for PY-01–07, exact transport and consumer R1–R10.

“Second implementation” here means an independently packaged host API and
adapter conforming to the same behavior. It does not require independently
reimplementing shared database enforcement. Interchange must still exercise
Python-write/TypeScript-read and the reverse with independent expected values
and native observations; sharing SQL routines does not by itself prove host
protocol or codec correctness.

Truss owns, maintains and ships the tested embeddable Python implementation in
the Truss repository. Python 3.11 is the initial consumer target. The owner
accepted this route on 2026-10-09; it amends ADR-001's Python restriction.
Driver/version qualification and published package names are engineering outputs.
Experimental imports alone still do not qualify complete runtime support.

## Alternatives

| Option | Pros | Cons | Evaluation |
|--------|------|------|------------|
| Port the core to Rust with Python bindings (ADR-001 D7) | One engine; memory-safe | Not built; per-platform binary builds; waits on a measured need beyond T1's wording | Kept open, not required for T1 |
| Run the TypeScript engine as a service for Python callers | Reuses code | A second runtime and service; the trigger text already excludes it where it does not meet the consumer's needs | Rejected for this consumer |
| A Python implementation with its own table design | Fast to start | Not interchangeable with truss; a second storage design | Rejected |
| **A Python implementation conforming to the shared contracts and corpus** | Interchangeable over one database; verified by data; no Rust dependency | Two implementations to keep in step; the contracts and corpus must exist first | **Accepted** |

## Consequences

| Type | Impact |
|------|--------|
| Positive | The layout is shared by Ashlar's feed, truss and a Python host. Divergence is caught by the corpus and the interchange check, not by reading prose. |
| Negative | The contracts become a maintained interface with versions. Two implementations multiply the work of every change to the layout. The seed corpus must be built from SPIKE-002's inputs before any conformance claim is possible. |
| Neutral | ADR-001's triggers T2 to T4 are unaffected. |

## Risks

| Risk | Prob | Impact | Mitigation |
|------|------|--------|------------|
| The provisional points of ADR-002 change the layout after a second implementation depends on it | M | H | Layout versions; the corpus carries the version; re-pin by a recorded decision |
| The corpus is too thin to catch divergence | M | H | Build the seed corpus from SPIKE-002 first; require the interchange check; add cases with every contract change |
| The Python implementation's needs (host-owned roles, stronger audit) leak into truss's tables | M | M | Extension rules in CONTRACT-001; host cases tagged `x-<host>` |

## Validation

| Success Metric | Review Trigger |
|----------------|----------------|
| A Python implementation passes the corpus and the interchange check against the TypeScript engine on a named PostgreSQL version | A case fails, or an implementation diverges |
| The layout DDL and its check pass on every supported PostgreSQL version | A statement fails on a supported version |

## Concern Impact

- **Concern selection**: none changes. `typescript-bun` still governs the TypeScript core; a conforming implementation in another language follows its own language concerns.
- **Practice override**: ADR-001 D4 applies to the TypeScript core only.
- **Amendment**: this ADR amends ADR-001's consequence that there is no in-process Python use until a Rust core exists. ADR-001 now points here.

## References

## Owner-directed database key derivation — 2026-10-15

Amended by ADR-015 D15 (2026-12-25): key derivation moves to the shared logic in UMF; until that stage this section stays in force.

The owner selects database-owned derivation after Astra review. PostgreSQL
MUST derive `umf-key-tuple-v1` bytes from accepted key definitions and the
actual typed values, including final values after alias/update resolution.
UMF retains semantic ownership. Truss qualifies its native realization against
the pinned owner producers; it does not invent a new key format.

Ordinary group, predicate, lookup, import and key-backfill calls MUST NOT
require client encoding, per-key full-document receipts, Bun or a new Weft
key API. Weft remains an optional query dependency; its compatibility release accepts
native 0.65/0.66/0.67 without adding a key encoder.
The preceding unreleased Rust-client proposal is superseded for Truss.
Existing protected security observation producers retain their separately
qualified original-UMF evidence contract; they are outside this ordinary
catalog-runtime change.

Preserve exact tuple bytes, hex transport, namespaces, definition pins,
source epochs, collision-safe routing/locking, accepted-source checks,
transaction custody and final authorization/current-value checks. Native
selected-key validation MUST preserve allowed-value membership, exact
numeric normalization and refusal of unknown relevant metadata. Defaults
MUST NOT fill missing key components. Native decimal support remains the
qualified precision18/scale2 or4 subset.

Historical context/receipt bytes remain untouched. New contexts use explicit
native-derivation profiles without fabricated owner receipts. Runtime0.67
updates procedures and its release ledger; it does not rewrite stored keys.
Registration still uses broader UMF Bun preparation. See
execution plan.

- [ADR-001](ADR-001-language-and-portable-core.md), [ADR-002](ADR-002-storage-strategy.md)
- [CONTRACT-001](../contracts/CONTRACT-001-storage-layout.md), [CONTRACT-002](../contracts/CONTRACT-002-journal.md), [CONTRACT-003](../contracts/CONTRACT-003-catalog-revision.md), [CONTRACT-004](../contracts/CONTRACT-004-mutation-and-conformance.md)
