# Publishing Truss 0.1.0

Wait for release approval and green checks on the merged release PR. Use the
commit on `main` that contains that PR for both releases. Keep a record of the
commit and the digests. Review the [platform and performance results](helix/02-design/adr/ADR-013-embedded-go-library.md#release-checks)
before tagging.
Confirm the separate macOS process-identity check during cache repair called
for by the ADR. The macOS browser trial alone does not cover that fault.

## 1. Prepare and compare the Go release tree

From a clean checkout of the approved main commit, run:

```sh
release=$(git rev-parse HEAD)
test "$(python3 -c 'import tomllib; print(tomllib.load(open("packages/python/pyproject.toml","rb"))["project"]["version"])')" = 0.1.0
python3 scripts/changelog_section.py 0.1.0 >/dev/null
git fetch origin main --tags
git merge-base --is-ancestor "$release" origin/main
git worktree add --detach .cache/go-0.1.0 "$release"
(
  cd .cache/go-0.1.0
  python3 scripts/build-go-runtime.py
  python3 scripts/build-go-runtime.py --check
  git add -f -- hosts/go/release/
  git diff --cached --name-only
  git commit -m 'Stage the Truss 0.1.0 Go runtime'
  git diff-tree --no-commit-id --name-status -r HEAD
  git diff --name-status hosts/go/v0.1.0-rc.1 HEAD -- hosts/go
)
```

The release-only commit must add only `hosts/go/release/`. The only expected
difference under `hosts/go` from rc.1 is `local/local_test.go`. The test now
resolves a symlinked cache path before inspecting it. The Go product code,
dependency pins, and every embedded catalog file match rc.1 byte for byte.
Keep the generated release tree off main. If the comparison finds a product
or runtime change, stop and qualify the changed module on the supported
platforms before publishing.

The Python package version is already `0.1.0`. It is independent of the
catalog release ID (`truss-catalog-runtime/0.76-candidate`) and of the
historical baseline metadata. The catalog manifest SHA-256, which also
identifies the current migration baseline, changed from
`a6fd2a6359cadb03c6e11aaa0aad83aac832b7e17c066f134886d3cd5ea248b5`
in 0.0.58 to
`18a19dafbf622edebdebf82ee7a106c52c52a5bd1b26b159d854d3ff12e37f1d`.
The change comes from installed SQL and its pins, including the ordered
installation manifest, rather than from the distribution version. There
is no migration edge from 0.0.58. Install 0.1.0 in a fresh database,
register the catalog and reload from the source before switching clients.
Use new feed and copy positions after the rebuild.

## 2. Publish and verify Python

After approval, tag the main release commit and push only that tag:

```sh
git tag -a v0.1.0 "$release" -m 'Truss 0.1.0'
git push origin refs/tags/v0.1.0
```

The `v*` tag triggers `release.yml`. It runs the CI jobs, checks the tag
against `pyproject.toml` and the changelog, builds and attests the wheel and
source distribution, and smoke-tests the wheel on Python 3.11 and 3.13.
The `publish` job uploads both distributions through PyPI Trusted Publishing.
Once that succeeds, `github-release` creates the GitHub Release with the same
artifacts, `SHA256SUMS`, and the changelog notes. A manual dry run only tests
and builds.

PyPI shows one project, [`umf-truss`](https://pypi.org/project/umf-truss/), at
version `0.1.0`. It shows the files `umf_truss-0.1.0-py3-none-any.whl` and
`umf_truss-0.1.0.tar.gz`. The import name is `truss`. The retired
`truss-toolkit` project receives no upload.

Verify both PyPI files against the GitHub Release hashes, then install
from PyPI in a fresh virtual environment and run the tagged quickstart:

```sh
mkdir -p .cache/verify-truss-0.1.0
verify=$(cd .cache/verify-truss-0.1.0 && pwd)
gh release download v0.1.0 --repo DocumentDrivenDX/truss --dir "$verify"
(cd "$verify" && sha256sum -c SHA256SUMS)
python3 - "$verify" <<'PY'
from hashlib import sha256
import json
from pathlib import Path
import sys
from urllib.request import urlopen

artifacts = Path(sys.argv[1])
with urlopen("https://pypi.org/pypi/umf-truss/0.1.0/json") as response:
    release = json.load(response)
files = {item["filename"]: item["digests"]["sha256"] for item in release["urls"]}
for name in ("umf_truss-0.1.0-py3-none-any.whl", "umf_truss-0.1.0.tar.gz"):
    assert sha256((artifacts / name).read_bytes()).hexdigest() == files[name], name
PY
git archive v0.1.0 packages/python/examples | tar -x -C "$verify"
python3 -m venv "$verify/venv"
"$verify/venv/bin/pip" install --no-cache-dir --index-url https://pypi.org/simple \
  --find-links https://github.com/DocumentDrivenDX/pgserver/releases/expanded_assets/pg18.6-pgv0.8.6-r2 \
  'umf-truss[local,native,query]==0.1.0'
(cd "$verify" && venv/bin/python packages/python/examples/quickstart.py ./demo)
```

Expect catalog acceptance, a committed mutation and feed acknowledgement,
and a relationship query result. For more detail, see
[PyPI's publishing documentation](https://docs.pypi.org/publishing/troubleshooting/).

## 3. Publish and verify Go

After the Python checks and with Go publication approved, tag the detached
release-only commit and push only the nested tag:

```sh
go_release=$(git -C .cache/go-0.1.0 rev-parse HEAD)
git -C .cache/go-0.1.0 diff-tree --no-commit-id --name-status -r "$go_release"
python3 .cache/go-0.1.0/scripts/build-go-runtime.py --check
git tag -a hosts/go/v0.1.0 "$go_release" -m 'Truss Go 0.1.0'
git push origin refs/tags/hosts/go/v0.1.0
```

The nested tag is discovered by Go for the module
`github.com/DocumentDrivenDX/truss/hosts/go`. It triggers no repository
publishing job and puts nothing on PyPI. Verify from a fresh consumer outside
the worktree:

```sh
mkdir -p "$verify/go-consumer"
(
  cd "$verify/go-consumer"
  export GOWORK=off GOPROXY=https://proxy.golang.org GOSUMDB=sum.golang.org
  export GOPRIVATE= GONOPROXY= GONOSUMDB=
  export GOMODCACHE="$PWD/modcache" CGO_ENABLED=0
  go mod init release-check
  go get github.com/DocumentDrivenDX/truss/hosts/go/...@v0.1.0
  go mod download -json github.com/DocumentDrivenDX/truss/hosts/go@v0.1.0
  go mod verify
  go build github.com/DocumentDrivenDX/truss/hosts/go/...
)
```

Record the module and go.mod sums. Copy `examples/go-graph` to a scratch
directory, update its requirement to `v0.1.0` with `go get` in the same
environment, and follow the [example README](../examples/go-graph/README.md)
to build and run the graph and browser checks with the published module.
The checked-in example can move to the stable version after those
checks, when its public checksums exist.

## Publication is permanent

PyPI never allows reuse of an uploaded filename, even after deletion.
If an artifact is bad, yank the affected release if appropriate and
publish a new version. The public Go proxy and checksum database retain
the content and fingerprints associated with the module version. Fix a
bad Go release with a new tag at a new version. Moving or deleting a Git
tag cannot recall packages or copies already fetched.
[PyPI filename policy](https://docs.pypi.org/publishing/troubleshooting/#why-am-i-getting-a-filename-or-contents-already-exists-or-filename-has-been-previously-used-error)
and [Go module publishing](https://go.dev/doc/modules/publishing).
