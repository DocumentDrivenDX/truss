// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build (linux && (amd64 || arm64)) || (darwin && arm64)

package local

import (
	"context"
	"encoding/binary"
	"errors"
	"hash/crc32"
	"io"
	"io/fs"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"testing"
	"time"

	"github.com/DocumentDrivenDX/pgserver/go"
	"github.com/DocumentDrivenDX/truss/hosts/go"
	"github.com/jackc/pgx/v5"
	"golang.org/x/sys/unix"
)

func syntheticControl(sysID uint64, mutate func([]byte)) []byte {
	raw := make([]byte, pgControlFileSize)
	binary.LittleEndian.PutUint64(raw[pgControlOffSystemID:], sysID)
	binary.LittleEndian.PutUint32(raw[pgControlOffVersion:], pgControlVersion18)
	binary.LittleEndian.PutUint32(raw[pgControlOffState:], pgDBStateShutdowned)
	binary.LittleEndian.PutUint64(raw[pgControlOffTime:], 1700000100)
	binary.LittleEndian.PutUint64(raw[pgControlOffCheckPoint:], 0x01000080)
	binary.LittleEndian.PutUint64(raw[pgControlOffRedo:], 0x01000060)
	binary.LittleEndian.PutUint32(raw[pgControlOffThisTLI:], 1)
	binary.LittleEndian.PutUint32(raw[pgControlOffPrevTLI:], 1)
	raw[pgControlOffFullPageWrites] = 1
	binary.LittleEndian.PutUint64(raw[pgControlOffNextXid:], 800)
	binary.LittleEndian.PutUint64(raw[pgControlOffCheckPointTime:], 1700000100)
	binary.LittleEndian.PutUint32(raw[pgControlOffMaxAlign:], pgMaxAlign)
	binary.LittleEndian.PutUint64(raw[pgControlOffFloatFormat:], math.Float64bits(pgFloatFormatValue))
	if mutate != nil {
		mutate(raw)
	}
	sum := crc32.Checksum(raw[:pgControlOffCRC], crc32cTable)
	binary.LittleEndian.PutUint32(raw[pgControlOffCRC:], sum)
	return raw
}

func TestParseControlData(t *testing.T) {
	const sysID uint64 = 7412345678901234567
	valid := syntheticControl(sysID, nil)
	ctrl, ok := parseControlData(valid)
	if !ok || !controlCleanShutdown(ctrl, sysID) {
		t.Fatalf("valid pg_control rejected: ok=%v ctrl=%+v", ok, ctrl)
	}
	if controlCleanShutdown(ctrl, sysID+1) {
		t.Fatal("accepted mismatched system_identifier")
	}

	if _, ok := parseControlData(valid[:pgControlFileSize-1]); ok {
		t.Fatal("accepted truncated pg_control")
	}
	corrupt := append([]byte(nil), valid...)
	corrupt[0] ^= 1
	if _, ok := parseControlData(corrupt); ok {
		t.Fatal("accepted corrupted CRC")
	}

	for _, tc := range []struct {
		name   string
		mutate func([]byte)
	}{
		{"wrong control version", func(b []byte) { binary.LittleEndian.PutUint32(b[pgControlOffVersion:], 1700) }},
		{"wrong maxAlign", func(b []byte) { binary.LittleEndian.PutUint32(b[pgControlOffMaxAlign:], 4) }},
		{"wrong floatFormat", func(b []byte) { binary.LittleEndian.PutUint64(b[pgControlOffFloatFormat:], math.Float64bits(42.0)) }},
		{"state startup", func(b []byte) { binary.LittleEndian.PutUint32(b[pgControlOffState:], 0) }},
		{"state shutdowned in recovery", func(b []byte) { binary.LittleEndian.PutUint32(b[pgControlOffState:], 2) }},
		{"state shutdowning", func(b []byte) { binary.LittleEndian.PutUint32(b[pgControlOffState:], 3) }},
		{"state in crash recovery", func(b []byte) { binary.LittleEndian.PutUint32(b[pgControlOffState:], 4) }},
		{"state in archive recovery", func(b []byte) { binary.LittleEndian.PutUint32(b[pgControlOffState:], 5) }},
		{"state in production", func(b []byte) { binary.LittleEndian.PutUint32(b[pgControlOffState:], 6) }},
		{"timeline 2", func(b []byte) {
			binary.LittleEndian.PutUint32(b[pgControlOffThisTLI:], 2)
			binary.LittleEndian.PutUint32(b[pgControlOffPrevTLI:], 2)
		}},
		{"timeline switch", func(b []byte) { binary.LittleEndian.PutUint32(b[pgControlOffThisTLI:], 2) }},
		{"full_page_writes off", func(b []byte) { b[pgControlOffFullPageWrites] = 0 }},
		{"zero checkpoint", func(b []byte) { binary.LittleEndian.PutUint64(b[pgControlOffCheckPoint:], 0) }},
		{"redo after checkpoint", func(b []byte) { binary.LittleEndian.PutUint64(b[pgControlOffRedo:], 0x02000000) }},
		{"nextXid too small", func(b []byte) { binary.LittleEndian.PutUint64(b[pgControlOffNextXid:], 2) }},
		{"zero control time", func(b []byte) { binary.LittleEndian.PutUint64(b[pgControlOffTime:], 0) }},
		{"zero checkpoint time", func(b []byte) { binary.LittleEndian.PutUint64(b[pgControlOffCheckPointTime:], 0) }},
		{"control time before checkpoint time", func(b []byte) { binary.LittleEndian.PutUint64(b[pgControlOffTime:], 1700000099) }},
		{"minRecoveryPoint set", func(b []byte) { binary.LittleEndian.PutUint64(b[pgControlOffMinRecoveryPoint:], 1) }},
		{"minRecoveryPointTLI set", func(b []byte) { binary.LittleEndian.PutUint32(b[pgControlOffMinRecoveryTLI:], 1) }},
		{"backupStartPoint set", func(b []byte) { binary.LittleEndian.PutUint64(b[pgControlOffBackupStartPoint:], 1) }},
		{"backupEndPoint set", func(b []byte) { binary.LittleEndian.PutUint64(b[pgControlOffBackupEndPoint:], 1) }},
		{"backupEndRequired set", func(b []byte) { b[pgControlOffBackupEndReq] = 1 }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c, ok := parseControlData(syntheticControl(sysID, tc.mutate))
			if ok && controlCleanShutdown(c, sysID) {
				t.Fatalf("accepted unsafe pg_control (%s): %+v", tc.name, c)
			}
		})
	}
}

