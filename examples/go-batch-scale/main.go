// SPDX-License-Identifier: MIT OR Apache-2.0

// Command go-batch-scale measures the embedded Go host's ApplyBatch import at
// scale with invented data only (docs/helix/02-design/graph-copy-batch-write.md).
// It loads -count generated documents in wire-bounded parts, proves the live
// count from storage after every part, applies 20 small change batches through
// a feed reader whose position was taken before the load, then stops cleanly
// and reopens the same store for a first-start reading.
//
// go-batch-scale is a measurement tool, not an example that runs by default:
// it refuses to start unless TRUSS_BATCH_SCALE=1 is set, needs at least 2,500
// documents so its change phase fits, and CI never invokes it. Server
// memory is measured from outside this process (see README.md); the program
// only writes phase markers that the external sampler reads.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io/fs"
	"log"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/DocumentDrivenDX/truss/hosts/go"
	"github.com/DocumentDrivenDX/truss/hosts/go/local"
	"github.com/jackc/pgx/v5"
)

var docType = truss.NodeType{DocumentID: "docs", ModuleID: "docs", RecordID: "Document"}

type partStat struct {
	dur   time.Duration
	nodes int
}

var splitCount int

func main() {
	if os.Getenv("TRUSS_BATCH_SCALE") != "1" {
		log.Fatal("go-batch-scale is a measurement tool; set TRUSS_BATCH_SCALE=1 to run it")
	}
	count := flag.Int("count", 0, "documents to load (run once per size)")
	work := flag.String("workdir", "", "scratch directory outside the repository (removed at exit unless -keep)")
	catalogPath := flag.String("catalog", "", "accepted catalog bundle (default: the repo's examples/go-graph/docs.catalog)")
	keep := flag.Bool("keep", false, "keep the scratch directory after the run")
	flag.Parse()
	if *count < 2500 || *work == "" {
		log.Fatal("supply -count (at least 2500 so the change phase has headroom) and -workdir")
	}
	if *catalogPath == "" {
		_, src, _, ok := runtime.Caller(0)
		if !ok {
			log.Fatal("cannot locate source dir; pass -catalog")
		}
		*catalogPath = filepath.Join(filepath.Dir(src), "..", "go-graph", "docs.catalog")
	}
	if err := run(context.Background(), *count, *work, *catalogPath, *keep); err != nil {
		log.Fatal(err)
	}
}

