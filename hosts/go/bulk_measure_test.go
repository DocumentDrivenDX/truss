// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build bulkmeasure

package truss

// Measurement, not a test of behaviour: how much CPU the Go side spends per
// document in ApplyBatch (build the request, encode it, run the Weft compile)
// and how that scales across goroutines, each with its own WASM instance.
// docs/helix/02-design/graph-bulk-load.md records the numbers. Run with
//
//	TRUSS_BATCH_SCALE=1 go test -tags bulkmeasure -run TestBulkWeftCompileScaling -v ./hosts/go
//
// It needs no database: the compile step does not read PostgreSQL.

import (
	"context"
	"fmt"
	"os"
	"strings"
	"sync"
	"testing"
	"time"
)

func bulkDoc(i int) Node {
	var b strings.Builder
	for b.Len() < 3300 {
		fmt.Fprintf(&b, "## Anchor %d\n\nGranite lichen willow upstream marsh valley %d. ", i, b.Len())
	}
	return Node{
		Ref: Ref{Type: NodeType{DocumentID: "docs", ModuleID: "docs", RecordID: "Document"},
			Key: []Value{String(fmt.Sprintf("scope-%02d", i%16)), String(fmt.Sprintf("%06d", i))}},
		Fields: []Field{{Name: "title", Value: String(fmt.Sprintf("Field note %06d", i))}, {Name: "note", Value: String(b.String())}},
	}
}

func TestBulkWeftCompileScaling(t *testing.T) {
	if os.Getenv("TRUSS_BATCH_SCALE") != "1" {
		t.Skip("measurement; set TRUSS_BATCH_SCALE=1")
	}
	bundle, err := os.ReadFile("../../examples/go-graph/docs.catalog")
	if err != nil {
		t.Fatal(err)
	}
	c, err := OpenCatalog(bundle, CatalogOptions{})
	if err != nil {
		t.Fatal(err)
	}
	const perPart = 146
	manifest, _ := release.ReadFile(runtimeDir + "manifest.json")
	buildRequest := func(base int) []byte {
		nodes := make([]object, perPart)
		for i := range nodes {
			n := bulkDoc(base + i)
			values := map[string]Value{}
			for _, f := range n.Fields {
				values[f.Name] = f.Value
			}
			nodes[i] = object{"type": [3]string{"docs", "docs", "Document"}, "key": n.Key, "values": values}
		}
		input := object{"putNodes": nodes, "putLinks": []object{}, "deleteNodes": []object{}, "deleteLinks": []object{},
			"release": object{"manifest_base64": manifest}}
		raw, err := wireJSON(object{"protocol": Protocol, "operation": "graph.apply_batch", "input": input})
		if err != nil {
			t.Fatal(err)
		}
		return raw
	}
	ctx := context.Background()
	// Encode cost, single thread.
	start := time.Now()
	const encodes = 50
	var request []byte
	for i := 0; i < encodes; i++ {
		request = buildRequest(i * perPart)
	}
	enc := time.Since(start) / encodes
	fmt.Printf("request bytes=%d docs=%d encode_ms_per_part=%.2f encode_us_per_doc=%.0f\n", len(request), perPart, float64(enc.Microseconds())/1000, float64(enc.Microseconds())/perPart)
	warm := c.weft.call(ctx, "compile_truss_graph_apply_batch_json", request)
	if warm.Program == nil {
		t.Fatalf("compile refused: %+v", warm.Outcome)
	}
	fmt.Printf("program bytes=%d\n", len(warm.Program))
	for _, workers := range []int{1, 2, 4, 8, 12, 16, 24} {
		const partsEach = 12
		reqs := make([][]byte, workers*partsEach)
		for i := range reqs {
			reqs[i] = buildRequest(i * perPart)
		}
		var wg sync.WaitGroup
		begin := time.Now()
		for w := 0; w < workers; w++ {
			wg.Add(1)
			go func(w int) {
				defer wg.Done()
				for p := 0; p < partsEach; p++ {
					if r := c.weft.call(ctx, "compile_truss_graph_apply_batch_json", reqs[w*partsEach+p]); r.Program == nil {
						t.Error("compile failed")
						return
					}
				}
			}(w)
		}
		wg.Wait()
		wall := time.Since(begin)
		docs := workers * partsEach * perPart
		fmt.Printf("workers=%d compile docs=%d wall_s=%.2f docs_per_s=%.0f ms_per_part_per_worker=%.1f\n",
			workers, docs, wall.Seconds(), float64(docs)/wall.Seconds(), float64(wall.Milliseconds())/partsEach)
	}
}
