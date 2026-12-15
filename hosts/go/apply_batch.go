// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"context"
	"encoding/json"
	"sort"

	"github.com/jackc/pgx/v5"
)

// Hard batch limits enforced by the host and independently by graph.apply_batch.
// Importers may start smaller (see docs/helix/02-design/graph-copy-batch-write.md):
// split at whichever recommended bound comes first and retry in a fresh
// transaction from the same source checkpoint.
const (
	BatchMaxBytes          = 2 << 20
	BatchMaxOperations     = 2048
	BatchDefaultBytes      = 512 << 10
	BatchDefaultOperations = 1000
)

// Batch describes the final disposition of its named keys in one graph delta.
// There is no ordering between entries: a node takes its scope from its key
// and a link its scope from its source. Omitted fields become absent; an
// explicit null stays null. Versions are ignored as in Replace. Deleting an
// absent key counts as unchanged and creates no tombstone.
type Batch struct {
	PutNodes    []Node
	PutLinks    []Link
	DeleteNodes []Ref
	DeleteLinks []LinkRef
}

// BatchResult counts this execution. Replaying a committed batch with no
// intervening edits yields Unchanged entries.
type BatchResult struct{ Created, Changed, Deleted, Unchanged int }

// BatchDiagnostic names one submitted entry by array and zero-based index.
// Fields lists up to five sorted field names; Side and Relationship identify
// the endpoint affected by a multiplicity verdict when they fit.
type BatchDiagnostic struct {
	Array        string   `json:"array"`
	Index        int      `json:"index"`
	Fields       []string `json:"fields,omitempty"`
	Side         string   `json:"side,omitempty"`
	Relationship string   `json:"relationship,omitempty"`
}

// BatchError is a structured refusal. Diagnostics hold at most 100 entries
// in array order; Truncated reports that more existed or did not fit.
type BatchError struct {
	Reason      string
	Diagnostics []BatchDiagnostic
	Truncated   bool
}

func (e *BatchError) Error() string { return "truss: batch refused: " + e.Reason }

func batchRef(r Ref) object {
	return object{"type": [3]string{r.Type.DocumentID, r.Type.ModuleID, r.Type.RecordID}, "key": nonNil(r.Key)}
}

func batchLinkType(t LinkType) [3]string {
	return [3]string{t.DocumentID, t.ModuleID, t.RelationshipID}
}

// batchRefBad names the offending parts of one node reference.
func batchRefBad(r Ref) []string {
	var bad []string
	if !validText(r.Type.DocumentID) || !validText(r.Type.ModuleID) || !validText(r.Type.RecordID) {
		bad = append(bad, "type")
	}
	for _, v := range r.Key {
		if !boundedValue(v) {
			bad = append(bad, "key")
			break
		}
	}
	return bad
}

// boundedValue checks one cell before encoding makes an escaped copy of it.
func boundedValue(v Value) bool { return v.raw != "" && len(v.raw) <= BatchMaxBytes }

func batchFields(fs []Field) (map[string]Value, []string) {
	fields := make(map[string]Value, len(fs))
	names := map[string]bool{}
	for _, f := range fs {
		if _, dup := fields[f.Name]; dup || !boundedValue(f.Value) || !validText(f.Name) {
			names[f.Name] = true
		}
		fields[f.Name] = f.Value
	}
	bad := make([]string, 0, len(names))
	for name := range names {
		bad = append(bad, name)
	}
	sort.Strings(bad)
	if len(bad) > 5 {
		bad = bad[:5]
	}
	return fields, bad
}

// batchError maps a terminal outcome. Known batch refusals carry bounded
// diagnostics; authorization, busy and cancellation keep their existing
// mappings, and an unusable transaction joins ErrTransactionUnusable.
func batchError(out Outcome) error {
	switch out.Code {
	case "busy", "not_ready", "start_over":
		return graphError(out, nil)
	case "second_write", "too_large", "invalid", "duplicate", "missing_end", "has_edges", "multiplicity", "work_limit":
	default:
		return graphError(out, nil)
	}
	var d struct {
		Diagnostics []BatchDiagnostic `json:"diagnostics"`
		Truncated   bool              `json:"truncated"`
	}
	if len(out.Detail) > 0 && json.Unmarshal(out.Detail, &d) != nil {
		return graphError(out, &OutcomeError{obligationError("Invalid batch refusal")})
	}
	return graphError(out, &BatchError{Reason: out.Code, Diagnostics: d.Diagnostics, Truncated: d.Truncated})
}