func run(ctx context.Context, n int, work, catalogPath string, keep bool) error {
	if err := os.MkdirAll(work, 0700); err != nil {
		return err
	}
	marker := func(phase string) {
		tmp := filepath.Join(work, ".phase.tmp")
		if err := os.WriteFile(tmp, []byte(phase), 0o644); err != nil {
			log.Print(err)
			return
		}
		_ = os.Rename(tmp, filepath.Join(work, ".phase"))
	}
	bundle, err := os.ReadFile(catalogPath)
	if err != nil {
		return err
	}
	c, err := truss.OpenCatalog(bundle, truss.CatalogOptions{})
	if err != nil {
		return err
	}
	storeDir, cacheDir := filepath.Join(work, "store"), filepath.Join(work, "cache")
	if !keep {
		defer func() { _ = os.RemoveAll(work) }()
	}

	// Phase: open. A fresh directory installs the copy-store generation.
	marker("open")
	opened := time.Now()
	store, err := local.Open(ctx, local.Options{Dir: storeDir, Cache: cacheDir, Catalog: c})
	if err != nil {
		return fmt.Errorf("open store: %w", err)
	}
	fmt.Printf("open_s=%.2f\n", time.Since(opened).Seconds())

	// Seed one document so a feed position exists, then take the reader
	// position before the bulk of the load. The resume check later proves
	// this reader continues from its position instead of starting over.
	marker("load")
	loadStart := time.Now()
	res, _, err := applyPart(ctx, store, truss.Batch{PutNodes: []truss.Node{makeDoc(0).node}})
	if err != nil {
		return fmt.Errorf("seed part: %w", err)
	}
	if res.Created != 1 {
		return fmt.Errorf("seed created %d", res.Created)
	}
	posSeed, seedItems, err := streamFeed(ctx, store, "", nil)
	if err != nil {
		return fmt.Errorf("reader position: %w", err)
	}
	if seedItems != 1 || posSeed == "" {
		return fmt.Errorf("reader position after seed: %d items %q", seedItems, posSeed)
	}
	fmt.Printf("seed_ok reader_position_chars=%d\n", len(posSeed))

	// Load docs 1..n-1 in parts that respect the recommended wire bounds.
	// After every committed part, a second reader streams the feed forward
	// from its own cursor and proves exactly that part's items became visible:
	// a per-part count read back through the graph interface, not internal
	// tables (the graph role deliberately cannot select them).
	var stats []partStat
	capBytes := truss.BatchDefaultBytes - 8192
	posCursor := posSeed
	part := []truss.Node{}
	partEst := 0
	flush := func() error {
		if len(part) == 0 {
			return nil
		}
		r, d, err := applyPart(ctx, store, truss.Batch{PutNodes: part})
		if err != nil {
			return fmt.Errorf("part of %d nodes: %w", len(part), err)
		}
		if r.Created != len(part) || r.Changed != 0 || r.Deleted != 0 {
			return fmt.Errorf("part of %d nodes counts %+v", len(part), *r)
		}
		stats = append(stats, partStat{d, len(part)})
		want := len(part)
		var newPos string
		var got int
		newPos, got, err = streamFeed(ctx, store, posCursor, nil)
		if err != nil {
			return fmt.Errorf("count read back after part of %d: %w", want, err)
		}
		if got != want {
			return fmt.Errorf("feed items after part of %d: got %d", want, got)
		}
		posCursor = newPos
		part, partEst = part[:0], 0
		return nil
	}
	for i := 1; i < n; i++ {
		doc := makeDoc(i)
		est := len(doc.title) + len(doc.note) + 220
		if len(part) > 0 && (partEst+est > capBytes || len(part) >= truss.BatchDefaultOperations) {
			if err := flush(); err != nil {
				return err
			}
		}
		part = append(part, doc.node)
		partEst += est
		if i%5000 == 0 {
			fmt.Printf("loaded=%d parts=%d\n", i, len(stats))
		}
	}
	if err := flush(); err != nil {
		return err
	}
	loadElapsed := time.Since(loadStart)
	fmt.Printf("RESULT count=%d parts=%d load_s=%.2f throughput_docs_s=%.0f splits=%d\n",
		n, len(stats), loadElapsed.Seconds(), float64(n)/loadElapsed.Seconds(), splitCount)
	reportParts(stats)

	// Phase: changes. Twenty small batches, each its own transaction: two
	// value updates, one new node, and two deletes of distinct tail documents.
	marker("changes")
	changesStart := time.Now()
	// Every batch asserts its own counters: two updates of existing documents
	// plus one new node, minus two deletes, nets -1 live document per batch.
	finalLive := n - 20
	for k := range 20 {
		u1 := 1 + (k*9973)%(n-2000)
		nodes := []truss.Node{}
		touched := map[string]bool{}
		for _, id := range [2]int{u1, u1 + 1} {
			d := makeDoc(id)
			touched[d.id] = true
			nodes = append(nodes, truss.Node{Ref: d.ref, Fields: []truss.Field{
				{Name: "title", Value: truss.String(d.title + fmt.Sprintf(" rev%d", k))},
				{Name: "note", Value: truss.String(fmt.Sprintf("Revision %d of the field note body.", k))},
			}})
		}
		nodes = append(nodes, makeDoc(n+k).node)
		deletes := []truss.Ref{}
		for j := range 2 {
			d := makeDoc(n - 1 - (k*2+j)*5)
			if touched[d.id] {
				return fmt.Errorf("change batch %d deletes an updated doc", k)
			}
			deletes = append(deletes, d.ref)
		}
		r, _, err := applyPart(ctx, store, truss.Batch{PutNodes: nodes, DeleteNodes: deletes})
		if err != nil {
			return fmt.Errorf("change batch %d: %w", k, err)
		}
		if *r != (truss.BatchResult{Created: 1, Changed: 2, Deleted: 2}) {
			return fmt.Errorf("change batch %d counts %+v", k, *r)
		}
	}
	fmt.Printf("RESULT changes_s=%.2f final_live=%d\n", time.Since(changesStart).Seconds(), finalLive)

	// Resume the pre-load reader from its saved position. It must receive
	// exactly the transactions since then, never the seed again, and never
	// raise StartOverError (which would mean it started over).
	seedSeen := false
	items, err := func() (int, error) {
		count := 0
		_, _, err := streamFeed(ctx, store, posSeed, func(ch truss.Change) error {
			count++
			if ch.Node != nil && len(ch.Node.Key) == 2 && ch.Node.Key[1].Text() == "000000" {
				seedSeen = true
			}
			return nil
		})
		return count, err
	}()
	if err != nil {
		var reset *truss.StartOverError
		if errors.As(err, &reset) {
			return fmt.Errorf("resume restarted from scratch: %s", reset.Reason)
		}
		return fmt.Errorf("resume: %w", err)
	}
	// Feed semantics (CONTRACT-016 graph_changes): each key comes once since
	// the position, as it is now or as a delete, however often it moved.
	// The updated and deleted keys below all already exist from the load, so
	// they fold into their single part-key entry; only the 20 created docs
	// add new keys.
	wantItems := (n - 1) + 20
	if items != wantItems {
		return fmt.Errorf("resume items %d want %d", items, wantItems)
	}
	if seedSeen {
		return errors.New("resume replayed the seed transaction")
	}
	fullItems, err := func() (int, error) {
		count := 0
		_, _, ferr := streamFeed(ctx, store, "", func(truss.Change) error {
			count++
			return nil
		})
		return count, ferr
	}()
	if err != nil {
		return err
	}
	// A full copy lists every live row and no deletes: n-20 live documents.
	if fullItems != finalLive {
		return fmt.Errorf("full copy items %d want %d live rows", fullItems, finalLive)
	}
	fmt.Printf("RESULT resume_items=%d full_live_items=%d resume_continued=true\n", items, fullItems)

	// Phase: stop, then a clean restart of the same store. Store.Close can
	// return nil while masking errLocked, so prove the old postmaster is gone
	// through its pid file rather than trusting the error.
	pidBefore, found, err := postmasterPID(storeDir)
	if err != nil {
		return err
	}
	if !found {
		return errors.New("no postmaster.pid before stop; cannot prove the old server exited")
	}
	marker("stop")
	if err := store.Close(); err != nil {
		return fmt.Errorf("close: %w", err)
	}
	for range 50 { // postmaster removes its pid file just before exiting
		_, found, err = postmasterPID(storeDir)
		if err != nil {
			return err
		}
		if !found {
			break
		}
		time.Sleep(100 * time.Millisecond)
	}
	if found {
		return fmt.Errorf("postmaster pid %d still holds %s after Close returned nil", pidBefore, storeDir)
	}
	time.Sleep(500 * time.Millisecond) // let the external sampler see the trough
	restartStart := time.Now()
	marker("firststart")
	openStart := time.Now()
	store, err = local.Open(ctx, local.Options{Dir: storeDir, Cache: cacheDir, Catalog: c})
	openElapsed := time.Since(openStart)
	if err != nil {
		return fmt.Errorf("reopen: %w", err)
	}
	feedStart := time.Now()
	startItems, err := func() (int, error) {
		count := 0
		_, _, ferr := streamFeed(ctx, store, "", func(truss.Change) error {
			count++
			return nil
		})
		return count, ferr
	}()
	feedElapsed := time.Since(feedStart)
	if err != nil {
		_ = store.Close()
		return fmt.Errorf("clean-restart feed: %w", err)
	}
	pidAfter, found, err := postmasterPID(storeDir)
	if err != nil {
		return err
	}
	if !found || pidAfter == pidBefore {
		_ = store.Close()
		return fmt.Errorf("postmaster did not change across the restart (before %d, after %d)", pidBefore, pidAfter)
	}
	if err := store.Close(); err != nil {
		return fmt.Errorf("close after clean restart: %w", err)
	}
	fmt.Printf("RESULT clean_restart=%q open_s=%.2f feed_read_s=%.2f total_s=%.2f items=%d postmaster_pid=%d->%d changed=true\n",
		"clean restart, warm OS cache, open plus full feed read",
		openElapsed.Seconds(), feedElapsed.Seconds(), time.Since(restartStart).Seconds(), startItems, pidBefore, pidAfter)
	if startItems != fullItems {
		return fmt.Errorf("clean-restart feed has %d items, want %d seen before stop", startItems, fullItems)
	}
	marker("done")
	return nil
}

