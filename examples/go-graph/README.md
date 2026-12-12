# Fieldnotes

An experimental Go graph with an offline browser copy. Six notes in two
projects share eight links. Follow a link, then use **Linked from** to get back.
**Update example** revises two notes, adds a seventh and syncs this tab.
Press it again to undo the edits and remove that note. Use **Sync** in another
tab to see the change. Restarting the program restores the original notes.

## Build

Run these commands from this example directory on Linux amd64, Linux arm64
with glibc, or macOS arm64. Use Go 1.24.0 or later, Bun, and Rust installed through
rustup. The example pins the published Truss Go release candidate, Weft,
and pgserver. Go downloads them from the public module proxy.

```sh
export GOWORK=off GOPROXY=https://proxy.golang.org GOSUMDB=sum.golang.org
git clone --depth 1 --branch v0.4.60 https://github.com/DocumentDrivenDX/weft.git .weft
WEFT="$(cd .weft && pwd)"
```

Build the copy-only browser module with Weft's pinned Rust toolchain, then
stage it alongside PGlite 0.5.10. Go embeds the entire site.

```sh
rustup toolchain install 1.90.0 --profile minimal --target wasm32-unknown-unknown
(cd "$WEFT" && rustup run 1.90.0 cargo build --locked -p weft-wasm --release \
  --target wasm32-unknown-unknown --features copy-only)
(cd "$WEFT" && rustup run 1.90.0 cargo install wasm-bindgen-cli --version 0.2.105 --locked)
bun install --frozen-lockfile --ignore-scripts
./stage.sh "$WEFT/target/wasm32-unknown-unknown/release/weft_wasm.wasm"
CGO_ENABLED=0 go build -mod=readonly -trimpath -ldflags='-s -w' -o go-graph .
./go-graph -dir "$HOME/.fieldnotes" -port 7341
```

Weft v0.4.60 pins Rust 1.90.0. `rustup run` selects its Cargo and Rust
compiler even if another `rustc` appears first on `PATH`. Using the
other compiler can fail with `can't find crate for core` for the WASM target.

`stage.sh` also builds the empty browser database archive from the pinned
PGlite package. The browser uses it only for a new copy. An existing copy
opens its saved database and position.

The PostgreSQL cache defaults to `$HOME/Library/Caches/truss` on macOS.
Pass `-cache /path/to/private-cache` to choose a different local directory.
On Linux the default is `$XDG_CACHE_HOME/truss`, or `$HOME/.cache/truss`
when `XDG_CACHE_HOME` is unset. The cache and workspace must be distinct.
Linux admits local ext4, XFS, Btrfs, ZFS, F2FS, tmpfs and OverlayFS, and
refuses shared or unsupported mounts. The cache must permit execution.

Open the printed loopback URL in Chromium. Wait for **Synced**, stop the
program with Ctrl+C, and reload. The service worker caches the page and
local assets. PGlite keeps the graph and position in IndexedDB. Keep the
same directory, port and browser profile. Reserve a separate port for each
workspace. PostgreSQL runs on a private Unix socket.

## Browser checks

Run `bunx playwright install chromium` or set `CHROMIUM` to a local executable.
Run `node test.mjs ./go-graph` from here. The test starts a fresh workspace
on port 47341 (override with `PORT`) and removes it afterwards. Set `SHOTS`
to an existing directory for wide and phone screenshots.

The server flushes one provisional change per line. Only a successful read
ends with a position and item count. The browser commits the changes and
position together after checking the count and reaching EOF. Each batch holds
up to 256 KiB of UTF-8 items and separators. A larger item travels alone,
up to the 1 MiB item limit. A five-second gap aborts the sync.
PGliteWorker keeps one database open across tabs. A Web Lock serializes
refreshes. Each read walks `copy.list` four notes at a time and follows links
in both directions in the same transaction.

## Updating the catalog

The executable needs no Python. A developer changing the document or Truss
runtime regenerates the bundle with the matching umf-truss package installed.

```sh
python3 ../../scripts/build-go-catalog.py -o docs.catalog --document r1 docs.umf.json
```

## Keeping the copy usable

The workspace records a random ID and a fixed port in `workspace.json`.
The ID names the store and browser copy, while the port is part of the
browser origin. A different port requires a fresh browser copy.

Match the catalog bundle to the Truss runtime manifest and the private
PostgreSQL archive to the target platform. Use compatible Go and copy-only
Weft builds with the same change format and keep PGlite at the pinned version.

If opening the copy or checking its schema or position fails, close it in every tab and
delete its entire IndexedDB database under the Web Lock. A new database
requires a full sync. If deletion is blocked, close the other tabs and retry.
