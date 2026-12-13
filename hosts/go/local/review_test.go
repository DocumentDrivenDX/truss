// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build (linux && (amd64 || arm64)) || (darwin && arm64)

package local

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"github.com/DocumentDrivenDX/truss/hosts/go"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"golang.org/x/sys/unix"
)

func proofQueryFailure(t *testing.T, ctx context.Context, o Options) *Store {
	t.Helper()
	s, err := openTestStore(ctx, o)
	must(t, err)
	defer s.Close()
	conn, err := connect(ctx, s.launch, database, admin, s.pid, true)
	must(t, err)
	defer closeConn(conn)
	_, err = conn.Exec(ctx, "ALTER TABLE truss.graph_copy_state RENAME TO review_temporary")
	must(t, err)
	got, proofErr := openTestStore(ctx, o)
	_, err = conn.Exec(ctx, "ALTER TABLE truss.review_temporary RENAME TO graph_copy_state")
	must(t, err)
	if got != nil {
		must(t, got.Close())
	}
	var serverErr *pgconn.PgError
	if !errors.As(proofErr, &serverErr) || serverErr.Code != "42P01" {
		t.Errorf("expected the native proof query error, got %v", proofErr)
	}
	must(t, s.Close())
	return s
}

func TestLifecycleDeadline(t *testing.T) {
	ctx, cancel := context.WithTimeoutCause(t.Context(), 0, ErrLifecycleTimeout)
	defer cancel()
	if err := lifecycleError(ctx, ctx.Err()); err != ErrLifecycleTimeout {
		t.Fatalf("internal deadline returned %v", err)
	}
	caller, cancel := context.WithTimeout(t.Context(), 0)
	defer cancel()
	if err := lifecycleError(caller, caller.Err()); err != context.DeadlineExceeded {
		t.Fatalf("caller deadline returned %v", err)
	}
}

func TestJoinAndStopLegacySettings(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("starting PostgreSQL requires an unprivileged user")
	}
	cacheRoot, err := filepath.Abs("../../../.cache")
	must(t, err)
	must(t, os.MkdirAll(cacheRoot, 0700))
	cacheRoot, err = filepath.EvalSymlinks(cacheRoot)
	must(t, err)
	root, err := os.MkdirTemp(cacheRoot, "local-legacy-")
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
	t.Cleanup(func() { cleanTestServers(t, o.Dir, s.boot) })
	must(t, s.Write(ctx, func(tx pgx.Tx) error {
		_, err := s.Graph().Replace(ctx, tx, replacementScopes(), truss.ReplaceOptions{})
		return err
	}))
	must(t, s.Close())

	startLegacy := func() launchRecord {
		t.Helper()
		lock, err := serverLock(ctx, s.gen, s.rec)
		must(t, err)
		must(t, clearLaunch(s.gen, s.boot))
		id := nonce()
		l := launchRecord{
			Version: 2, Nonce: id, Boot: s.boot, Dir: s.gen.path,
			Program: s.launch.Program, DataID: s.launch.DataID, ProgramID: s.launch.ProgramID,
		}
		run := filepath.Join(s.gen.path, "runs", id)
		must(t, os.MkdirAll(run, 0700))
		must(t, os.WriteFile(filepath.Join(run, "pg_service.conf"), []byte("[truss_local]\n"), 0600))
		log, err := openRegular(filepath.Join(run, "server.log"), unix.O_CREAT|unix.O_EXCL|unix.O_WRONLY)
		must(t, err)
		defer log.Close()
		must(t, record(filepath.Join(s.gen.path, "launch.json"), &l))
		must(t, os.Mkdir(l.socket(), 0700))
		p, err := startChild(l.Program, []string{
			"-D", l.data(), "-p", "5432", "-k", l.socket(),
			"-c", "listen_addresses=", "-c", "unix_socket_permissions=0700",
			"-c", "hba_file=" + filepath.Join(l.data(), "pg_hba.conf"), "-c", "ident_file=" + filepath.Join(l.data(), "pg_ident.conf"),
			"-c", "TimeZone=UTC", "-c", "fsync=on", "-c", "full_page_writes=on", "-c", "synchronous_commit=on",
			"-c", "shared_buffers=128MB", "-c", "io_method=worker",
		}, lock, log)
		if err != nil {
			lock.Close()
			removeSocket(l)
			t.Fatal(err)
		}
		lock.Close()
		proof, err := waitReady(ctx, l, s.boot, p)
		must(t, err)
		proof.close()
		return l
	}

	// Open must join a live 0.1.0 server (128MB shared_buffers, worker io_method)
	// and see its committed data rather than replacing the generation.
	l := startLegacy()
	joined, err := openTestStore(ctx, o)
	must(t, err)
	defer joined.Close()
	if joined.gen != s.gen || joined.launch != l {
		t.Fatalf("Open replaced legacy server %v/%v with %v/%v", s.gen, l, joined.gen, joined.launch)
	}
	all, err := generations(o.Dir)
	must(t, err)
	if len(all) != 1 {
		t.Fatalf("expected 1 generation after joining legacy server, got %d", len(all))
	}
	must(t, joined.Read(ctx, func(tx pgx.Tx) error {
		var legacy bool
		if err := tx.QueryRow(ctx, `SELECT pg_size_bytes(current_setting('shared_buffers')) = 134217728
			AND current_setting('io_method') = 'worker'`).Scan(&legacy); err != nil {
			return err
		}
		if !legacy {
			return errors.New("joined server did not keep its 0.1.0 settings")
		}
		nodes := 0
		if _, err := joined.Graph().Changes(ctx, tx, "", func(ch truss.Change) error {
			if ch.Node != nil {
				nodes++
			}
			return nil
		}); err != nil {
			return err
		}
		if nodes != 1 {
			return errors.New("joined legacy server did not expose committed data")
		}
		return nil
	}))
	must(t, joined.Close())
	lock, err := serverLock(ctx, s.gen, s.rec)
	must(t, err)
	lock.Close()

	// Stop must also shut down an idle 0.1.0 server.
	startLegacy()
	must(t, Stop(ctx, o.Dir))
	lock, err = serverLock(ctx, s.gen, s.rec)
	must(t, err)
	lock.Close()
}
