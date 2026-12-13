// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build (linux && (amd64 || arm64)) || (darwin && arm64)

package local

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/DocumentDrivenDX/pgserver/go"
	"github.com/DocumentDrivenDX/truss/hosts/go"
	"github.com/DocumentDrivenDX/truss/hosts/go/internal/localinstall"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"golang.org/x/sys/unix"
)

type digests struct{ Release, Bundle, Archive string }

type installed struct {
	System, Installation, Release, ReleaseHash, Registration, Report string
	Revision                                                         int
}

type storeRecord struct {
	Version     int
	Path, Key   string
	Number      uint64
	Digests     digests
	Use, Server fileID
	Installed   installed
}

type Store struct {
	graph  *truss.Graph
	gen    generation
	rec    storeRecord
	launch launchRecord
	boot   string
	pid    int
	use    *os.File
	pool   *pgxpool.Pool

	mu       sync.Mutex
	active   sync.WaitGroup
	closed   bool
	done     chan struct{}
	closeErr error
}

func prerequisites(path string) (string, error) {
	return checkPrerequisites(path, os.Geteuid(), bootID)
}

func checkPrerequisites(path string, uid int, bootIdentity func() (string, error)) (string, error) {
	if uid == 0 {
		return "", refuse("root", path)
	}
	boot, err := bootIdentity()
	if err != nil || boot == "" {
		return "", fmt.Errorf("%w: kernel process proof unavailable: %v", refuse("platform", path), err)
	}
	return boot, nil
}

