// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"sort"
	"strings"
	"unicode/utf8"

	"github.com/jackc/pgx/v5"
)

// Graph uses a prepared catalog on caller-owned transactions.
type Graph struct{ catalog *Catalog }

func NewGraph(c *Catalog) *Graph { return &Graph{c} }

type NodeType struct{ DocumentID, ModuleID, RecordID string }
type LinkType struct{ DocumentID, ModuleID, RelationshipID string }
type Field struct {
	Name  string
	Value Value
}
type Ref struct {
	Type NodeType
	Key  []Value
}
type LinkRef struct {
	Type LinkType
	Key  Value
}
type Node struct {
	Ref
	Fields  []Field
	Version string
}
type Link struct {
	LinkRef
	Source, Target Ref
	Fields         []Field
	Version        string
}

// Scope holds all nodes in one scope and every link starting there.
type Scope struct {
	Name  string
	Nodes []Node
	Links []Link
}

// Value holds an exact CONTRACT-010 cell. The zero value is unset.
type Value struct{ raw string }

func wireJSON(v any) ([]byte, error) {
	var b bytes.Buffer
	encoder := json.NewEncoder(&b)
	encoder.SetEscapeHTML(false)
	err := encoder.Encode(v)
	return bytes.TrimSuffix(b.Bytes(), []byte{'\n'}), err
}

func cell(v object) Value {
	raw, err := wireJSON(v)
	if err != nil {
		return Value{}
	}
	return Value{string(raw)}
}
func textCell(kind, text string) Value {
	if !validText(text) {
		return Value{}
	}
	return cell(object{"kind": kind, "text": text})
}

func validText(s string) bool  { return utf8.ValidString(s) && !strings.ContainsRune(s, 0) }
func Date(s string) Value      { return textCell("date", s) }
func Binary(b []byte) Value    { return textCell("binary", base64.StdEncoding.EncodeToString(b)) }
func String(s string) Value    { return textCell("string", s) }
func Integer(s string) Value   { return textCell("integer", s) }
func Decimal(s string) Value   { return textCell("decimal", s) }
func Timestamp(s string) Value { return textCell("timestamp", s) }
func Bool(b bool) Value        { return cell(object{"kind": "boolean", "value": b}) }
func Null() Value              { return Value{`{"kind":"null"}`} }
func List(items []Value) Value { return cell(object{"kind": "sequence", "items": nonNil(items)}) }
func Map(fields []Field) Value {
	entries := make([]object, len(fields))
	seen := map[string]bool{}
	for i, f := range fields {
		if seen[f.Name] || !validText(f.Name) {
			return Value{}
		}
		seen[f.Name] = true
		entries[i] = object{"key": f.Name, "value": f.Value}
	}
	return cell(object{"kind": "map", "entries": entries})
}

func nonNil[T any](a []T) []T {
	if a == nil {
		return []T{}
	}
	return a
}

func (v Value) MarshalJSON() ([]byte, error) {
	if v.raw == "" {
		return nil, errors.New("truss: unset value")
	}
	return []byte(v.raw), nil
}

// UnmarshalJSON accepts only closed cells, preserving exact text and map order.
func (v *Value) UnmarshalJSON(raw []byte) error {
	m := catalogObject(raw, len(raw), len(raw))
	if !validCell(m) {
		return errors.New("truss: invalid value")
	}
	*v = cell(m)
	return nil
}

func validCell(m object) bool {
	kind, _ := m["kind"].(string)
	if kind == "null" {
		return len(m) == 1
	}
	if len(m) != 2 {
		return false
	}
	switch kind {
	case "string", "decimal", "integer", "date", "timestamp", "localTimestamp", "binary":
		s, ok := m["text"].(string)
		if !ok || !validText(s) {
			return false
		}
		if kind == "binary" {
			b, err := base64.StdEncoding.DecodeString(s)
			return err == nil && base64.StdEncoding.EncodeToString(b) == s
		}
		return true
	case "boolean":
		_, ok := m["value"].(bool)
		return ok
	case "map", "sequence":
		name := "items"
		if kind == "map" {
			name = "entries"
		}
		a, ok := m[name].([]any)
		seen := map[string]bool{}
		for _, x := range a {
			child, _ := x.(object)
			if kind == "map" {
				k, present := child["key"].(string)
				if !present || len(child) != 2 || !validText(k) || seen[k] {
					return false
				}
				seen[k] = true
				child, _ = child["value"].(object)
			}
			if !validCell(child) {
				return false
			}
		}
		return ok
	}
	return false
}

func (v Value) scalar() (s struct {
	Kind, Text string
	Value      bool
}) {
	_ = json.Unmarshal([]byte(v.raw), &s)
	return
}
func (v Value) Kind() string { return v.scalar().Kind }
func (v Value) Text() string {
	s := v.scalar()
	if s.Kind == "binary" {
		return ""
	}
	return s.Text
}
func (v Value) Bool() bool { return v.scalar().Value }
func (v Value) Bytes() []byte {
	s := v.scalar()
	if s.Kind != "binary" {
		return nil
	}
	b, _ := base64.StdEncoding.DecodeString(s.Text)
	return b
}
func (v Value) Items() []Value {
	var d struct{ Items []Value }
	_ = json.Unmarshal([]byte(v.raw), &d)
	return d.Items
}
func (v Value) Entries() []Field {
	var d struct {
		Entries []struct {
			Key   string
			Value Value
		}
	}
	_ = json.Unmarshal([]byte(v.raw), &d)
	if d.Entries == nil {
		return nil
	}
	out := make([]Field, len(d.Entries))
	for i, e := range d.Entries {
		out[i] = Field{e.Key, e.Value}
	}
	return out
}

