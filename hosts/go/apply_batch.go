// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"context"
	"encoding/json"
	"fmt"
	"sort"

	"github.com/jackc/pgx/v5"
)

// Hard batch limits enforced by the host and independently by graph.apply_batch.
// Sizes charge against BatchMaxBytes under Weft wire semantics, not Go's
// escaping, so a batch that fits is never refused here. Importers may start
// smaller (see docs/helix/02-design/graph-copy-batch-write.md): split at
// whichever recommended bound comes first and retry in a fresh transaction
// from the same source checkpoint.
const (
	BatchMaxBytes          = 2 << 20
	BatchMaxOperations     = 2048
	BatchDefaultBytes      = 512 << 10
	BatchDefaultOperations = 1000
)

// batchDiagnosticBudget mirrors runtime_graph_batch_refusal: the server's
// refusal envelope reserves 128 of its 65536 bytes for the reason, so the
// host lists diagnostics inside the same budget instead of growing past it.
const batchDiagnosticBudget = 65536 - 128

// batchEnvelopeCost prices {"putNodes":[],"putLinks":[],"deleteNodes":[],
// "deleteLinks":[]}; entries and inter-item commas charge on top. The cost
// helpers below mirror the objects ApplyBatch builds, and TestBatchWireCosts
// pins them against wireJSON's actual output.
const batchEnvelopeCost = 63

// wireLen reports the byte count an encoded JSON document carries on the Weft
// wire. Go escapes U+2028 and U+2029 as \uXXXX where the wire sends them as
// literal UTF-8, so each real escape gives three bytes back; an escaped
// backslash keeps its payload literal, which the pair skip handles.
func wireLen(encoded string) int {
	n := len(encoded)
	for i := 0; i+1 < len(encoded); {
		if encoded[i] != '\\' {
			i++
			continue
		}
		if i+6 <= len(encoded) && encoded[i+1] == 'u' &&
			encoded[i+2] == '2' && encoded[i+3] == '0' && encoded[i+4] == '2' &&
			(encoded[i+5] == '8' || encoded[i+5] == '9') {
			n -= 3
			i += 6
		} else {
			i += 2
		}
	}
	return n
}

// wireStringLen reports s's byte length inside a Weft wire JSON string: the
// standard escapes, except U+2028 and U+2029 which ride along as UTF-8.
func wireStringLen(s string) int {
	n := len(s)
	for i := 0; i < len(s); i++ {
		switch c := s[i]; {
		case c == '"' || c == '\\' || c == '\n' || c == '\r' || c == '\t' || c == '\b' || c == '\f':
			n++
		case c < 0x20:
			n += 5
		}
	}
	return n
}

func quotedLen(s string) int { return wireStringLen(s) + 2 }

// typeIdCost prices "type":["d","m","r"], including its two inner commas.
func typeIdCost(ids [3]string) int {
	return 11 + quotedLen(ids[0]) + quotedLen(ids[1]) + quotedLen(ids[2])
}

// keyCellsCost prices the contents of a "key" array.
func keyCellsCost(cells []Value) int {
	cost := 0
	for _, c := range cells {
		cost += wireLen(c.raw)
	}
	if len(cells) > 1 {
		cost += len(cells) - 1
	}
	return cost
}

// valuesCost prices the contents of a "values" object.
func valuesCost(values map[string]Value) int {
	cost, named := 0, 0
	for name, v := range values {
		cost += quotedLen(name) + 1 + wireLen(v.raw)
		named++
	}
	if named > 1 {
		cost += named - 1
	}
	return cost
}

// refCost prices batchRef(r): {"key":[...],"type":[...]}.
func refCost(r Ref) int {
	return 11 + keyCellsCost(r.Key) +
		typeIdCost([3]string{r.Type.DocumentID, r.Type.ModuleID, r.Type.RecordID})
}

// nodeEntryCost prices one putNodes entry.
func nodeEntryCost(typ [3]string, keys []Value, values map[string]Value) int {
	return 23 + keyCellsCost(keys) + typeIdCost(typ) + valuesCost(values)
}

// linkEntryCost prices one putLinks entry: braces, four member commas, the
// "key" and "values" wrappers plus their braces, and the "source"/"target"
// member names around the two reference objects.
func linkEntryCost(typ [3]string, key Value, source, target Ref, values map[string]Value) int {
	return 43 + wireLen(key.raw) + refCost(source) + refCost(target) +
		typeIdCost(typ) + valuesCost(values)
}

// deleteLinkCost prices one deleteLinks entry.
func deleteLinkCost(typ [3]string, key Value) int {
	return 11 + wireLen(key.raw) + typeIdCost(typ)
}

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

// QualifiedRelationship names one relationship type by its document-qualified
// identity. graph.apply_batch reports multiplicity verdicts against it as the
// three-part array [documentId, moduleId, relationshipId].
type QualifiedRelationship struct{ DocumentID, ModuleID, RelationshipID string }

