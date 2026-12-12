// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"context"
	"encoding/json"
	"errors"
	"testing"
)

func TestValue(t *testing.T) {
	v := Map([]Field{{"nested", List([]Value{String("\u2028<&"), Decimal("1.00"), Date("2024-02-29"), Binary([]byte{255}), Bool(true), Null()})}})
	raw, err := json.Marshal(Ref{Key: []Value{v}})
	if err != nil {
		t.Fatal(err)
	}
	var r Ref
	if err = json.Unmarshal(raw, &r); err != nil || r.Key[0] != v {
		t.Fatal(string(raw), err)
	}
	a := r.Key[0].Entries()[0].Value.Items()
	if a[0].Text() != "\u2028<&" || a[1].Text() != "1.00" || a[2].Kind() != "date" || a[2].Text() != "2024-02-29" || a[3].Bytes()[0] != 255 || !a[4].Bool() || a[5].Kind() != "null" {
		t.Fatal(a)
	}
	if v.Text() != "" || v.Bool() || v.Items() != nil || v.Bytes() != nil || a[0].Entries() != nil || a[3].Text() != "" {
		t.Fatal("wrong kind")
	}
	for _, bad := range []string{`{}`, `null`, `{"kind":"boolean","value":1}`, `{"kind":"null","kind":"null"}`, `{"kind":"string","text":"x","other":1}`, `{"kind":"sequence","items":[{}]}`, `{"kind":"binary","text":"!"}`, `{"kind":"map","entries":[{"key":"x","value":null}]}`} {
		if json.Unmarshal([]byte(bad), &v) == nil {
			t.Fatal(bad)
		}
	}
}

func TestInvalidField(t *testing.T) {
	g := NewGraph(&Catalog{})
	for _, fs := range [][]Field{{{"title", Value{}}}, {{"title", String("x")}, {"title", String("y")}}, {{"title", String("x\x00")}}} {
		n := Node{Ref: Ref{Key: []Value{String("p")}}, Fields: fs}
		_, err := g.Replace(t.Context(), nil, []Scope{{Name: "p", Nodes: []Node{n}}}, ReplaceOptions{})
		var e *ReplaceError
		if !errors.As(err, &e) || e.Reason != "invalid" || e.Nodes[0].Key[0] != String("p") || e.Nodes[0].Fields[0] != "title" {
			t.Fatal(err)
		}
		l := Link{LinkRef: LinkRef{Key: String("id")}, Fields: fs}
		_, err = g.Replace(t.Context(), nil, []Scope{{Name: "p", Links: []Link{l}}}, ReplaceOptions{})
		if !errors.As(err, &e) || e.Reason != "invalid" || e.Links[0].Key != l.Key || e.Links[0].Fields[0] != "title" {
			t.Fatal(err)
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	_, err := g.Replace(ctx, nil, []Scope{{}}, ReplaceOptions{})
	var out *OutcomeError
	if !errors.As(err, &out) || !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}

func TestChangeJSON(t *testing.T) {
	const node = `"key":[{"kind":"string","text":"a"},{"kind":"integer","text":"9007199254740993"}],"type":["d","m","n"]`
	const other = `"key":[{"kind":"string","text":"b"},{"kind":"integer","text":"1"}],"type":["d","m","n"]`
	const link = `"key":[{"kind":"string","text":"k"}]`
	for _, want := range []string{
		`{"node":{` + node + `,"values":{"paid":{"kind":"boolean","value":true},"price":{"kind":"decimal","text":"1.00"}},"version":"2"}}`,
		`{"link":{` + link + `,"source":{` + node + `},"target":{` + other + `},"type":["d","m","l"],"values":{},"version":"3"}}`,
		`{"deletedNode":{` + node + `}}`,
		`{"deletedLink":{` + link + `,"type":["d","m","l"]}}`,
	} {
		c, err := change([]byte(want))
		if err != nil {
			t.Fatal(err)
		}
		if got, err := json.Marshal(c); err != nil || string(got) != want {
			t.Errorf("got %s (%v), want %s", got, err, want)
		}
	}
	for _, c := range []Change{{}, {Node: &Node{}, Link: &Link{}}} {
		if _, err := json.Marshal(c); err == nil {
			t.Error("accepted invalid change")
		}
	}
}
