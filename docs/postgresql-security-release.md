# PostgreSQL Security Release Runbook

Use this runbook when PostgreSQL publishes a new 18.x minor security release and
Truss updates the bundled PostgreSQL 18 runtime it ships and tests.

## Keep the admission floor separate from the bundled runtime

The [ADR-012](helix/02-design/adr/ADR-012-postgresql-server-version-admission.md)
admission floor is PostgreSQL 18.6 (`180006`, with `pgserver-pg18>=18.6.1,<19`).
It is separate from the bundled runtime version and is **not** bumped for a
PostgreSQL 18.x security release.

- Leave `180006`, `18.6`, and `18.6.1` unchanged in
  `packages/python/src/truss/_profiles/local-postgres-runtime.json`,
  `packages/python/src/truss/_catalog_runtime/runtime.sql`,
  `packages/python/src/truss/_catalog_runtime/manifest.json`, `query-abi.json`,
  and `query-temporal-abi.json`. Leaving the floor unchanged keeps PostgreSQL
  18.6+ servers admitted and avoids churning `_catalog_runtime/` and
  `release_sha256`.
- Do not pin `pgserver-pg18` to an exact point release in
  `packages/python/pyproject.toml` or edit Python or embedded SQL version
  checks. Every Python module, embedded SQL routine, and `LocalPostgres`
  already admits any PostgreSQL 18.x at or above `180006` and any
  `pgserver-pg18>=18.6.1,<19`.

## 1. Update and tag `DocumentDrivenDX/pgserver`

1. Confirm `build-versions.json` on `main` has the new PostgreSQL 18.x
   `version`, official `sha256`, `package_version`, and `release_tag`. The
   scheduled `update-postgres.yml` workflow updates pins from the official
   PostgreSQL feed every six hours and can be dispatched manually; run
   `python scripts/update-postgres.py --pending` to check pending majors.
2. Re-audit `go/licenses/THIRD-PARTY.txt` against the new PostgreSQL source so
   it names the new version, and update `THIRD_PARTY_SHA256` in
   `scripts/package-go-archive.py` on `main`.
3. Tag `main` with `pgserver-pg18-v<package_version>` (for example
   `pgserver-pg18-v18.7.0`, matching `postgres["18"].package_version` in
   `build-versions.json`) and push the tag.
4. Wait for `.github/workflows/release.yml` to succeed. It builds and tests the
   12 Python wheels (Linux x86_64/arm64 and macOS arm64, CPython 3.11–3.14),
   builds and tests the 3 Go archives (`linux_amd64`, `linux_arm64`,
   `darwin_arm64`) and their `.json` manifests, publishes `pgserver-pg18` to
   PyPI and verifies the PyPI install, and creates the GitHub Release with the
   wheels, Go archives, manifests, and `SHA256SUMS`.

## 2. Tag the Go module manually in `DocumentDrivenDX/pgserver`

Following `pgserver` `go/README.md` and Truss ADR-013 D3, generated Go archives
stay off `main` and are committed only on a detached commit pointed to by
`go/v<semver>` (for example `go/v0.1.1`).

1. From a clean `pgserver` checkout, fetch tags and check out the release tag on
   a detached HEAD (`git checkout --detach pgserver-pg18-v<package_version>`).
2. Download `SHA256SUMS`, the three `*cp311*.whl` wheels, the three `*.tar.zst`
   archives, and the three `*.json` manifests from the GitHub Release, verify
   all nine files against `SHA256SUMS`, and copy `*.tar.zst` and `*.json` into
   `go/assets/`.
3. Verify the archives and Go module:
   - `python3 scripts/test-go-archives.py "$stage" --assets go/assets` (add
     `--all` when both ELF and Mach-O inspection tools are installed)
   - `(cd go && CGO_ENABLED=0 go test -v ./...)`
   - Cross-build `go/...` with `CGO_ENABLED=0` for `linux/amd64`, `linux/arm64`,
     and `darwin/arm64`.
4. Force-add only `go/assets/*.tar.zst` and `go/assets/*.json`, confirm
   `git status --short`, commit on the detached HEAD, create annotated tag
   `go/v<semver>`, and push only `go/v<semver>`.
5. Switch back to `main` and delete untracked `go/assets/`.

## 3. Update Truss version pins

Change only the bundled runtime pins and docs, not the `180006` / `18.6.1`
admission floor:

- **Go embedded runtime**
  - `hosts/go/go.mod` (and `hosts/go/go.sum` via `go mod tidy`): bump
    `github.com/DocumentDrivenDX/pgserver/go` to `v<semver>`. Because
    `hosts/go/local` hashes `pgserver.SHA256()` into the store key, a new
    archive automatically opens a new rebuildable store generation rather than
    running `pg_upgrade` (ADR-013 D5).
  - After publishing the next Truss Go tag, update `examples/go-graph/go.mod`
    and `examples/go-graph/go.sum` to match.
- **Python wheel source (CI and local launcher)**
  - `packages/python/pyproject.toml` already allows `pgserver-pg18>=18.6.1,<19`;
    do not replace that range with an exact pin. Change `psycopg[binary]` and
    `PsycopgProfile.libpq` only if updating `psycopg` as well.
  - While CI and `scripts/truss-local` pull `pgserver-pg18` wheels from GitHub
    release assets, update `PIP_FIND_LINKS` in `.github/workflows/ci.yml`,
    `.github/workflows/hosts.yml`, `.github/workflows/nightly.yml`,
    `.github/workflows/release.yml`, and the default URL in
    `scripts/truss-local`, or drop `--find-links` / `PIP_FIND_LINKS` once
    `pgserver-pg18` installs cleanly from PyPI alone.
- **Docs naming the tested minor or wheel URL**
  - Once CI tests the new minor, update `README.md`,
    `packages/python/README.md`, `AGENTS.md`, `hosts/README.md`, `ROADMAP.md`,
    `website/content/start.md`, `website/layouts/home.html`, and
    `CHANGELOG.md`. Keep the tested minor distinct from the ADR-012 18.6+
    admission floor.

## 4. Run Truss checks

Run the native checks on your platform and let CI verify Linux:

1. TypeScript, module boundaries, and size guard:
   - `bun install --frozen-lockfile && bun run typecheck && bun test`
   - `python3 scripts/check-module-boundaries.py`
   - `python3 scripts/check-module-boundaries-controls.py`
   - `bash scripts/size-guard.sh`
2. Python build, tests, and quickstart:
   - `python -m build packages/python`
   - Install the built wheel with `[local,native,query]` (plus
     `experimental-pg8000` for CI parity) and run
     `cd packages/python/tests && pytest -n 4 -m "not slow"`. Confirm
     `test_server_profile.py` still admits `180006` and `test_local_runtime.py`
     passes with the newly installed `pgserver-pg18` minor.
   - Run `python packages/python/examples/quickstart.py /tmp/truss-demo`.
3. Go and thin hosts:
   - `python3 scripts/build-go-runtime.py && python3 scripts/build-go-runtime.py --check`
   - `python3 scripts/check-host-thinness.py`
   - `(cd hosts/go && CGO_ENABLED=0 go test -count=1 ./...)` (including `./local`
     to verify archive digest, startup, and generation rebuild)
   - Run four-CLI parity with `scripts/with-host-test-cluster.py` and
     `scripts/check-host-parity.py` (as in `.github/workflows/hosts.yml`).
4. If cutting a new Truss release, follow `AGENTS.md` (and
   [docs/release-0.1.0.md](release-0.1.0.md) for staging `hosts/go/release/` on
   a detached worktree).
