// SPDX-License-Identifier: MIT OR Apache-2.0

// Command bulk-client is the Go side of the bulk-load measurements in
// docs/helix/02-design/graph-bulk-load.md. Invented data only. Subcommands:
//
//	gen    write the corpus as JSON lines files (the "documents on disk")
//	stage  read those files and COPY them into staging tables, in G goroutines
//	load   load the same corpus through Graph.ApplyBatch into a fresh local store
//	       (the reference store the prototype's rows are compared with)
//
// It refuses to run unless TRUSS_BATCH_SCALE=1.
package main

import (
	"bufio"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/DocumentDrivenDX/truss/hosts/go"
	"github.com/DocumentDrivenDX/truss/hosts/go/local"
	"github.com/jackc/pgx/v5"
)

const shards = 24

type rec struct {
	Seq    int    `json:"s"`
	Kind   string `json:"k"`           // doc, folder, links, in
	P      string `json:"p,omitempty"` // scope of the node, or of the link source
	ID     string `json:"i"`
	Title  string `json:"t,omitempty"`
	Note   string `json:"n,omitempty"`
	SrcP   string `json:"sp,omitempty"`
	SrcID  string `json:"si,omitempty"`
	TgtP   string `json:"tp,omitempty"`
	TgtID  string `json:"ti,omitempty"`
	LinkID string `json:"l,omitempty"`
}

func main() {
	if os.Getenv("TRUSS_BATCH_SCALE") != "1" || len(os.Args) < 2 {
		log.Fatal("measurement tool; set TRUSS_BATCH_SCALE=1; subcommand gen|stage|load")
	}
	sub := os.Args[1]
	fs := flag.NewFlagSet(sub, flag.ExitOnError)
	dir := fs.String("dir", "", "corpus directory")
	docs := fs.Int("docs", 100000, "documents")
	folders := fs.Int("folders", 500, "folders")
	sock := fs.String("sock", "", "postgres socket directory")
	workers := fs.Int("workers", 8, "goroutines")
	work := fs.String("workdir", "", "store scratch dir (load)")
	catalog := fs.String("catalog", "", "catalog bundle (load)")
	fs.Parse(os.Args[2:])
	switch sub {
	case "gen":
		gen(*dir, *docs, *folders)
	case "stage":
		stage(*dir, *sock, *workers)
	case "load":
		load(*dir, *work, *catalog)
	}
}

func scope(i int) string { return fmt.Sprintf("scope-%02d", i%16) }
func did(i int) string   { return fmt.Sprintf("%06d", i) }

func gen(dir string, n, nf int) {
	must(os.MkdirAll(dir, 0o755))
	files := map[string]*bufio.Writer{}
	var closers []*os.File
	w := func(name string) *bufio.Writer {
		if b, ok := files[name]; ok {
			return b
		}
		f, err := os.Create(filepath.Join(dir, name))
		must(err)
		closers = append(closers, f)
		b := bufio.NewWriterSize(f, 1<<20)
		files[name] = b
		return b
	}
	put := func(name string, r rec) {
		raw, _ := json.Marshal(r)
		w(name).Write(raw)
		w(name).WriteByte('\n')
	}
	for i := 0; i < nf; i++ {
		put("folders.jsonl", rec{Seq: i + 1, Kind: "folder", P: scope(i), ID: fmt.Sprintf("f%04d", i), Title: fmt.Sprintf("Folder %d", i)})
	}
	lseq := 0
	for i := 0; i < n; i++ {
		d := makeDoc(i)
		put(fmt.Sprintf("docs.%d.jsonl", i%shards), rec{Seq: i + 1, Kind: "doc", P: scope(i), ID: did(i), Title: d.title, Note: d.note})
		t1, t2 := (i+1)%n, (i*7+3)%n
		targets := []int{t1}
		if t2 != t1 {
			targets = append(targets, t2)
		}
		for _, t := range targets {
			if t == i {
				continue
			}
			lseq++
			put(fmt.Sprintf("links.%d.jsonl", lseq%shards), rec{Seq: lseq, Kind: "links", SrcP: scope(i), SrcID: did(i), TgtP: scope(t), TgtID: did(t), LinkID: fmt.Sprintf("%d-%d", i, t)})
		}
		lseq++
		fi := i % nf
		put(fmt.Sprintf("links.%d.jsonl", lseq%shards), rec{Seq: lseq, Kind: "in", SrcP: scope(i), SrcID: did(i), TgtP: scope(fi), TgtID: fmt.Sprintf("f%04d", fi), LinkID: fmt.Sprintf("m%d", i)})
	}
	for _, b := range files {
		must(b.Flush())
	}
	for _, f := range closers {
		must(f.Close())
	}
	fmt.Printf("gen docs=%d folders=%d links=%d\n", n, nf, lseq)
}