// Open creates or restarts the private server, keeping graph positions across a proved clean restart.
func Open(ctx context.Context, o Options) (_ *Store, err error) {
	boot, err := prerequisites(o.Dir)
	if err != nil {
		return nil, err
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	defer func() {
		if err != nil && ctx.Err() != nil {
			err = ctx.Err()
		}
	}()
	if o.Cache == "" {
		o.Cache, err = os.UserCacheDir()
		if err != nil {
			return nil, err
		}
		o.Cache = filepath.Join(o.Cache, "truss")
	}
	// Bind checks the Catalog before touching either root.
	binding, err := localinstall.Bind(o.Catalog, o.Cache)
	if err != nil {
		return nil, err
	}
	dir, err := rootDir(o.Dir, true)
	if err != nil {
		return nil, err
	}
	cache, err := rootDir(o.Cache, true)
	if err != nil {
		return nil, err
	}
	if dir == cache {
		return nil, errors.New("truss local: Dir and Cache must be distinct")
	}
	if err := privateDir(filepath.Join(cache, "weft"), true); err != nil {
		return nil, err
	}
	binding, err = localinstall.Bind(o.Catalog, cache)
	if err != nil {
		return nil, err
	}
	key, hashes, err := storeKey(binding)
	if err != nil {
		return nil, err
	}
	start, err := takeLock(ctx, filepath.Join(dir, "start.lock"), fileID{}, true, true)
	if err != nil {
		return nil, err
	}
	defer start.Close()
	checkpoint("start lock")
	all, err := generations(dir)
	if err != nil {
		return nil, err
	}
	var g generation
	var rec storeRecord
	var highest uint64
	for _, candidate := range all {
		if candidate.number == 0 {
			return nil, refuse("unclear_state", candidate.path)
		}
		highest = max(highest, candidate.number)
		if candidate.temp {
			discard(ctx, candidate, boot, nil)
			continue
		}
		if candidate.key == key && candidate.number > g.number {
			if r, err := loadStore(candidate); err == nil && r.Digests == hashes {
				g, rec = candidate, r
			}
		}
	}
	var abandoned string
	var firstExit *startupExit
	if g.number != 0 {
		s, err := openGeneration(ctx, g, rec, boot, cache, "", binding)
		if err == nil {
			retain(ctx, dir, boot, key, "")
			return s, nil
		}
		if errors.As(err, &firstExit) && exitReleasedLock(ctx, g, rec, err) {
			s, err = openGeneration(ctx, g, rec, boot, cache, "", binding)
			if err == nil {
				retain(ctx, dir, boot, key, "")
				return s, nil
			}
			if !exitReleasedLock(ctx, g, rec, err) {
				return nil, err
			}
		} else {
			var refusal *RefusedError
			if ctx.Err() != nil || !errors.As(err, &refusal) || refusal.Reason != "unclear_state" {
				return nil, err
			}
			if err := checkReplacement(ctx, dir, g, rec); err != nil {
				return nil, err
			}
		}
		abandoned = g.path
	}
	// If even a fresh installation fails, keep the diagnostic of the first
	// startup. Its log belongs to the generation we are leaving in place.
	defer func() {
		if err != nil && firstExit != nil {
			err = firstExit
		}
	}()
	if highest == ^uint64(0) {
		return nil, refuse("unclear_state", dir)
	}
	server, archiveLock, err := unpack(ctx, cache)
	if err != nil {
		return nil, err
	}
	defer archiveLock.Close()
	g = generation{key: key, number: highest + 1, path: filepath.Join(dir, fmt.Sprintf("%s.%d", key, highest+1))}
	rec, err = build(ctx, g, boot, server, hashes, binding)
	if err != nil {
		return nil, err
	}
	s, err := openGeneration(ctx, g, rec, boot, cache, server, binding)
	if err != nil {
		cleanup, cancel := context.WithTimeout(context.Background(), lifecycleTimeout)
		defer cancel()
		discard(cleanup, g, boot, &rec)
		return nil, err
	}
	retain(ctx, dir, boot, key, abandoned)
	return s, nil
}

func exitReleasedLock(ctx context.Context, g generation, r storeRecord, err error) bool {
	var exited *startupExit
	if !errors.As(err, &exited) {
		return false
	}
	lock, err := serverLock(ctx, g, r)
	if err != nil {
		return false
	}
	lock.Close()
	return true
}

func openGeneration(ctx context.Context, g generation, r storeRecord, boot, cache, server string, binding localinstall.Binding) (*Store, error) {
	use, err := takeFlock(ctx, filepath.Join(g.path, "use.lock"), r.Use, unix.LOCK_SH, false, false)
	if err != nil {
		if errors.Is(err, errLocked) {
			err = refuse("unclear_state", g.path)
		}
		return nil, err
	}
	s, err := openLaunch(ctx, g, r, boot, cache, server, binding, use)
	if err != nil {
		use.Close()
	}
	return s, err
}

func openLaunch(ctx context.Context, g generation, r storeRecord, boot, cache, server string, binding localinstall.Binding, use *os.File) (_ *Store, err error) {
	lock, live, err := findServer(ctx, g, r, boot, false)
	if err != nil {
		return nil, err
	}
	started := false
	defer func() {
		if started && err != nil {
			cleanup, cancel := context.WithTimeout(context.Background(), lifecycleTimeout)
			defer cancel()
			_ = shutdown(cleanup, g, r, boot)
		}
	}()
	var restart restartProof
	if lock != nil {
		defer lock.Close()
		if err := checkData(g); err != nil {
			return nil, err
		}
		restart = cleanRestart(g, r, boot)
		if err := clearLaunch(g, boot); err != nil {
			return nil, err
		}
		if server == "" {
			var archiveLock *os.File
			server, archiveLock, err = unpack(ctx, cache)
			if err != nil {
				return nil, err
			}
			defer archiveLock.Close()
		}
		l, p, err := spawn(g, server, boot, lock)
		if err != nil {
			return nil, err
		}
		// The start lock excluded other openers of this launch. Any existing
		// shared use locks belong to handles for older, ended launches.
		started = true
		proof, err := waitReady(ctx, l, boot, p)
		if err != nil {
			if exitReleasedLock(ctx, g, r, err) {
				l.StartupFailed = true
				_ = record(filepath.Join(g.path, "launch.json"), l)
			}
			return nil, err
		}
		live = &liveServer{launchRecord: l, serverProof: proof}
		live.served, err = verifyServing(ctx, g, r, l, proof)
		if err != nil {
			live.close()
			return nil, err
		}
	}
	defer live.close()
	l := live.launchRecord
	if !live.served {
		if err := serve(ctx, g, l, live.serverProof, binding.Reset, restart); err != nil {
			return nil, err
		}
	}
	checkpoint("use lock")
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	cfg, err := connectionConfig(l, database, graphUser, live.pid, true)
	if err != nil {
		return nil, err
	}
	cfg.MaxConns = 4
	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		return nil, err
	}
	return &Store{
		graph: truss.NewGraph(binding.Catalog.(*truss.Catalog)),
		gen:   g, rec: r, launch: l, boot: boot, pid: live.pid, use: use, pool: pool, done: make(chan struct{}),
	}, nil
}