// ApplyBatch applies one bounded, atomic graph delta in the caller's
// transaction. It never commits, buffers across batches or retries; open one
// short transaction per batch, commit it, then advance the source checkpoint.
// A refused part leaves nothing behind: checks run before the write guard opens.
func (g *Graph) ApplyBatch(ctx context.Context, tx pgx.Tx, b Batch) (*BatchResult, error) {
	count := len(b.PutNodes) + len(b.PutLinks) + len(b.DeleteNodes) + len(b.DeleteLinks)
	if count > BatchMaxOperations {
		return nil, &BatchError{Reason: "too_large"}
	}
	valid := true
	check := func(s string) string { valid = valid && validText(s); return s }
	truncated := false
	var diagnostics []BatchDiagnostic
	add := func(array string, index int, fields []string) {
		if len(diagnostics) < 100 {
			diagnostics = append(diagnostics, BatchDiagnostic{Array: array, Index: index, Fields: fields})
		} else {
			truncated = true
		}
	}
	nodes := make([]object, len(b.PutNodes))
	for i, n := range b.PutNodes {
		bad := batchRefBad(n.Ref)
		values, fields := batchFields(n.Fields)
		bad = append(bad, fields...)
		sort.Strings(bad)
		if len(bad) > 5 {
			bad = bad[:5]
		}
		if len(bad) > 0 {
			add("putNodes", i, bad)
		}
		typ := [3]string{check(n.Type.DocumentID), check(n.Type.ModuleID), check(n.Type.RecordID)}
		nodes[i] = object{"type": typ, "key": nonNil(n.Key), "values": values}
	}
	links := make([]object, len(b.PutLinks))
	for i, l := range b.PutLinks {
		var bad []string
		if !boundedValue(l.Key) {
			bad = append(bad, "key")
		}
		if len(batchRefBad(l.Source)) > 0 {
			bad = append(bad, "source")
		}
		if len(batchRefBad(l.Target)) > 0 {
			bad = append(bad, "target")
		}
		for _, id := range [3]string{l.Type.DocumentID, l.Type.ModuleID, l.Type.RelationshipID} {
			if !validText(id) {
				bad = append(bad, "type")
				break
			}
		}
		values, fields := batchFields(l.Fields)
		bad = append(bad, fields...)
		sort.Strings(bad)
		if len(bad) > 5 {
			bad = bad[:5]
		}
		if len(bad) > 0 {
			add("putLinks", i, bad)
		}
		t := batchLinkType(l.Type)
		for j := range t {
			t[j] = check(t[j])
		}
		links[i] = object{"type": t, "key": [1]Value{l.Key}, "values": values,
			"source": batchRef(l.Source), "target": batchRef(l.Target)}
	}
	deletes := make([]object, len(b.DeleteNodes))
	for i, r := range b.DeleteNodes {
		if bad := batchRefBad(r); len(bad) > 0 {
			add("deleteNodes", i, bad)
		}
		deletes[i] = batchRef(r)
	}
	linkDeletes := make([]object, len(b.DeleteLinks))
	for i, r := range b.DeleteLinks {
		var bad []string
		if !boundedValue(r.Key) {
			bad = append(bad, "key")
		}
		for _, id := range [3]string{r.Type.DocumentID, r.Type.ModuleID, r.Type.RelationshipID} {
			if !validText(id) {
				bad = append(bad, "type")
				break
			}
		}
		if len(bad) > 0 {
			add("deleteLinks", i, bad)
		}
		linkDeletes[i] = object{"type": batchLinkType(r.Type), "key": [1]Value{r.Key}}
	}
	if len(diagnostics) > 0 || !valid {
		return nil, &BatchError{Reason: "invalid", Diagnostics: diagnostics, Truncated: truncated}
	}
	// Weft closes the request around the four arrays and injects
	// interfaceVersion "truss-graph-apply-batch/0.1.0" into the stored batch.
	input := object{
		"putNodes":    nodes,
		"putLinks":    links,
		"deleteNodes": deletes,
		"deleteLinks": linkDeletes,
	}
	raw, err := wireJSON(input)
	if err != nil {
		return nil, &OutcomeError{obligationError("Invalid batch input")}
	}
	if len(raw) > BatchMaxBytes {
		return nil, &BatchError{Reason: "too_large"}
	}
	out := g.catalog.operation(ctx, tx, "graph.apply_batch", input, nil)
	if out.Outcome != "ok" {
		return nil, batchError(out)
	}
	var v struct {
		Created   int `json:"created,string"`
		Changed   int `json:"changed,string"`
		Deleted   int `json:"deleted,string"`
		Unchanged int `json:"unchanged,string"`
	}
	if json.Unmarshal(out.Value, &v) != nil {
		return nil, &OutcomeError{obligationError("Invalid batch counts")}
	}
	return &BatchResult{v.Created, v.Changed, v.Deleted, v.Unchanged}, nil
}
