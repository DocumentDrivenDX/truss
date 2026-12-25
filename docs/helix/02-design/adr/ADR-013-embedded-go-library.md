---
ddx:
  id: ADR-013
  type: adr
  activity: design
  status: proposed
  authoring:
    home: repo
  links:
    - id: ADR-010
      kind: informed_by
    - id: ADR-011
      kind: informed_by
    - id: ADR-012
      kind: informed_by
    - id: ADR-002
      kind: informed_by
    - id: ADR-007
      kind: informed_by
    - id: CONTRACT-006
      kind: informed_by
    - id: CONTRACT-015
      kind: informed_by
    - id: CONTRACT-016
      kind: informed_by
---

# ADR-013: Truss as an embedded Go library

| Field | Value |
|-------|-------|
| Status | **Proposed**; D1 simplified after the review of its database contract |
| Date | 2026-12-12 |
| Decider | Project owner |
| Amends | ADR-010 D4, Go row: Weft runs as WebAssembly, not through cgo. ADR-002: a copy store keeps no history (D1) |
| Amended by | [ADR-015](ADR-015-shared-rust-logic-native-io-hosts.md) D11, once accepted: Go will reach the shared logic through cgo over a C ABI once UMF's Go interface (SD-039) exists. Until then Go is held as it is and D2 stays in effect (ADR-015 D11, D16) |
| Related | [CONTRACT-015 §Go module](../contracts/CONTRACT-015-host-interface.md#go-module) has the planned Go API |

## Problem

A Go program must be able to use Truss with nothing for its user to install. The first is
ddx, whose document browser shows linked documents from several projects. The Go host on
main does not allow that:

- it runs only `installation.inspect`; the graph operations are `truss-host/0.2`;
- it links Weft through cgo from a sibling checkout, so no other project can import it;
- it cannot install Truss or accept a catalog. Only the Python package can;
- it supplies no PostgreSQL.

## What was measured

Synthetic graph of 300 nodes and 1,600 to 1,713 links, PostgreSQL 18.6, Linux amd64, on a
busy computer (load 10 to 25), so read times as ratios.

| Question | Result |
|---|---|
| Weft without cgo | Works. The proof passes with `CGO_ENABLED=0` |
| WASM size | 1.0 MB; 0.32 MB with gzip |
| First Weft call in a process | 3.4 s with an empty compile cache; 60 to 70 ms with it filled |
| Full load, existing operations | 65 to 111 s, of which Weft 5 s (cgo) to 15 s (WASM) |
| Put, delete, put of the same key | Refused: `key_conflict` |
| PostgreSQL server files, zstd | 4.3 to 5.0 MB per platform; 17 to 21 MB unpacked |
| `initdb`, start, stop | 3.0 s, 0.1 s, 0.1 s |
| Rows and position read in two statements, with a commit between them | Old rows with the new position: the update would be lost |
| The same in one statement | Both from one moment |
| One statement that calls a function which itself reads a table | Mixed again: that function sees the newer commit |
| A writer that commits late, with the position below | The next answer contains it |
| 400 MB answer read row by row in Go | Go heap at most 2 MB; server process at most 33 MB |

Not proven: a full load in 2 s, a refresh in 2 s, and running on any platform other than
Linux amd64. A successful cross-compile shows only that it builds.

## Decision

### D1. Two new operations, through Weft

The Go module runs `truss-host` pairs and adds no graph logic. The existing graph operations
cannot serve an embedded index, so two are new.

**`graph.replace`** makes the stored graph equal to the set it is given.

- The set is complete: every *scope* (for ddx, a project) with all its nodes and links. The
  accepted catalog declares which node types are managed and which key field names the scope,
  in a Truss extension vocabulary. The caller cannot choose either. A link belongs to the scope of
  its source. The catalog of a copy store has only such node types and links between them. Every
  type has one key.
- It is one call and one SQL statement in the caller's transaction. Nothing is staged, so there
  is nothing to finish, forget or clean up. A refusal changes nothing and leaves the
  transaction usable.
- It validates the whole result first. It refuses, and lists up to 100 of, with their number: a scope, node key or link key
  given twice; a node or link in the wrong scope; a link with a missing end; an item over 1 MiB as `graph.changes` would
  send it, with its keys, end keys and envelope; a set over 16 MiB; a second replace in one
  transaction.
- A stored scope that is not in the set is refused unless the options name it for removal. A
  name that is not stored is accepted, so a repeated call succeeds. A scope without nodes is
  refused. An empty set also needs `AllowEmpty`. The caller must call only after every scan
  succeeded.
- Only differences are written. An unchanged item gets no new version. The graph then reads by
  key and by neighbours as if the same changes had been made with `graph.apply`.
- Everything it writes commits together and durably. It refuses a server with `fsync` off and
  turns `synchronous_commit` on for the transaction. The owner of the transaction must leave it
  on until the commit; `local` sees to that.
- It never waits for another writer: the answer is `busy` at once.

**`graph.changes`** gives a full copy, or the current state of everything changed since a
position, as one streamed answer.

- All data comes from one `SELECT`, the only data statement of the routine
  `truss.graph_changes`: the snapshot (`pg_current_snapshot()`), the epoch, the rows, the deleted
  keys and the read grants. It reads only the tables listed in CONTRACT-016 and calls no Truss
  function. The installed-routine check refuses any other table, view, function or row policy. So
  everything is from one committed moment. A transaction that has written is refused.
- Each type and key appears once, in no promised order. A node or link that exists is sent
  complete, a link with both end keys; one that is gone is sent as a delete.
- The position is the oldest unfinished transaction, capped at one past the last durable
  replace because crash recovery can reuse later numbers. The next answer includes the
  transaction at that position, so it may repeat an item but cannot miss one.
- The reader must be allowed to read every managed type. Otherwise the answer is refused; it is
  never filtered.
- **Memory.** PostgreSQL spills the answer to disk beyond its working memory. It arrives in
  parts of about 256 KiB of whole items, each checked by Weft and handed on before the next is
  read. An item larger than a part gets its own. Every stored item fits, because writing counts
  the same bytes as sending.
- **A broken stream.** The position comes last, after everything was checked. Without it the
  answer is worthless: throw it away and ask again with the old position.

**Positions are tied to an epoch**, a random value stored in the database. A position holds the
installation, the epoch and the protocol. Any other epoch, a malformed position or one from the
future is answered with *start over* and the reason. Refused access and temporary errors stay
separate.

- **`local`** keeps the epoch across a proved clean restart of the same store (owner decision:
  "Yes, keep it after a clean restart"): under the start lock and before clearing the prior
  launch, it proves that the previous launch served a recorded epoch with the same pgserver
  archive build and data-directory identity (device and inode within a boot; inode across boots),
  has no `postmaster.pid` or recovery/backup signal files, and has a valid CRC-checked
  `global/pg_control` in `DB_SHUTDOWNED` on timeline 1 with matching `system_identifier`,
  `full_page_writes = on`, no pending recovery or backup bounds, `pg_control` update time at or
  after its shutdown checkpoint time, and shutdown checkpoint time no earlier than `serving.json`'s
  modification time (whole seconds); after starting the server, it confirms the live server is not
  in recovery, stays on timeline 1, still holds that epoch, and agrees internally with its own
  `pg_control` `nextXid` (`pg_snapshot_xmin >= nextXid`, and `last_replace_xid < nextXid` when set)
  before writing the new `serving.json`. A process joining that same proved live server also keeps
  the epoch. In every other checked case — first start, crash or unfinished recovery, a directory
  copied to a new path or `data/` replaced with a new inode, a data-only restore whose shutdown
  checkpoint predates `serving.json`, different system identifier or data-directory identity,
  missing or unreadable `serving.json` or control data, different pgserver build, a live server
  found without a serving record because the starter was killed, timeline 2 or later after archive
  recovery (permanent for that generation), or any doubt — `local` writes a new epoch through
  `ResetPositions` before recording the server as serving.
  **Limits of `local` detection:** without changing the on-disk format or consulting external state,
  `local` cannot detect an in-place restore that preserves `data/`'s inode (for example
  `rsync -a --delete` or `cp -a` of a generation, or a same-second data-only restore), in-place
  overwrites inside `data/`, a volume or VM snapshot rollback (APFS, ZFS, LVM, Time Machine, VM
  rollback, or block-level volume clone), or an offline `pg_resetwal` (or other offline rewrite of
  `pg_control` back to `DB_SHUTDOWNED` on timeline 1); on macOS without `fsync_writethrough`, power
  loss on a drive with a volatile write cache during the shutdown checkpoint is also outside this
  proof. In those cases the epoch is kept and readers can miss changes silently unless the operator
  forces a reset: while the store is stopped (after `Close` or `local.Stop`) and before the next
  `Open`, delete `serving.json` in each generation directory (`<Dir>/<key>.<n>/serving.json`). The
  next `Open` then commits a fresh epoch through `ResetPositions` without rebuilding the store.
  Clean-restart position retention has been verified natively on macOS arm64 and cross-compiled on
  Linux amd64 and arm64 (native Linux verification remains experimental until run on Linux).
