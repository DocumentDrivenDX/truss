# Publishing Truss 0.3.0

Truss 0.3.0 removes the embedded V8 engine (`mini-racer`) from the Python package
`umf-truss`. The Go module `github.com/DocumentDrivenDX/truss/hosts/go` never used it;
it is versioned with the same number and carries the other changes merged since 0.2.0. Catalog preparation now uses UMF's Rust
package `umf-core` 0.10.24, so Truss runs no JavaScript. The release also carries the
set-based `graph_apply_batch` writes, retained-read readership re-checks, the
`umf-weft==0.4.63` query pin and the loader's UMF engine repin; see `CHANGELOG.md`
for the full list and the platform and temporal-route consequences.

Wait for release approval and green checks on the merged release PR. Use the commit
on `main` that contains that PR for both releases, and keep a record of the commit
and artifact digests.

## Data compatibility and pre-1.0 reload policy

Until 1.0 there is no upgrade path between Truss releases.

**0.2.0 data does not carry over to 0.3.0 and must be reloaded from its source.**
The catalog runtime changed again, so the fresh-install baseline and the qualified
target digest differ from 0.2.0, and the tool refuses a store installed by 0.2.0
instead of upgrading it (ADR-008). Re-provision: a fresh database, a fresh
installation of 0.3.0, catalog registration, and a reload from source.

## 1. Prepare and compare the Go release tree

From a clean checkout of the approved `main` commit, run:

```sh
release=$(git rev-parse HEAD)
test "$(python3 -c 'import tomllib; print(tomllib.load(open("packages/python/pyproject.toml","rb"))["project"]["version"])')" = 0.3.0
python3 scripts/changelog_section.py 0.3.0 >/dev/null
git fetch origin main --tags
git merge-base --is-ancestor "$release" origin/main
git worktree add --detach .cache/go-0.3.0 "$release"
(
  cd .cache/go-0.3.0
  python3 scripts/build-go-runtime.py
  python3 scripts/build-go-runtime.py --check
  git add -f -- hosts/go/release/
  git diff --cached --name-only
  git commit -m 'Stage the Truss 0.3.0 Go runtime'
  git diff-tree --no-commit-id --name-status -r HEAD
  # Review every file under hosts/go/release/ against hosts/go/v0.2.0: the
  # catalog runtime SQL and the Go host sources changed since 0.2.0; confirm
  # each difference traces to a merged change.
  git diff --name-status hosts/go/v0.2.0 HEAD -- hosts/go
)
```

The release-only commit must add only `hosts/go/release/`. Keep the generated
`hosts/go/release/` tree off `main` (ADR-013 D3).

## 2. Publish and verify Python

After approval, tag the main release commit and push only that tag:

```sh
git tag -a v0.3.0 "$release" -m 'Truss 0.3.0'
git push origin refs/tags/v0.3.0
```

The `v*` tag triggers `.github/workflows/release.yml`. It runs CI, checks the tag
against `packages/python/pyproject.toml` and `CHANGELOG.md`, builds and attests
`umf_truss-0.3.0-py3-none-any.whl` and `umf_truss-0.3.0.tar.gz`, smoke-tests the
locally built wheel (installing dependencies from PyPI) on Python 3.11 and 3.13,
publishes to PyPI via Trusted Publishing, and creates the GitHub Release with
`SHA256SUMS` and the `CHANGELOG.md` notes.

Verify the published PyPI files against the GitHub Release hashes, install from
PyPI alone, and run the tagged quickstart:

```sh
mkdir -p .cache/verify-truss-0.3.0
verify=$(cd .cache/verify-truss-0.3.0 && pwd)
gh release download v0.3.0 --repo DocumentDrivenDX/truss --dir "$verify"
(cd "$verify" && sha256sum -c SHA256SUMS)
python3 - "$verify" <<'PY'
from hashlib import sha256
import json
from pathlib import Path
import sys
from urllib.request import urlopen

artifacts = Path(sys.argv[1])
with urlopen("https://pypi.org/pypi/umf-truss/0.3.0/json") as response:
    release = json.load(response)
files = {item["filename"]: item["digests"]["sha256"] for item in release["urls"]}
for name in ("umf_truss-0.3.0-py3-none-any.whl", "umf_truss-0.3.0.tar.gz"):
    assert sha256((artifacts / name).read_bytes()).hexdigest() == files[name], name
PY
git archive v0.3.0 packages/python/examples | tar -x -C "$verify"
python3 -m venv "$verify/venv"
"$verify/venv/bin/pip" install --no-cache-dir --index-url https://pypi.org/simple \
  'umf-truss[local,native,query]==0.3.0'
(cd "$verify" && venv/bin/python packages/python/examples/quickstart.py ./demo)
```

## 3. Publish and verify Go

After Python verification and with Go publication approved, tag the detached
release-only commit and push only the nested Go tag:

```sh
go_release=$(git -C .cache/go-0.3.0 rev-parse HEAD)
git -C .cache/go-0.3.0 diff-tree --no-commit-id --name-status -r "$go_release"
python3 .cache/go-0.3.0/scripts/build-go-runtime.py --check
git tag -a hosts/go/v0.3.0 "$go_release" -m 'Truss Go 0.3.0'
git push origin refs/tags/hosts/go/v0.3.0
```

Clean up the detached worktree once pushed (`git worktree remove .cache/go-0.3.0`).

Verify the published Go module from a fresh consumer outside the worktree:

```sh
mkdir -p "$verify/go-consumer"
(
  cd "$verify/go-consumer"
  export GOWORK=off GOPROXY=https://proxy.golang.org GOSUMDB=sum.golang.org
  export GOPRIVATE= GONOPROXY= GONOSUMDB=
  export GOMODCACHE="$PWD/modcache" CGO_ENABLED=0
  go mod init release-check
  go get github.com/DocumentDrivenDX/truss/hosts/go/...@v0.3.0
  go mod download -json github.com/DocumentDrivenDX/truss/hosts/go@v0.3.0
  go mod verify
  go build github.com/DocumentDrivenDX/truss/hosts/go/...
)
```

After `hosts/go/v0.3.0` is published and its public checksums exist on
`sum.golang.org`, follow up with a PR updating `examples/go-graph/go.mod`,
`examples/go-graph/go.sum`, and `examples/go-graph/README.md` to `v0.3.0`.

## Publication is permanent

PyPI never allows reuse of an uploaded filename, even after deletion, and the
public Go proxy and checksum database retain published module versions and
checksums permanently. Fix any post-publication defect with a new version.