func cell(s string) string {
	raw, _ := json.Marshal(map[string]string{"kind": "string", "text": s})
	return string(raw)
}

func stage(dir, sock string, workers int) {
	ctx := context.Background()
	start := time.Now()
	var names []string
	for _, pat := range []string{"folders.jsonl", "docs.*.jsonl", "links.*.jsonl"} {
		m, _ := filepath.Glob(filepath.Join(dir, pat))
		names = append(names, m...)
	}
	ch := make(chan string)
	var wg sync.WaitGroup
	var mu sync.Mutex
	rows := 0
	for g := 0; g < workers; g++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			conn, err := pgx.Connect(ctx, fmt.Sprintf("host=%s user=truss_local_admin dbname=truss_local", sock))
			must(err)
			defer conn.Close(ctx)
			for name := range ch {
				f, err := os.Open(name)
				must(err)
				sc := bufio.NewScanner(f)
				sc.Buffer(make([]byte, 1<<20), 1<<26)
				var nodes, links [][]any
				for sc.Scan() {
					var r rec
					must(json.Unmarshal(sc.Bytes(), &r))
					if r.Kind == "doc" || r.Kind == "folder" {
						vals := map[string]json.RawMessage{}
						if r.Kind == "doc" {
							vals["title"] = json.RawMessage(cell(r.Title))
							vals["note"] = json.RawMessage(cell(r.Note))
						} else {
							vals["name"] = json.RawMessage(cell(r.Title))
						}
						vj, _ := json.Marshal(vals)
						nodes = append(nodes, []any{r.Seq, r.Kind, "[" + cell(r.P) + "," + cell(r.ID) + "]", string(vj)})
					} else {
						links = append(links, []any{r.Seq, r.Kind, cell(r.LinkID), "[" + cell(r.SrcP) + "," + cell(r.SrcID) + "]", "[" + cell(r.TgtP) + "," + cell(r.TgtID) + "]"})
					}
				}
				must(sc.Err())
				f.Close()
				if len(nodes) > 0 {
					_, err = conn.CopyFrom(ctx, pgx.Identifier{"bulk_scratch", "stage_node"}, []string{"seq", "kind", "key_cells", "vals"}, pgx.CopyFromRows(nodes))
					must(err)
				}
				if len(links) > 0 {
					_, err = conn.CopyFrom(ctx, pgx.Identifier{"bulk_scratch", "stage_link"}, []string{"seq", "kind", "key_cell", "src_key", "tgt_key"}, pgx.CopyFromRows(links))
					must(err)
				}
				mu.Lock()
				rows += len(nodes) + len(links)
				mu.Unlock()
			}
		}()
	}
	for _, n := range names {
		ch <- n
	}
	close(ch)
	wg.Wait()
	fmt.Printf("STAGE rows=%d files=%d workers=%d seconds=%.2f\n", rows, len(names), workers, time.Since(start).Seconds())
}

