// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build (linux && (amd64 || arm64)) || (darwin && arm64)

package local

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
	"testing"
	"time"

	"github.com/DocumentDrivenDX/pgserver/go"
	"github.com/DocumentDrivenDX/truss/hosts/go"
	"github.com/DocumentDrivenDX/truss/hosts/go/internal/localinstall"
	"github.com/jackc/pgx/v5"
	"golang.org/x/sys/unix"
)

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func wantRefusal(t *testing.T, reason string, err error) {
	t.Helper()
	var r *RefusedError
	if !errors.As(err, &r) || r.Reason != reason || r.Path == "" {
		t.Fatalf("want refusal %s, got %v", reason, err)
	}
}

func TestOpenRequiresCatalog(t *testing.T) {
	_, err := Open(t.Context(), Options{Dir: t.TempDir()})
	if err == nil {
		t.Fatal("Open accepted a missing catalog")
	}
}

func TestEmbeddedArchive(t *testing.T) {
	raw := pgserver.Archive()
	if got := fmt.Sprintf("%x", sha256.Sum256(raw)); got != pgserver.SHA256() {
		t.Fatalf("archive digest %s differs from its manifest", got)
	}
	inventory, err := scanArchive(t.Context(), raw, "")
	must(t, err)
	for _, name := range []string{"bin/initdb", "bin/postgres"} {
		if inventory.Files[name].Mode != 0700 {
			t.Fatalf("%s is missing or has an unexpected mode", name)
		}
	}
}

const testStartupTimeout = 2 * time.Minute

func openTestStore(ctx context.Context, o Options) (*Store, error) {
	ctx, cancel := context.WithTimeout(ctx, testStartupTimeout)
	defer cancel()
	return Open(ctx, o)
}

