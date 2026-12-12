// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"context"
	"encoding/json"
	"sort"

	"github.com/jackc/pgx/v5"
)

type ReplaceOptions struct {
	Remove     []string
	AllowEmpty bool
}
type ReplaceResult struct{ Created, Changed, Deleted, Unchanged int }
type ReplaceError struct {
	Reason string
	Total  int
	Scopes []string
	Nodes  []RefusedNode
	Links  []RefusedLink
}
type RefusedNode struct {
	Ref
	Fields []string
}
type RefusedLink struct {
	LinkRef
	Fields []string
}

func (e *ReplaceError) Error() string { return "truss: replace refused: " + e.Reason }

func replacementError(out Outcome) error {
	switch out.Code {
	case "unlisted_scope", "empty", "duplicate", "wrong_scope", "missing_end", "too_large", "second_replace", "invalid", "multiplicity":
	default:
		return graphError(out, nil)
	}
	type refused struct {
		wireRef
		Fields []string
	}
	var d struct {
		Total        int `json:"total,string"`
		Scopes       []string
		Nodes, Links []refused
	}
	if json.Unmarshal(out.Detail, &d) != nil {
		return graphError(out, &OutcomeError{obligationError("Invalid replacement refusal")})
	}
	e := &ReplaceError{Reason: out.Code, Total: d.Total, Scopes: d.Scopes}
	for _, n := range d.Nodes {
		e.Nodes = append(e.Nodes, RefusedNode{n.ref(), n.Fields})
	}
	for _, l := range d.Links {
		e.Links = append(e.Links, RefusedLink{l.linkRef(), l.Fields})
	}
	return graphError(out, e)
}

func invalidKey(r Ref) bool {
	if !validText(r.Type.DocumentID) || !validText(r.Type.ModuleID) || !validText(r.Type.RecordID) {
		return true
	}
	for _, v := range r.Key {
		if v.raw == "" {
			return true
		}
	}
	return false
}

func values(fs []Field, bad ...string) (map[string]Value, []string) {
	fields := make(map[string]Value, len(fs))
	names := map[string]bool{}
	for _, name := range bad {
		names[name] = true
	}
	for _, f := range fs {
		if _, dup := fields[f.Name]; dup || f.Value.raw == "" || !validText(f.Name) {
			names[f.Name] = true
		}
		fields[f.Name] = f.Value
	}
	bad = nil
	for name := range names {
		bad = append(bad, name)
	}
	sort.Strings(bad)
	return fields, bad[:min(5, len(bad))]
}

// Replace checks the complete set and stores only differences. Versions are ignored.
func (g *Graph) Replace(ctx context.Context, tx pgx.Tx, scopes []Scope, o ReplaceOptions) (*ReplaceResult, error) {
	invalid := &ReplaceError{Reason: "invalid"}
	valid := true
	check := func(s string) string { valid = valid && validText(s); return s }
	ref := func(r Ref) object {
		return object{"type": [3]string{check(r.Type.DocumentID), check(r.Type.ModuleID), check(r.Type.RecordID)}, "key": nonNil(r.Key)}
	}
	set := make([]object, len(scopes))
	for i, s := range scopes {
		if ctx.Err() != nil {
			return nil, &OutcomeError{databaseError(ctx.Err())}
		}
		nodes := make([]object, len(s.Nodes))
		for k, n := range s.Nodes {
			nodes[k] = ref(n.Ref)
			var bad []string
			if invalidKey(n.Ref) {
				bad = append(bad, "key")
			}
			nodes[k]["values"], bad = values(n.Fields, bad...)
			if len(bad) > 0 {
				invalid.Total++
				if len(invalid.Nodes) < 100 {
					invalid.Nodes = append(invalid.Nodes, RefusedNode{n.Ref, bad})
				}
			}
		}
		links := make([]object, len(s.Links))
		for k, l := range s.Links {
			var bad []string
			if l.Key.raw == "" {
				bad = append(bad, "key")
			}
			if invalidKey(l.Source) {
				bad = append(bad, "source")
			}
			if invalidKey(l.Target) {
				bad = append(bad, "target")
			}
			if !validText(l.Type.DocumentID) || !validText(l.Type.ModuleID) || !validText(l.Type.RelationshipID) {
				bad = append(bad, "type")
			}
			fields, bad := values(l.Fields, bad...)
			if len(bad) > 0 {
				invalid.Total++
				if len(invalid.Links) < 100 {
					invalid.Links = append(invalid.Links, RefusedLink{l.LinkRef, bad})
				}
			}
			links[k] = object{"type": [3]string{check(l.Type.DocumentID), check(l.Type.ModuleID), check(l.Type.RelationshipID)},
				"key": [1]Value{l.Key}, "values": fields, "source": ref(l.Source), "target": ref(l.Target)}
		}
		set[i] = object{"name": check(s.Name), "nodes": nodes, "links": links}
	}
	for _, name := range o.Remove {
		check(name)
	}
	if invalid.Total > 0 {
		invalid.Links = invalid.Links[:min(len(invalid.Links), 100-len(invalid.Nodes))]
		return nil, invalid
	}
	if !valid {
		return nil, &OutcomeError{Outcome{Outcome: "refused", Code: "invalid_request", Message: "Invalid UTF-8 or NUL in scope name"}}
	}
	out := g.catalog.operation(ctx, tx, "graph.replace", object{"scopes": set, "options": object{"remove": nonNil(o.Remove), "allowEmpty": o.AllowEmpty}}, nil)
	if out.Outcome != "ok" {
		return nil, replacementError(out)
	}
	var v struct {
		Created   int `json:"created,string"`
		Changed   int `json:"changed,string"`
		Deleted   int `json:"deleted,string"`
		Unchanged int `json:"unchanged,string"`
	}
	if json.Unmarshal(out.Value, &v) != nil {
		return nil, &OutcomeError{obligationError("Invalid replacement counts")}
	}
	return &ReplaceResult{v.Created, v.Changed, v.Deleted, v.Unchanged}, nil
}
