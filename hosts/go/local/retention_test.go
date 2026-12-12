// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build (linux && (amd64 || arm64)) || (darwin && arm64)

package local

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/DocumentDrivenDX/truss/hosts/go"
	"github.com/DocumentDrivenDX/truss/hosts/go/internal/localinstall"
	"github.com/jackc/pgx/v5"
	"golang.org/x/sys/unix"
)

func retention(t *testing.T, ctx context.Context, o Options, old *Store) {
	t.Helper()
	binding, err := localinstall.Bind(o.Catalog, o.Cache)
	must(t, err)
	binding.Bundle = sha256.Sum256([]byte("another catalog"))
	key, hashes, err := storeKey(binding)
	must(t, err)
	generationAt := func(n uint64) generation {
		return generation{key: key, number: n, path: filepath.Join(o.Dir, fmt.Sprintf("%s.%d", key, n))}
	}
	fixture := func(g generation) storeRecord {
		r := old.rec
		r.Digests = hashes
		return retentionFixture(t, g, r)
	}

	foreign := generationAt(14)
	fixture(foreign)
	// The store record names this path, but the launch belongs to a different data directory.
	must(t, record(filepath.Join(foreign.path, "launch.json"), &old.launch))
	busy := generationAt(3)
	r := fixture(busy)
	use, err := takeFlock(ctx, filepath.Join(busy.path, "use.lock"), r.Use, unix.LOCK_SH, false, false)
	must(t, err)
	defer use.Close()
	replaced := generationAt(11)
	fixture(replaced)
	lock := filepath.Join(replaced.path, "server.lock")
	must(t, os.Rename(lock, lock+".original"))
	must(t, os.WriteFile(lock, nil, 0600))
	link := generationAt(15)
	must(t, os.Symlink(foreign.path, link.path))
	defer os.Remove(link.path)
	wrongDir := generationAt(16)
	r = fixture(wrongDir)
	r.Path = filepath.Join(filepath.Dir(o.Dir), filepath.Base(wrongDir.path))
	must(t, record(filepath.Join(wrongDir.path, "store.json"), r))

	remove := generationAt(7)
	fixture(remove)
	newer := generationAt(8)
	fixture(newer)
	newest := generationAt(9)
	fixture(newest)
	failedOld, failedNew := generationAt(10), generationAt(12)
	for _, g := range []generation{failedOld, failedNew} {
		fixture(g)
		l := old.launch
		l.Dir, l.Nonce, l.StartupFailed = g.path, nonce(), true
		must(t, record(filepath.Join(g.path, "launch.json"), l))
	}
	protected := []generation{foreign, busy, replaced, link, wrongDir, newer, newest, failedNew}
	before := make([]map[string]fileState, len(protected))
	for i, g := range protected {
		before[i] = retentionState(t, g.path)
	}
	s, err := openTestStore(ctx, o)
	must(t, err)
	defer s.Close()
	for i, g := range protected {
		if got := retentionState(t, g.path); !reflect.DeepEqual(got, before[i]) {
			t.Errorf("retention touched protected generation %s", g.path)
		}
	}
	for _, g := range []generation{remove, failedOld} {
		if _, err := os.Lstat(g.path); !os.IsNotExist(err) {
			t.Errorf("retention did not retire eligible old generation %s", g.path)
		}
	}
	must(t, s.Close())
}

func retentionFixture(t *testing.T, g generation, r storeRecord) storeRecord {
	t.Helper()
	must(t, os.Mkdir(g.path, 0700))
	must(t, os.Mkdir(filepath.Join(g.path, "data"), 0700))
	must(t, os.WriteFile(filepath.Join(g.path, "data", "PG_VERSION"), []byte("18\n"), 0600))
	must(t, os.WriteFile(filepath.Join(g.path, "data", "marker"), []byte("fixture"), 0600))
	r.Path, r.Key, r.Number = g.finalPath(), g.key, g.number
	for name, id := range map[string]*fileID{"use.lock": &r.Use, "server.lock": &r.Server} {
		path := filepath.Join(g.path, name)
		must(t, os.WriteFile(path, nil, 0600))
		st, err := os.Lstat(path)
		must(t, err)
		*id = identity(st)
	}
	must(t, record(filepath.Join(g.path, "store.json"), r))
	return r
}

type fileState struct {
	id       fileID
	modified int64
	mode     os.FileMode
	content  string
}

func retentionState(t *testing.T, root string) map[string]fileState {
	t.Helper()
	result := map[string]fileState{}
	must(t, filepath.WalkDir(root, func(path string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		st, err := d.Info()
		if err != nil {
			return err
		}
		state := fileState{identity(st), st.ModTime().UnixNano(), st.Mode(), ""}
		switch {
		case st.Mode().IsRegular():
			raw, err := os.ReadFile(path)
			if err != nil {
				return err
			}
			state.content = string(raw)
		case st.Mode()&os.ModeSymlink != 0:
			state.content, err = os.Readlink(path)
			if err != nil {
				return err
			}
		}
		result[path] = state
		return nil
	}))
	return result
}

