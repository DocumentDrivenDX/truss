// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build (linux && (amd64 || arm64)) || (darwin && arm64)

package local

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"time"

	"github.com/jackc/pgx/v5"
	"golang.org/x/sys/unix"
)

func loadServing(g generation, l launchRecord) (servingRecord, error) {
	var s servingRecord
	path := filepath.Join(g.path, "serving.json")
	if err := readRecord(path, &s); err != nil {
		return s, err
	}
	if s.Version != 1 || s.Nonce != l.Nonce || s.Birth == "" || s.Epoch == "" {
		return s, refuse("unclear_state", path)
	}
	return s, nil
}

func serverLock(ctx context.Context, g generation, r storeRecord) (*os.File, error) {
	return takeLock(ctx, filepath.Join(g.path, "server.lock"), r.Server, false, false)
}

type liveServer struct {
	launchRecord
	serverProof
	served bool
}

// findServer returns either the exclusive lock of an ended launch or proof
// of a ready postmaster. Open and Stop both hold the start lock while waiting.
func findServer(ctx context.Context, g generation, r storeRecord, boot string, once bool) (_ *os.File, _ *liveServer, err error) {
	wait, cancel := context.WithTimeoutCause(ctx, lifecycleTimeout, ErrLifecycleTimeout)
	defer cancel()
	defer func() { err = lifecycleError(wait, err) }()
	var l launchRecord
	for {
		lock, err := serverLock(wait, g, r)
		if !errors.Is(err, errLocked) {
			return lock, nil, err
		}
		if l.Nonce == "" {
			l, err = loadLaunch(g)
			if err != nil {
				return nil, nil, refuse("unclear_state", g.path)
			}
		}
		p, err := prove(wait, l, boot, 0)
		if err == nil {
			served, verifyErr := verifyServing(wait, g, r, l, p)
			if verifyErr == nil {
				return nil, &liveServer{l, p, served}, nil
			}
			p.signal.close()
			_ = p.conn.Close(wait)
			return nil, nil, verifyErr
		}
		if once || !errors.Is(err, errNotReady) {
			return nil, nil, err
		}
		if err := pause(wait); err != nil {
			if _, servingErr := loadServing(g, l); ctx.Err() == nil && !os.IsNotExist(servingErr) {
				err = refuse("unclear_state", g.path)
			}
			return nil, nil, err
		}
	}
}

// clearLaunch runs only with an exclusive server lock. A stale postmaster.pid
// may have outlived a crash, but an unexplained file is left undisturbed.
func clearLaunch(g generation, boot string) error {
	dataDir := filepath.Join(g.path, "data")
	if err := privateDir(dataDir, false); err != nil && !os.IsNotExist(err) {
		return refuse("unclear_state", dataDir)
	}
	launchPath := filepath.Join(g.path, "launch.json")
	servingPath := filepath.Join(g.path, "serving.json")
	pidPath := filepath.Join(g.path, "data", "postmaster.pid")
	l, err := loadLaunch(g)
	if os.IsNotExist(err) {
		for _, path := range []string{pidPath, servingPath} {
			if _, err := os.Lstat(path); !os.IsNotExist(err) {
				return refuse("unclear_state", path)
			}
		}
		return nil
	}
	if err != nil {
		return refuse("unclear_state", launchPath)
	}
	s, err := loadServing(g, l)
	if err != nil && !os.IsNotExist(err) {
		return refuse("unclear_state", servingPath)
	}
	if _, err := os.Lstat(pidPath); !os.IsNotExist(err) {
		pid, err := readPID(l)
		if err != nil {
			return refuse("unclear_state", pidPath)
		}
		if boot == l.Boot {
			data, err := os.Lstat(l.data())
			if err != nil || identity(data) != l.DataID {
				return refuse("unclear_state", l.data())
			}
			birth, err := processBirth(pid)
			switch {
			case os.IsNotExist(err):
			case err == nil && s.Birth != "" && s.Birth != birth:
			default:
				return refuse("unclear_state", pidPath)
			}
		}
		if err := os.Remove(pidPath); err != nil {
			return err
		}
		if err := syncPath(l.data()); err != nil {
			return err
		}
	}
	removeSocket(l)
	for _, path := range []string{servingPath, launchPath} {
		if err := os.Remove(path); err != nil && !os.IsNotExist(err) {
			return err
		}
		if err := syncPath(g.path); err != nil {
			return err
		}
	}
	return nil
}

