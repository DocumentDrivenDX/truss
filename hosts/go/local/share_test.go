// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build (linux && (amd64 || arm64)) || (darwin && arm64)

package local

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
)

type clientProcess struct {
	cmd  *exec.Cmd
	in   *os.File
	out  *os.File
	scan *bufio.Scanner
}

func concurrentReads(t *testing.T, ctx context.Context, o Options, first *Store) {
	t.Helper()
	const handles, reads = 10, 24
	stores := []*Store{first}
	for len(stores) < handles {
		s, err := openTestStore(ctx, o)
		must(t, err)
		defer s.Close()
		stores = append(stores, s)
	}
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	start := make(chan struct{})
	results := make(chan error, handles*reads)
	for _, s := range stores {
		for range reads {
			go func() {
				<-start
				results <- s.Read(ctx, func(tx pgx.Tx) error {
					_, err := tx.Exec(ctx, "SELECT pg_sleep(0.15)")
					return err
				})
			}()
		}
	}
	close(start)
	for range handles * reads {
		if err := <-results; err != nil {
			t.Error(err)
		}
	}
	for _, s := range stores {
		if got := s.pool.Stat().MaxConns(); got != 4 {
			t.Fatalf("pool allows %d connections, want 4", got)
		}
	}
}

func client(t *testing.T, ctx context.Context, o Options, bundle string, gate *os.File) *clientProcess {
	t.Helper()
	in, pipe, err := os.Pipe()
	must(t, err)
	t.Cleanup(func() { pipe.Close(); in.Close() })
	cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestClientHelper$")
	cmd.Env = append(os.Environ(), "TRUSS_LOCAL_CLIENT="+o.Dir, "TRUSS_LOCAL_CACHE="+o.Cache, "TRUSS_LOCAL_BUNDLE="+bundle)
	if gate != nil {
		cmd.Env = append(cmd.Env, "TRUSS_LOCAL_GATE=1")
		cmd.ExtraFiles = []*os.File{gate}
	}
	out, stdout, err := os.Pipe()
	must(t, err)
	t.Cleanup(func() { out.Close(); stdout.Close() })
	cmd.Stdin, cmd.Stdout, cmd.Stderr = in, stdout, os.Stderr
	must(t, cmd.Start())
	stdout.Close()
	t.Cleanup(func() { _ = cmd.Process.Kill(); _ = cmd.Wait() })
	p := &clientProcess{cmd, pipe, out, bufio.NewScanner(out)}
	p.expect(t, "ready")
	return p
}

func (p *clientProcess) send(t *testing.T, message string) {
	t.Helper()
	_, err := fmt.Fprintln(p.in, message)
	must(t, err)
}

func (p *clientProcess) expect(t *testing.T, prefix string) string {
	t.Helper()
	must(t, p.out.SetReadDeadline(time.Now().Add(testStartupTimeout)))
	for p.scan.Scan() {
		if value, ok := strings.CutPrefix(p.scan.Text(), prefix); ok {
			return value
		}
		t.Log(p.scan.Text())
	}
	t.Fatalf("client did not send %q: %v", prefix, p.scan.Err())
	return ""
}

func TestClientHelper(t *testing.T) {
	dir := os.Getenv("TRUSS_LOCAL_CLIENT")
	if dir == "" {
		return
	}
	o := helperOptions(t, dir)
	in := bufio.NewScanner(os.Stdin)
	fmt.Println("ready")
	if os.Getenv("TRUSS_LOCAL_GATE") != "" {
		gate := os.NewFile(3, "start gate")
		_, err := gate.Read(make([]byte, 1))
		gate.Close()
		if !errors.Is(err, io.EOF) {
			t.Fatalf("start gate did not close: %v", err)
		}
	}
	var s *Store
	spawned := false
	checkpoint = func(point string) { spawned = spawned || point == "final spawn" }
	for in.Scan() {
		switch in.Text() {
		case "open":
			var err error
			start := time.Now()
			s, err = openTestStore(t.Context(), o)
			must(t, err)
			defer s.Close()
			if spawned {
				fmt.Printf("startup %s\n", time.Since(start))
			}
			fmt.Printf("open %d %s %t\n", s.pid, s.launch.Nonce, spawned)
		case "read":
			must(t, s.Read(t.Context(), func(tx pgx.Tx) error {
				_, err := tx.Exec(t.Context(), "SELECT 1")
				return err
			}))
			state := snapshot(t, t.Context(), s)
			fmt.Println("epoch " + state.graph)
		case "close":
			must(t, s.Close())
			fmt.Println("closed")
			return
		}
	}
	must(t, in.Err())
}