- **On a PostgreSQL the host brings**, the operator must call `ResetPositions` after every
  restore, copy, rollback or promotion, and before opening the database to anyone. Truss cannot
  detect these. Without the call a reader can keep wrong rows without an error. Rolling back a
  running virtual machine is not supported unless the host can do this first.

With clean restarts keeping the epoch, `local` pays a full copy only when a reset is required
(crash, recovery, detected copy/replace, operator reset, rebuild or doubt). The existing
`source_epoch` is left
alone, because stored receipts and feeds are compared with it. The record of a deleted key is never
removed in the first release, so a delete cannot be missed.

**Copy stores.** When a store is created, `key_reuse` is `forbid` (default) or `allow`, and it can
never change. A store with `allow` is a copy store; `local` creates one.

- Its graph is in the same object, edge and key tables as any other. **It has no journal and no
  history.** One table has a row for each key, with the exact text that `graph.changes` sends: the
  item as it is now, or a delete. Nobody reads the history of a copy that is loaded again from its
  source, and writing it was the largest part of the work. Reading history or the feed is refused,
  not answered with nothing.
- A returning key gets a new physical identity and starts at version 1.
- `graph.replace` and the batch write are the ways to write its graph, and the two new operations work on no other
  store. The tables themselves refuse every other writer. So one size count covers every write.