func TestLocal(t *testing.T) {
	if os.Geteuid() == 0 {
		_, err := Open(t.Context(), Options{Dir: "unused"})
		wantRefusal(t, "root", err)
		t.Skip("starting PostgreSQL requires an unprivileged user")
	}
	// The cluster, bundle, caches and Go tool outputs stay off /tmp.
	cacheRoot, err := filepath.Abs("../../../.cache")
	must(t, err)
	must(t, os.MkdirAll(cacheRoot, 0700))
	cacheRoot, err = filepath.EvalSymlinks(cacheRoot)
	must(t, err)
	root, err := os.MkdirTemp(cacheRoot, "local-test-")
	must(t, err)
	t.Cleanup(func() {
		if !t.Failed() {
			must(t, os.RemoveAll(root))
		} else {
			t.Logf("test logs in %s", root)
		}
	})
	ctx := t.Context()
	o := Options{Cache: filepath.Join(root, "cache")}
	bundle := prepareBundle(t, ctx, root)
	o.Catalog, err = loadTestCatalog(bundle)
	must(t, err)
	boot, err := prerequisites(root)
	must(t, err)
	for key, value := range map[string]string{
		"PGHOST": "invalid.invalid", "PGPORT": "broken", "PGOPTIONS": "-c timezone=bad",
		"PGTZ": "bad", "PGSERVICE": "missing", "PGSERVICEFILE": "/missing",
		"PGSSLMODE": "invalid", "PGSSLNEGOTIATION": "invalid", "PGCONNECT_TIMEOUT": "bad",
		"PGTARGETSESSIONATTRS": "bad",
	} {
		t.Setenv(key, value)
	}

	t.Run("refusals", func(t *testing.T) {
		noProof := func() (string, error) { return "", errors.New("kernel proof unavailable") }
		_, err := checkPrerequisites(root, 0, noProof)
		wantRefusal(t, "root", err)
		_, err = checkPrerequisites(root, 1, noProof)
		wantRefusal(t, "platform", err)
		bad := o
		bad.Dir = filepath.Join(root, "public")
		must(t, os.Mkdir(bad.Dir, 0755))
		_, err = Open(ctx, bad)
		wantRefusal(t, "owner", err)
		bad.Dir = filepath.Join(root, "link")
		must(t, os.Symlink(root, bad.Dir))
		_, err = Open(ctx, bad)
		wantRefusal(t, "owner", err)
		bad.Dir, bad.Cache = filepath.Join(root, "empty"), filepath.Join(root, "public")
		_, err = Open(ctx, bad)
		wantRefusal(t, "owner", err)
		// procfs has no safe store semantics even when the mount is local.
		if _, err := os.Stat("/proc"); err == nil {
			wantRefusal(t, "storage", localStorage("/proc"))
		}
		bad.Cache = o.Cache
		lock, err := takeLock(ctx, filepath.Join(bad.Dir, "start.lock"), fileID{}, true, false)
		must(t, err)
		defer lock.Close()
		wait, cancel := context.WithTimeout(ctx, 30*time.Millisecond)
		defer cancel()
		_, err = Open(wait, bad)
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("waiting for start lock returned %v", err)
		}
	})

	o.Dir = filepath.Join(root, "main")
	t.Run("simultaneous", func(t *testing.T) { simultaneous(t, ctx, o, bundle, boot) })
	t.Cleanup(func() { cleanTestServers(t, o.Dir, boot) })
	start := time.Now()
	s, err := openTestStore(ctx, o)
	must(t, err)
	t.Logf("start after both clients closed: %s", time.Since(start))
	defer s.Close()
	if lock, err := serverLock(ctx, s.gen, s.rec); !errors.Is(err, errLocked) {
		if lock != nil {
			lock.Close()
		}
		t.Fatalf("postmaster did not retain the server lock: %v", err)
	}
	wantRefusal(t, "in_use", Stop(ctx, o.Dir))
	joined, err := openTestStore(ctx, o)
	must(t, err)
	if joined.pool == s.pool || joined.launch != s.launch {
		t.Fatal("two handles for the same launch did not have separate pools")
	}
	must(t, joined.Close())
	wantRefusal(t, "in_use", Stop(ctx, o.Dir))
	t.Run("concurrent reads", func(t *testing.T) { concurrentReads(t, ctx, o, s) })
	must(t, s.Write(ctx, func(tx pgx.Tx) error {
		_, err := tx.Exec(ctx, "SET SESSION TimeZone = 'US/Eastern'; SET SESSION synchronous_commit = off")
		return err
	}))
	must(t, s.Read(ctx, func(tx pgx.Tx) error {
		var checked bool
		err := tx.QueryRow(ctx, `SELECT session_user = 'truss_local_graph'
			AND current_setting('transaction_read_only') = 'on'
			AND current_setting('transaction_isolation') = 'read committed'
			AND current_setting('TimeZone') = 'UTC' AND current_setting('fsync') = 'on'
			AND current_setting('synchronous_commit') = 'on'
			AND pg_size_bytes(current_setting('shared_buffers')) = 8388608
			AND current_setting('io_method') = 'sync'`).Scan(&checked)
		if err == nil && !checked {
			err = errors.New("read-only session settings differ from the contract")
		}
		return err
	}))
	must(t, s.Write(ctx, func(tx pgx.Tx) error {
		var mode string
		if err := tx.QueryRow(ctx, "SHOW transaction_read_only").Scan(&mode); err != nil {
			return err
		}
		if mode != "off" {
			t.Fatal("write transaction was read-only")
		}
		return nil
	}))
	rejected := errors.New("discard callback")
	write := func(tx pgx.Tx) error {
		_, err := s.Graph().Replace(ctx, tx, []truss.Scope{{Name: "project", Nodes: []truss.Node{{
			Ref: truss.Ref{
				Type: truss.NodeType{DocumentID: "docs", ModuleID: "docs", RecordID: "Document"},
				Key:  []truss.Value{truss.String("project"), truss.String("document")},
			},
		}}}}, truss.ReplaceOptions{})
		return err
	}
	if err := s.Write(ctx, func(tx pgx.Tx) error {
		if err := write(tx); err != nil {
			return err
		}
		return rejected
	}); !errors.Is(err, rejected) {
		t.Fatalf("Write returned %v", err)
	}
	ignore := func(truss.Change) error { return nil }
	if err := s.Read(ctx, func(tx pgx.Tx) error {
		_, err := s.Graph().Changes(ctx, tx, "", ignore)
		return err
	}); !errors.Is(err, truss.ErrNotReady) {
		t.Fatalf("rolled-back write produced a ready graph: %v", err)
	}
	must(t, s.Write(ctx, write))
	var position string
	must(t, s.Read(ctx, func(tx pgx.Tx) error {
		var err error
		position, err = s.Graph().Changes(ctx, tx, "", ignore)
		return err
	}))
	before := snapshot(t, ctx, s)
	must(t, s.Close())
	must(t, s.Close())
	if err := s.Read(ctx, nil); err == nil {
		t.Fatal("closed store accepted a reader")
	}
	start = time.Now()
	reopened, err := openTestStore(ctx, o)
	must(t, err)
	t.Logf("later start: %s", time.Since(start))
	after := snapshot(t, ctx, reopened)
	// Owner decision: keep the change position across a clean restart of the same store.
	if err := reopened.Read(ctx, func(tx pgx.Tx) error {
		count := 0
		_, err := reopened.Graph().Changes(ctx, tx, position, func(truss.Change) error {
			count++
			return nil
		})
		if err == nil && count != 0 {
			return fmt.Errorf("expected 0 changes right after clean restart, got %d", count)
		}
		return err
	}); err != nil {
		t.Fatalf("cleanly restarted store refused the old graph position: %v", err)
	}
	must(t, reopened.Close())
	if before.source != after.source || before.graph != after.graph || reopened.gen != s.gen {
		t.Fatalf("clean restart changed the generation, source epoch or graph epoch: %v -> %v", before, after)
	}
	if !t.Run("device renumbering", func(t *testing.T) {
		for i := uint64(1); i <= 2; i++ {
			r := s.rec
			r.Use.Device += i
			r.Server.Device += i
			must(t, record(filepath.Join(s.gen.path, "store.json"), r))
			got, err := openTestStore(ctx, o)
			must(t, err)
			defer got.Close()
			if got.gen != s.gen {
				t.Fatal("device renumbering replaced the generation")
			}
			count := 0
			must(t, got.Read(ctx, func(tx pgx.Tx) error {
				_, err := got.Graph().Changes(ctx, tx, "", func(c truss.Change) error {
					if c.Node != nil {
						count++
					}
					return nil
				})
				return err
			}))
			if count != 1 {
				t.Fatalf("device renumbering left %d nodes", count)
			}
			must(t, got.Close())
			reopened = got
		}
	}) {
		return
	}
	t.Run("empty drafts", func(t *testing.T) {
		for _, operation := range []string{"Open", "Stop"} {
			for _, lockName := range []string{"", "use.lock", "server.lock"} {
				g := s.gen.temporary()
				must(t, os.Mkdir(g.path, 0700))
				if lockName != "" {
					must(t, os.WriteFile(filepath.Join(g.path, lockName), nil, 0600))
				}
				if operation == "Open" {
					got, err := openTestStore(ctx, o)
					must(t, err)
					must(t, got.Close())
					reopened = got
				} else {
					must(t, Stop(ctx, o.Dir))
				}
				if _, err := os.Lstat(g.path); !os.IsNotExist(err) {
					t.Errorf("%s left a draft containing %q: %v", operation, lockName, err)
					must(t, os.RemoveAll(g.path))
				}
			}
		}
	})
	t.Run("proof query failure", func(t *testing.T) { reopened = proofQueryFailure(t, ctx, o) })
	replacedLock := filepath.Join(s.gen.path, "use.lock")
	must(t, os.Rename(replacedLock, replacedLock+".original"))
	must(t, os.WriteFile(replacedLock, nil, 0600))
	_, err = takeFlock(ctx, replacedLock, s.rec.Use, unix.LOCK_SH, false, false)
	wantRefusal(t, "unclear_state", err)
	must(t, os.Rename(replacedLock+".original", replacedLock))
	// An ended launch with an empty or copied PID file cannot authorize its
	// removal. Give the next legitimate start a PID with a different birth.
	l := reopened.launch
	pidFile := filepath.Join(l.data(), "postmaster.pid")
	must(t, os.WriteFile(pidFile, []byte("foreign\n"), 0600))
	server, err := serverLock(ctx, s.gen, s.rec)
	must(t, err)
	wantRefusal(t, "unclear_state", clearLaunch(s.gen, boot))
	server.Close()
	raw, err := os.ReadFile(pidFile)
	must(t, err)
	if string(raw) != "foreign\n" {
		t.Fatal("Open changed an ambiguous postmaster.pid")
	}
	must(t, os.WriteFile(pidFile, []byte(fmt.Sprintf("%d\n%s\n0\n5432\n%s\n\n", os.Getpid(), l.data(), l.socket())), 0600))

	t.Run("restart with old handle", func(t *testing.T) { restartWithOldHandle(t, ctx, o, bundle) })
	t.Run("stop several", func(t *testing.T) { stopSeveral(t, ctx, o, bundle, boot) })

	// Drafts and deletion checkpoints run next to a completed fixture so
	// recovery can exercise the real cleanup path without reinstalling it.
	crashes := []struct {
		point       string
		fresh, live bool
	}{
		{point: "start lock"},
		{point: "unpack"},
		{point: "initdb"},
		{point: "bootstrap spawn"},
		{point: "installed"},
		{point: "sync data"},
		{point: "published", fresh: true},
		{point: "final launch"},
		{point: "final spawn", live: true},
		{point: "epoch", live: true},
		{point: "serving", live: true},
		{point: "use lock", live: true},
		{point: "returned", live: true},
		{point: "drained", live: true},
		{point: "before shutdown signal", live: true},
		{point: "shutdown signalled"},
		{point: "server exited"},
		{point: "renamed for deletion"},
		{point: "deleted data"},
		{point: "unlinked use.lock"},
		{point: "unlinked server.lock"},
	}
	for n, tc := range crashes {
		t.Run(tc.point, func(t *testing.T) {
			opts := o
			if tc.fresh {
				opts.Dir = filepath.Join(root, fmt.Sprintf("crash-%d", n))
			}
			if tc.point == "unpack" {
				tree := filepath.Dir(filepath.Dir(s.launch.Program))
				must(t, os.WriteFile(filepath.Join(tree, "share/postgresql/postgres.bki"), nil, 0600))
			}
			t.Cleanup(func() { cleanTestServers(t, opts.Dir, boot) })
			killAt(t, ctx, opts, bundle, tc.point)
			var old launchRecord
			var before epochs
			if tc.live {
				old, err = loadLaunch(s.gen)
				must(t, err)
				if tc.point != "final spawn" {
					p, err := prove(ctx, old, boot, 0)
					must(t, err)
					before = queryEpochs(t, ctx, p.conn)
					p.close()
				}
				if tc.point == "serving" {
					checkProofRefusal(t, ctx, o, s.gen)
				}
			}
			if tc.point == "initdb" || tc.point == "sync data" {
				// A killed Go parent leaves initdb running under the inherited
				// server lock. Let it exit before testing draft removal.
				wait, cancel := context.WithTimeout(ctx, testStartupTimeout)
				defer cancel()
				all, err := generations(opts.Dir)
				must(t, err)
				for _, g := range all {
					if g.temp {
						f, err := takeLock(wait, filepath.Join(g.path, "server.lock"), fileID{}, false, true)
						must(t, err)
						f.Close()
					}
				}
			}
			got, err := openTestStore(ctx, opts)
			must(t, err)
			defer got.Close()
			if tc.live {
				if got.launch != old {
					t.Fatalf("started another postmaster after %s", tc.point)
				}
				if tc.point != "final spawn" {
					after := snapshot(t, ctx, got)
					if after.source != before.source || (after.graph != before.graph) != (tc.point == "epoch") {
						t.Fatalf("unexpected epochs after %s: %v -> %v", tc.point, before, after)
					}
				}
			}
			must(t, got.Close())
			if tc.point == "published" && got.gen.number != 1 {
				t.Fatalf("the published store was replaced: %s", got.gen.path)
			}
			all, err := generations(opts.Dir)
			must(t, err)
			for _, g := range all {
				if !g.temp {
					continue
				}
				t.Errorf("did not clean up unfinished store %s", g.path)
				if _, err := os.Lstat(filepath.Join(g.path, "data")); !os.IsNotExist(err) {
					t.Errorf("unfinished store still contains data: %s", g.path)
				}
			}
		})
	}
	t.Run("retention", func(t *testing.T) { retention(t, ctx, o, s) })
	t.Run("replacement", func(t *testing.T) { replacement(t, ctx, o, root, bundle) })
}

