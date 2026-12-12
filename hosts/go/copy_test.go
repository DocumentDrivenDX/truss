// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5"
)

// @covers ADR-013-V1
func testCopy(t *testing.T, c *Catalog, cfg *pgx.ConnConfig) {
	ctx := t.Context()
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	cfg.User = "truss_local_graph"
	cfg.RuntimeParams["timezone"] = "UTC"
	person, err := pgx.ConnectConfig(ctx, cfg)
	must(err)
	defer person.Close(ctx)
	g := NewGraph(c)
	read, err := person.Begin(ctx)
	must(err)
	ignore := func(Change) error { return nil }
	if pos, err := g.Changes(ctx, read, "", ignore); pos != "" || !errors.Is(err, ErrNotReady) {
		t.Fatalf("before replace: %q %v", pos, err)
	}
	must(read.Rollback(ctx))
	write, err := person.Begin(ctx)
	must(err)
	defer write.Rollback(ctx)
	doc := func(id string) Node {
		return Node{Ref: Ref{NodeType{"docs", "docs", "Document"}, []Value{String("p"), String(id)}}, Version: "ignored"}
	}
	a, b, d := doc("a"), doc("b"), doc("d")
	// Force multiple response parts with unread data when the callback stops.
	a.Fields = []Field{{"title", String(strings.Repeat("x", 300<<10))}}
	b.Fields = a.Fields
	q := doc("d")
	q.Key[0] = String("q")
	edge := func(id string, to Node) Link {
		return Link{LinkRef: LinkRef{LinkType{"docs", "docs", "links"}, String(id)}, Source: d.Ref, Target: to.Ref, Fields: []Field{{"kind", String("cites")}}}
	}
	cross := edge("one\u2028", q)
	set := []Scope{{Name: "p", Nodes: []Node{a, b, d}, Links: []Link{cross}}, {Name: "q", Nodes: []Node{q}}}
	result, err := g.Replace(ctx, write, set, ReplaceOptions{})
	must(err)
	if *result != (ReplaceResult{Created: 5}) {
		t.Fatal(result)
	}
	other, err := pgx.ConnectConfig(ctx, cfg)
	must(err)
	defer other.Close(ctx)
	blocked, err := other.Begin(ctx)
	must(err)
	if _, err = g.Replace(ctx, blocked, set, ReplaceOptions{}); !errors.Is(err, ErrBusy) {
		t.Fatal(err)
	}
	must(blocked.Rollback(ctx))
	must(write.Commit(ctx))
	write, err = person.Begin(ctx)
	must(err)
	defer write.Rollback(ctx)
	bad, large := d, doc(strings.Repeat("z", 500<<10))
	bad.Fields = []Field{{"title", Integer("1")}}
	large.Fields = []Field{{"title", String(strings.Repeat("x", 600<<10))}}
	for _, tc := range []struct {
		reason string
		scope  Scope
		total  int
	}{
		{"empty", Scope{Name: "p"}, 1},
		{"wrong_scope", Scope{Name: "other", Nodes: []Node{d}}, 1},
		{"duplicate", Scope{Name: "p", Nodes: []Node{d, d}}, 1},
		{"invalid", Scope{Name: "p", Nodes: []Node{bad}}, 1},
		{"missing_end", set[0], 1},
		{"multiplicity", Scope{Name: "p", Nodes: []Node{a, b, d}, Links: []Link{edge("one", a), edge("two", b)}}, 1},
		{"too_large", Scope{Name: "p", Nodes: []Node{large}}, 1},
		{"unlisted_scope", Scope{Name: "other", Nodes: []Node{{Ref: Ref{d.Type, []Value{String("other"), String("d")}}}}}, 1},
		{"second_replace", set[0], 0},
	} {
		if tc.reason == "second_replace" {
			_, err := g.Replace(ctx, write, set, ReplaceOptions{})
			must(err)
		}
		_, err := g.Replace(ctx, write, []Scope{tc.scope}, ReplaceOptions{Remove: []string{"q"}})
		var e *ReplaceError
		if !errors.As(err, &e) || e.Reason != tc.reason || e.Total != tc.total {
			t.Fatalf("want %s (%d), got %#v", tc.reason, tc.total, err)
		}
		if tc.reason == "missing_end" && (len(e.Links) != 1 || e.Links[0].LinkRef != cross.LinkRef) {
			t.Fatal(e)
		}
		if tc.reason == "invalid" && (len(e.Nodes) != 1 || strings.Join(e.Nodes[0].Fields, ",") != "title") {
			t.Fatal(e)
		}
	}
	must(write.Rollback(ctx))
	read, err = person.Begin(ctx)
	must(err)
	defer read.Rollback(ctx)
	var items []Change
	pos, err := g.Changes(ctx, read, "", func(item Change) error { items = append(items, item); return nil })
	must(err)
	if pos == "" || len(items) != 5 {
		t.Fatalf("position %q, changes %d", pos, len(items))
	}
	for _, item := range items {
		if item.Node != nil && item.Node.Version == "1" {
			continue
		}
		if item.Link == nil || item.Link.LinkRef != cross.LinkRef || item.Link.Source.Key[0] != String("p") || item.Link.Target.Key[0] != String("q") || len(item.Link.Fields) != 1 || item.Link.Fields[0].Value != String("cites") {
			t.Fatal("wrong link or version")
		}
	}
	for direction, from := range map[string]Node{"out": d, "in": q} {
		node := object{"type": object{"document_id": "docs", "module_id": "docs", "record_id": "Document"}, "key": from.Key}
		page := c.operation(ctx, read, "edges.neighborhood", object{"node": node, "direction": direction, "relationship": nil, "limit": "100", "continuation": nil, "maximum_bytes": "8388608"}, nil)
		var answer struct {
			Edges []struct {
				Key            []Value
				Source, Target struct{ Key []json.RawMessage }
			}
		}
		if page.Outcome != "ok" || json.Unmarshal(page.Value, &answer) != nil || len(answer.Edges) != 1 {
			t.Fatalf("%s: %s %s %s %s", direction, page.Code, page.Message, page.Detail, page.Value)
		}
		e := answer.Edges[0]
		if e.Key[0] != cross.Key || string(e.Source.Key[0]) != String("p").raw || string(e.Target.Key[0]) != String("q").raw {
			t.Fatalf("%s: %s", direction, page.Value)
		}
	}
	must(read.Rollback(ctx))
	read, err = person.Begin(ctx)
	must(err)
	defer read.Rollback(ctx)
	stop := errors.New("stop")
	for _, want := range []error{stop, context.Canceled} {
		call, cancel := context.WithCancel(ctx)
		count := 0
		got, err := g.Changes(call, read, "", func(Change) error {
			count++
			if want == stop {
				return stop
			}
			cancel()
			return nil
		})
		cancel()
		if got != "" || !errors.Is(err, want) || count != 1 || errors.Is(err, ErrTransactionUnusable) {
			t.Fatalf("expected %v once: %d %q %v", want, count, got, err)
		}
		_, err = read.Exec(ctx, "SELECT 1")
		must(err)
	}
	must(read.Rollback(ctx))
	write, err = person.Begin(ctx)
	must(err)
	defer write.Rollback(ctx)
	result, err = g.Replace(ctx, write, []Scope{{Name: "p", Nodes: []Node{a, b, d}}}, ReplaceOptions{Remove: []string{"q"}})
	must(err)
	if *result != (ReplaceResult{Deleted: 2, Unchanged: 3}) {
		t.Fatal(result)
	}
	must(write.Commit(ctx))
	read, err = person.Begin(ctx)
	must(err)
	defer read.Rollback(ctx)
	var deletedNode, deletedLink bool
	next, err := g.Changes(ctx, read, pos, func(item Change) error {
		if item.DeletedNode != nil {
			deletedNode = item.DeletedNode.Key[0] == String("q")
		}
		if item.DeletedLink != nil {
			deletedLink = *item.DeletedLink == cross.LinkRef
		}
		return nil
	})
	must(err)
	if next == "" || !deletedNode || !deletedLink {
		t.Fatalf("incomplete deletion: %s %v %v", next, deletedNode, deletedLink)
	}
	future := pos[:strings.LastIndex(pos, ":")+1] + "18446744073709551615"
	checkRestart := func(after, reason string) {
		t.Helper()
		got, err := g.Changes(ctx, read, after, ignore)
		var start *StartOverError
		if got != "" || !errors.As(err, &start) || start.Reason != reason {
			t.Fatalf("expected %s: %q %v", reason, got, err)
		}
	}
	checkRestart("bad", "malformed")
	checkRestart(future, "future")
	cfg.User = "truss_local_registrar"
	registrar, err := pgx.ConnectConfig(ctx, cfg)
	must(err)
	defer registrar.Close(ctx)
	must(pgx.BeginFunc(ctx, registrar, func(tx pgx.Tx) error { return ResetPositions(ctx, tx) }))
	checkRestart(pos, "epoch")
}