func replacement(t *testing.T, ctx context.Context, o Options, root, bundle string) {
	t.Helper()
	old, err := openTestStore(ctx, o)
	must(t, err)
	defer old.Close()

	// Each build input contributes to generation identity independently.
	for _, change := range []struct {
		name string
		set  func(*digests)
	}{
		{"release", func(d *digests) { d.Release = zeroDigest }},
		{"catalog", func(d *digests) { d.Bundle = zeroDigest }},
		{"archive", func(d *digests) { d.Archive = zeroDigest }},
	} {
		d := old.rec.Digests
		change.set(&d)
		key, err := digestKey(d)
		must(t, err)
		if key == old.gen.key {
			t.Errorf("%s did not change the store key", change.name)
		}
	}

	path := prepareRevision(t, ctx, root, "r2")
	o.Catalog, err = loadTestCatalog(path)
	must(t, err)
	next, err := openTestStore(ctx, o)
	must(t, err)
	defer next.Close()
	if next.gen.number <= old.gen.number || next.gen.key == old.gen.key || next.launch.socket() == old.launch.socket() {
		t.Fatal("catalog change reused the old generation")
	}
	ignore := func(truss.Change) error { return nil }
	must(t, old.Read(ctx, func(tx pgx.Tx) error {
		_, err := old.Graph().Changes(ctx, tx, "", ignore)
		return err
	}))
	if err := next.Read(ctx, func(tx pgx.Tx) error {
		_, err := next.Graph().Changes(ctx, tx, "", ignore)
		return err
	}); !errors.Is(err, truss.ErrNotReady) {
		t.Fatalf("new store Changes returned %v", err)
	}
	must(t, next.Write(ctx, func(tx pgx.Tx) error {
		_, err := next.Graph().Replace(ctx, tx, replacementScopes(), truss.ReplaceOptions{})
		return err
	}))
	must(t, next.Read(ctx, func(tx pgx.Tx) error {
		_, err := next.Graph().Changes(ctx, tx, "", ignore)
		return err
	}))
	t.Run("unproved idle server", func(t *testing.T) {
		p := client(t, ctx, o, bundle, nil)
		p.send(t, "open")
		p.expect(t, "open ")
		must(t, old.Close())
		must(t, p.cmd.Process.Kill())
		_ = p.cmd.Wait()

		socket := old.launch.socket()
		socketFile := filepath.Join(socket, ".s.PGSQL.5432")
		moved := socketFile + ".hidden"
		must(t, os.Rename(socketFile, moved))
		defer func() { must(t, os.Rename(moved, socketFile)) }()
		wait, cancel := context.WithTimeout(ctx, 5*time.Second)
		defer cancel()
		joined, err := Open(wait, o)
		must(t, err)
		defer joined.Close()
		must(t, wait.Err())
		if lock, err := serverLock(ctx, old.gen, old.rec); !errors.Is(err, errLocked) {
			if lock != nil {
				lock.Close()
			}
			t.Fatalf("unproved server lost its lock: %v", err)
		}
	})
	// Stop visits the now-provable older server even while next is in use and
	// the retention fixtures in this Dir can produce unrelated refusals.
	_ = Stop(ctx, o.Dir)
	lock, err := serverLock(ctx, old.gen, old.rec)
	must(t, err)
	lock.Close()
	must(t, next.Close())
	must(t, old.Close())

	wal := filepath.Join(next.gen.path, "data", "pg_wal")
	files, err := os.ReadDir(wal)
	must(t, err)
	for _, f := range files {
		if len(f.Name()) == 24 && f.Type().IsRegular() {
			must(t, os.Truncate(filepath.Join(wal, f.Name()), 0))
		}
	}
	t.Run("preserve first startup error", func(t *testing.T) {
		var first string
		before, err := generations(o.Dir)
		must(t, err)
		oldCheckpoint := checkpoint
		defer func() { checkpoint = oldCheckpoint }()
		checkpoint = func(point string) {
			switch point {
			case "final launch":
				if first == "" {
					l, err := loadLaunch(next.gen)
					must(t, err)
					first = filepath.Join(l.Dir, "runs", l.Nonce, "server.log")
				}
			case "bootstrap launch":
				all, err := generations(o.Dir)
				must(t, err)
				for _, g := range all {
					if g.temp && g.key == next.gen.key {
						path := filepath.Join(g.path, "data", "postgresql.auto.conf")
						must(t, os.WriteFile(path, []byte("invalid_review_fixture_setting = on\n"), 0600))
					}
				}
			}
		}
		got, err := openTestStore(ctx, o)
		if got != nil {
			must(t, got.Close())
		}
		if first == "" || err == nil || !strings.Contains(err.Error(), first) {
			t.Fatalf("expected first startup log %q, got %v", first, err)
		}
		after, err := generations(o.Dir)
		must(t, err)
		if !reflect.DeepEqual(after, before) {
			t.Fatal("the failed replacement left a new generation")
		}
	})
	before, err := os.ReadDir(filepath.Join(next.gen.path, "runs"))
	must(t, err)
	rebuilt, err := openTestStore(ctx, o)
	must(t, err)
	defer rebuilt.Close()
	after, err := os.ReadDir(filepath.Join(next.gen.path, "runs"))
	must(t, err)
	if rebuilt.gen.key != next.gen.key || rebuilt.gen.number <= next.gen.number || len(after)-len(before) != 2 {
		t.Fatalf("damaged cluster did not get one retry and a replacement: %v, attempts=%d", rebuilt.gen, len(after)-len(before))
	}
	must(t, rebuilt.Close())

}

const zeroDigest = "0000000000000000000000000000000000000000000000000000000000000000"

func replacementScopes() []truss.Scope {
	return []truss.Scope{{Name: "project", Nodes: []truss.Node{{
		Ref: truss.Ref{
			Type: truss.NodeType{DocumentID: "docs", ModuleID: "docs", RecordID: "Document"},
			Key:  []truss.Value{truss.String("project"), truss.String("document")},
		},
	}}}}
}