- After the first replace its catalog is fixed. Another catalog needs another store.

#### Proposed follow-up for bounded writes

Add `Graph.ApplyBatch(ctx, tx, batch)` for copy stores through a Weft compile/check pair.
The caller owns one transaction per batch and can stream a full load or apply a small edit.
Replace remains the complete-set operation. The proposed design shares its writer lock and
durability rules, and preserves Changes positions across both operations on the same
installation. The [batch write proposal](../graph-copy-batch-write.md) specifies committed
visibility during first load, the Go API and the release measurement at 25,000 and 100,000
documents. The owner chose to apply the 1,200 MB gate to Truss and PostgreSQL server-side
work at those sizes; the full browser copy is later work and is not part of this qualification.

### D2. Weft runs as WebAssembly inside the Go process

Weft's C functions are compiled to one WASM module without imports and run by wazero. Weft
releases it as the Go module `github.com/DocumentDrivenDX/weft/bindings/go`, and Truss requires
an exact version. One file serves every platform, and a consumer needs no C or Rust toolchain.
The compiled code is cached in the user's cache directory.

Cancelling the context stops a running call. The host sets how much memory an instance may use.
The default is 512 MiB: Weft needs much more memory than its input, and a set of 16 MiB with many
small items needs up to 422 MiB. Calls at the same time each use up to the limit. Instances
are never shared between goroutines. At most two idle ones are kept; one that trapped, failed, was
cancelled or is large (over 32 MiB) is closed.