type epochs struct{ graph, source string }

func snapshot(t *testing.T, ctx context.Context, s *Store) epochs {
	t.Helper()
	conn, err := connect(ctx, s.launch, database, admin, s.pid, true)
	must(t, err)
	defer closeConn(conn)
	return queryEpochs(t, ctx, conn)
}

func queryEpochs(t *testing.T, ctx context.Context, conn *pgx.Conn) epochs {
	t.Helper()
	var e epochs
	var err error
	e.graph, err = readEpoch(ctx, conn)
	must(t, err)
	must(t, conn.QueryRow(ctx, "SELECT coalesce((SELECT source_epoch FROM truss.source_epoch_current WHERE singleton_id=1), '')").Scan(&e.source))
	return e
}

func loadTestCatalog(bundle string) (*truss.Catalog, error) {
	raw, err := os.ReadFile(bundle)
	if err != nil {
		return nil, err
	}
	return truss.OpenCatalog(raw, truss.CatalogOptions{})
}

func prepareBundle(t *testing.T, ctx context.Context, root string) string {
	return prepareRevision(t, ctx, root, "r1")
}

func prepareRevision(t *testing.T, ctx context.Context, root, revision string) string {
	t.Helper()
	raw, err := os.ReadFile("../testdata/docs.umf.json")
	must(t, err)
	raw = bytes.Replace(raw, []byte(`"vocabularies": {}`), []byte(`"vocabularies":{"truss.graph":{"version":"0.1.0"}}`), 1)
	raw = bytes.Replace(raw, []byte(`"extensions": {}},`), []byte(`"extensions":{"truss.graph":{"scope":{"module":"docs","element":"Document-project"}}}},`), 1)
	raw = bytes.Replace(raw, []byte(`"targetMultiplicity": {"min": 0, "max": "*"}`), []byte(`"targetMultiplicity": {"min": 0, "max": 1}`), 1)
	source := filepath.Join(root, "docs.json")
	bundle := filepath.Join(root, revision+".catalog")
	must(t, os.WriteFile(source, raw, 0600))
	cmd := exec.CommandContext(ctx, "python3", "../../../scripts/build-go-catalog.py", "-o", bundle, "--document", revision, source)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("prepare catalog: %v\n%s", err, out)
	}
	return bundle
}