func (q *QualifiedRelationship) UnmarshalJSON(data []byte) error {
	var parts []string
	if err := json.Unmarshal(data, &parts); err != nil {
		return err
	}
	if len(parts) != 3 {
		return fmt.Errorf("truss: qualified relationship wants three parts, got %d", len(parts))
	}
	q.DocumentID, q.ModuleID, q.RelationshipID = parts[0], parts[1], parts[2]
	return nil
}

func (q QualifiedRelationship) MarshalJSON() ([]byte, error) {
	return wireJSON([3]string{q.DocumentID, q.ModuleID, q.RelationshipID})
}

// BatchDiagnostic names one submitted entry by array and zero-based index.
// Fields lists up to five sorted field names; Side and Relationship identify
// the endpoint affected by a multiplicity verdict when they fit. A
// Relationship the host cannot decode as a qualified tuple stays nil instead
// of dropping the whole refusal into an execution obligation.
type BatchDiagnostic struct {
	Array        string                 `json:"array"`
	Index        int                    `json:"index"`
	Fields       []string               `json:"fields,omitempty"`
	Side         string                 `json:"side,omitempty"`
	Relationship *QualifiedRelationship `json:"relationship,omitempty"`
}

// BatchError is a structured refusal. Diagnostics hold at most 100 entries
// in array order within the server's diagnostic budget; Truncated reports
// that more existed, that a field list was clipped to five names, or that
// the budget ran out.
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

// batchRefBad names the offending parts of one node reference. An oversized
// key can never fit any batch and refuses it as too_large on its own.
func batchRefBad(r Ref) ([]string, bool) {
	var bad []string
	if !validText(r.Type.DocumentID) || !validText(r.Type.ModuleID) || !validText(r.Type.RecordID) {
		bad = append(bad, "type")
	}
	for _, v := range r.Key {
		if wireLen(v.raw) > BatchMaxBytes {
			return bad, true
		}
		if v.raw == "" {
			bad = append(bad, "key")
			break
		}
	}
	return bad, false
}

// batchFields collects the authored fields and names duplicates plus unusable
// cells. A cell whose wire size alone exceeds the batch limit refuses it as
// too_large ahead of any diagnostic.
func batchFields(fs []Field) (map[string]Value, []string, bool) {
	fields := make(map[string]Value, len(fs))
	names := map[string]bool{}
	for _, f := range fs {
		if wireLen(f.Value.raw) > BatchMaxBytes {
			return nil, nil, true
		}
		if _, dup := fields[f.Name]; dup || f.Value.raw == "" || !validText(f.Name) {
			names[f.Name] = true
		}
		fields[f.Name] = f.Value
	}
	bad := make([]string, 0, len(names))
	for name := range names {
		bad = append(bad, name)
	}
	sort.Strings(bad)
	return fields, bad, false
}

// clipFields keeps the five names the runtime reports and flags drops.
func clipFields(names []string) ([]string, bool) {
	if len(names) > 5 {
		return names[:5], true
	}
	return names, false
}