func checkData(g generation) error {
	data := filepath.Join(g.path, "data")
	if err := privateDir(data, false); err != nil {
		return fmt.Errorf("%w: %w", refuse("unclear_state", data), err)
	}
	version := filepath.Join(data, "PG_VERSION")
	major, _, _ := strings.Cut(pgserver.Version(), ".")
	got, err := readFile(version, 64)
	if err != nil || strings.TrimSpace(string(got)) != major {
		return refuse("unclear_state", version)
	}
	return nil
}

func serve(ctx context.Context, g generation, l launchRecord, proof serverProof, reset func(context.Context, pgx.Tx) error, restart restartProof) error {
	keep, err := canKeepLiveEpoch(ctx, proof.conn, restart)
	if err != nil {
		return err
	}
	if !keep {
		reg, err := connect(ctx, l, database, registrar, proof.pid, true)
		if err != nil {
			return err
		}
		defer closeConn(reg)
		if err := pgx.BeginTxFunc(ctx, reg, pgx.TxOptions{IsoLevel: pgx.ReadCommitted}, func(tx pgx.Tx) error {
			return reset(ctx, tx)
		}); err != nil {
			return fmt.Errorf("reset graph positions: %w", err)
		}
	}
	checkpoint("epoch")
	epoch, err := readEpoch(ctx, proof.conn)
	if err != nil {
		return err
	}
	if keep && epoch != restart.epoch {
		return refuse("unclear_state", g.path)
	}
	if err := record(filepath.Join(g.path, "serving.json"), servingRecord{1, l.Nonce, proof.birth, epoch}); err != nil {
		return err
	}
	checkpoint("serving")
	return nil
}

func closeConn(conn *pgx.Conn) {
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	conn.Close(ctx)
}

func storeKey(b localinstall.Binding) (string, digests, error) {
	d := digests{hex.EncodeToString(b.Release[:]), hex.EncodeToString(b.Bundle[:]), pgserver.SHA256()}
	key, err := digestKey(d)
	return key, d, err
}

func digestKey(d digests) (string, error) {
	hash := sha256.New()
	for _, encoded := range []string{d.Release, d.Bundle, d.Archive} {
		raw, err := hex.DecodeString(encoded)
		if err != nil || len(raw) != sha256.Size || hex.EncodeToString(raw) != encoded {
			return "", errors.New("truss local: invalid store digest")
		}
		hash.Write(raw)
	}
	return hex.EncodeToString(hash.Sum(nil)), nil
}

func loadStore(g generation) (storeRecord, error) {
	r, err := readStore(g)
	if err == nil && r.Path != g.finalPath() {
		err = refuse("unclear_state", filepath.Join(g.path, "store.json"))
	}
	return r, err
}

// A foreign canonical path bars selection and deletion. The remaining record
// still identifies its server lock when checking for other live generations.
func readStore(g generation) (storeRecord, error) {
	var r storeRecord
	if err := privateDir(g.path, false); err != nil {
		return r, err
	}
	path := filepath.Join(g.path, "store.json")
	if err := readRecord(path, &r); err != nil {
		return r, err
	}
	// Older records included device numbers, which can change after reboot.
	r.Use.Device, r.Server.Device = 0, 0
	key, err := digestKey(r.Digests)
	if err != nil || r.Version != 1 || key != g.key || r.Key != g.key || r.Number != g.number || g.number == 0 ||
		r.Use.Inode == 0 || r.Server.Inode == 0 || r.Use == r.Server ||
		r.Installed.System == "" || r.Installed.Installation == "" || r.Installed.Registration == "" ||
		r.Installed.Release == "" || r.Installed.ReleaseHash == "" || r.Installed.Report == "" || r.Installed.Revision < 1 {
		return r, refuse("unclear_state", path)
	}
	return r, nil
}

