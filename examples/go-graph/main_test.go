// SPDX-License-Identifier: MIT OR Apache-2.0

package main

import (
	"errors"
	"net"
	"os"
	"path/filepath"
	"testing"
)

func TestWorkspacePort(t *testing.T) {
	dir := t.TempDir()
	busy, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := busy.Addr().(*net.TCPAddr).Port
	defer busy.Close()

	for _, refused := range []int{70000, port} {
		_, ln, err := listenWorkspace(dir, refused)
		if err == nil {
			ln.Close()
			t.Fatalf("accepted unavailable port %d", refused)
		}
		if _, err := os.Stat(filepath.Join(dir, "workspace.json")); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("unavailable port persisted: %v", err)
		}
	}
	if err := busy.Close(); err != nil {
		t.Fatal(err)
	}
	first, ln, err := listenWorkspace(dir, port)
	if err != nil {
		t.Fatal(err)
	}
	ln.Close()
	reopened, ln, err := listenWorkspace(dir, 0)
	if err != nil {
		t.Fatal(err)
	}
	ln.Close()
	if first != reopened || reopened.Port != port {
		t.Fatalf("workspace changed after reopen: %+v, %+v", first, reopened)
	}
}