// applyPart commits one batch in one short transaction. A too_large refusal on
// a multi-node part splits it and retries both halves in fresh transactions,
// as graph-copy-batch-write.md prescribes.
func applyPart(ctx context.Context, s *local.Store, b truss.Batch) (*truss.BatchResult, time.Duration, error) {
	start := time.Now()
	attempt := func(batch truss.Batch) (*truss.BatchResult, error) {
		var res *truss.BatchResult
		err := s.Write(ctx, func(tx pgx.Tx) error {
			r, e := s.Graph().ApplyBatch(ctx, tx, batch)
			if e != nil {
				return e
			}
			res = r
			return nil
		})
		return res, err
	}
	res, err := attempt(b)
	dur := time.Since(start)
	if err != nil {
		var be *truss.BatchError
		if errors.As(err, &be) && be.Reason == "too_large" && len(b.PutNodes) > 1 {
			splitCount++
			mid := len(b.PutNodes) / 2
			r1, d1, e1 := applyPart(ctx, s, truss.Batch{PutNodes: b.PutNodes[:mid]})
			if e1 != nil {
				return nil, dur, e1
			}
			r2, d2, e2 := applyPart(ctx, s, truss.Batch{PutNodes: b.PutNodes[mid:]})
			if e2 != nil {
				return nil, dur, e2
			}
			return &truss.BatchResult{Created: r1.Created + r2.Created, Changed: r1.Changed + r2.Changed, Deleted: r1.Deleted + r2.Deleted, Unchanged: r1.Unchanged + r2.Unchanged}, d1 + d2, nil
		}
		return nil, dur, err
	}
	return res, dur, nil
}

