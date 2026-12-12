// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build darwin && arm64

package local

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"

	"golang.org/x/sys/unix"
)

func init() {
	if os.Getenv("TRUSS_LOCAL_HOLD") == "1" {
		time.Sleep(30 * time.Second)
		os.Exit(0)
	}
}

func hold(path string) *exec.Cmd {
	cmd := exec.Command(path)
	cmd.Env = append(os.Environ(), "TRUSS_LOCAL_HOLD=1")
	return cmd
}

func TestDarwinProcInfoPath(t *testing.T) {
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	if _, err := programIdentity(os.Getpid(), self); err != nil {
		t.Fatalf("proc_info path for this process: %v", err)
	}
	for _, root := range []string{"/tmp", "/var/tmp"} {
		t.Run(root, func(t *testing.T) {
			link := filepath.Join(root, "truss-proc-info-"+nonce())
			if err := os.Symlink(filepath.Dir(self), link); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { os.Remove(link) })
			via := filepath.Join(link, filepath.Base(self))
			recorded, err := filepath.EvalSymlinks(via)
			if err != nil {
				t.Fatal(err)
			}
			cmd := hold(via)
			if err := cmd.Start(); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() {
				cmd.Process.Kill()
				cmd.Wait()
			})
			time.Sleep(100 * time.Millisecond)
			got, err := procPath(cmd.Process.Pid)
			if err != nil {
				t.Fatal(err)
			}
			t.Logf("exec %s", via)
			t.Logf("eval %s", recorded)
			t.Logf("proc %s", got)
			if _, err := programIdentity(cmd.Process.Pid, recorded); err != nil {
				t.Fatalf("resolved path: %v", err)
			}
			if _, err := programIdentity(cmd.Process.Pid, via); err != nil {
				t.Fatalf("symlink path: %v", err)
			}
		})
	}
}

func TestDarwinMovedProgram(t *testing.T) {
	parent := t.TempDir()
	dir := filepath.Join(parent, "tree")
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	raw, err := os.ReadFile(self)
	if err != nil {
		t.Fatal(err)
	}
	bin := filepath.Join(dir, "hold")
	if err := os.WriteFile(bin, raw, 0700); err != nil {
		t.Fatal(err)
	}
	cmd := hold(bin)
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		cmd.Process.Kill()
		cmd.Wait()
	})
	time.Sleep(100 * time.Millisecond)
	aside := dir + ".aside"
	replacement := dir + ".new"
	if err := os.Mkdir(replacement, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(replacement, "hold"), raw, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(dir, aside); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(replacement, dir); err != nil {
		t.Fatal(err)
	}
	got, err := procPath(cmd.Process.Pid)
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("proc after move %s", got)
	id, idErr := programIdentity(cmd.Process.Pid, bin)
	asideInfo, asideErr := os.Stat(filepath.Join(aside, "hold"))
	if asideErr == nil {
		t.Logf("same-running-inode=%v err=%v", idErr == nil && id == identity(asideInfo), idErr)
	}
	if idErr == nil {
		t.Fatal("replaced program path still proved the running process")
	}
}

func TestDarwinSocketPath(t *testing.T) {
	// sockaddr_un.sun_path on Darwin holds 104 bytes, including the NUL.
	full := "/tmp/truss-" + nonce() + "/.s.PGSQL.5432"
	if len(full) > 103 {
		t.Fatalf("socket path length %d", len(full))
	}
}

func TestDarwinUnpackRuns(t *testing.T) {
	cacheRoot, err := filepath.Abs("../../../.cache")
	if err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(cacheRoot, 0700); err != nil {
		t.Fatal(err)
	}
	root, err := os.MkdirTemp(cacheRoot, "darwin-unpack-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(root) })
	server, lock, err := unpack(context.Background(), root)
	if err != nil {
		t.Fatal(err)
	}
	defer lock.Close()
	for _, name := range []string{"bin/postgres", "bin/initdb"} {
		path := filepath.Join(server, name)
		buf := make([]byte, 256)
		_, err := unix.Getxattr(path, "com.apple.quarantine", buf)
		if !errors.Is(err, unix.ENOATTR) {
			t.Fatalf("%s quarantine xattr: %v", name, err)
		}
		out, err := exec.Command(path, "--version").CombinedOutput()
		if err != nil {
			t.Fatalf("%s: %v\n%s", name, err, out)
		}
	}
}