// batchWireDiagnostic decodes one server diagnostic without committing to a
// Relationship shape; the tuple is decoded separately and kept optional.
type batchWireDiagnostic struct {
	Array        string          `json:"array"`
	Index        int             `json:"index"`
	Fields       []string        `json:"fields,omitempty"`
	Side         string          `json:"side,omitempty"`
	Relationship json.RawMessage `json:"relationship,omitempty"`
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
		Diagnostics []batchWireDiagnostic `json:"diagnostics"`
		Truncated   bool                  `json:"truncated"`
	}
	if len(out.Detail) > 0 && json.Unmarshal(out.Detail, &d) != nil {
		return graphError(out, &OutcomeError{obligationError("Invalid batch refusal")})
	}
	diagnostics := make([]BatchDiagnostic, 0, len(d.Diagnostics))
	for _, w := range d.Diagnostics {
		item := BatchDiagnostic{Array: w.Array, Index: w.Index, Fields: w.Fields, Side: w.Side}
		if len(w.Relationship) > 0 {
			var rel QualifiedRelationship
			if json.Unmarshal(w.Relationship, &rel) == nil {
				item.Relationship = &rel
			}
		}
		diagnostics = append(diagnostics, item)
	}
	return graphError(out, &BatchError{Reason: out.Code, Diagnostics: diagnostics, Truncated: d.Truncated})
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
	diagUsed := 0
	diagStopped := false
	var diagnostics []BatchDiagnostic
	add := func(array string, index int, fields []string, clipped bool) {
		if clipped {
			truncated = true
		}
		if diagStopped || len(diagnostics) >= 100 {
			truncated = true
			return
		}
		d := BatchDiagnostic{Array: array, Index: index, Fields: fields}
		size, err := wireJSON(d)
		if err != nil || len(size)+2 > batchDiagnosticBudget-diagUsed {
			// The server drops fields and relationship before giving up on
			// one entry; mirror that and flag the drop, then stop listing
			// further entries once one entry is given up on entirely.
			d.Fields = nil
			truncated = true
			size, err = wireJSON(d)
			if err != nil || len(size)+2 > batchDiagnosticBudget-diagUsed {
				diagStopped = true
				return
			}
		}
		diagnostics = append(diagnostics, d)
		diagUsed += len(size) + 2
	}
	// Sizes charge against the batch limit as entries are built, under wire
	// semantics, so an oversized batch stops allocating at the limit instead
	// of materializing the whole document first.
	used := batchEnvelopeCost
	firstIn := [4]bool{true, true, true, true}
	charge := func(array int, cost int) bool {
		if firstIn[array] {
			firstIn[array] = false
		} else {
			cost++ // the comma before this item
		}
		used += cost
		return used <= BatchMaxBytes
	}
	tooLarge := &BatchError{Reason: "too_large"}
	nodes := make([]object, len(b.PutNodes))
	for i, n := range b.PutNodes {
		bad, over := batchRefBad(n.Ref)
		if over {
			return nil, tooLarge
		}
		values, fields, over := batchFields(n.Fields)
		if over {
			return nil, tooLarge
		}
		bad = append(bad, fields...)
		sort.Strings(bad)
		bad, clipped := clipFields(bad)
		if len(bad) > 0 {
			add("putNodes", i, bad, clipped)
		}
		typ := [3]string{check(n.Type.DocumentID), check(n.Type.ModuleID), check(n.Type.RecordID)}
		nodes[i] = object{"type": typ, "key": nonNil(n.Key), "values": values}
		if !charge(0, nodeEntryCost(typ, n.Key, values)) {
			return nil, tooLarge
		}
	}
	links := make([]object, len(b.PutLinks))
	for i, l := range b.PutLinks {
		var bad []string
		if wireLen(l.Key.raw) > BatchMaxBytes {
			return nil, tooLarge
		}
		if l.Key.raw == "" {
			bad = append(bad, "key")
		}
		sourceBad, over := batchRefBad(l.Source)
		if over {
			return nil, tooLarge
		}
		if len(sourceBad) > 0 {
			bad = append(bad, "source")
		}
		targetBad, over := batchRefBad(l.Target)
		if over {
			return nil, tooLarge
		}
		if len(targetBad) > 0 {
			bad = append(bad, "target")
		}
		for _, id := range [3]string{l.Type.DocumentID, l.Type.ModuleID, l.Type.RelationshipID} {
			if !validText(id) {
				bad = append(bad, "type")
				break
			}
		}
		values, fields, over := batchFields(l.Fields)
		if over {
			return nil, tooLarge
		}
		bad = append(bad, fields...)
		sort.Strings(bad)
		bad, clipped := clipFields(bad)
		if len(bad) > 0 {
			add("putLinks", i, bad, clipped)
		}
		t := batchLinkType(l.Type)
		for j := range t {
			t[j] = check(t[j])
		}
		links[i] = object{"type": t, "key": [1]Value{l.Key}, "values": values,
			"source": batchRef(l.Source), "target": batchRef(l.Target)}
		if !charge(1, linkEntryCost(t, l.Key, l.Source, l.Target, values)) {
			return nil, tooLarge
		}
	}
	deletes := make([]object, len(b.DeleteNodes))
	for i, r := range b.DeleteNodes {
		bad, over := batchRefBad(r)
		if over {
			return nil, tooLarge
		}
		if len(bad) > 0 {
			add("deleteNodes", i, bad, false)
		}
		deletes[i] = batchRef(r)
		if !charge(2, refCost(r)) {
			return nil, tooLarge
		}
	}
	linkDeletes := make([]object, len(b.DeleteLinks))
	for i, r := range b.DeleteLinks {
		var bad []string
		if wireLen(r.Key.raw) > BatchMaxBytes {
			return nil, tooLarge
		}
		if r.Key.raw == "" {
			bad = append(bad, "key")
		}
		for _, id := range [3]string{r.Type.DocumentID, r.Type.ModuleID, r.Type.RelationshipID} {
			if !validText(id) {
				bad = append(bad, "type")
				break
			}
		}
		if len(bad) > 0 {
			add("deleteLinks", i, bad, false)
		}
		linkDeletes[i] = object{"type": batchLinkType(r.Type), "key": [1]Value{r.Key}}
		if !charge(3, deleteLinkCost(batchLinkType(r.Type), r.Key)) {
			return nil, tooLarge
		}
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
	if wireLen(string(raw)) > BatchMaxBytes {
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
