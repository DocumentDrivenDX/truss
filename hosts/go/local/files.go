// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build (linux && (amd64 || arm64)) || (darwin && arm64)

package local

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

const lifecycleTimeout = 60 * time.Second

type fileID struct {
	Device uint64 `json:"Device,omitempty"`
	Inode  uint64
}

func identity(st os.FileInfo) fileID {
	sys := st.Sys().(*syscall.Stat_t)
	return fileID{uint64(sys.Dev), uint64(sys.Ino)}
}

func owned(st os.FileInfo) bool {
	return st.Sys().(*syscall.Stat_t).Uid == uint32(os.Geteuid()) && st.Mode()&(os.ModeSetuid|os.ModeSetgid|os.ModeSticky|0022) == 0
}

func privateDir(path string, create bool) error {
	if create {
		if err := os.Mkdir(path, 0700); err != nil && !os.IsExist(err) {
			return err
		}
	}
	st, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if !owned(st) || !st.IsDir() || st.Mode().Perm() != 0700 {
		return refuse("owner", path)
	}
	if err := localStorage(path); err != nil {
		return err
	}
	return nil
}

// Canonicalize the parent but inspect the requested directory before following it.
func rootDir(path string, create bool) (string, error) {
	if path == "" {
		return "", errors.New("truss local: Dir is required")
	}
	path, err := filepath.Abs(path)
	if err != nil {
		return "", err
	}
	parent := filepath.Dir(path)
	if create {
		// Check the filesystem of the closest existing parent before creating
		// directories there.
		for ancestor := parent; ; ancestor = filepath.Dir(ancestor) {
			if _, err := os.Stat(ancestor); !os.IsNotExist(err) {
				if err != nil {
					return "", err
				}
				if err := localStorage(ancestor); err != nil {
					return "", err
				}
				break
			}
		}
		if err := os.MkdirAll(parent, 0700); err != nil {
			return "", err
		}
	}
	parent, err = filepath.EvalSymlinks(parent)
	if err != nil {
		return "", err
	}
	path = filepath.Join(parent, filepath.Base(path))
	return path, privateDir(path, create)
}

func openRegular(path string, flags int) (*os.File, error) {
	fd, err := unix.Open(path, flags|unix.O_CLOEXEC|unix.O_NOFOLLOW|unix.O_NONBLOCK, 0600)
	if err != nil {
		return nil, &os.PathError{Op: "open", Path: path, Err: err}
	}
	f := os.NewFile(uintptr(fd), path)
	st, err := f.Stat()
	if err == nil && (!st.Mode().IsRegular() || !owned(st)) {
		err = refuse("owner", path)
	}
	if err != nil {
		f.Close()
		return nil, err
	}
	return f, nil
}

func matchesLock(st os.FileInfo, expected fileID) bool {
	actual := identity(st)
	return expected.Inode == 0 || (expected.Inode == actual.Inode &&
		(expected.Device == 0 || expected.Device == actual.Device))
}

var errLocked = errors.New("lock held")

// Lock lifetime follows the file description, including any copies in children.
func takeLock(ctx context.Context, path string, expected fileID, create, wait bool) (*os.File, error) {
	return takeFlock(ctx, path, expected, unix.LOCK_EX, create, wait)
}

func takeFlock(ctx context.Context, path string, expected fileID, mode int, create, wait bool) (*os.File, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	flags := unix.O_RDWR
	if create {
		flags |= unix.O_CREAT
	}
	f, err := openRegular(path, flags)
	if err != nil {
		if !create || errors.Is(err, unix.ELOOP) {
			return nil, refuse("unclear_state", path)
		}
		return nil, err
	}
	st, err := f.Stat()
	if err != nil || !matchesLock(st, expected) {
		f.Close()
		return nil, refuse("unclear_state", path)
	}
	for {
		err = unix.Flock(int(f.Fd()), mode|unix.LOCK_NB)
		if err == nil {
			name, nameErr := os.Lstat(path)
			if nameErr == nil && os.SameFile(st, name) {
				return f, nil
			}
			err = refuse("unclear_state", path)
			break
		}
		if errors.Is(err, unix.EINTR) {
			continue
		}
		if !errors.Is(err, unix.EWOULDBLOCK) {
			err = refuse("storage", path)
			break
		}
		if !wait {
			err = errLocked
			break
		}
		if err = pause(ctx); err != nil {
			break
		}
	}
	f.Close()
	return nil, err
}