// shutdown is only called by the lifecycle operator.
func shutdown(ctx context.Context, g generation, r storeRecord, boot string) (err error) {
	ctx, cancel := context.WithTimeoutCause(ctx, lifecycleTimeout, ErrLifecycleTimeout)
	defer cancel()
	defer func() { err = lifecycleError(ctx, err) }()
	lock, live, err := findServer(ctx, g, r, boot, false)
	if err != nil {
		return err
	}
	if live != nil {
		err = signal(ctx, live.serverProof)
		live.close()
		if err != nil {
			return err
		}
		checkpoint("shutdown signalled")
		lock, err = takeLock(ctx, filepath.Join(g.path, "server.lock"), r.Server, false, true)
		if err != nil {
			return err
		}
	}
	defer lock.Close()
	if l, err := loadLaunch(g); err == nil {
		removeSocket(l)
	}
	checkpoint("server exited")
	return nil
}

func verifyServing(ctx context.Context, g generation, r storeRecord, l launchRecord, p serverProof) (bool, error) {
	if !l.bootstrap {
		if err := verifyInstalled(ctx, p.conn, r); err != nil {
			return false, err
		}
	}
	s, err := loadServing(g, l)
	if os.IsNotExist(err) {
		return false, nil
	}
	if err != nil || s.Birth != p.birth {
		return false, refuse("unclear_state", g.path)
	}
	epoch, err := readEpoch(ctx, p.conn)
	if err != nil && !errors.Is(err, pgx.ErrNoRows) {
		return false, err
	}
	if err != nil || s.Epoch != epoch {
		return false, refuse("unclear_state", g.path)
	}
	return true, nil
}

func signal(ctx context.Context, p serverProof) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	checkpoint("before shutdown signal")
	if err := p.signal.fast(); err != nil && !errors.Is(err, unix.ESRCH) && !os.IsNotExist(err) {
		return err
	}
	return nil
}

func stopOne(ctx context.Context, g generation, r storeRecord, boot string) error {
	use, err := takeLock(ctx, filepath.Join(g.path, "use.lock"), r.Use, false, false)
	if err != nil {
		return err
	}
	defer use.Close()
	return shutdown(ctx, g, r, boot)
}

// Retention gives an idle postmaster one bounded proof attempt and doesn't
// wait for its exit. Open, Close and Stop can settle the shutdown later.
func tryStopIdle(ctx context.Context, g generation, r storeRecord, boot string) {
	use, err := takeLock(ctx, filepath.Join(g.path, "use.lock"), r.Use, false, false)
	if err != nil {
		return
	}
	defer use.Close()
	ctx, cancel := context.WithTimeout(ctx, 500*time.Millisecond)
	defer cancel()
	lock, live, err := findServer(ctx, g, r, boot, true)
	if lock != nil {
		lock.Close()
	}
	if err != nil || live == nil {
		return
	}
	_ = signal(ctx, live.serverProof)
	live.signal.close()
	_ = live.conn.Close(ctx)
}

// Stop shuts down proved idle servers and reports any it could not stop.
func Stop(ctx context.Context, dir string) error {
	boot, err := prerequisites(dir)
	if err != nil {
		return err
	}
	dir, err = rootDir(dir, false)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return err
	}
	start, err := takeLock(ctx, filepath.Join(dir, "start.lock"), fileID{}, true, true)
	if err != nil {
		return err
	}
	defer start.Close()
	stores, err := generations(dir)
	if err != nil {
		return err
	}
	var failures []error
	for _, g := range stores {
		if err := ctx.Err(); err != nil {
			failures = append(failures, err)
			break
		}
		if removeLockShell(ctx, g) {
			continue
		}
		r, err := cleanupRecord(g)
		if err == nil {
			err = stopOne(ctx, g, r, boot)
		}
		if errors.Is(err, errLocked) {
			err = refuse("in_use", g.path)
		}
		if err != nil {
			failures = append(failures, err)
		}
		checkpoint("stop visited store")
	}
	return errors.Join(failures...)
}