func simultaneous(t *testing.T, ctx context.Context, o Options, bundle, boot string) {
	t.Helper()
	t.Cleanup(func() { cleanTestServers(t, o.Dir, boot) })
	gate, release, err := os.Pipe()
	must(t, err)
	defer gate.Close()
	defer release.Close()
	a, b := client(t, ctx, o, bundle, gate), client(t, ctx, o, bundle, gate)
	a.send(t, "open")
	b.send(t, "open")
	must(t, release.Close())
	first, firstSpawned := clientLaunch(t, a)
	second, secondSpawned := clientLaunch(t, b)
	if first != second || firstSpawned == secondSpawned {
		t.Fatalf("expected one postmaster: %q and %q", first, second)
	}
	if secondSpawned {
		a, b = b, a
	}
	all, err := generations(o.Dir)
	must(t, err)
	if len(all) != 1 || all[0].temp {
		t.Fatalf("expected one published store, got %v", all)
	}
	a.send(t, "read")
	epoch := a.expect(t, "epoch ")
	must(t, a.cmd.Process.Kill())
	_ = a.cmd.Wait()
	b.send(t, "read")
	if got := b.expect(t, "epoch "); got != epoch {
		t.Fatalf("killing a client changed the surviving epoch: %s -> %s", epoch, got)
	}
	// Corrupt an unused file in the running archive. A rebuilt unpack must
	// keep the original executable where the live launch recorded it.
	g := all[0]
	l, err := loadLaunch(g)
	must(t, err)
	tree := filepath.Dir(filepath.Dir(l.Program))
	must(t, os.WriteFile(filepath.Join(tree, "share/postgresql/postgres.bki"), nil, 0600))
	fresh, archiveLock, err := unpack(ctx, o.Cache)
	must(t, err)
	archiveLock.Close()
	if fresh == tree {
		t.Fatal("unpack overwrote the running program's directory")
	}
	other := o
	other.Cache = filepath.Join(filepath.Dir(o.Cache), "other-cache")

	c := client(t, ctx, other, bundle, nil)
	c.send(t, "open")
	if got, spawned := clientLaunch(t, c); got != first || spawned {
		t.Fatalf("third client did not join %q: %q", first, got)
	}
	b.send(t, "close")
	b.expect(t, "closed")
	must(t, b.cmd.Wait())
	c.send(t, "read")
	if got := c.expect(t, "epoch "); got != epoch {
		t.Fatalf("closing a client changed the surviving epoch: %s -> %s", epoch, got)
	}
	c.send(t, "close")
	c.expect(t, "closed")
	must(t, c.cmd.Wait())
	rec, err := loadStore(all[0])
	must(t, err)
	lock, err := serverLock(ctx, all[0], rec)
	must(t, err)
	lock.Close()
}

func helperOptions(t *testing.T, dir string) Options {
	t.Helper()
	c, err := loadTestCatalog(os.Getenv("TRUSS_LOCAL_BUNDLE"))
	must(t, err)
	return Options{Dir: dir, Cache: os.Getenv("TRUSS_LOCAL_CACHE"), Catalog: c}
}

func clientLaunch(t *testing.T, p *clientProcess) (string, bool) {
	t.Helper()
	line := p.expect(t, "open ")
	at := strings.LastIndexByte(line, ' ')
	if at < 0 {
		t.Fatalf("bad client launch: %q", line)
	}
	return line[:at], line[at+1:] == "true"
}