### D3. Module path, versions and releases

- The path stays `github.com/DocumentDrivenDX/truss/hosts/go`. Go requires the directory in
  the tag: `hosts/go/v<version>`, the same number as the `umf-truss` release it matches. A Go
  tag is optional: `umf-truss` 0.3.0 has none, by owner decision, while the Go host is held
  (ADR-015 D16). `scripts/release-go-host.py` builds and checks the release commit.
- The module embeds a copy of the runtime release from
  `packages/python/src/truss/_catalog_runtime`. A check fails when the two differ. Its file
  `installation.json` is read by the Python installer and by Weft.
- Generated files go into a release commit that only the tag points to. `main` has no build
  output.

### D4. Install and catalog acceptance without Python

The release manifest pins `installation.json`. Python and the planned Weft installer share
its ordered SQL units, preparation settings, relation inventory query and role grants.
A unit with `startAt` starts at the first occurrence of that text, including the text itself.
The two person entrypoint files still supply the public signatures.

Installing, accepting and granting access become Weft pairs. The catalog arrives as a *bundle*,
a file prepared by a developer and committed by the consumer, with the documents, the prepared
input and the digest of its Truss release. Each consumer release ships the matching bundle;
another is refused before any database is touched.

**The first release installs only into a fresh database, with a superuser as installer, where no
other role has been given rights.** That is what the private PostgreSQL of D5 gives. Anything else
is refused and points to the Python installer, which handles a database shared with others.

### D5. The private PostgreSQL is an optional package, carried in the binary

Package `hosts/go/local` runs PostgreSQL for rebuildable indexes. It embeds one zstd
archive per platform from `DocumentDrivenDX/pgserver` and ships both licence notices.
PostgreSQL uses a private Unix socket, UTC in the server and connections, locale C,
and durable writes. Network filesystems are refused.

The start lock serializes lifecycle operations, clients share a use lock, and the
server inherits its own lock until all its processes exit. The last closer drains
connections and stops an idle server. Joining or signalling requires proof of the
socket, process, program and data directory. `Stop` stops the servers it can prove
are idle and reports the rest.

Unpacks and stores publish by rename. The store key includes the release, catalog
bundle and pgserver archive digests. A changed digest or unusable store gets a new
numbered directory. PostgreSQL patches rebuild the index. There is no `pg_upgrade`.
Old users may keep serving their old graph. The new graph returns `ErrNotReady`
until its first replace commits. Automatic retention removes only owned, verified,
idle generations and keeps the newest two, as specified in CONTRACT-015.

Planned platforms are Linux amd64 and arm64 with glibc, and macOS arm64. Each becomes
supported when V2 passes on it.

### D6. A browser keeps a plain table copy, not a Truss installation

A Truss installation is wrong in PGlite: its routines refuse a superuser, and copied rows would
get new ids, versions and history. The copy is three plain tables: nodes, links and position.
Weft supplies their definitions, the apply step and the neighbour reads as `copy.*` in its WASM
build, so the page holds no graph logic. The copy is read-only.

- **One commit.** The page starts one PGlite transaction, reads the held position in it, applies the answer as it arrives, for a
  full copy after deleting the old rows, and writes the position last. If the stream breaks or
  the tab closes, the transaction is undone and the old rows and position are still there.
- **One sync at a time**, across tabs. PGlite has one connection, so reads wait while a sync runs. The
  page ends a sync that stalls, and the old copy is readable again.
- **Another format.** The copy records the version of its tables. When the page's Weft has another
  one, or PGlite cannot open the stored data, the page deletes the copy and asks for a full one.
