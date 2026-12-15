// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

// graph.apply_batch through the Go host
// (docs/helix/02-design/graph-copy-batch-write.md). Requires
// TRUSS_TEST_DATABASE_URL (see scripts/with-host-test-cluster.py).

import (
	"context"
	"errors"
	"fmt"
	"os"
	"reflect"
	"strings"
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
		// The savepoint cleanup left the caller's transaction usable; the
		// caller commits the clean transaction instead of resending.
		var probe int
		must(write.QueryRow(ctx, "SELECT 1").Scan(&probe))
		must(write.Commit(ctx))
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
	var seenNode3, seenLinkTwo bool
	for _, item := range items {
		switch {
		case item.Node != nil:
			n := item.Node
			if seenNode3 || n.Type != (NodeType{"docs", "docs", "Document"}) ||
				len(n.Key) != 2 || n.Key[0] != String("p") || n.Key[1] != String("3") ||
				len(n.Fields) != 1 || n.Fields[0].Name != "title" || n.Fields[0].Value != String("third") {
				t.Fatal(items)
			}
			seenNode3 = true
		case item.Link != nil:
			l := item.Link
			if seenLinkTwo || l.LinkRef.Key != String("two") ||
				l.Source.Type != (NodeType{"docs", "docs", "Document"}) || len(l.Source.Key) != 2 ||
				l.Source.Key[1] != String("2") || len(l.Target.Key) != 2 || l.Target.Key[1] != String("3") ||
				len(l.Fields) != 1 || l.Fields[0].Name != "kind" || l.Fields[0].Value != String("cites") {
				t.Fatal(items)
			}
			seenLinkTwo = true
		default:
			t.Fatal(items)
		}
	}
	if !seenNode3 || !seenLinkTwo {
		t.Fatalf("resumed items are not two distinct identities: %+v", items)
	}

	// Max-one outgoing holds across batches: node 1 already carries link
	// "one", so a second distinct outgoing link is refused with the qualified
	// relationship tuple decoded from the runtime's three-part array.
	var e *BatchError
	preMultiplicity, _ := copyAll("")
	err = refuse(Batch{PutLinks: []Link{link("dup", one, three)}})
	if !errors.As(err, &e) || e.Reason != "multiplicity" {
		t.Fatalf("want multiplicity, got %v", err)
	}
	if len(e.Diagnostics) != 1 || e.Truncated {
		t.Fatalf("multiplicity diagnostics: %#v", e)
	}
	d := e.Diagnostics[0]
	wantRel := QualifiedRelationship{DocumentID: "docs", ModuleID: "docs", RelationshipID: "links"}
	if d.Array != "putLinks" || d.Index != 0 || d.Side != "source" ||
		d.Relationship == nil || *d.Relationship != wantRel {
		t.Fatalf("multiplicity diagnostic: %#v", d)
	}
	afterMultiplicity, _ := copyAll("")
	if !reflect.DeepEqual(afterMultiplicity, preMultiplicity) {
		t.Fatalf("refusal changed the graph:\n%+v\n%+v", afterMultiplicity, preMultiplicity)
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

	// A refused part writes nothing: the savepoint rolls back, the caller's
	// transaction stays usable and may commit, and a corrected retry resumes
	// from the saved cursor with both identities present.
	preRefusal, cursor := copyAll("")
	err = refuse(Batch{PutLinks: []Link{link("bad", node("9", "ghost"), one)}})
	if !errors.As(err, &e) || e.Reason != "missing_end" {
		t.Fatalf("want missing_end, got %v", err)
	}
	after, _ := copyAll("")
	if !reflect.DeepEqual(after, preRefusal) {
		t.Fatalf("refusal changed the graph:\n%+v\n%+v", after, preRefusal)
	}
	result, err = apply(Batch{
		PutNodes: []Node{node("9", "ghost")},
		PutLinks: []Link{link("bad", node("9", "ghost"), one)},
	}, true)
	must(err)
	if *result != (BatchResult{Created: 2}) {
		t.Fatal(result)
	}
	items, _ = copyAll(cursor)
	if len(items) != 2 {
		t.Fatalf("retry resumed %d items: %+v", len(items), items)
	}
	var seenGhost, seenBad bool
	for _, item := range items {
		if item.Node != nil && len(item.Node.Key) == 2 && item.Node.Key[1] == String("9") &&
			item.Node.Fields[0].Value == String("ghost") {
			seenGhost = true
			continue
		}
		if item.Link != nil && item.Link.LinkRef.Key == String("bad") &&
			len(item.Link.Source.Key) == 2 && item.Link.Source.Key[1] == String("9") &&
			len(item.Link.Target.Key) == 2 && item.Link.Target.Key[1] == String("1") {
			seenBad = true
			continue
		}
		t.Fatal(items)
	}
	if !seenGhost || !seenBad {
		t.Fatalf("retry did not resume both identities: %+v", items)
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

// TestApplyBatchWireLimits measures batch sizes under Weft wire semantics:
// U+2028 rides as literal UTF-8, an oversized cell refuses the batch on its
// own, and a flood of nodes sharing one large value stops at the limit.
func TestApplyBatchWireLimits(t *testing.T) {
	ctx := t.Context()
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	c, _ := testCatalogBundle(t)
	url := databaseURL(t, "go_apply_batch_wire", "")
	db, err := pgx.Connect(ctx, url)
	must(err)
	defer func() {
		must(db.Close(ctx))
		admin, err := pgx.Connect(ctx, os.Getenv("TRUSS_TEST_DATABASE_URL"))
		must(err)
		defer admin.Close(ctx)
		_, err = admin.Exec(ctx, "DROP DATABASE go_apply_batch_wire")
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
	apply := func(b Batch) error {
		t.Helper()
		write, err := person.Begin(ctx)
		must(err)
		_, err = g.ApplyBatch(ctx, write, b)
		if err != nil {
			must(write.Rollback(ctx))
			return err
		}
		must(write.Commit(ctx))
		return nil
	}
	node := func(id, title string) Node {
		return Node{Ref: Ref{NodeType{"docs", "docs", "Document"}, []Value{String("p"), String(id)}}, Fields: []Field{{"title", String(title)}}}
	}
	var e *BatchError

	// Under wire semantics three 120k-character U+2028 titles fit the limit;
	// Go's escaping would report them nearly twice the size and refuse a
	// batch the runtime accepts.
	lineSep := strings.Repeat("\u2028", 120_000)
	must(apply(Batch{PutNodes: []Node{node("a", lineSep), node("b", lineSep), node("c", lineSep)}}))
	read, err := person.Begin(ctx)
	must(err)
	var titles int
	_, err = g.Changes(ctx, read, "", func(item Change) error {
		if item.Node != nil {
			titles++
			if item.Node.Fields[0].Value != String(lineSep) {
				t.Fatal("U+2028 title did not survive the round trip")
			}
		}
		return nil
	})
	must(err)
	must(read.Rollback(ctx))
	if titles != 3 {
		t.Fatalf("wire-fit batch applied %d nodes", titles)
	}

	// One cell larger than the whole limit refuses the batch as too_large.
	err = apply(Batch{PutNodes: []Node{node("big", strings.Repeat("x", BatchMaxBytes))}})
	if !errors.As(err, &e) || e.Reason != "too_large" {
		t.Fatalf("want too_large for oversize cell, got %v", err)
	}

	// Nodes sharing one large value stop charging at the limit instead of
	// materializing the whole document first.
	shared := String(strings.Repeat("v", 1<<20))
	flood := make([]Node, BatchMaxOperations)
	for i := range flood {
		flood[i] = Node{
			Ref:    Ref{NodeType{"docs", "docs", "Document"}, []Value{String("p"), String(fmt.Sprint(i))}},
			Fields: []Field{{"title", shared}},
		}
	}
	err = apply(Batch{PutNodes: flood})
	if !errors.As(err, &e) || e.Reason != "too_large" {
		t.Fatalf("want too_large for shared-value flood, got %v", err)
	}
}

// TestBatchWireCosts pins the incremental sizing helpers against wireJSON's
// actual output, including U+2028, escaped backslashes, quotes, newlines and
// control characters in keys, field names and cells.
func TestBatchWireCosts(t *testing.T) {
	nasty := "a\u2028b\\c\"d\n\u0001é"
	keys := []Value{String("p"), String(nasty)}
	values := map[string]Value{"ti\u2028tle": String(nasty), "other": String("x")}
	typ := [3]string{"docs", "docs", "Document"}
	source := Ref{NodeType{"docs", "docs", "Document"}, keys}
	target := Ref{NodeType{"docs", "docs", "Document"}, []Value{String("q")}}
	linkKey := String(nasty)
	linkTyp := [3]string{"docs", "docs", "links"}
	deleteKey := String("del\u2028ete")

	nodeDoc := object{"type": typ, "key": nonNil(keys), "values": values}
	refDoc := batchRef(source)
	linkDoc := object{"type": linkTyp, "key": [1]Value{linkKey}, "values": values,
		"source": batchRef(source), "target": batchRef(target)}
	deleteDoc := object{"type": linkTyp, "key": [1]Value{deleteKey}}
	empty := object{"putNodes": []object{}, "putLinks": []object{}, "deleteNodes": []object{}, "deleteLinks": []object{}}

	wire := func(v any) string {
		t.Helper()
		raw, err := wireJSON(v)
		if err != nil {
			t.Fatal(err)
		}
		return string(raw)
	}
	if got, want := batchEnvelopeCost, wireLen(wire(empty)); got != want {
		t.Fatalf("envelope cost %d vs %d", got, want)
	}
	for _, pair := range []struct {
		name string
		got  int
		doc  any
	}{
		{"node", nodeEntryCost(typ, keys, values), nodeDoc},
		{"ref", refCost(source), refDoc},
		{"link", linkEntryCost(linkTyp, linkKey, source, target, values), linkDoc},
		{"deleteLink", deleteLinkCost(linkTyp, deleteKey), deleteDoc},
	} {
		if want := wireLen(wire(pair.doc)); pair.got != want {
			t.Fatalf("%s cost %d vs %d", pair.name, pair.got, want)
		}
	}
	// Whole-document pricing including inter-item commas.
	input := object{
		"putNodes":    []object{nodeDoc, nodeDoc},
		"putLinks":    []object{linkDoc},
		"deleteNodes": []object{refDoc},
		"deleteLinks": []object{deleteDoc},
	}
	want := batchEnvelopeCost + 2*nodeEntryCost(typ, keys, values) + 1 +
		linkEntryCost(linkTyp, linkKey, source, target, values) +
		refCost(source) + deleteLinkCost(linkTyp, deleteKey)
	if got := wireLen(wire(input)); got != want {
		t.Fatalf("document cost %d vs %d", got, want)
	}
}

// TestApplyBatchDiagnosticBounds keeps host diagnostics inside the runtime's
// envelope: field lists clip to five names with Truncated set, a field list
// over the budget drops its fields with Truncated set, and one entry given up
// on entirely stops all later listings, like runtime_graph_batch_refusal.
// More than 100 refused entries stop listing too. Invalid batches return
// before any statement runs, so no database is needed.
func TestApplyBatchDiagnosticBounds(t *testing.T) {
	ctx := context.Background()
	g := &Graph{}
	var e *BatchError

	clipped := Node{Ref: Ref{NodeType{"docs", "docs", "Document"}, []Value{String("p"), String("1")}}}
	for _, name := range []string{"f6", "f5", "f4", "f3", "f2", "f1"} {
		clipped.Fields = append(clipped.Fields, Field{name, Value{}})
	}
	_, err := g.ApplyBatch(ctx, nil, Batch{PutNodes: []Node{clipped}})
	if !errors.As(err, &e) || e.Reason != "invalid" || !e.Truncated {
		t.Fatalf("want truncated invalid, got %v", err)
	}
	if len(e.Diagnostics) != 1 || len(e.Diagnostics[0].Fields) != 5 {
		t.Fatalf("clipped diagnostics: %#v", e.Diagnostics)
	}

	// A field list that outruns the diagnostic budget keeps its entry with
	// the fields dropped and Truncated set; later entries still list.
	badNode := func(id, name string) Node {
		return Node{Ref: Ref{NodeType{"docs", "docs", "Document"}, []Value{String("p"), String(id)}},
			Fields: []Field{{name, Value{}}}}
	}
	long, wide := strings.Repeat("x", 40_000), strings.Repeat("y", 40_000)
	_, err = g.ApplyBatch(ctx, nil, Batch{PutNodes: []Node{badNode("1", long), badNode("2", wide), badNode("3", "f3")}})
	if !errors.As(err, &e) || e.Reason != "invalid" || !e.Truncated {
		t.Fatalf("want truncated invalid, got %v", err)
	}
	if len(e.Diagnostics) != 3 || len(e.Diagnostics[0].Fields) != 1 || e.Diagnostics[0].Fields[0] != long {
		t.Fatalf("budget-dropped diagnostics: %#v", e.Diagnostics)
	}
	if len(e.Diagnostics[1].Fields) != 0 {
		t.Fatalf("second diagnostic kept over-budget fields: %#v", e.Diagnostics[1])
	}
	if len(e.Diagnostics[2].Fields) != 1 || e.Diagnostics[2].Fields[0] != "f3" {
		t.Fatalf("listing stopped after a field drop: %#v", e.Diagnostics)
	}

	// Once one entry cannot fit at all, the budget is spent and no later
	// entry lists. Size the first diagnostic to fill the budget exactly so
	// any follow-up must be given up on.
	base, berr := wireJSON(BatchDiagnostic{Array: "putNodes", Index: 0, Fields: []string{""}})
	if berr != nil {
		t.Fatal(berr)
	}
	filler := strings.Repeat("z", batchDiagnosticBudget-2-len(base))
	_, err = g.ApplyBatch(ctx, nil, Batch{PutNodes: []Node{badNode("1", filler), badNode("2", "g"), badNode("3", "h")}})
	if !errors.As(err, &e) || e.Reason != "invalid" || !e.Truncated || len(e.Diagnostics) != 1 {
		t.Fatalf("want one listed diagnostic after the budget ran out, got %v", err)
	}
	if len(e.Diagnostics[0].Fields) != 1 || e.Diagnostics[0].Fields[0] != filler {
		t.Fatalf("filler diagnostic: %#v", e.Diagnostics[0])
	}

	flood := make([]Node, 150)
	for i := range flood {
		flood[i] = Node{Ref: Ref{NodeType{"docs", "docs", "Document"}, []Value{{}}}}
	}
	_, err = g.ApplyBatch(ctx, nil, Batch{PutNodes: flood})
	if !errors.As(err, &e) || e.Reason != "invalid" || !e.Truncated {
		t.Fatalf("want truncated invalid, got %v", err)
	}
	if len(e.Diagnostics) != 100 {
		t.Fatalf("listed %d diagnostics, want 100", len(e.Diagnostics))
	}
}