// These types mirror the checked Weft answer.
type wireRef struct {
	Type [3]string
	Key  []Value
}

func (r wireRef) ref() Ref {
	return Ref{NodeType{r.Type[0], r.Type[1], r.Type[2]}, r.Key}
}
func (r wireRef) linkRef() LinkRef {
	var key Value
	if len(r.Key) == 1 {
		key = r.Key[0]
	}
	return LinkRef{LinkType{r.Type[0], r.Type[1], r.Type[2]}, key}
}

type wireItem struct {
	wireRef
	Source, Target wireRef
	Values         map[string]Value
	Version        string
}

func (i wireItem) fields() []Field {
	fields := make([]Field, 0, len(i.Values))
	for k, v := range i.Values {
		fields = append(fields, Field{k, v})
	}
	sort.Slice(fields, func(a, b int) bool { return fields[a].Name < fields[b].Name })
	return fields
}

// Change has exactly one non-nil member.
type Change struct {
	Node        *Node
	Link        *Link
	DeletedNode *Ref
	DeletedLink *LinkRef
}

// MarshalJSON encodes one Weft copy.apply item.
func (c Change) MarshalJSON() ([]byte, error) {
	node := func(r Ref) object {
		return object{"type": [3]string{r.Type.DocumentID, r.Type.ModuleID, r.Type.RecordID}, "key": nonNil(r.Key)}
	}
	link := func(l LinkRef) object {
		return object{"type": [3]string{l.Type.DocumentID, l.Type.ModuleID, l.Type.RelationshipID}, "key": []Value{l.Key}}
	}
	item := object{}
	var fields []Field
	var live object
	if n := c.Node; n != nil {
		live, fields = node(n.Ref), n.Fields
		live["version"], item["node"] = n.Version, live
	}
	if l := c.Link; l != nil {
		live, fields = link(l.LinkRef), l.Fields
		live["source"], live["target"] = node(l.Source), node(l.Target)
		live["version"], item["link"] = l.Version, live
	}
	if r := c.DeletedNode; r != nil {
		item["deletedNode"] = node(*r)
	}
	if r := c.DeletedLink; r != nil {
		item["deletedLink"] = link(*r)
	}
	if len(item) != 1 {
		return nil, errors.New("truss: expected exactly one change variant")
	}
	if live != nil {
		v, bad := values(fields)
		if len(bad) != 0 {
			return nil, errors.New("truss: invalid change fields")
		}
		live["values"] = v
	}
	return wireJSON(item)
}

func change(raw json.RawMessage) (Change, error) {
	var item struct {
		Node, Link               *wireItem
		DeletedNode, DeletedLink *wireRef
	}
	if json.Unmarshal(raw, &item) == nil {
		if n := item.Node; n != nil {
			return Change{Node: &Node{n.ref(), n.fields(), n.Version}}, nil
		}
		if l := item.Link; l != nil {
			return Change{Link: &Link{l.linkRef(), l.Source.ref(), l.Target.ref(), l.fields(), l.Version}}, nil
		}
		if item.DeletedNode != nil {
			r := item.DeletedNode.ref()
			return Change{DeletedNode: &r}, nil
		}
		if item.DeletedLink != nil {
			r := item.DeletedLink.linkRef()
			return Change{DeletedLink: &r}, nil
		}
	}
	return Change{}, &OutcomeError{obligationError("Invalid change")}
}

// ErrNotReady means no replacement has committed yet.
var ErrNotReady = errors.New("truss: no committed replacement")

// ErrBusy means another writer holds the store lock.
var ErrBusy = errors.New("truss: another writer is active")

// StartOverError requires a full copy with an empty position.
type StartOverError struct{ Reason string }

func (e *StartOverError) Error() string { return "truss: restart with an empty position: " + e.Reason }

func graphError(out Outcome, err error) error {
	if err == nil {
		switch out.Code {
		case "busy":
			err = ErrBusy
		case "not_ready":
			err = ErrNotReady
		case "start_over":
			var d struct{ Detail string }
			if json.Unmarshal(out.Detail, &d) == nil {
				err = &StartOverError{d.Detail}
			}
		}
		if err == nil && out.Outcome != "ok" {
			return &OutcomeError{out}
		}
	}
	if out.TransactionUnusable {
		return errors.Join(err, ErrTransactionUnusable)
	}
	return err
}

// Changes streams a full copy when after is empty. Discard all items on error.
func (g *Graph) Changes(ctx context.Context, tx pgx.Tx, after string, each func(Change) error) (string, error) {
	if each == nil {
		return "", &OutcomeError{Outcome{Outcome: "refused", Code: "invalid_request", Message: "A change callback is required"}}
	}
	if !utf8.ValidString(after) {
		return "", &StartOverError{"malformed"}
	}
	input := object{"after": nil}
	if after != "" {
		input["after"] = after
	}
	var first error
	out := g.catalog.operation(ctx, tx, "graph.changes", input, func(items []json.RawMessage) bool {
		for _, raw := range items {
			if ctx.Err() != nil {
				return false
			}
			item, err := change(raw)
			if err == nil {
				err = each(item)
			}
			if err != nil {
				first = err
				return false
			}
		}
		return ctx.Err() == nil
	})
	if err := graphError(out, first); err != nil {
		return "", err
	}
	var v struct{ Position string }
	if json.Unmarshal(out.Value, &v) != nil || v.Position == "" {
		return "", &OutcomeError{obligationError("Invalid position")}
	}
	return v.Position, nil
}

// ResetPositions invalidates outstanding positions on commit. Requires a registrar login.
func ResetPositions(ctx context.Context, tx pgx.Tx) error {
	c := Catalog{weft: defaultWeft}
	return graphError(c.operation(ctx, tx, "graph.reset_positions", object{}, nil), nil)
}
