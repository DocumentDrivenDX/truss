# Publishing Truss 0.2.0

Truss 0.2.0 is the bounded batched-write release for the Python package `umf-truss`
and the Go module `github.com/DocumentDrivenDX/truss/hosts/go`. It ships
`graph.apply_batch` (CONTRACT-016) as the bounded atomic put/delete write path for
copy-store graphs and its `Graph.ApplyBatch` counterpart in the embedded Go host
(ADR-013), plus the gated experimental bulk-load work (ADR-014 Part A): the Rust
loader payload shipped inside the wheel, the guarded single-transaction load driver,
bulk-load audit storage, and the S1b differential gates. The optional fast mode is
implemented but disabled; it carries no admitted public surface and enabling it
requires separate acceptance (ADR-014 Part A2). This release makes no throughput
claim.

Wait for release approval and green checks on the merged release PR. Use the commit
on `main` that contains that PR for both releases, and keep a record of the commit
and artifact digests.

## Data compatibility and pre-1.0 reload policy

Until 1.0 there is no upgrade path between Truss releases; moving to a new release
may require provisioning a fresh database, installing the new runtime, registering
the catalog, and loading the data again from its source.

**0.1.1 data does not carry over to 0.2.0 and must be reloaded from its source.**
The catalog runtime SQL changed since 0.1.1 (bounded batch routines, fast-state
relation, reader gates), and a store installed by an earlier release lacks the
fast-state relation. The latest tool refuses such a store unchanged instead of
repairing it, and no additive migration is shipped or admissible (ADR-008 owner
decision 2026-12-12; CONTRACT-001 F1m delivery). Re-provisioning is the only
documented path: a fresh database, a fresh installation of 0.2.0, catalog
registration, and a reload from source. Until a store is replaced that way, fast
usage stays confined to fresh qualified installations.

## 1. Prepare and compare the Go release tree

From a clean checkout of the approved `main` commit, run:

```sh
release=$(git rev-parse HEAD)
test "$(python3 -c 'import tomllib; print(tomllib.load(open("packages/python/pyproject.toml","rb"))["project"]["version"])')" = 0.2.0
python3 scripts/changelog_section.py 0.2.0 >/dev/null
git fetch origin main --tags
git merge-base --is-ancestor "$release" origin/main
git worktree add --detach .cache/go-0.2.0 "$release"
(
  cd .cache/go-0.2.0
  python3 scripts/build-go-runtime.py
  python3 scripts/build-go-runtime.py --check
  git add -f -- hosts/go/release/
  git diff --cached --name-only
  git commit -m 'Stage the Truss 0.2.0 Go runtime'
  git diff-tree --no-commit-id --name-status -r HEAD
  # Unlike 0.1.1, the generated runtime tree is expected to DIFFER from
  # hosts/go/v0.1.1: the catalog runtime SQL gained the bounded batch routines,
  # the fast-state relation and the reader gates. Review every file under
  # hosts/go/release/ for exactly those differences; nothing else may change.
  git diff --name-status hosts/go/v0.1.1 HEAD -- hosts/go
)
```

The release-only commit must add only `hosts/go/release/`. Keep the generated
`hosts/go/release/` tree off `main` (ADR-013 D3).

## 2. Publish and verify Python

After approval, tag the main release commit and push only that tag:

```sh
git tag -a v0.2.0 "$release" -m 'Truss 0.2.0'
git push origin refs/tags/v0.2.0
```

The `v*` tag triggers `.github/workflows/release.yml`. It runs CI, checks the tag
against `packages/python/pyproject.toml` and `CHANGELOG.md`, builds and attests
`umf_truss-0.2.0-py3-none-any.whl` and `umf_truss-0.2.0.tar.gz`, smoke-tests the
locally built wheel (installing dependencies from PyPI) on Python 3.11 and 3.13,
publishes to PyPI via Trusted Publishing, and creates the GitHub Release with
`SHA256SUMS` and the `CHANGELOG.md` notes.

Verify the published PyPI files against the GitHub Release hashes, install from
PyPI alone, and run the tagged quickstart:

```sh
mkdir -p .cache/verify-truss-0.2.0
verify=$(cd .cache/verify-truss-0.2.0 && pwd)
gh release download v0.2.0 --repo DocumentDrivenDX/truss --dir "$verify"
(cd "$verify" && sha256sum -c SHA256SUMS)
python3 - "$verify" <<'PY'
from hashlib import sha256
import json
from pathlib import Path
import sys
from urllib.request import urlopen

artifacts = Path(sys.argv[1])
with urlopen("https://pypi.org/pypi/umf-truss/0.2.0/json") as response:
    release = json.load(response)
files = {item["filename"]: item["digests"]["sha256"] for item in release["urls"]}
for name in ("umf_truss-0.2.0-py3-none-any.whl", "umf_truss-0.2.0.tar.gz"):
    assert sha256((artifacts / name).read_bytes()).hexdigest() == files[name], name
PY
git archive v0.2.0 packages/python/examples | tar -x -C "$verify"
python3 -m venv "$verify/venv"
"$verify/venv/bin/pip" install --no-cache-dir --index-url https://pypi.org/simple \
  'umf-truss[local,native,query]==0.2.0'
(cd "$verify" && venv/bin/python packages/python/examples/quickstart.py ./demo)
```

## 3. Publish and verify Go

After Python verification and with Go publication approved, tag the detached
release-only commit and push only the nested Go tag:

```sh
go_release=$(git -C .cache/go-0.2.0 rev-parse HEAD)
git -C .cache/go-0.2.0 diff-tree --no-commit-id --name-status -r "$go_release"
python3 .cache/go-0.2.0/scripts/build-go-runtime.py --check
git tag -a hosts/go/v0.2.0 "$go_release" -m 'Truss Go 0.2.0'
git push origin refs/tags/hosts/go/v0.2.0
```

Clean up the detached worktree once pushed (`git worktree remove .cache/go-0.2.0`).

Verify the published Go module from a fresh consumer outside the worktree:

```sh
mkdir -p "$verify/go-consumer"
(
  cd "$verify/go-consumer"
  export GOWORK=off GOPROXY=https://proxy.golang.org GOSUMDB=sum.golang.org
  export GOPRIVATE= GONOPROXY= GONOSUMDB=
  export GOMODCACHE="$PWD/modcache" CGO_ENABLED=0
  go mod init release-check
  go get github.com/DocumentDrivenDX/truss/hosts/go/...@v0.2.0
  go mod download -json github.com/DocumentDrivenDX/truss/hosts/go@v0.2.0
  go mod verify
  go build github.com/DocumentDrivenDX/truss/hosts/go/...
)
```

After `hosts/go/v0.2.0` is published and its public checksums exist on
`sum.golang.org`, follow up with a PR updating `examples/go-graph/go.mod`,
`examples/go-graph/go.sum`, and `examples/go-graph/README.md` to `v0.2.0`.

## Publication is permanent

PyPI never allows reuse of an uploaded filename, even after deletion, and the
public Go proxy and checksum database retain published module versions and
checksums permanently. Fix any post-publication defect with a new version.