func cleanupRecord(g generation) (storeRecord, error) {
	if g.number == 0 {
		return storeRecord{}, refuse("unclear_state", g.path)
	}
	if err := privateDir(g.path, false); err != nil {
		return storeRecord{}, err
	}
	if g.temp {
		if _, err := os.Lstat(filepath.Join(g.path, "store.json")); os.IsNotExist(err) {
			return storeRecord{}, nil
		}
	}
	r, err := loadStore(g)
	if err != nil {
		return r, fmt.Errorf("%w: %w", refuse("unclear_state", g.path), err)
	}
	return r, nil
}

// A draft with only lock files cannot contain data. Hold every remaining
// lock before removing their names, and leave directories with other entries alone.
func removeLockShell(ctx context.Context, g generation) bool {
	if !g.temp || g.number == 0 || privateDir(g.path, false) != nil {
		return false
	}
	entries, err := os.ReadDir(g.path)
	if err != nil {
		return false
	}
	for _, entry := range entries {
		if entry.Name() != "use.lock" && entry.Name() != "server.lock" {
			return false
		}
	}
	for _, entry := range entries {
		lock, err := takeLock(ctx, filepath.Join(g.path, entry.Name()), fileID{}, false, false)
		if err != nil {
			return false
		}
		defer lock.Close()
	}
	for _, entry := range entries {
		if err := os.Remove(filepath.Join(g.path, entry.Name())); err != nil {
			return false
		}
	}
	return os.Remove(g.path) == nil && syncPath(filepath.Dir(g.path)) == nil
}

func discard(ctx context.Context, g generation, boot string, expected *storeRecord) {
	if expected == nil && removeLockShell(ctx, g) {
		return
	}
	r, err := cleanupRecord(g)
	if err != nil || (expected != nil && r != *expected) {
		return
	}
	use, err := takeLock(ctx, filepath.Join(g.path, "use.lock"), r.Use, false, false)
	if err != nil {
		return
	}
	defer use.Close()
	lock, err := serverLock(ctx, g, r)
	if errors.Is(err, errLocked) && g.temp {
		// An initializing child owns the lock but has no launch record. An
		// abandoned bootstrap server can be stopped once it proves ready.
		if _, err := loadLaunch(g); err != nil {
			return
		}
		ctx, cancel := context.WithTimeout(ctx, lifecycleTimeout)
		defer cancel()
		if shutdown(ctx, g, r, boot) != nil {
			return
		}
		lock, err = serverLock(ctx, g, r)
	}
	if err != nil {
		return
	}
	defer lock.Close()
	if err := clearLaunch(g, boot); err != nil {
		return
	}
	if !g.temp {
		tmp := g.temporary()
		if err := publish(g.path, tmp.path); err != nil {
			return
		}
		g = tmp
		checkpoint("renamed for deletion")
	}
	if err := os.RemoveAll(filepath.Join(g.path, "data")); err != nil {
		return
	}
	checkpoint("deleted data")
	entries, err := os.ReadDir(g.path)
	if err != nil {
		return
	}
	for _, entry := range entries {
		if entry.Name() == "use.lock" || entry.Name() == "server.lock" {
			continue
		}
		if err := os.RemoveAll(filepath.Join(g.path, entry.Name())); err != nil {
			return
		}
	}
	if syncPath(g.path) != nil {
		return
	}
	for _, name := range []string{"use.lock", "server.lock"} {
		if err := os.Remove(filepath.Join(g.path, name)); err != nil {
			return
		}
		checkpoint("unlinked " + name)
	}
	if os.Remove(g.path) == nil {
		_ = syncPath(filepath.Dir(g.path))
	}
}