func load(dir, work, catalogPath string) {
	ctx := context.Background()
	bundle, err := os.ReadFile(catalogPath)
	must(err)
	c, err := truss.OpenCatalog(bundle, truss.CatalogOptions{})
	must(err)
	store, err := local.Open(ctx, local.Options{Dir: filepath.Join(work, "store"), Cache: filepath.Join(work, "cache"), Catalog: c})
	must(err)
	defer store.Close()
	read := func(pat string) []rec {
		m, _ := filepath.Glob(filepath.Join(dir, pat))
		var out []rec
		for _, name := range m {
			f, err := os.Open(name)
			must(err)
			sc := bufio.NewScanner(f)
			sc.Buffer(make([]byte, 1<<20), 1<<26)
			for sc.Scan() {
				var r rec
				must(json.Unmarshal(sc.Bytes(), &r))
				out = append(out, r)
			}
			f.Close()
		}
		return out
	}
	ref := func(typ, p, id string) truss.Ref {
		return truss.Ref{Type: truss.NodeType{DocumentID: "docs", ModuleID: "docs", RecordID: typ}, Key: []truss.Value{truss.String(p), truss.String(id)}}
	}
	apply := func(b truss.Batch) {
		must(store.Write(ctx, func(tx pgx.Tx) error { _, e := store.Graph().ApplyBatch(ctx, tx, b); return e }))
	}
	start := time.Now()
	var nodes []truss.Node
	est := 0
	flush := func() {
		if len(nodes) > 0 {
			apply(truss.Batch{PutNodes: nodes})
			nodes, est = nil, 0
		}
	}
	for _, r := range read("folders.jsonl") {
		nodes = append(nodes, truss.Node{Ref: ref("Folder", r.P, r.ID), Fields: []truss.Field{{Name: "name", Value: truss.String(r.Title)}}})
	}
	flush()
	for _, r := range read("docs.*.jsonl") {
		e := len(r.Note) + len(r.Title) + 220
		if len(nodes) > 0 && (est+e > truss.BatchDefaultBytes-8192 || len(nodes) >= truss.BatchDefaultOperations) {
			flush()
		}
		nodes = append(nodes, truss.Node{Ref: ref("Document", r.P, r.ID), Fields: []truss.Field{{Name: "title", Value: truss.String(r.Title)}, {Name: "note", Value: truss.String(r.Note)}}})
		est += e
	}
	flush()
	nodeSecs := time.Since(start).Seconds()
	var links []truss.Link
	for _, r := range read("links.*.jsonl") {
		rel, tt := "links", "Document"
		if r.Kind == "in" {
			rel, tt = "in", "Folder"
		}
		links = append(links, truss.Link{LinkRef: truss.LinkRef{Type: truss.LinkType{DocumentID: "docs", ModuleID: "docs", RelationshipID: rel}, Key: truss.String(r.LinkID)},
			Source: ref("Document", r.SrcP, r.SrcID), Target: ref(tt, r.TgtP, r.TgtID)})
		if len(links) >= 500 {
			apply(truss.Batch{PutLinks: links})
			links = nil
		}
	}
	if len(links) > 0 {
		apply(truss.Batch{PutLinks: links})
	}
	fmt.Printf("LOAD node_s=%.2f total_s=%.2f\n", nodeSecs, time.Since(start).Seconds())
}

func must(err error) {
	if err != nil {
		log.Fatal(err)
	}
}

type doc struct{ title, note string }

func makeDoc(i int) doc {
	id := did(i)
	r := &rng{s: uint64(i)*0x2545F4914F6CDD1D + 1}
	title := fmt.Sprintf("Field note %s: %s %s", id, word(r), word(r))
	target := 2300 + (i*61)%1500
	var b strings.Builder
	for b.Len() < target {
		fmt.Fprintf(&b, "## %s %s\n\n", cap1(word(r)), cap1(word(r)))
		for s := 4 + int(r.next()%5); s > 0; s-- {
			nw := 7 + int(r.next()%6)
			parts := make([]string, nw)
			for w := range parts {
				parts[w] = word(r)
			}
			b.WriteString(cap1(strings.Join(parts, " ")) + ". ")
			if r.next()%4 == 0 {
				b.WriteString("\n\n")
			}
		}
		b.WriteString("\n")
	}
	return doc{title, strings.TrimSpace(b.String())}
}

func cap1(s string) string { return strings.ToUpper(s[:1]) + s[1:] }

var words = strings.Fields("anchor basin cedar dune estuary fen granite hollow inlet juniper kettle lichen marsh notch outlook peat quartz ridge slack tide upstream valley weir willow brook cairn drift ember floe gale heather knoll loch moor niche otter prow quill surf tarn venture")

type rng struct{ s uint64 }

func (r *rng) next() uint64 {
	r.s += 0x9E3779B97F4A7C15
	z := r.s
	z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9
	z = (z ^ (z >> 27)) * 0x94D049BB133111EB
	return z ^ (z >> 31)
}

func word(r *rng) string { return words[r.next()%uint64(len(words))] }
