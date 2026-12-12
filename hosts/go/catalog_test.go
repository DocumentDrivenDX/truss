// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func TestCatalogBundle(t *testing.T) {
	source, err := os.ReadFile("testdata/docs.umf.json")
	if err != nil {
		t.Fatal(err)
	}
	other := bytes.ReplaceAll(bytes.ReplaceAll(source, []byte(`"docs"`), []byte(`"abc1"`)), []byte("\n"), []byte("\r\n"))
	build := func() []byte {
		dir := t.TempDir()
		path := filepath.Join(dir, "other.json")
		if err := os.WriteFile(path, other, 0600); err != nil {
			t.Fatal(err)
		}
		cmd := exec.Command("python3", "../../scripts/build-go-catalog.py", "-o", path+".bundle",
			"--document", "r1", "testdata/docs.umf.json", "--document", "r2", path)
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("%v: %s", err, out)
		}
		b, err := os.ReadFile(path + ".bundle")
		if err != nil {
			t.Fatal(err)
		}
		return b
	}
	b := build()
	if !bytes.Equal(b, build()) {
		t.Fatal("bundle depends on build or path")
	}
	for _, limit := range []int64{-1, 64<<20 - 1, 1<<32 + 1} {
		var refused *OutcomeError
		if _, err := OpenCatalog(b, CatalogOptions{WeftMemory: limit}); !errors.As(err, &refused) || refused.Outcome.Code != "invalid_input" || !strings.Contains(err.Error(), "WeftMemory") {
			t.Fatalf("limit %d: %v", limit, err)
		}
	}
	c, err := OpenCatalog(b, CatalogOptions{WeftMemory: 64 << 20})
	if err != nil {
		t.Fatal(err)
	}
	if c.weft.engine.Load().limit != 64<<20 {
		t.Fatal("limit ignored")
	}
	checkInspect(t, c.weft)

	seal := func(body []byte) []byte {
		sum := sha256.Sum256(body)
		return append(bytes.Clone(body), sum[:]...)
	}
	body := bytes.Clone(b[:len(b)-32])
	old := bytes.Clone(body)
	old[len("TRUSS-CATALOG/1\n")] ^= 1
	if _, err = OpenCatalog(seal(old), CatalogOptions{}); !errors.Is(err, ErrCatalogOutdated) {
		t.Fatal(err)
	}
	badLength := bytes.Clone(old)
	binary.BigEndian.PutUint64(badLength[len("TRUSS-CATALOG/1\n")+32:], ^uint64(0))
	badPin := bytes.Clone(body)
	pin := sha256.Sum256(source)
	badPin[bytes.Index(body, []byte(hex.EncodeToString(pin[:])))] = '!'
	for name, bad := range map[string][]byte{
		"unsealed release": append(old, b[len(body):]...),
		"length overflow":  seal(badLength),
		"truncated":        b[:len(b)-1],
		"extra":            seal(append(body, 0)),
		"format":           seal(bytes.Replace(body, []byte("CATALOG/1"), []byte("CATALOG/2"), 1)),
		"source":           seal(bytes.Replace(body, []byte("Document-title"), []byte("Document-other"), 1)),
		"duplicate pin":    seal(bytes.ReplaceAll(body, []byte("abc1"), []byte("docs"))),
		"revision":         seal(bytes.Replace(body, []byte(`"r1"`), []byte(`null`), 1)),
		"evidence":         seal(bytes.Replace(body, []byte(`"valid":true`), []byte(`"valid":null`), 1)),
		"wrong settings":   seal(bytes.Replace(body, []byte("strict"), []byte("report"), 1)),
		"bad pin digest":   seal(badPin),
		"malformed":        seal(bytes.Replace(body, []byte(`"input"`), []byte(`!input"`), 1)),
	} {
		t.Run(name, func(t *testing.T) {
			var outcome *OutcomeError
			if _, err := OpenCatalog(bad, CatalogOptions{}); !errors.As(err, &outcome) || outcome.Outcome.Code != "invalid_input" || outcome.Outcome.Message == "" {
				t.Fatalf("got %v", err)
			}
		})
	}
	clear(b)
	if !bytes.Equal(c.documents[0], source) || !bytes.Equal(c.documents[1], other) || !bytes.Contains(c.prepared, []byte("r1")) {
		t.Fatal("catalog lost original bytes or order")
	}
}
