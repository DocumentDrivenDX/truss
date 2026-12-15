// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

// graph.apply_batch through the Go host
// (docs/helix/02-design/graph-copy-batch-write.md). Requires
// TRUSS_TEST_DATABASE_URL (see scripts/with-host-test-cluster.py).

import (
	"errors"
	"os"
	"testing"

	"github.com/jackc/pgx/v5"
)

func TestApplyBatch(t *testing.T) {
	ctx := t.Context()
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	c, _ := testCatalogBundle(t)
	url := databaseURL(t, "go_apply_batch", "")
	db, err := pgx.Connect(ctx, url)
	must(err)
	defer func() {
		must(db.Close(ctx))
		admin, err := pgx.Connect(ctx, os.Getenv("TRUSS_TEST_DATABASE_URL"))
		must(err)
		defer admin.Close(ctx)
		_, err = admin.Exec(ctx, "DROP DATABASE go_apply_batch")
		must(err)
		_, err = admin.Exec(ctx, "DROP ROLE truss_local_graph,truss_local_registrar,truss_local_reader,truss_local_writer,truss_local_owner,truss_local_registration")
		must(err)
	}()
	tx, err := db.Begin(ctx)
	must(err)
	must(c.install(ctx, tx, "allow"))
	must(tx.Commit(ctx))
	cfg := db.Config()
	cfg.User = "truss_local_graph"
	cfg.RuntimeParams["timezone"] = "UTC"
	person, err := pgx.ConnectConfig(ctx, cfg)
	must(err)
	defer person.Close(ctx)
	g := NewGraph(c)

	node := func(id, title string) Node {
		return Node{Ref: Ref{NodeType{"docs", "docs", "Document"}, []Value{String("p"), String(id)}}, Fields: []Field{{"title", String(title)}}}
	}
	link := func(key string, from, to Node) Link {
		return Link{LinkRef: LinkRef{LinkType{"docs", "docs", "links"}, String(key)}, Source: from.Ref, Target: to.Ref, Fields: []Field{{"kind", String("cites")}}}
	}
	linkRef := func(key string) LinkRef { return LinkRef{LinkType{"docs", "docs", "links"}, String(key)} }
	copyAll := func(after string) ([]Change, string) {
		t.Helper()
		read, err := person.Begin(ctx)
		must(err)
		defer read.Rollback(ctx)
		var items []Change
		pos, err := g.Changes(ctx, read, after, func(item Change) error { items = append(items, item); return nil })
		must(err)
		return items, pos
	}
	// Each batch owns one short transaction: commit it, then advance the
	// source checkpoint. A refused part rolls its own transaction back.
	apply := func(b Batch, commit bool) (*BatchResult, error) {
		t.Helper()
		write, err := person.Begin(ctx)
		must(err)
		res, err := g.ApplyBatch(ctx, write, b)
		if err != nil || !commit {
			must(write.Rollback(ctx))
		} else {
			must(write.Commit(ctx))
		}
		return res, err
	}
	refuse := func(b Batch) error {
		t.Helper()
		write, err := person.Begin(ctx)
		must(err)
		_, err = g.ApplyBatch(ctx, write, b)
		// The savepoint cleanup left the caller's transaction usable.
		var probe int
		must(write.QueryRow(ctx, "SELECT 1").Scan(&probe))
		must(write.Rollback(ctx))
		return err
	}

	one, two, three := node("1", "first"), node("2", "second"), node("3", "third")
	firstPart := Batch{PutNodes: []Node{one, two}, PutLinks: []Link{link("one", one, two)}}
	secondPart := Batch{PutNodes: []Node{three}, PutLinks: []Link{link("two", two, three)}}

	result, err := apply(firstPart, true)
	must(err)
	if *result != (BatchResult{Created: 3}) {
		t.Fatal(result)
	}
	items, pos := copyAll("")
	if len(items) != 3 || pos == "" {
		t.Fatalf("first part: %d items %q", len(items), pos)
	}

	// A later part commits after the reader's snapshot; the reader resumes
	// from its saved position instead of starting over.
	result, err = apply(secondPart, true)
	must(err)
	if *result != (BatchResult{Created: 2}) {
		t.Fatal(result)
	}
	items, posAfterSecond := copyAll(pos)
	if len(items) != 2 || posAfterSecond == "" || posAfterSecond == pos {
		t.Fatalf("resume after second part: %d items %q", len(items), posAfterSecond)
	}
	for _, item := range items {
		if item.Node != nil && item.Node.Key[1] == String("3") {
			continue
		}
		if item.Link == nil || item.Link.LinkRef.Key != String("two") {
			t.Fatal(items)
		}
	}
	beforeEdit := posAfterSecond

	// One batch changes a value and deletes the link naming the old target.
	result, err = apply(Batch{PutNodes: []Node{node("1", "edited")}, DeleteLinks: []LinkRef{linkRef("one")}}, true)
	must(err)
	if *result != (BatchResult{Changed: 1, Deleted: 1}) {
		t.Fatal(result)
	}
	items, _ = copyAll(beforeEdit)
	var edited, removed bool
	for _, item := range items {
		if item.Node != nil && item.Node.Key[1] == String("1") && item.Node.Fields[0].Value == String("edited") {
			edited = true
		}
		if item.DeletedLink != nil && item.DeletedLink.Key == String("one") {
			removed = true
		}
	}
	if !edited || !removed {
		t.Fatalf("edit batch: edited=%v removed=%v %+v", edited, removed, items)
	}

	// Deleting a node and its surviving incident link together is valid.
	live, _ := copyAll("")
	if len(live) != 4 {
		t.Fatalf("live before delete: %d", len(live))
	}
	result, err = apply(Batch{DeleteNodes: []Ref{three.Ref}, DeleteLinks: []LinkRef{linkRef("two")}}, true)
	must(err)
	if *result != (BatchResult{Deleted: 2}) {
		t.Fatal(result)
	}
	items, _ = copyAll(beforeEdit)
	var goneNode, goneLink bool
	for _, item := range items {
		if item.DeletedNode != nil && item.DeletedNode.Key[1] == String("3") {
			goneNode = true
		}
		if item.DeletedLink != nil && item.DeletedLink.Key == String("two") {
			goneLink = true
		}
	}
	if !goneNode || !goneLink {
		t.Fatalf("delete batch: %v %v %+v", goneNode, goneLink, items)
	}

	// A refused part writes nothing: the savepoint rolls back and the caller's
	// transaction stays usable, and a fresh copy matches the last commit.
	preRefusal, _ := copyAll("")
	err = refuse(Batch{PutLinks: []Link{link("bad", node("9", "ghost"), one)}})
	var e *BatchError
	if !errors.As(err, &e) || e.Reason != "missing_end" {
		t.Fatalf("want missing_end, got %v", err)
	}
	after, _ := copyAll("")
	if len(after) != len(preRefusal) {
		t.Fatalf("refusal changed the graph: %d vs %d", len(after), len(preRefusal))
	}

	// Local refusals never reach the database.
	_, err = apply(Batch{PutNodes: make([]Node, BatchMaxOperations+1)}, false)
	if !errors.As(err, &e) || e.Reason != "too_large" {
		t.Fatalf("want too_large, got %v", err)
	}
	_, err = apply(Batch{PutNodes: []Node{{Ref: one.Ref, Fields: []Field{{"title", Value{}}}}}}, false)
	if !errors.As(err, &e) || e.Reason != "invalid" || len(e.Diagnostics) != 1 ||
		e.Diagnostics[0].Array != "putNodes" || e.Diagnostics[0].Index != 0 || len(e.Diagnostics[0].Fields) != 1 || e.Diagnostics[0].Fields[0] != "title" {
		t.Fatalf("want invalid field diagnostic, got %#v %v", err, e)
	}
	_, posFinal := copyAll("")
	if posFinal == "" {
		t.Fatal("positions stopped after local refusals")
	}
}