func readInstalled(ctx context.Context, conn *pgx.Conn) (installed, error) {
	var i installed
	err := conn.QueryRow(ctx, `SELECT (pg_catalog.pg_control_system()).system_identifier::text,
		i.installation_id::text, i.release_id, i.release_sha256, r.registration_id::text, encode(r.report_sha256, 'hex'), r.revision
		FROM truss.catalog_runtime_installation i
		JOIN truss.catalog_registration_request r ON r.installation_id = i.installation_id
		JOIN truss.schema_head h ON h.rev = r.revision
		JOIN truss.setting s ON s.key = 'key_reuse' AND s.value = '"allow"'::jsonb
		WHERE r.request_key = 'setup'`).Scan(&i.System, &i.Installation, &i.Release, &i.ReleaseHash, &i.Registration, &i.Report, &i.Revision)
	return i, err
}

func verifyInstalled(ctx context.Context, conn *pgx.Conn, rec storeRecord) error {
	got, err := readInstalled(ctx, conn)
	if err != nil && !errors.Is(err, pgx.ErrNoRows) {
		return err
	}
	if err != nil || got != rec.Installed {
		return refuse("unclear_state", rec.Path)
	}
	return nil
}

func readEpoch(ctx context.Context, conn *pgx.Conn) (string, error) {
	var epoch string
	err := conn.QueryRow(ctx, "SELECT epoch::text FROM truss.graph_copy_state WHERE singleton").Scan(&epoch)
	return epoch, err
}

func build(ctx context.Context, final generation, boot, server string, hashes digests, binding localinstall.Binding) (_ storeRecord, err error) {
	g := final.temporary()
	if err := os.Mkdir(g.path, 0700); err != nil {
		return storeRecord{}, err
	}
	defer func() {
		if err != nil {
			cleanup, cancel := context.WithTimeout(context.Background(), lifecycleTimeout)
			defer cancel()
			discard(cleanup, g, boot, nil)
		}
	}()
	use, err := takeLock(ctx, filepath.Join(g.path, "use.lock"), fileID{}, true, false)
	if err != nil {
		return storeRecord{}, err
	}
	defer use.Close()
	lock, err := takeLock(ctx, filepath.Join(g.path, "server.lock"), fileID{}, true, false)
	if err != nil {
		return storeRecord{}, err
	}
	defer lock.Close()
	useInfo, err := use.Stat()
	if err != nil {
		return storeRecord{}, err
	}
	serverInfo, err := lock.Stat()
	if err != nil {
		return storeRecord{}, err
	}
	r := storeRecord{Version: 1, Path: final.path, Key: g.key, Number: g.number,
		Digests: hashes, Use: fileID{Inode: identity(useInfo).Inode}, Server: fileID{Inode: identity(serverInfo).Inode}}
	binding.Warm()
	if err := initialize(ctx, g, server, lock); err != nil {
		return r, err
	}
	l, p, err := spawn(g, server, boot, lock)
	if err != nil {
		return r, err
	}
	proof, err := waitReady(ctx, l, boot, p)
	if err != nil {
		return r, err
	}
	_, err = proof.conn.Exec(ctx, "CREATE DATABASE "+database)
	proof.close()
	if err != nil {
		return r, err
	}
	conn, err := connect(ctx, l, database, admin, p.pid, true)
	if err != nil {
		return r, err
	}
	defer closeConn(conn)
	if err := pgx.BeginTxFunc(ctx, conn, pgx.TxOptions{IsoLevel: pgx.ReadCommitted}, func(tx pgx.Tx) error {
		checkpoint("install")
		if err := binding.Install(ctx, tx); err != nil {
			return err
		}
		checkpoint("installed")
		return nil
	}); err != nil {
		return r, fmt.Errorf("install private store: %w", err)
	}
	r.Installed, err = readInstalled(ctx, conn)
	if err != nil {
		return r, err
	}
	closeConn(conn)
	if err := shutdown(ctx, g, r, boot); err != nil {
		return r, err
	}
	lock, err = takeLock(ctx, filepath.Join(g.path, "server.lock"), r.Server, false, false)
	if err != nil {
		return r, err
	}
	defer lock.Close()
	if err := clearLaunch(g, boot); err != nil {
		return r, err
	}
	if err := runInitdb(ctx, g, server, lock, "sync data", "--sync-only"); err != nil {
		return r, err
	}
	if err := record(filepath.Join(g.path, "store.json"), r); err != nil {
		return r, err
	}
	if err := publish(g.path, final.path); err != nil {
		return r, err
	}
	checkpoint("published")
	return r, nil
}