func TestMatchesArchiveProgram(t *testing.T) {
	digest := pgserver.SHA256()
	if !matchesArchiveProgram("/cache/postgres/"+digest+"/bin/postgres", digest) {
		t.Fatal("rejected primary archive program path")
	}
	if !matchesArchiveProgram("/cache/postgres/"+digest+"-"+nonce()+"/bin/postgres", digest) {
		t.Fatal("rejected replacement archive program path")
	}
	for _, bad := range []string{
		"/usr/bin/postgres",
		"/cache/postgres/" + zeroDigest + "/bin/postgres",
		"/cache/postgres/" + digest + "-nothex/bin/postgres",
		"/cache/postgres/" + digest + "/bin/initdb",
		"/cache/postgres/" + digest + "/postgres",
	} {
		if matchesArchiveProgram(bad, digest) {
			t.Fatalf("accepted unexpected program path %q", bad)
		}
	}
}

func docNode(project, name, title string) truss.Node {
	var fields []truss.Field
	if title != "" {
		fields = []truss.Field{{Name: "title", Value: truss.String(title)}}
	}
	return truss.Node{
		Ref: truss.Ref{
			Type: truss.NodeType{DocumentID: "docs", ModuleID: "docs", RecordID: "Document"},
			Key:  []truss.Value{truss.String(project), truss.String(name)},
		},
		Fields: fields,
	}
}

func docLink(key, srcProject, srcName, dstProject, dstName string) truss.Link {
	return truss.Link{
		LinkRef: truss.LinkRef{
			Type: truss.LinkType{DocumentID: "docs", ModuleID: "docs", RelationshipID: "links"},
			Key:  truss.String(key),
		},
		Source: truss.Ref{
			Type: truss.NodeType{DocumentID: "docs", ModuleID: "docs", RecordID: "Document"},
			Key:  []truss.Value{truss.String(srcProject), truss.String(srcName)},
		},
		Target: truss.Ref{
			Type: truss.NodeType{DocumentID: "docs", ModuleID: "docs", RecordID: "Document"},
			Key:  []truss.Value{truss.String(dstProject), truss.String(dstName)},
		},
	}
}

func readChanges(t *testing.T, ctx context.Context, s *Store, after string) ([]truss.Change, string, error) {
	t.Helper()
	var changes []truss.Change
	var pos string
	err := s.Read(ctx, func(tx pgx.Tx) error {
		var err error
		pos, err = s.Graph().Changes(ctx, tx, after, func(c truss.Change) error {
			changes = append(changes, c)
			return nil
		})
		return err
	})
	return changes, pos, err
}

