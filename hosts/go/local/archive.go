// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build (linux && (amd64 || arm64)) || (darwin && arm64)

package local

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"reflect"
	"strings"

	"github.com/DocumentDrivenDX/pgserver/go"
	"github.com/klauspost/compress/zstd"
	"golang.org/x/sync/errgroup"
	"golang.org/x/sys/unix"
)

type archiveFile struct {
	SHA256 string
	Mode   os.FileMode
}

type unpackRecord struct {
	Version           int
	Archive, Postgres string
	Files             map[string]archiveFile
}

func unpack(ctx context.Context, root string) (_ string, _ *os.File, err error) {
	cache := filepath.Join(root, "postgres")
	if err := privateDir(cache, true); err != nil {
		return "", nil, err
	}
	if err := executableStorage(cache); err != nil {
		return "", nil, err
	}
	digest := pgserver.SHA256()
	lock, err := takeLock(ctx, filepath.Join(cache, digest+".lock"), fileID{}, true, true)
	if err != nil {
		return "", nil, err
	}
	defer func() {
		if err != nil {
			lock.Close()
		}
	}()
	raw := pgserver.Archive()
	if fmt.Sprintf("%x", sha256.Sum256(raw)) != digest {
		return "", nil, errors.New("truss local: embedded PostgreSQL archive digest mismatch")
	}
	expected, err := scanArchive(ctx, raw, "")
	if err != nil {
		return "", nil, err
	}
	primary := filepath.Join(cache, digest)
	prefix := ".unpack-" + digest + "-"
	entries, err := os.ReadDir(cache)
	if err != nil {
		return "", nil, err
	}
	var verified string
	for _, entry := range entries {
		name := entry.Name()
		path := filepath.Join(cache, name)
		switch {
		case strings.HasPrefix(name, prefix) && strings.HasSuffix(name, ".tmp") &&
			hexNonce.MatchString(strings.TrimSuffix(strings.TrimPrefix(name, prefix), ".tmp")):
			if privateDir(path, false) == nil {
				if err := os.RemoveAll(path); err != nil {
					return "", nil, err
				}
			}
		case name == digest, strings.HasPrefix(name, digest+"-") && hexNonce.MatchString(strings.TrimPrefix(name, digest+"-")):
			if verified == "" && verifyUnpack(ctx, path, expected) && executableStorage(path) == nil {
				verified = path
			}
		}
	}
	if verified != "" {
		return verified, lock, ctx.Err()
	}
	id := nonce()
	final := primary
	if _, err := os.Lstat(primary); !os.IsNotExist(err) {
		final += "-" + id
	}
	tmp := filepath.Join(cache, prefix+id+".tmp")
	if err := os.Mkdir(tmp, 0700); err != nil {
		return "", nil, err
	}
	if _, err := scanArchive(ctx, raw, tmp); err != nil {
		return "", nil, err
	}
	if err := record(filepath.Join(tmp, "unpacked.json"), expected); err != nil {
		return "", nil, err
	}
	if err := syncTree(ctx, tmp); err != nil {
		return "", nil, err
	}
	if err := publish(tmp, final); err != nil {
		return "", nil, err
	}
	return final, lock, ctx.Err()
}

func scanArchive(ctx context.Context, raw []byte, dest string) (unpackRecord, error) {
	result := unpackRecord{1, pgserver.SHA256(), pgserver.Version(), map[string]archiveFile{}}
	dec, err := zstd.NewReader(bytes.NewReader(raw), zstd.WithDecoderConcurrency(1))
	if err != nil {
		return result, err
	}
	defer dec.Close()
	r := tar.NewReader(dec)
	for {
		if err := ctx.Err(); err != nil {
			return result, err
		}
		h, err := r.Next()
		if errors.Is(err, io.EOF) {
			return result, nil
		}
		if err != nil {
			return result, err
		}
		if h.Typeflag != tar.TypeReg || !fs.ValidPath(h.Name) || h.Name == "." ||
			result.Files[h.Name] != (archiveFile{}) || (h.Mode != 0644 && h.Mode != 0755) {
			return result, fmt.Errorf("truss local: unexpected archive entry %q", h.Name)
		}
		sum := sha256.New()
		mode := os.FileMode(h.Mode) & 0700
		var writer io.Writer = sum
		var f *os.File
		if dest != "" {
			path := filepath.Join(dest, h.Name)
			if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
				return result, err
			}
			f, err = os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, mode)
			if err != nil {
				return result, err
			}
			writer = io.MultiWriter(sum, f)
		}
		_, err = io.Copy(writer, r)
		if f != nil {
			err = errors.Join(err, f.Close())
		}
		if err != nil {
			return result, err
		}
		if f != nil && len(result.Files) == 0 {
			checkpoint("unpack")
		}
		result.Files[h.Name] = archiveFile{hex.EncodeToString(sum.Sum(nil)), mode}
	}
}

func verifyUnpack(ctx context.Context, root string, expected unpackRecord) bool {
	if privateDir(root, false) != nil {
		return false
	}
	var saved unpackRecord
	if readRecord(filepath.Join(root, "unpacked.json"), &saved) != nil || !reflect.DeepEqual(saved, expected) {
		return false
	}
	count := 0
	err := filepath.WalkDir(root, func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		if entry.IsDir() {
			return privateDir(path, false)
		}
		name, err := filepath.Rel(root, path)
		if err != nil || name == "unpacked.json" {
			return err
		}
		if !checkArchiveFile(path, expected.Files[name]) {
			return refuse("unclear_state", path)
		}
		count++
		return nil
	})
	return err == nil && count == len(expected.Files)
}

func checkArchiveFile(path string, expected archiveFile) bool {
	if expected.SHA256 == "" {
		return false
	}
	f, err := openRegular(path, unix.O_RDONLY)
	if err != nil {
		return false
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil || st.Mode().Perm() != expected.Mode {
		return false
	}
	hash := sha256.New()
	_, err = io.Copy(hash, f)
	return err == nil && hex.EncodeToString(hash.Sum(nil)) == expected.SHA256
}

func syncTree(ctx context.Context, root string) error {
	var files errgroup.Group
	files.SetLimit(8)
	var dirs []string
	walkErr := filepath.WalkDir(root, func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		if entry.IsDir() {
			dirs = append(dirs, path)
		} else {
			files.Go(func() error { return syncPath(path) })
		}
		return nil
	})
	if err := errors.Join(walkErr, files.Wait()); err != nil {
		return err
	}
	for i := len(dirs) - 1; i >= 0; i-- {
		if err := syncPath(dirs[i]); err != nil {
			return err
		}
	}
	return ctx.Err()
}
