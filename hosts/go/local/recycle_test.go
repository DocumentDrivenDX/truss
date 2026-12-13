// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build (linux && (amd64 || arm64)) || (darwin && arm64)

package local

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/jackc/pgx/v5"
)

func TestProcessFootprint(t *testing.T) {
	size, ok := processFootprint(os.Getpid())
	if !ok || size == 0 || size > 1<<40 {
		t.Fatalf("footprint of this process = %d, ok=%v", size, ok)
	}
	if _, ok := processFootprint(-1); ok {
		t.Fatal("processFootprint accepted a pid that cannot be read")
	}
}

func TestReadReleasesGrownBackend(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("starting PostgreSQL requires an unprivileged user")
	}
	cacheRoot, err := filepath.Abs("../../../.cache")
	must(t, err)
	must(t, os.MkdirAll(cacheRoot, 0700))
	cacheRoot, err = filepath.EvalSymlinks(cacheRoot)
	must(t, err)
	root, err := os.MkdirTemp(cacheRoot, "local-recycle-")
	must(t, err)
	t.Cleanup(func() {
		if !t.Failed() {
			must(t, os.RemoveAll(root))
		} else {
			t.Logf("test logs in %s", root)
		}
	})
	ctx := t.Context()
	catalog, err := loadTestCatalog("../../../examples/go-graph/docs.catalog")
	must(t, err)
	o := Options{
		Cache:   filepath.Join(root, "cache"),
		Dir:     filepath.Join(root, "store"),
		Catalog: catalog,
	}
	s, err := openTestStore(ctx, o)
	must(t, err)
	t.Cleanup(func() { must(t, s.Close()) })

	pidOf := func(write bool) int {
		t.Helper()
		var pid int
		call := s.Read
		if write {
			call = s.Write
		}
		must(t, call(ctx, func(tx pgx.Tx) error {
			return tx.QueryRow(ctx, "SELECT pg_backend_pid()").Scan(&pid)
		}))
		return pid
	}
	first := pidOf(false)
	if second := pidOf(false); second != first {
		t.Fatalf("small reads changed backend %d to %d", first, second)
	}
	written := pidOf(true)
	if again := pidOf(true); again != written {
		t.Fatalf("small writes changed backend %d to %d", written, again)
	}

	// Distinct 12 KB values are separate allocator blocks. They are live
	// together in the hash table, then freed when the query ends. On darwin
	// that zone stays resident. One large allocation would be returned to
	// the kernel and hide the bug.
	must(t, s.Read(ctx, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, "SET LOCAL work_mem = '256MB'"); err != nil {
			return err
		}
		var n int
		return tx.QueryRow(ctx, `SELECT count(*) FROM (
			SELECT i::text || repeat('x', 12000) AS body
			FROM generate_series(1, 4000) i
			GROUP BY body
		) held`).Scan(&n)
	}))
	after := pidOf(false)
	if after == first {
		size, ok := processFootprint(first)
		if !ok {
			t.Fatal("grown backend stayed and its footprint could not be read")
		}
		if size > grownBackendBytes {
			t.Fatalf("kept grown backend %d at %d bytes", first, size)
		}
		t.Logf("allocator returned the growth; backend %d stayed at %d bytes", first, size)
		return
	}
	if kept := pidOf(false); kept != after {
		t.Fatalf("small read after recycle changed backend %d to %d", after, kept)
	}
}