func (s *Store) Graph() *truss.Graph { return s.graph }

func (s *Store) Read(ctx context.Context, f func(pgx.Tx) error) error {
	return s.transaction(ctx, pgx.ReadOnly, f)
}

func (s *Store) Write(ctx context.Context, f func(pgx.Tx) error) error {
	return s.transaction(ctx, pgx.ReadWrite, f)
}

// grownBackendBytes is between a fresh backend (about 6 MB) and one whose
// allocator kept the working set of a large read (about 70 MB). A read past
// this limit closes that connection so the next read starts a small backend.
// Writes keep their connection. An unreadable footprint keeps it too.
const grownBackendBytes = 32 << 20

func backendGrew(pid int) bool {
	size, ok := processFootprint(pid)
	return ok && size > grownBackendBytes
}

func (s *Store) transaction(ctx context.Context, mode pgx.TxAccessMode, f func(pgx.Tx) error) error {
	s.mu.Lock()
	if s.closed {
		s.mu.Unlock()
		return errors.New("truss local: store closed")
	}
	s.active.Add(1)
	s.mu.Unlock()
	defer s.active.Done()
	acquired, err := s.pool.Acquire(ctx)
	if err != nil {
		return err
	}
	recycle := false
	defer func() {
		if !recycle {
			acquired.Release()
			return
		}
		closeConn(acquired.Hijack())
	}()
	tx, err := acquired.BeginTx(ctx, pgx.TxOptions{IsoLevel: pgx.ReadCommitted, AccessMode: mode})
	if err != nil {
		return err
	}
	// Rollback runs first, then the footprint check, then release or close.
	defer func() {
		if mode == pgx.ReadOnly {
			recycle = backendGrew(int(acquired.Conn().PgConn().PID()))
		}
	}()
	defer func() {
		cleanup, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		tx.Rollback(cleanup)
	}()
	if _, err := tx.Exec(ctx, "SET LOCAL TimeZone = 'UTC'; SET LOCAL synchronous_commit = on"); err != nil {
		return err
	}
	if err := f(tx); err != nil {
		return err
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	return tx.Commit(ctx)
}

func (s *Store) Close() error {
	s.mu.Lock()
	if s.closed {
		s.mu.Unlock()
		<-s.done
		return s.closeErr
	}
	s.closed = true
	s.mu.Unlock()
	defer close(s.done)

	s.active.Wait()
	s.pool.Close()
	checkpoint("drained")
	ctx, cancel := context.WithTimeoutCause(context.Background(), lifecycleTimeout, ErrLifecycleTimeout)
	defer cancel()
	start, err := takeLock(ctx, filepath.Join(filepath.Dir(s.gen.path), "start.lock"), fileID{}, false, true)
	s.use.Close()
	if err != nil {
		s.closeErr = lifecycleError(ctx, err)
		return s.closeErr
	}
	defer start.Close()
	s.closeErr = lifecycleError(ctx, stopOne(ctx, s.gen, s.rec, s.boot))
	if errors.Is(s.closeErr, errLocked) {
		s.closeErr = nil
	}
	return s.closeErr
}