func killAt(t *testing.T, ctx context.Context, o Options, bundle, point string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(ctx, testStartupTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestCrashHelper$")
	cmd.Env = append(os.Environ(), "TRUSS_LOCAL_CRASH="+point, "TRUSS_LOCAL_DIR="+o.Dir,
		"TRUSS_LOCAL_CACHE="+o.Cache, "TRUSS_LOCAL_BUNDLE="+bundle)
	out, err := cmd.StdoutPipe()
	must(t, err)
	cmd.Stderr = os.Stderr
	must(t, cmd.Start())
	defer cmd.Wait()
	defer cmd.Process.Kill()
	scan := bufio.NewScanner(out)
	for scan.Scan() {
		if scan.Text() == "checkpoint "+point {
			must(t, cmd.Process.Kill())
			return
		}
		t.Log(scan.Text())
	}
	t.Fatalf("helper did not reach %q: %v", point, scan.Err())
}

func TestCrashHelper(t *testing.T) {
	point := os.Getenv("TRUSS_LOCAL_CRASH")
	if point == "" {
		return
	}
	arm := func(got string) {
		if got == point {
			fmt.Println("checkpoint " + point)
			_ = syscall.Kill(os.Getpid(), syscall.SIGSTOP)
			// Delivery can stop another Go thread first. Keep this thread
			// from advancing to the next lifecycle step.
			time.Sleep(time.Hour)
		}
	}
	checkpoint = arm
	ctx := t.Context()
	o := helperOptions(t, os.Getenv("TRUSS_LOCAL_DIR"))
	switch point {
	case "initdb", "bootstrap spawn", "installed", "sync data",
		"renamed for deletion", "deleted data", "unlinked use.lock", "unlinked server.lock":
		crashDraft(t, ctx, o, point)
		t.Fatal("draft operation returned before the checkpoint")
	}

	if point == "stop visited store" {
		must(t, Stop(ctx, o.Dir))
		t.Fatal("Stop returned before the checkpoint")
	}
	s, err := openTestStore(ctx, o)
	must(t, err)
	checkpoint("returned")
	must(t, s.Close())
}

func crashDraft(t *testing.T, ctx context.Context, o Options, point string) {
	t.Helper()
	boot, err := prerequisites(o.Dir)
	must(t, err)
	start, err := takeLock(ctx, filepath.Join(o.Dir, "start.lock"), fileID{}, false, true)
	must(t, err)
	defer start.Close()
	binding, err := localinstall.Bind(o.Catalog, o.Cache)
	must(t, err)
	key, hashes, err := storeKey(binding)
	must(t, err)
	all, err := generations(o.Dir)
	must(t, err)
	if len(all) != 1 || all[0].temp {
		t.Fatalf("expected one completed fixture, got %v", all)
	}
	g := generation{key: key, number: all[0].number + 1}
	g.path = filepath.Join(o.Dir, fmt.Sprintf("%s.%d", key, g.number))
	switch point {
	case "renamed for deletion", "deleted data", "unlinked use.lock", "unlinked server.lock":
		// The deletion state machine uses only the directory and lock
		// identities once the generation is stopped.
		r, err := loadStore(all[0])
		must(t, err)
		must(t, os.Mkdir(g.path, 0700))
		must(t, os.Mkdir(filepath.Join(g.path, "data"), 0700))
		must(t, os.WriteFile(filepath.Join(g.path, "data", "marker"), nil, 0600))
		r.Path, r.Number = g.path, g.number
		for name, id := range map[string]*fileID{"use.lock": &r.Use, "server.lock": &r.Server} {
			path := filepath.Join(g.path, name)
			must(t, os.WriteFile(path, nil, 0600))
			info, err := os.Stat(path)
			must(t, err)
			*id = fileID{Inode: identity(info).Inode}
		}
		must(t, record(filepath.Join(g.path, "store.json"), r))
		discard(ctx, g, boot, &r)
	default:
		server, lock, err := unpack(ctx, o.Cache)
		must(t, err)
		defer lock.Close()
		_, err = build(ctx, g, boot, server, hashes, binding)
		must(t, err)
	}
}

func checkProofRefusal(t *testing.T, ctx context.Context, o Options, g generation) {
	t.Helper()
	path := filepath.Join(g.path, "launch.json")
	l, err := loadLaunch(g)
	must(t, err)
	defer func() { must(t, record(path, l)) }()
	other := l
	other.ProgramID.Inode++
	must(t, record(path, other))
	wantRefusal(t, "unclear_state", Stop(ctx, filepath.Dir(g.path)))

	// A second same-key generation prevents building beside this unproved
	// live launch. Exercise a held lock and then an unestablishable one.
	guard := g
	guard.number++
	guard = guard.temporary()
	must(t, os.Mkdir(guard.path, 0700))
	defer os.RemoveAll(guard.path)
	filename := filepath.Join(guard.path, "server.lock")
	lock, err := takeLock(ctx, filename, fileID{}, true, false)
	must(t, err)
	defer lock.Close()
	unexpected, err := openTestStore(ctx, o)
	if unexpected != nil {
		defer unexpected.Close()
	}
	wantRefusal(t, "unclear_state", err)
	lock.Close()
	must(t, os.Remove(filename))
	must(t, os.WriteFile(filepath.Join(guard.path, "marker"), nil, 0600))
	must(t, record(path, l))
	servingPath := filepath.Join(g.path, "serving.json")
	serving, err := loadServing(g, l)
	must(t, err)
	defer func() { must(t, record(servingPath, serving)) }()
	bad := serving
	bad.Epoch = "different"
	must(t, record(servingPath, bad))
	unexpected, err = openTestStore(ctx, o)
	must(t, record(servingPath, serving))
	if unexpected != nil {
		defer unexpected.Close()
	}
	wantRefusal(t, "unclear_state", err)
}

// Always run for fixtures with a possible live server, using the same process
// proof as normal shutdown and touching only generations in this test's root.
func cleanTestServers(t *testing.T, dir, boot string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	start, err := takeLock(ctx, filepath.Join(dir, "start.lock"), fileID{}, false, true)
	if err != nil {
		if _, statErr := os.Stat(dir); !os.IsNotExist(statErr) {
			t.Errorf("test cleanup cannot take lifecycle lock: %v", err)
		}
		return
	}
	defer start.Close()
	all, err := generations(dir)
	if err != nil {
		t.Errorf("test cleanup cannot enumerate generations: %v", err)
		return
	}
	for _, g := range all {
		r, err := cleanupRecord(g)
		if err == nil {
			err = stopOne(ctx, g, r, boot)
		}
		if err != nil {
			if _, launchErr := os.Lstat(filepath.Join(g.path, "launch.json")); !os.IsNotExist(launchErr) {
				t.Errorf("test cleanup could not stop %s: %v", g.path, err)
			}
		}
	}
}