- **Fixed address.** A browser ties stored data to scheme, host and port. So the consumer creates
  a workspace id once and never derives it from the project list. It uses it for the copy's name
  and for `local`'s `Dir`. It saves one port with it and always serves `http://127.0.0.1:<port>`,
  never `localhost`. If the port is taken it says so and stops; it never picks another. Changing
  the port is allowed and costs a full copy.
- **Offline** means the graph. Document text, images and the page itself are the consumer's
  matter. To match them to a graph, it stores its own generation id in a node.

## Not in the first release

The public API and README must not promise any of these.

- Answers in pages, or a guarantee tested with several simultaneous writers.
- Refusing a replace that is based on an older scan than the stored one.
- Receipts that return the original counts after a lost answer; repeating the call is safe.
- A token that separates two lives of one key; `Version` is for display only.
- A second check that catches a forgotten `ResetPositions`.
- Several sync attempts at once in one browser.
- Server reads, `Walk`, single writes, browser edits, own server files, removal of old stores.
- History in a copy store. A later release can keep it from then on.

## Rejected

| Alternative | Reason |
|---|---|
| Prebuilt Weft libraries with cgo | Every consumer needs a C toolchain per target |
| A Python process, or a one-time install | The owner ruled it out |
| Graph logic in Go | ADR-010 D2 |
| PostgreSQL downloaded on first use | Fails offline, and saves only about 5 MB |
| `fergusstrange/embedded-postgres` | Uses TCP, which AGENTS.md forbids, and a server Truss does not test |
| A server per process | Two commands could not share one index |
| Staging scopes and then finishing | A caller can forget or repeat a step; one statement cannot be half done |
| Leaving out links with a missing end | The caller has the whole set and can decide before it calls |
| The server's start time as the epoch | Two servers can share it, and a promotion does not change it |
| Snapshot id in the key | Every refresh would rewrite and resend everything |
| `feed.read_after` for the copy | Cannot return a project loaded in one transaction, and has no first copy |
| A replica in tables of its own, filled from the graph feed with a separate first load | A feed page can show a link before its node, or two live rows for one key, so the replica needs staging, catalog and grant checks, and a full reload when history is trimmed. A copy store keeps one row for each key and answers from one moment, for the first copy and every later one |
| The journal of `graph.apply` in a copy store | About 1,000 more lines of SQL and seven more days, for a history that nobody reads |
| A copy store with only the sent text, without objects and edges | Five days less, but no Truss read would work on it |

## Release checks

Before tagging, verify the private server's process identity on macOS during cache
repair. With the owner's approval, stage the exact Go release files at
`hosts/go/v<version>-rc.1`. Test an external consumer on each supported platform,
measure the limits below, and replace the server with a patched build. Publish the
same tested content after the owner approves it.

Agree on these limits before release and measure them on a quiet computer. The memory run
sends several parts and one item of the maximum size, and is cancelled once during a Weft check:

| What | Limit |
|---|---|
| Added to a stripped binary | 20 MB |
| First start, empty caches | 15 s |
| Later start | 2 s |
| Full load, and refresh with ten changes, 300 nodes and 1,600 links | 2 s each |
| Go memory kept after a full load | 150 MB |
| Peak memory on first start, server-side load | 1,200 MB simultaneous total for Go and native PostgreSQL, with Weft included in the process that runs it; browser copy at 25,000 and 100,000 documents is later work |

### 0.1.0 release evidence

An external consumer used the published Go release candidate with module
checksum verification. It passed on macOS arm64 and Linux amd64 with the
browser, and on Linux arm64 through the native Go example without a browser.
These platform trials cover the candidate Go module. The browser example was
subsequently tested on Linux amd64 with its memory and takeover fixes.

The PostgreSQL 18.7 replacement trial opened a separate generation while the
18.6 server kept serving all 1,900 items. The new generation refused reads
before replacement and returned all 1,900 items after a 1.523 s rebuild.
This trial used a local 18.7 build and exercised replacement of a rebuildable
store.

