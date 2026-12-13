# Publishing Truss 0.1.1

Truss 0.1.1 is the PostgreSQL 18.7 security patch release for the Python package
`umf-truss` and the Go module `github.com/DocumentDrivenDX/truss/hosts/go`. It
also ships PostgreSQL 18.6+ point-release admission across all surfaces
(ADR-012, PR #92), lighter `hosts/go/local` private-server memory settings and
backend recycling (PR #90), preserved graph change positions across proved clean
restarts (PR #91), and newer-database refusal (PR #89).

Wait for release approval and green checks on the merged release PR. Use the
commit on `main` that contains that PR for both releases, and keep a record of
the commit and artifact digests.

## Data compatibility and pre-1.0 reload policy

Until 1.0 there is no upgrade path between Truss releases; moving to a new
release may require provisioning a fresh database, installing the new runtime,
registering the catalog, and loading the data again from its source.

Compatibility of 0.1.0 data with 0.1.1 was checked by hand before release (no
committed CI test covers cross-version data):

- **Python (`umf-truss`) and external PostgreSQL 18.6+ databases: 0.1.0 data
  works with 0.1.1.** The installed SQL, catalog runtime manifest, and
  `release_sha256`
  (`18a19dafbf622edebdebf82ee7a106c52c52a5bd1b26b159d854d3ff12e37f1d`) are
  unchanged from 0.1.0 (`truss-catalog-runtime/0.76-candidate`), and PostgreSQL
  18.6 and 18.7 share the PostgreSQL 18 cluster format. Checked by hand by
  creating and populating a `LocalPostgres` cluster with released
  `umf-truss==0.1.0` and `pgserver-pg18==18.6.1` (PostgreSQL 18.6), then opening
  the same directory with `umf-truss==0.1.1` and `pgserver-pg18==18.7.0`
  (PostgreSQL 18.7): installation identity, release hash, catalog revision, key
  lookups, Weft relationship queries, accepted-document lookups, new atomic
  writes, and feed delivery/acknowledgement on the existing 0.1.0 consumer all
  succeeded. Connecting `umf-truss==0.1.1` to a live PostgreSQL 18.6 database
  installed by 0.1.0 also succeeded. All 78 embedded catalog runtime files in
  `hosts/go/release/` match `hosts/go/v0.1.0` byte for byte.
- **Go private embedded store (`hosts/go/local`): 0.1.0 data is not carried over
  and must be reloaded from its source.** Because `hosts/go/local` hashes
  `pgserver.SHA256()` into the store generation key (ADR-013 D5), bumping
  `github.com/DocumentDrivenDX/pgserver/go` from `v0.1.0` (PostgreSQL 18.6) to
  `v0.1.1` (PostgreSQL 18.7) opens a fresh empty PostgreSQL 18.7 generation.
  Checked by hand by opening a directory populated by `hosts/go@v0.1.0` with
  0.1.1: `Changes` returns `truss: no committed replacement` until the
  application reloads the graph with `Replace`, and after reload a 0.1.0 change
  position returns `StartOverError` (`truss: restart with an empty position:
  epoch`) so copy consumers restart from an empty position.

## 1. Prepare and compare the Go release tree

From a clean checkout of the approved `main` commit, run:

```sh
release=$(git rev-parse HEAD)
test "$(python3 -c 'import tomllib; print(tomllib.load(open("packages/python/pyproject.toml","rb"))["project"]["version"])')" = 0.1.1
python3 scripts/changelog_section.py 0.1.1 >/dev/null
git fetch origin main --tags
git merge-base --is-ancestor "$release" origin/main
git worktree add --detach .cache/go-0.1.1 "$release"
(
  cd .cache/go-0.1.1
  python3 scripts/build-go-runtime.py
  python3 scripts/build-go-runtime.py --check
  git add -f -- hosts/go/release/
  git diff --cached --name-only
  git commit -m 'Stage the Truss 0.1.1 Go runtime'
  git diff-tree --no-commit-id --name-status -r HEAD
  git diff --name-status hosts/go/v0.1.0 HEAD -- hosts/go
)
```

The release-only commit must add only `hosts/go/release/`. Comparing against
`hosts/go/v0.1.0`, every file under `hosts/go/release/` must match byte for
byte; the only changes under `hosts/go` are `go.mod`/`go.sum`
(`pgserver/go` `v0.1.1`) and `hosts/go/local/` (PRs #90 and #91). Keep the
generated `hosts/go/release/` tree off `main` (ADR-013 D3).

## 2. Publish and verify Python

After approval, tag the main release commit and push only that tag:

```sh
git tag -a v0.1.1 "$release" -m 'Truss 0.1.1'
git push origin refs/tags/v0.1.1
```

The `v*` tag triggers `.github/workflows/release.yml`. It runs CI, checks the
tag against `packages/python/pyproject.toml` and `CHANGELOG.md`, builds and
attests `umf_truss-0.1.1-py3-none-any.whl` and `umf_truss-0.1.1.tar.gz`,
smoke-tests the locally built wheel (installing dependencies from PyPI without
`--find-links`) on Python 3.11 and 3.13, publishes to PyPI via Trusted
Publishing, and creates the GitHub Release with `SHA256SUMS` and the
`CHANGELOG.md` notes.

Verify the published PyPI files against the GitHub Release hashes, install from
PyPI alone (no `--find-links`), confirm `pgserver-pg18` 18.7.x and PostgreSQL
18.7, and run the tagged quickstart:

```sh
mkdir -p .cache/verify-truss-0.1.1
verify=$(cd .cache/verify-truss-0.1.1 && pwd)
gh release download v0.1.1 --repo DocumentDrivenDX/truss --dir "$verify"
(cd "$verify" && sha256sum -c SHA256SUMS)
python3 - "$verify" <<'PY'
from hashlib import sha256
import json
from pathlib import Path
import sys
from urllib.request import urlopen

artifacts = Path(sys.argv[1])
with urlopen("https://pypi.org/pypi/umf-truss/0.1.1/json") as response:
    release = json.load(response)
files = {item["filename"]: item["digests"]["sha256"] for item in release["urls"]}
for name in ("umf_truss-0.1.1-py3-none-any.whl", "umf_truss-0.1.1.tar.gz"):
    assert sha256((artifacts / name).read_bytes()).hexdigest() == files[name], name
PY
git archive v0.1.1 packages/python/examples | tar -x -C "$verify"
python3 -m venv "$verify/venv"
"$verify/venv/bin/pip" install --no-cache-dir --index-url https://pypi.org/simple \
  'umf-truss[local,native,query]==0.1.1'
"$verify/venv/bin/python" -c "import importlib.metadata as m; v=m.version('pgserver-pg18'); print('pgserver-pg18:', v); assert v.startswith('18.7.'), v"
(cd "$verify" && venv/bin/python packages/python/examples/quickstart.py ./demo)
```

## 3. Publish and verify Go

After Python verification and with Go publication approved, tag the detached
release-only commit and push only the nested Go tag:

```sh
go_release=$(git -C .cache/go-0.1.1 rev-parse HEAD)
git -C .cache/go-0.1.1 diff-tree --no-commit-id --name-status -r "$go_release"
python3 .cache/go-0.1.1/scripts/build-go-runtime.py --check
git tag -a hosts/go/v0.1.1 "$go_release" -m 'Truss Go 0.1.1'
git push origin refs/tags/hosts/go/v0.1.1
```

Clean up the detached worktree once pushed (`git worktree remove .cache/go-0.1.1`).

Verify the published Go module from a fresh consumer outside the worktree:

```sh
mkdir -p "$verify/go-consumer"
(
  cd "$verify/go-consumer"
  export GOWORK=off GOPROXY=https://proxy.golang.org GOSUMDB=sum.golang.org
  export GOPRIVATE= GONOPROXY= GONOSUMDB=
  export GOMODCACHE="$PWD/modcache" CGO_ENABLED=0
  go mod init release-check
  go get github.com/DocumentDrivenDX/truss/hosts/go/...@v0.1.1
  go mod download -json github.com/DocumentDrivenDX/truss/hosts/go@v0.1.1
  go mod verify
  go build github.com/DocumentDrivenDX/truss/hosts/go/...
)
```

After `hosts/go/v0.1.1` is published and its public checksums exist on
`sum.golang.org`, follow up with a PR updating `examples/go-graph/go.mod`,
`examples/go-graph/go.sum`, and `examples/go-graph/README.md` to `v0.1.1`.

## Publication is permanent

PyPI never allows reuse of an uploaded filename, even after deletion, and the
public Go proxy and checksum database retain published module versions and
checksums permanently. Fix any post-publication defect with a new version.