func streamFeed(ctx context.Context, s *local.Store, after string, each func(truss.Change) error) (string, int, error) {
	items := 0
	pos, err := func() (string, error) {
		var p string
		err := s.Read(ctx, func(tx pgx.Tx) error {
			var e error
			p, e = s.Graph().Changes(ctx, tx, after, func(ch truss.Change) error {
				items++
				if each != nil {
					return each(ch)
				}
				return nil
			})
			return e
		})
		return p, err
	}()
	return pos, items, err
}

func reportParts(stats []partStat) {
	durs := make([]time.Duration, len(stats))
	for i, st := range stats {
		durs[i] = st.dur
	}
	sort.Slice(durs, func(i, j int) bool { return durs[i] < durs[j] })
	pct := func(p float64) time.Duration { return durs[min(int(float64(len(durs)-1)*p), len(durs)-1)] }
	var sum time.Duration
	for _, d := range durs {
		sum += d
	}
	ms := func(d time.Duration) float64 { return float64(d.Microseconds()) / 1000 }
	fmt.Printf("RESULT part_ms min=%.1f avg=%.1f p50=%.1f p95=%.1f max=%.1f\n",
		ms(durs[0]), ms(sum/time.Duration(len(durs))), ms(pct(0.5)), ms(pct(0.95)), ms(durs[len(durs)-1]))
}

type doc struct {
	title, note string
	ref         truss.Ref
	node        truss.Node
	id          string
}

// makeDoc invents one deterministic markdown-shaped document of roughly 2-4 KB.
// Negative indices are never used; callers pass distinct non-negative ids.
func makeDoc(i int) doc {
	scope := fmt.Sprintf("scope-%02d", i%16)
	id := fmt.Sprintf("%06d", i)
	r := newRng(uint64(i)*0x2545F4914F6CDD1D + 1)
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
			sentence := strings.Join(parts, " ")
			b.WriteString(cap1(sentence) + ". ")
			if r.next()%4 == 0 {
				b.WriteString("\n\n")
			}
		}
		b.WriteString("\n")
	}
	note := strings.TrimSpace(b.String())
	ref := truss.Ref{Type: docType, Key: []truss.Value{truss.String(scope), truss.String(id)}}
	node := truss.Node{Ref: ref, Fields: []truss.Field{
		{Name: "title", Value: truss.String(title)},
		{Name: "note", Value: truss.String(note)},
	}}
	return doc{title: title, note: note, ref: ref, node: node, id: id}
}

func cap1(s string) string { return strings.ToUpper(s[:1]) + s[1:] }

var words = strings.Fields("anchor basin cedar dune estuary fen granite hollow inlet juniper kettle lichen marsh notch outlook peat quartz ridge slack tide upstream valley weir willow brook cairn drift ember floe gale heather knoll loch moor niche otter prow quill surf tarn venture")

type rng struct{ s uint64 }

func newRng(seed uint64) *rng { return &rng{s: seed} }

func (r *rng) next() uint64 {
	r.s += 0x9E3779B97F4A7C15
	z := r.s
	z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9
	z = (z ^ (z >> 27)) * 0x94D049BB133111EB
	return z ^ (z >> 31)
}

func word(r *rng) string { return words[r.next()%uint64(len(words))] }

// postmasterPID reads the pid from the single postmaster pid file under dir
// (<dir>/<generation>/data/postmaster.pid). found reports whether one exists;
// multiple matches are an error because they mean overlapping servers.
func postmasterPID(dir string) (pid int, found bool, err error) {
	matches, gerr := filepath.Glob(filepath.Join(dir, "*", "data", "postmaster.pid"))
	if gerr != nil {
		return 0, false, gerr
	}
	switch len(matches) {
	case 0:
		return 0, false, nil
	case 1:
	default:
		return 0, false, fmt.Errorf("multiple postmaster.pid files under %s", dir)
	}
	raw, rerr := os.ReadFile(matches[0])
	if rerr != nil {
		if errors.Is(rerr, fs.ErrNotExist) { // vanished between glob and read
			return 0, false, nil
		}
		return 0, false, rerr
	}
	line, _, _ := strings.Cut(string(raw), "\n")
	pid, perr := strconv.Atoi(strings.TrimSpace(line))
	if perr != nil || pid <= 1 {
		return 0, false, fmt.Errorf("postmaster.pid %s does not name a pid: %v", matches[0], perr)
	}
	return pid, true, nil
}
