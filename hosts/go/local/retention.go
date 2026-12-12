// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build (linux && (amd64 || arm64)) || (darwin && arm64)

package local

import (
	"cmp"
	"context"
	"errors"
	"os"
	"path/filepath"
	"slices"
)

// If the abandoned generation may still have a server, prove that no other
// generation of the same key can already be serving.
func checkReplacement(ctx context.Context, dir string, abandoned generation, r storeRecord) error {
	lock, err := serverLock(ctx, abandoned, r)
	if !errors.Is(err, errLocked) {
		if lock != nil {
			lock.Close()
		}
		return ctx.Err()
	}
	all, err := generations(dir)
	if err != nil {
		return err
	}
	for _, g := range all {
		if g.path == abandoned.path || g.key != abandoned.key {
			continue
		}
		if err := privateDir(g.path, false); err != nil {
			return refuse("unclear_state", g.path)
		}
		lock, err := takeLock(ctx, filepath.Join(g.path, "server.lock"), fileID{}, false, false)
		if err != nil {
			return refuse("unclear_state", g.path)
		}
		lock.Close()
	}
	return ctx.Err()
}

func retain(ctx context.Context, dir, boot, selectedKey, abandoned string) {
	all, err := generations(dir)
	if err != nil {
		return
	}
	slices.SortFunc(all, func(a, b generation) int {
		if n := cmp.Compare(b.number, a.number); n != 0 {
			return n
		}
		return cmp.Compare(a.path, b.path)
	})
	complete := 0
	for _, g := range all {
		if g.temp || g.path == abandoned {
			continue
		}
		if ctx.Err() != nil {
			return
		}
		r, err := loadStore(g)
		if err != nil {
			continue
		}
		if !completeGeneration(g, r) {
			continue
		}
		if g.key != selectedKey {
			if _, err := loadLaunch(g); err == nil {
				_ = stopOne(ctx, g, r, boot)
			}
		}
		complete++
		if complete > 2 {
			discard(ctx, g, boot, &r)
		}
	}
}

func completeGeneration(g generation, r storeRecord) bool {
	for name, id := range map[string]fileID{"use.lock": r.Use, "server.lock": r.Server} {
		st, err := os.Lstat(filepath.Join(g.path, name))
		if err != nil || !st.Mode().IsRegular() || !owned(st) || !matchesLock(st, id) {
			return false
		}
	}
	if checkData(g) != nil {
		return false
	}
	l, err := loadLaunch(g)
	if os.IsNotExist(err) {
		return true
	}
	if err != nil || l.StartupFailed {
		return false
	}
	_, err = loadServing(g, l)
	return err == nil || os.IsNotExist(err)
}