func lifecycleError(ctx context.Context, err error) error {
	if errors.Is(err, context.DeadlineExceeded) && context.Cause(ctx) == ErrLifecycleTimeout {
		return ErrLifecycleTimeout
	}
	return err
}

func pause(ctx context.Context) error {
	timer := time.NewTimer(25 * time.Millisecond)
	defer timer.Stop()
	select {
	case <-timer.C:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func nonce() string {
	var data [16]byte
	rand.Read(data[:])
	return hex.EncodeToString(data[:])
}

func syncPath(path string) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	if err := f.Sync(); err != nil {
		return fmt.Errorf("%w: %v", refuse("storage", path), err)
	}
	return nil
}

func publish(old, new string) error {
	if err := os.Rename(old, new); err != nil {
		return err
	}
	return syncPath(filepath.Dir(new))
}

func record(path string, value any) error {
	data, err := json.Marshal(value)
	if err != nil {
		return err
	}
	tmp := filepath.Join(filepath.Dir(path), "."+filepath.Base(path)+"-"+nonce()+".tmp")
	f, err := openRegular(tmp, unix.O_WRONLY|unix.O_CREAT|unix.O_EXCL)
	if err != nil {
		return err
	}
	defer os.Remove(tmp)
	_, err = f.Write(data)
	if err == nil {
		err = f.Sync()
	}
	if closeErr := f.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	return publish(tmp, path)
}

func readFile(path string, limit int64) ([]byte, error) {
	f, err := openRegular(path, unix.O_RDONLY)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, limit+1))
	if err == nil && int64(len(data)) > limit {
		err = errors.New("file exceeds lifecycle record limit")
	}
	return data, err
}

func readRecord(path string, dest any) error {
	data, err := readFile(path, 1<<20)
	if err != nil {
		return err
	}
	return json.Unmarshal(data, dest)
}

var finalName = regexp.MustCompile(`^([a-f0-9]{64})\.([1-9][0-9]*)$`)
var tempName = regexp.MustCompile(`^\.store-([a-f0-9]{64})\.([1-9][0-9]*)-([a-f0-9]{32})\.tmp$`)
var hexNonce = regexp.MustCompile(`^[a-f0-9]{32}$`)

type generation struct {
	path, key string
	number    uint64
	temp      bool
}

func generations(dir string) ([]generation, error) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil, err
	}
	var stores []generation
	for _, e := range entries {
		match := finalName.FindStringSubmatch(e.Name())
		temp := match == nil
		if temp {
			match = tempName.FindStringSubmatch(e.Name())
		}
		if match == nil {
			continue
		}
		n, err := strconv.ParseUint(match[2], 10, 64)
		if err != nil {
			n = 0 // An unrepresentable store number makes only this entry unproved.
		}
		stores = append(stores, generation{filepath.Join(dir, e.Name()), match[1], n, temp})
	}
	return stores, nil
}

func (g generation) finalPath() string {
	return filepath.Join(filepath.Dir(g.path), fmt.Sprintf("%s.%d", g.key, g.number))
}

func (g generation) temporary() generation {
	g.path = filepath.Join(filepath.Dir(g.path), ".store-"+filepath.Base(g.finalPath())+"-"+nonce()+".tmp")
	g.temp = true
	return g
}

// Assigned only inside the crash test's helper process.
var checkpoint = func(string) {}