func stopSeveral(t *testing.T, ctx context.Context, o Options, bundle, boot string) {
	t.Helper()
	s, err := openTestStore(ctx, o)
	must(t, err)
	defer s.Close()
	b := client(t, ctx, o, bundle, nil)
	b.send(t, "open")
	clientLaunch(t, b)
	spare := bootstrapFixture(t, ctx, o, s.gen, boot, generation{})
	bad := filepath.Join(o.Dir, s.gen.key+"."+strings.Repeat("9", 30))
	must(t, os.Mkdir(bad, 0700))
	err = Stop(ctx, o.Dir)
	failures, ok := err.(interface{ Unwrap() []error })
	if !ok || len(failures.Unwrap()) != 2 {
		t.Fatalf("Stop did not report both blocked stores: %v", err)
	}
	wantRefusal(t, "in_use", failures.Unwrap()[0])
	wantRefusal(t, "unclear_state", failures.Unwrap()[1])
	ended, err := serverLock(ctx, spare, storeRecord{})
	must(t, err)
	ended.Close()
	must(t, os.Remove(bad))
	must(t, s.Read(ctx, func(tx pgx.Tx) error {
		_, err := tx.Exec(ctx, "SELECT 1")
		return err
	}))

	// Kill the idle Stop operator immediately after the first generation.
	// The previously selected generation must still serve its old epoch.
	epoch := snapshot(t, ctx, s)
	old := s.launch
	must(t, s.Close())
	must(t, b.cmd.Process.Kill())
	_ = b.cmd.Wait()
	bootstrapFixture(t, ctx, o, s.gen, boot, spare)
	killAt(t, ctx, o, bundle, "stop visited store")
	rejoined, err := openTestStore(ctx, o)
	must(t, err)
	defer rejoined.Close()
	if rejoined.launch != old || snapshot(t, ctx, rejoined) != epoch {
		t.Fatal("a killed Stop changed a generation it had not visited")
	}
	must(t, rejoined.Close())
}

func bootstrapFixture(t *testing.T, ctx context.Context, o Options, selected generation, boot string, g generation) generation {
	t.Helper()
	ctx, cancel := context.WithTimeout(ctx, testStartupTimeout)
	defer cancel()
	start, err := takeLock(ctx, filepath.Join(o.Dir, "start.lock"), fileID{}, false, true)
	must(t, err)
	defer start.Close()
	server, archiveLock, err := unpack(ctx, o.Cache)
	must(t, err)
	defer archiveLock.Close()
	fresh := g.path == ""
	if fresh {
		g = selected
		g.number++
		g = g.temporary()
		must(t, os.Mkdir(g.path, 0700))
	}
	use, err := takeLock(ctx, filepath.Join(g.path, "use.lock"), fileID{}, fresh, false)
	must(t, err)
	defer use.Close()
	lock, err := takeLock(ctx, filepath.Join(g.path, "server.lock"), fileID{}, fresh, false)
	must(t, err)
	defer lock.Close()
	if fresh {
		must(t, initialize(ctx, g, server, lock))
	} else {
		must(t, clearLaunch(g, boot))
	}
	l, child, err := spawn(g, server, boot, lock)
	must(t, err)
	p, err := waitReady(ctx, l, boot, child)
	must(t, err)
	p.close()
	return g
}

func restartWithOldHandle(t *testing.T, ctx context.Context, o Options, bundle string) {
	t.Helper()
	s, err := openTestStore(ctx, o)
	must(t, err)
	defer s.Close()
	before := snapshot(t, ctx, s)
	// Simulate the postmaster ending outside a client lifecycle operation.
	p, err := prove(ctx, s.launch, s.boot, s.pid)
	must(t, err)
	err = p.signal.fast()
	p.close()
	must(t, err)
	wait, cancel := context.WithTimeout(ctx, testStartupTimeout)
	defer cancel()
	lock, err := takeLock(wait, filepath.Join(s.gen.path, "server.lock"), s.rec.Server, false, true)
	must(t, err)
	lock.Close()
	b := client(t, ctx, o, bundle, nil)
	b.send(t, "open")
	_, spawned := clientLaunch(t, b)
	if !spawned {
		t.Fatal("reopen did not start an ended generation")
	}
	if err := s.Read(ctx, nil); err == nil {
		t.Fatal("an old handle connected to the new launch")
	}
	must(t, s.Close())
	// Owner decision: a clean fast shutdown (SIGINT) keeps the graph epoch on reopen.
	b.send(t, "read")
	if got := b.expect(t, "epoch "); got != before.graph {
		t.Fatalf("clean fast shutdown changed the graph epoch: %s -> %s", before.graph, got)
	}
	b.send(t, "close")
	b.expect(t, "closed")
	must(t, b.cmd.Wait())
}