The Linux amd64 measurements used disk-backed temporary storage and kept the
sampled one-minute load below 8. Memory figures use decimal MB.

| Check | Result |
|---|---|
| Added to a stripped binary | 19.87 MB including the empty browser database archive, under 20 MB |
| First start, empty caches | 9.271 s to open, 11.272 s including the full replacement |
| Later start | 0.386 s to open, 1.515 s including the unchanged replacement |
| Full load | 1.6–2.0 s against 2 s. Exact observed range was 1.588–2.001 s, with one sample 0.001 s over |
| Refresh with ten changes | 0.952–1.788 s against 2 s |
| Go memory kept after a full load | 24.2 MB live heap after GC, 91.9 MB process PSS |
| First-start peak, full load and full copy | 954.6 MB simultaneous PSS with the empty database archive, against 1,200 MB. The earlier candidate sample reached 1,190.0 MB |

The earlier 1,190.0 MB run measured separate PSS peaks of 148.7 MB for Go,
140.7 MB for native PostgreSQL and 924.5 MB for Chromium including PGlite.
The archive run measured 220.1 MB median PSS for empty Chromium and a
642.2 MB browser peak opening empty PGlite. The existing-copy run peaked
at 866.0 MB total, with separate peaks of 103.9 MB for Go, 126.0 MB for
native PostgreSQL and 636.1 MB for Chromium. Separate peaks can occur at
different times. Weft's observed linear-memory capacity was 24.90 MB per
Go instance and 10.09 MB in the browser after applying the full copy.
Those figures are part of their hosts' memory and are not added to the PSS
total. Cancelling during a Weft check returned no position and the retry
returned all 1,900 items.

## Validation

| ID | Check | Verification |
|---|---|---|
| V1 | A Go test loads two projects and follows a link between them both ways, with the real engine and no cgo | Go graph integration |
| V2 | A program outside this repository downloads the module at its pre-release tag and then works offline, without Python or cgo: first start, load, browser copy, follow a link both ways, small refresh, removal, kill, upgrade | External candidate check |
| V3 | After the same changes with `graph.replace` on a copy store and `graph.apply` on an ordinary store, reads by key and neighbours are equal, apart from ids, versions and times. A lost row makes the replace fail | Graph replacement parity |
| V4 | Removing a scope that another scope links to is refused; an unnamed, empty or partial set is refused | Replacement validation |
| V5 | A node and a link are removed and return; a copy resumed before or after the removal is correct | Copy resume after real replacements |
| V6 | `graph.changes` is paused after its snapshot while a replace commits. The answer has the whole old graph and the old position, and the next one has the change. Also with a writer whose transaction is the old position itself | Native copy reader and installed copy path |
| V7 | A copied store that has moved past a held position answers start over, also when the starter was killed before serving | Copy reset and private-server recovery |
| V8 | The tab is killed during a sync; the old copy and its position are intact | Browser copy recovery |
| V9 | Processes open, close and are killed at each point of create, start and stop; the next `Open` works or refuses with a reason | Private-server lifecycle tests |
| V10 | An item exactly at the limit is stored and sent; one byte more is refused by the write | Replacement validation and installed copy path |
| V11 | A function that reads a table, a view or a row policy, added to the one `SELECT`, makes the installed-routine check fail | Admission and closure checks |
| V12 | Every other write routine is refused on a copy store, before and after a replace and in its transaction; an ordinary store behaves as before | Write guards and installed copy path |
| V13 | A node key comes back in another spelling, and the copy still has one row for it. An answer with each link before its nodes applies. A copy with another table version is replaced by a full one; a stalled sync leaves the old copy readable | Replacement parity and browser copy recovery |

## Conditions that would change this decision

1. WASM proves unreliable on a target. The fallback is prebuilt libraries with cgo.
2. Replace misses 2 s by a wide margin. The browser copy hides the delay, and the owner decides
   whether Truss fits this use.
3. A consumer needs `local` for primary data. Migration of installations comes first.