func wantStartOverEpoch(t *testing.T, err error) {
	t.Helper()
	var reset *truss.StartOverError
	if !errors.As(err, &reset) || reset.Reason != "epoch" {
		t.Fatalf("want StartOverError{epoch}, got %v", err)
	}
}

func copyTree(t *testing.T, src, dst string) {
	t.Helper()
	must(t, filepath.WalkDir(src, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(src, path)
		if err != nil {
			return err
		}
		target := filepath.Join(dst, rel)
		info, err := d.Info()
		if err != nil {
			return err
		}
		if d.IsDir() {
			return os.MkdirAll(target, info.Mode().Perm())
		}
		in, err := os.Open(path)
		if err != nil {
			return err
		}
		defer in.Close()
		out, err := os.OpenFile(target, os.O_CREATE|os.O_EXCL|os.O_WRONLY, info.Mode().Perm())
		if err != nil {
			return err
		}
		if _, err := io.Copy(out, in); err != nil {
			out.Close()
			return err
		}
		return out.Close()
	}))
}

func TestPositionAcrossRestart(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("starting PostgreSQL requires an unprivileged user")
	}
	cacheRoot, err := filepath.Abs("../../../.cache")
	must(t, err)
	must(t, os.MkdirAll(cacheRoot, 0700))
	cacheRoot, err = filepath.EvalSymlinks(cacheRoot)
	must(t, err)
	root, err := os.MkdirTemp(cacheRoot, "local-position-")
	must(t, err)
	t.Cleanup(func() {
		if !t.Failed() {
			must(t, os.RemoveAll(root))
		} else {
			t.Logf("test logs in %s", root)
		}
	})
	ctx := t.Context()
	bundle := prepareBundle(t, ctx, root)
	catalog, err := loadTestCatalog(bundle)
	must(t, err)
	boot, err := prerequisites(root)
	must(t, err)
	baseOpts := func(name string) Options {
		dir := filepath.Join(root, name)
		t.Cleanup(func() { cleanTestServers(t, dir, boot) })
		return Options{Dir: dir, Cache: filepath.Join(root, "cache"), Catalog: catalog}
	}

	t.Run("clean close keeps position and returns exact later changes", func(t *testing.T) {
		o := baseOpts("clean")
		s, err := openTestStore(ctx, o)
		must(t, err)
		must(t, s.Write(ctx, func(tx pgx.Tx) error {
			_, err := s.Graph().Replace(ctx, tx, []truss.Scope{{
				Name:  "alpha",
				Nodes: []truss.Node{docNode("alpha", "a.md", "A1"), docNode("alpha", "b.md", "B1")},
				Links: []truss.Link{docLink("l1", "alpha", "a.md", "alpha", "b.md")},
			}}, truss.ReplaceOptions{})
			return err
		}))
		initial, pos1, err := readChanges(t, ctx, s, "")
		must(t, err)
		if len(initial) != 3 {
			t.Fatalf("want 3 initial items, got %d", len(initial))
		}
		before := snapshot(t, ctx, s)
		gen := s.gen
		rec := s.rec
		must(t, s.Close())

		// Verify real pg_control after clean shutdown matches our parser and store record.
		sysID, err := strconv.ParseUint(rec.Installed.System, 10, 64)
		must(t, err)
		servingInfo, err := os.Lstat(filepath.Join(gen.path, "serving.json"))
		must(t, err)
		ctrl, ok := readControlData(filepath.Join(gen.path, "data"))
		if !ok || !controlCleanShutdown(ctrl, sysID) || ctrl.checkPointTime < servingInfo.ModTime().Unix() {
			t.Fatalf("real clean shutdown pg_control failed verification: ok=%v ctrl=%+v servingUnix=%d",
				ok, ctrl, servingInfo.ModTime().Unix())
		}

		// Reopen cleanly: epoch stays and old position returns no spurious changes.
		s2, err := openTestStore(ctx, o)
		must(t, err)
		after1 := snapshot(t, ctx, s2)
		if s2.gen != gen || after1 != before {
			t.Fatalf("clean reopen changed generation or epochs: %v -> %v", before, after1)
		}
		none, pos2, err := readChanges(t, ctx, s2, pos1)
		must(t, err)
		if len(none) != 0 {
			t.Fatalf("expected 0 changes right after clean reopen, got %d", len(none))
		}

		// Write changes, cleanly close again, reopen again, and resume from pos1 and pos2.
		must(t, s2.Write(ctx, func(tx pgx.Tx) error {
			_, err := s2.Graph().Replace(ctx, tx, []truss.Scope{{
				Name:  "alpha",
				Nodes: []truss.Node{docNode("alpha", "a.md", "A2"), docNode("alpha", "c.md", "C1")},
				Links: []truss.Link{docLink("l2", "alpha", "a.md", "alpha", "c.md")},
			}}, truss.ReplaceOptions{})
			return err
		}))
		must(t, s2.Close())

		s3, err := openTestStore(ctx, o)
		must(t, err)
		defer s3.Close()
		after2 := snapshot(t, ctx, s3)
		if s3.gen != gen || after2 != before {
			t.Fatalf("second clean reopen changed generation or epochs: %v -> %v", before, after2)
		}
		got, pos3, err := readChanges(t, ctx, s3, pos2)
		must(t, err)
		summary := map[string]string{}
		for _, c := range got {
			switch {
			case c.Node != nil:
				title := ""
				for _, f := range c.Node.Fields {
					if f.Name == "title" {
						title = f.Value.Text()
					}
				}
				summary["node:"+c.Node.Key[1].Text()] = title
			case c.Link != nil:
				summary["link:"+c.Link.Key.Text()] = c.Link.Source.Key[1].Text() + "->" + c.Link.Target.Key[1].Text()
			case c.DeletedNode != nil:
				summary["delNode:"+c.DeletedNode.Key[1].Text()] = ""
			case c.DeletedLink != nil:
				summary["delLink:"+c.DeletedLink.Key.Text()] = ""
			}
		}
		want := map[string]string{
			"node:a.md":    "A2",
			"node:c.md":    "C1",
			"link:l2":      "a.md->c.md",
			"delNode:b.md": "",
			"delLink:l1":   "",
		}
		if len(summary) != len(want) {
			t.Fatalf("unexpected delta count: got %v, want %v", summary, want)
		}
		for k, v := range want {
			if summary[k] != v {
				t.Fatalf("delta[%q] = %q, want %q (all: %v)", k, summary[k], v, summary)
			}
		}
		again, _, err := readChanges(t, ctx, s3, pos3)
		must(t, err)
		if len(again) != 0 {
			t.Fatalf("expected 0 changes from latest position, got %d", len(again))
		}
		must(t, s3.Close())
	})

	t.Run("kill -9 then reopen starts over", func(t *testing.T) {
		o := baseOpts("kill9")
		s, err := openTestStore(ctx, o)
		must(t, err)
		must(t, s.Write(ctx, func(tx pgx.Tx) error {
			_, err := s.Graph().Replace(ctx, tx, []truss.Scope{{
				Name:  "alpha",
				Nodes: []truss.Node{docNode("alpha", "a.md", "A1")},
			}}, truss.ReplaceOptions{})
			return err
		}))
		_, pos, err := readChanges(t, ctx, s, "")
		must(t, err)
		before := snapshot(t, ctx, s)
		gen, rec, pid := s.gen, s.rec, s.pid

		// Crash the postmaster abruptly with SIGKILL.
		must(t, unix.Kill(pid, unix.SIGKILL))
		wait, cancel := context.WithTimeout(ctx, testStartupTimeout)
		defer cancel()
		lock, err := takeLock(wait, filepath.Join(gen.path, "server.lock"), rec.Server, false, true)
		must(t, err)
		lock.Close()
		must(t, s.Close())

		ctrl, ok := readControlData(filepath.Join(gen.path, "data"))
		if !ok || ctrl.state == pgDBStateShutdowned {
			t.Fatalf("expected non-shutdown pg_control after SIGKILL: ok=%v ctrl=%+v", ok, ctrl)
		}

		reopened, err := openTestStore(ctx, o)
		must(t, err)
		defer reopened.Close()
		after := snapshot(t, ctx, reopened)
		if reopened.gen != gen || after.source != before.source || after.graph == before.graph {
			t.Fatalf("SIGKILL reopen did not reset graph epoch on same generation: %v -> %v", before, after)
		}
		_, _, err = readChanges(t, ctx, reopened, pos)
		wantStartOverEpoch(t, err)
		all, _, err := readChanges(t, ctx, reopened, "")
		must(t, err)
		if len(all) != 1 {
			t.Fatalf("expected 1 durable node after crash recovery, got %d", len(all))
		}
		must(t, reopened.Close())
	})

	t.Run("copied directory starts over", func(t *testing.T) {
		o := baseOpts("copy-src")
		s, err := openTestStore(ctx, o)
		must(t, err)
		must(t, s.Write(ctx, func(tx pgx.Tx) error {
			_, err := s.Graph().Replace(ctx, tx, []truss.Scope{{
				Name:  "alpha",
				Nodes: []truss.Node{docNode("alpha", "a.md", "A1")},
			}}, truss.ReplaceOptions{})
			return err
		}))
		_, pos, err := readChanges(t, ctx, s, "")
		must(t, err)
		before := snapshot(t, ctx, s)
		gen := s.gen
		must(t, s.Close())

		// 1. Copy the whole store directory to another Dir: gets a fresh generation,
		// so the old position cannot work (ErrNotReady before replace, epoch start-over after).
		copiedDir := filepath.Join(root, "copy-dst")
		copied := Options{Dir: copiedDir, Cache: o.Cache, Catalog: catalog}
		copyTree(t, o.Dir, copied.Dir)
		sCopy, err := openTestStore(ctx, copied)
		must(t, err)
		defer sCopy.Close()
		_, _, err = readChanges(t, ctx, sCopy, pos)
		if !errors.Is(err, truss.ErrNotReady) {
			t.Fatalf("copied Dir before replace: want ErrNotReady, got %v", err)
		}
		must(t, sCopy.Write(ctx, func(tx pgx.Tx) error {
			_, err := sCopy.Graph().Replace(ctx, tx, []truss.Scope{{
				Name:  "alpha",
				Nodes: []truss.Node{docNode("alpha", "a.md", "A1")},
			}}, truss.ReplaceOptions{})
			return err
		}))
		_, _, err = readChanges(t, ctx, sCopy, pos)
		wantStartOverEpoch(t, err)
		must(t, sCopy.Close())

		// 2. Replace only data/ with a clean copy (new data-directory inode while
		// store.json, launch.json, serving.json and pg_control stay intact):
		// must reset the epoch and force start-over.
		dataDir := filepath.Join(gen.path, "data")
		dataCopy := filepath.Join(root, "copy-data-tmp")
		copyTree(t, dataDir, dataCopy)
		must(t, os.RemoveAll(dataDir))
		must(t, os.Rename(dataCopy, dataDir))

		reopened, err := openTestStore(ctx, o)
		must(t, err)
		defer reopened.Close()
		after := snapshot(t, ctx, reopened)
		if reopened.gen != gen || after.graph == before.graph {
			t.Fatalf("copied data/ did not reset graph epoch: %v -> %v", before, after)
		}
		_, _, err = readChanges(t, ctx, reopened, pos)
		wantStartOverEpoch(t, err)
		must(t, reopened.Close())
	})

	t.Run("position before lost writes starts over", func(t *testing.T) {
		// Case A: position taken before writes that are lost in a crash (kill -9).
		o := baseOpts("lost-crash")
		s, err := openTestStore(ctx, o)
		must(t, err)
		must(t, s.Write(ctx, func(tx pgx.Tx) error {
			_, err := s.Graph().Replace(ctx, tx, []truss.Scope{{
				Name:  "alpha",
				Nodes: []truss.Node{docNode("alpha", "keep.md", "Keep")},
			}}, truss.ReplaceOptions{})
			return err
		}))
		_, posBefore, err := readChanges(t, ctx, s, "")
		must(t, err)
		gen, rec, pid := s.gen, s.rec, s.pid

		// Start a replace that writes new rows and obtains an xid, then kill -9 before commit.
		tx, err := s.pool.BeginTx(ctx, pgx.TxOptions{IsoLevel: pgx.ReadCommitted, AccessMode: pgx.ReadWrite})
		must(t, err)
		_, err = s.Graph().Replace(ctx, tx, []truss.Scope{{
			Name:  "alpha",
			Nodes: []truss.Node{docNode("alpha", "keep.md", "Keep"), docNode("alpha", "lost.md", "Lost")},
		}}, truss.ReplaceOptions{})
		must(t, err)
		must(t, unix.Kill(pid, unix.SIGKILL))
		wait, cancel := context.WithTimeout(ctx, testStartupTimeout)
		defer cancel()
		lock, err := takeLock(wait, filepath.Join(gen.path, "server.lock"), rec.Server, false, true)
		must(t, err)
		lock.Close()
		_ = tx.Rollback(ctx)
		must(t, s.Close())

		reopened, err := openTestStore(ctx, o)
		must(t, err)
		_, _, err = readChanges(t, ctx, reopened, posBefore)
		wantStartOverEpoch(t, err)
		all, _, err := readChanges(t, ctx, reopened, "")
		must(t, err)
		if len(all) != 1 || all[0].Node == nil || all[0].Node.Key[1].Text() != "keep.md" {
			t.Fatalf("unexpected graph after lost in-flight write: %+v", all)
		}
		must(t, reopened.Close())

		// Case B: position taken before committed writes that are later lost by
		// restoring a cleanly shut down pre-write copy of data/.
		o2 := baseOpts("lost-restore")
		s1, err := openTestStore(ctx, o2)
		must(t, err)
		must(t, s1.Write(ctx, func(tx pgx.Tx) error {
			_, err := s1.Graph().Replace(ctx, tx, []truss.Scope{{
				Name:  "alpha",
				Nodes: []truss.Node{docNode("alpha", "v1.md", "V1")},
			}}, truss.ReplaceOptions{})
			return err
		}))
		_, posPreWrite, err := readChanges(t, ctx, s1, "")
		must(t, err)
		gen2 := s1.gen
		must(t, s1.Close())

		// Save a clean shutdown copy of data/ before the next write.
		backupData := filepath.Join(root, "lost-restore-backup")
		copyTree(t, filepath.Join(gen2.path, "data"), backupData)

		// Reopen cleanly, commit more writes, and record a position after them too.
		s2, err := openTestStore(ctx, o2)
		must(t, err)
		must(t, s2.Write(ctx, func(tx pgx.Tx) error {
			_, err := s2.Graph().Replace(ctx, tx, []truss.Scope{{
				Name:  "alpha",
				Nodes: []truss.Node{docNode("alpha", "v1.md", "V1"), docNode("alpha", "v2.md", "V2")},
			}}, truss.ReplaceOptions{})
			return err
		}))
		delta, posPostWrite, err := readChanges(t, ctx, s2, posPreWrite)
		must(t, err)
		if len(delta) != 1 || delta[0].Node == nil || delta[0].Node.Key[1].Text() != "v2.md" {
			t.Fatalf("expected v2.md delta before restore, got %+v", delta)
		}
		must(t, s2.Close())

		// Lose the committed v2.md write by restoring the earlier clean data/.
		dataDir2 := filepath.Join(gen2.path, "data")
		must(t, os.RemoveAll(dataDir2))
		must(t, os.Rename(backupData, dataDir2))

		s3, err := openTestStore(ctx, o2)
		must(t, err)
		defer s3.Close()
		_, _, err = readChanges(t, ctx, s3, posPreWrite)
		wantStartOverEpoch(t, err)
		_, _, err = readChanges(t, ctx, s3, posPostWrite)
		wantStartOverEpoch(t, err)
		restored, _, err := readChanges(t, ctx, s3, "")
		must(t, err)
		if len(restored) != 1 || restored[0].Node == nil || restored[0].Node.Key[1].Text() != "v1.md" {
			t.Fatalf("expected only v1.md after restore, got %+v", restored)
		}
		must(t, s3.Close())
	})

	t.Run("missing or mismatched metadata and unfinished recovery start over", func(t *testing.T) {
		o := baseOpts("doubt")
		s, err := openTestStore(ctx, o)
		must(t, err)
		must(t, s.Write(ctx, func(tx pgx.Tx) error {
			_, err := s.Graph().Replace(ctx, tx, []truss.Scope{{
				Name:  "alpha",
				Nodes: []truss.Node{docNode("alpha", "a.md", "A1")},
			}}, truss.ReplaceOptions{})
			return err
		}))
		_, pos, err := readChanges(t, ctx, s, "")
		must(t, err)
		gen := s.gen
		rec := s.rec
		must(t, s.Close())

		reopenExpectReset := func(name string) {
			t.Helper()
			s, err := openTestStore(ctx, o)
			must(t, err)
			defer s.Close()
			if s.gen != gen {
				t.Fatalf("%s: expected same generation, got %v", name, s.gen)
			}
			_, _, err = readChanges(t, ctx, s, pos)
			wantStartOverEpoch(t, err)
			_, pos, err = readChanges(t, ctx, s, "")
			must(t, err)
			must(t, s.Close())
		}

		// 1. Missing serving.json resets the epoch.
		must(t, os.Remove(filepath.Join(gen.path, "serving.json")))
		reopenExpectReset("missing serving.json")

		// 2. Unreadable serving.json fails cleanRestart (and clearLaunch rebuilds rather than keeping epoch).
		servingPath := filepath.Join(gen.path, "serving.json")
		must(t, os.Chmod(servingPath, 0000))
		if got := cleanRestart(gen, rec, boot); got.epoch != "" {
			t.Fatalf("unreadable serving.json kept epoch: %+v", got)
		}
		must(t, os.Chmod(servingPath, 0600))

		// 3. Unreadable pg_control fails cleanRestart.
		ctrlPath := filepath.Join(gen.path, "data", "global", "pg_control")
		must(t, os.Chmod(ctrlPath, 0000))
		if got := cleanRestart(gen, rec, boot); got.epoch != "" {
			t.Fatalf("unreadable pg_control kept epoch: %+v", got)
		}
		must(t, os.Chmod(ctrlPath, 0600))

		// 4. Mismatched epoch in serving.json resets the epoch.
		l, err := loadLaunch(gen)
		must(t, err)
		srv, err := loadServing(gen, l)
		must(t, err)
		srv.Epoch = "00000000-0000-0000-0000-000000000000"
		must(t, record(servingPath, srv))
		reopenExpectReset("mismatched serving.json epoch")

		// 5. Different DataID.Device within the same boot resets the epoch.
		l, err = loadLaunch(gen)
		must(t, err)
		l.DataID.Device++
		must(t, record(filepath.Join(gen.path, "launch.json"), l))
		reopenExpectReset("different DataID.Device on same boot")

		// 6. Launch naming a different pgserver archive digest resets the epoch.
		l, err = loadLaunch(gen)
		must(t, err)
		l.Program = filepath.Join(o.Cache, "postgres", zeroDigest, "bin", "postgres")
		must(t, record(filepath.Join(gen.path, "launch.json"), l))
		reopenExpectReset("different archive program in launch.json")

		// 7. Different Boot (simulated reboot) with unchanged DataID.Inode keeps the epoch.
		l, err = loadLaunch(gen)
		must(t, err)
		l.Boot = "previous-boot"
		l.DataID.Device++
		must(t, record(filepath.Join(gen.path, "launch.json"), l))
		s, err = openTestStore(ctx, o)
		must(t, err)
		delta, nextPos, err := readChanges(t, ctx, s, pos)
		must(t, err)
		if len(delta) != 0 {
			t.Fatalf("cross-boot clean reopen returned unexpected delta: %+v", delta)
		}
		pos = nextPos
		must(t, s.Close())

		// 8. Unfinished recovery (DB_SHUTDOWNED_IN_RECOVERY in pg_control) resets the epoch.
		rawCtrl, err := os.ReadFile(ctrlPath)
		must(t, err)
		binary.LittleEndian.PutUint32(rawCtrl[pgControlOffState:], 2) // DB_SHUTDOWNED_IN_RECOVERY
		binary.LittleEndian.PutUint32(rawCtrl[pgControlOffCRC:], crc32.Checksum(rawCtrl[:pgControlOffCRC], crc32cTable))
		must(t, os.WriteFile(ctrlPath, rawCtrl, 0600))
		reopenExpectReset("DB_SHUTDOWNED_IN_RECOVERY")

		// 9. Archive recovery (recovery.signal + restore_command = 'false') advances
		// timeline to 2 and resets the epoch on reopen, and also keeps resetting on
		// subsequent reopens because timeline is no longer 1.
		autoConf := filepath.Join(gen.path, "data", "postgresql.auto.conf")
		must(t, os.WriteFile(autoConf, []byte("hot_standby = off\nrestore_command = 'false'\n"), 0600))
		must(t, os.WriteFile(filepath.Join(gen.path, "data", "recovery.signal"), nil, 0600))
		reopenExpectReset("archive recovery via recovery.signal")
		reopenExpectReset("post-recovery timeline 2")
	})

	t.Run("shutdown checkpoint earlier than serving.json starts over", func(t *testing.T) {
		o := baseOpts("checkpoint-time")
		s, err := openTestStore(ctx, o)
		must(t, err)
		must(t, s.Write(ctx, func(tx pgx.Tx) error {
			_, err := s.Graph().Replace(ctx, tx, []truss.Scope{{
				Name:  "alpha",
				Nodes: []truss.Node{docNode("alpha", "a.md", "A1")},
			}}, truss.ReplaceOptions{})
			return err
		}))
		_, pos, err := readChanges(t, ctx, s, "")
		must(t, err)
		before := snapshot(t, ctx, s)
		gen := s.gen
		must(t, s.Close())

		// Simulate a data-only in-place restore whose shutdown checkpoint predates
		// the current launch's serving.json, while keeping data/'s inode intact.
		servingPath := filepath.Join(gen.path, "serving.json")
		ctrl, ok := readControlData(filepath.Join(gen.path, "data"))
		if !ok {
			t.Fatal("could not read real pg_control")
		}
		newer := time.Unix(ctrl.checkPointTime+10, 0)
		must(t, os.Chtimes(servingPath, newer, newer))

		reopened, err := openTestStore(ctx, o)
		must(t, err)
		defer reopened.Close()
		after := snapshot(t, ctx, reopened)
		if reopened.gen != gen || after.graph == before.graph {
			t.Fatalf("stale checkpoint time did not reset graph epoch: %v -> %v", before, after)
		}
		_, _, err = readChanges(t, ctx, reopened, pos)
		wantStartOverEpoch(t, err)
		must(t, reopened.Close())
	})

	t.Run("deleting serving.json while stopped forces reset after in-place restore", func(t *testing.T) {
		o := baseOpts("inplace-reset")
		s1, err := openTestStore(ctx, o)
		must(t, err)
		must(t, s1.Write(ctx, func(tx pgx.Tx) error {
			_, err := s1.Graph().Replace(ctx, tx, []truss.Scope{{
				Name:  "alpha",
				Nodes: []truss.Node{docNode("alpha", "v1.md", "V1")},
			}}, truss.ReplaceOptions{})
			return err
		}))
		gen := s1.gen
		must(t, s1.Close())

		// Back up data/, launch.json and serving.json (including mtimes) at v1.
		backupDir := filepath.Join(root, "inplace-backup")
		copyTree(t, filepath.Join(gen.path, "data"), filepath.Join(backupDir, "data"))
		backupLaunch, err := os.ReadFile(filepath.Join(gen.path, "launch.json"))
		must(t, err)
		backupServing, err := os.ReadFile(filepath.Join(gen.path, "serving.json"))
		must(t, err)
		backupServingInfo, err := os.Lstat(filepath.Join(gen.path, "serving.json"))
		must(t, err)

		// Reopen cleanly, write v2, capture a position after v2, then close cleanly.
		s2, err := openTestStore(ctx, o)
		must(t, err)
		must(t, s2.Write(ctx, func(tx pgx.Tx) error {
			_, err := s2.Graph().Replace(ctx, tx, []truss.Scope{{
				Name:  "alpha",
				Nodes: []truss.Node{docNode("alpha", "v1.md", "V1"), docNode("alpha", "v2.md", "V2")},
			}}, truss.ReplaceOptions{})
			return err
		}))
		_, posAfterV2, err := readChanges(t, ctx, s2, "")
		must(t, err)
		must(t, s2.Close())

		// Restore data/ IN PLACE (preserving data/'s exact inode) and restore the
		// older launch.json and serving.json with preserved mtime (simulating an
		// in-place whole-generation restore or snapshot rollback).
		dataDir := filepath.Join(gen.path, "data")
		beforeDataInfo, err := os.Lstat(dataDir)
		must(t, err)
		entries, err := os.ReadDir(dataDir)
		must(t, err)
		for _, entry := range entries {
			must(t, os.RemoveAll(filepath.Join(dataDir, entry.Name())))
		}
		copyTree(t, filepath.Join(backupDir, "data"), dataDir)
		afterDataInfo, err := os.Lstat(dataDir)
		must(t, err)
		if identity(beforeDataInfo) != identity(afterDataInfo) {
			t.Fatal("in-place restore test did not preserve data/ inode")
		}
		must(t, os.WriteFile(filepath.Join(gen.path, "launch.json"), backupLaunch, 0600))
		must(t, os.WriteFile(filepath.Join(gen.path, "serving.json"), backupServing, 0600))
		must(t, os.Chtimes(filepath.Join(gen.path, "serving.json"), backupServingInfo.ModTime(), backupServingInfo.ModTime()))

		// Documented operator recovery step: delete serving.json while stopped.
		must(t, os.Remove(filepath.Join(gen.path, "serving.json")))

		// Reopen and advance past the old position's xid with several replaces:
		// the old position must still be rejected with StartOverError{epoch},
		// never silently accepted as caught up.
		s3, err := openTestStore(ctx, o)
		must(t, err)
		defer s3.Close()
		for i := range 8 {
			name := "r" + strconv.Itoa(i) + ".md"
			must(t, s3.Write(ctx, func(tx pgx.Tx) error {
				_, err := s3.Graph().Replace(ctx, tx, []truss.Scope{{
					Name:  "alpha",
					Nodes: []truss.Node{docNode("alpha", "v1.md", "V1"), docNode("alpha", name, name)},
				}}, truss.ReplaceOptions{})
				return err
			}))
		}
		_, _, err = readChanges(t, ctx, s3, posAfterV2)
		wantStartOverEpoch(t, err)
		must(t, s3.Close())
	})
}
