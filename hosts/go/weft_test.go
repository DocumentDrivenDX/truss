// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const inspectCall = "compile_truss_installation_inspect_json"
const inspectRequest = `{"protocol":"truss-host/0.1","operation":"installation.inspect","input":{}}`

func checkInspect(t *testing.T, w *weftModule) {
	t.Helper()
	if got := w.call(t.Context(), inspectCall, []byte(inspectRequest)); got.Program == nil {
		t.Errorf("expected a program, got %+v", got.Outcome)
	}
}

func TestWeftCancel(t *testing.T) {
	checkInspect(t, defaultWeft)
	// Many small values keep the guest busy well beyond the cancellation.
	input := append([]byte(`{"program":{},"results":[`), bytes.Repeat([]byte(`"x",`), 1<<20)...)
	input = append(input[:len(input)-1], ']', '}')
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	timer := time.AfterFunc(30*time.Millisecond, cancel)
	defer timer.Stop()
	start := time.Now()
	got := defaultWeft.call(ctx, checkCall, input)
	if !errors.Is(&OutcomeError{got.Outcome}, context.Canceled) || time.Since(start) > time.Second {
		t.Fatalf("expected prompt cancellation, got %+v after %v", got.Outcome, time.Since(start))
	}
	checkInspect(t, defaultWeft)
	deadline, stop := context.WithDeadline(t.Context(), time.Now().Add(-time.Second))
	defer stop()
	if _, err := InspectInstallation(deadline, nil); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal(err)
	}
	if result := defaultWeft.call(t.Context(), inspectCall, []byte{0}); !strings.Contains(result.Message, "NUL") {
		t.Fatal(result)
	}
}

func TestWeftConcurrent(t *testing.T) {
	done := make(chan struct{}, 2)
	for range 2 {
		go func() {
			defer func() { done <- struct{}{} }()
			for range 10 {
				checkInspect(t, defaultWeft)
			}
		}()
	}
	<-done
	<-done
}

const checkCall = "check_truss_graph_apply_json"

// Weft parses both members before validating the program.
func graphCheck(size int) []byte {
	input := append([]byte(`{"program":{},"results":["`), bytes.Repeat([]byte("x"), size)...)
	return append(input, `"]}`...)
}

func TestWeftTrap(t *testing.T) {
	w := newWeft(CatalogOptions{WeftMemory: 6 << 20}, "")
	got := w.call(t.Context(), checkCall, graphCheck(3<<20))
	if got.Class != "execution_obligation" || !strings.Contains(got.Message, "unreachable") || len(w.idle) != 0 {
		t.Fatalf("expected discarded instance after trap, got %+v", got.Outcome)
	}
	checkInspect(t, w)
}

func TestWeftDamagedCache(t *testing.T) {
	root := t.TempDir()
	checkInspect(t, newWeft(CatalogOptions{}, root))
	var entry string
	err := filepath.WalkDir(root, func(path string, d os.DirEntry, err error) error {
		if err == nil && d.Type().IsRegular() && !strings.HasSuffix(path, ".sha256") {
			entry = path
		}
		return err
	})
	if err != nil || entry == "" {
		t.Fatalf("no cache entry: %v", err)
	}
	original, err := os.ReadFile(entry)
	if err != nil {
		t.Fatal(err)
	}
	for _, damage := range []string{"missing digest", "header corruption"} {
		if damage == "missing digest" {
			err = os.Remove(entry + ".sha256")
		} else {
			bad := bytes.Clone(original)
			clear(bad[64:128])
			err = os.WriteFile(entry, bad, 0600)
		}
		if err != nil {
			t.Fatal(err)
		}
		checkInspect(t, newWeft(CatalogOptions{}, root))
		repaired, err := os.ReadFile(entry)
		if err != nil || !bytes.Equal(original, repaired) {
			t.Fatalf("%s: entry not repaired: %v", damage, err)
		}
	}
}
