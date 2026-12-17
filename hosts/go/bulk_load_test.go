// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

// The guarded bulk load call (docs/helix/02-design/graph-bulk-load.md, ADR-014
// Part A) exercised end to end against an installed copy store: parity with the
// single-transaction Python driver's supported cells and refusals, named-gate
// refusals that leave the store empty, interruption that restores the store, and
// the feed and normal writes that follow a committed load. Requires
// TRUSS_TEST_DATABASE_URL (scripts/with-host-test-cluster.py), UMF_PREPARED_WASM
// (the G1b prepared-evaluator artifact) and TRUSS_BULK_LOADER_WASM (the loader
// guest built from loader/ at the revision pinned in loader/Cargo.toml); the
// five engine-resource texts resolve from TRUSS_BULK_LOADER_UMF_ROOT or the
// cargo git checkout carrying that pinned revision. Without those artifacts the
// tests skip, exactly as the prepared-evaluator tests do.

import (
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
)

// bulkWriteSurfaceTables lists the tables the emptiness guard covers and the
// load writes; receipts and post-load counts agree across all of them.
var bulkWriteSurfaceTables = []string{"object", "edge", "key_bucket_guard",
	"object_key_bucket", "graph_copy_item", "object_key_reservation_bucket"}

// bulkLoaderResourceFiles maps the five prepared-ABI resource members onto their
// spec files at the pinned revision (loader/build.rs RESOURCE_PATHS).
var bulkLoaderResourceFiles = [][2]string{
	{"coreSchema", "spec/core/schema.json"},
	{"referenceSchema", "spec/core/semantic-type-reference.schema.json"},
	{"packageSchema", "spec/core/extension-package.schema.json"},
	{"constraints", "spec/metamodel/generated/core-constraints.json"},
	{"domainPolicy", "spec/metamodel/generated/domain-policy.json"},
}

// bulkPinnedUMFRev reads the revision loader/Cargo.toml pins for umf-core; the
// loader guest compiles exactly that revision and reports it in its revisions.
func bulkPinnedUMFRev(t *testing.T) string {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "loader", "Cargo.toml"))
	if err != nil {
		t.Fatalf("read loader/Cargo.toml: %v", err)
	}
	match := regexp.MustCompile(`(?m)^\s*umf-core\s*=.*rev\s*=\s*"([0-9a-f]{40})"`).FindSubmatch(raw)
	if match == nil {
		t.Fatal("loader/Cargo.toml pins no umf-core revision")
	}
	return string(match[1])
}

// bulkPinnedResources resolves the checkout carrying the pinned revision and
// reads the five spec files verbatim; both guests pin to this one set of texts.
func bulkPinnedResources(t *testing.T, rev string) map[string]string {
	t.Helper()
	var roots []string
	if env := os.Getenv("TRUSS_BULK_LOADER_UMF_ROOT"); env != "" {
		roots = append(roots, env)
	} else {
		home, err := os.UserHomeDir()
		if err != nil {
			t.Skipf("resolve home for the cargo git checkouts: %v", err)
		}
		matches, err := filepath.Glob(filepath.Join(home, ".cargo", "git", "checkouts", "umf-*", "*", "spec", "core", "schema.json"))
		if err != nil {
			t.Fatalf("glob cargo git checkouts: %v", err)
		}
		for _, path := range matches {
			dir := filepath.Dir(filepath.Dir(filepath.Dir(path)))
			if strings.HasPrefix(rev, filepath.Base(dir)) {
				roots = append(roots, dir)
			}
		}
	}
	var chosen string
	for _, root := range roots {
		if _, err := os.Stat(filepath.Join(root, "spec", "core", "schema.json")); err == nil {
			chosen = root
			break
		}
	}
	if chosen == "" {
		t.Skipf("no UMF checkout at %s; set TRUSS_BULK_LOADER_UMF_ROOT", rev)
	}
	resources := map[string]string{}
	for _, pair := range bulkLoaderResourceFiles {
		raw, err := os.ReadFile(filepath.Join(chosen, pair[1]))
		if err != nil {
			t.Fatalf("read %s at %s: %v", pair[1], chosen, err)
		}
		resources[pair[0]] = string(raw)
	}
	return resources
}

// bulkLoadGuests builds both pinned guests and the shared resource set. Each
// guest takes its own compiled-in pin check; the tests pass an accepted pin so
// the gate under test stays the driver's, not the loader's.
func bulkLoadGuests(t *testing.T) (*BulkLoaderHost, *UMFHost, string, map[string]string) {
	t.Helper()
	rev := bulkPinnedUMFRev(t)
	loaderPath := os.Getenv("TRUSS_BULK_LOADER_WASM")
	if loaderPath == "" {
		t.Skip("TRUSS_BULK_LOADER_WASM not set; skipping Go bulk load tests")
	}
	loaderWasm, err := os.ReadFile(loaderPath)
	if err != nil || len(loaderWasm) == 0 {
		t.Fatalf("read %s: %v", loaderPath, err)
	}
	loader, err := NewBulkLoaderHost(loaderWasm, "", UMFOptions{})
	if err != nil {
		t.Fatalf("NewBulkLoaderHost: %v", err)
	}
	prepared, err := NewUMFHost(umfTestArtifact(t), "", UMFOptions{})
	if err != nil {
		t.Fatalf("NewUMFHost: %v", err)
	}
	return loader, prepared, rev, bulkPinnedResources(t, rev)
}

// bulkNodeRecord renders one admitted Document record: project and id present,
// title optional, ids caller-chosen integers above zero.
func bulkNodeRecord(id int64, project, docID, title string) json.RawMessage {
	titleField := map[string]any{"field": map[string]string{"module": "docs", "element": "Document-title"}, "state": "absent"}
	if title != "" {
		titleField = map[string]any{"field": map[string]string{"module": "docs", "element": "Document-title"},
			"state": "present", "value": map[string]string{"string": title}}
	}
	record := map[string]any{"id": id, "module": "docs", "element": "Document", "values": []any{
		map[string]any{"field": map[string]string{"module": "docs", "element": "Document-project"},
			"state": "present", "value": map[string]string{"string": project}},
		map[string]any{"field": map[string]string{"module": "docs", "element": "Document-id"},
			"state": "present", "value": map[string]string{"string": docID}},
		titleField,
	}}
	raw, err := json.Marshal(record)
	if err != nil {
		panic(err)
	}
	return raw
}

// bulkLinkRecord renders one association record chaining two Documents; the end
// carriers follow the endpoint type's key order (project, id).
func bulkLinkRecord(id int64, linkID, sourceID, targetID string) json.RawMessage {
	record := map[string]any{"id": id, "module": "docs", "element": "Link", "values": []any{
		map[string]any{"field": map[string]string{"module": "docs", "element": "Link-id"},
			"state": "present", "value": map[string]string{"string": linkID}},
		map[string]any{"field": map[string]string{"module": "docs", "element": "Link-kind"}, "state": "absent"},
	}, "source": []any{map[string]string{"string": "p"}, map[string]string{"string": sourceID}},
		"target": []any{map[string]string{"string": "p"}, map[string]string{"string": targetID}}}
	raw, err := json.Marshal(record)
	if err != nil {
		panic(err)
	}
	return raw
}

// bulkChainRecords builds a node-before-link chain: nodes n001..nNNN keyed
// (p, doc-NNN) and links chaining consecutive nodes, respecting the catalog's
// target multiplicity of one.
func bulkChainRecords(nodes, links int, titlePad int) []json.RawMessage {
	var records []json.RawMessage
	pad := strings.Repeat("x", titlePad)
	for i := 1; i <= nodes; i++ {
		records = append(records, bulkNodeRecord(int64(i), "p", fmt.Sprintf("doc-%03d", i), pad))
	}
	for i := 1; i <= links; i++ {
		records = append(records, bulkLinkRecord(int64(nodes+i), fmt.Sprintf("link-%03d", i),
			fmt.Sprintf("doc-%03d", i), fmt.Sprintf("doc-%03d", i%nodes+1)))
	}
	return records
}

// bulkLoadFixture installs the checked catalog into a fresh database and returns
// the admin connection; cleanup drops the database and the local roles.
func bulkLoadFixture(t *testing.T, name string) (*Catalog, *pgx.Conn) {
	t.Helper()
	ctx := t.Context()
	c, _ := testCatalogBundle(t)
	url := databaseURL(t, name, "")
	db, err := pgx.Connect(ctx, url)
	if err != nil {
		t.Fatal(err)
	}
	tx, err := db.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if err := c.install(ctx, tx, "allow"); err != nil {
		t.Fatalf("install: %v", err)
	}
	if err := tx.Commit(ctx); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		_ = db.Close(context.Background())
		admin, err := pgx.Connect(context.Background(), os.Getenv("TRUSS_TEST_DATABASE_URL"))
		if err != nil {
			return
		}
		defer admin.Close(context.Background())
		_, _ = admin.Exec(context.Background(), "DROP DATABASE IF EXISTS "+name)
		for _, role := range []string{"truss_local_graph", "truss_local_registrar", "truss_local_reader",
			"truss_local_writer", "truss_local_owner", "truss_local_registration"} {
			_, _ = admin.Exec(context.Background(), "DROP ROLE IF EXISTS "+role)
		}
	})
	return c, db
}

// bulkTableCounts reads every written-table count in one round trip.
func bulkTableCounts(t *testing.T, db *pgx.Conn) map[string]int64 {
	t.Helper()
	counts := map[string]int64{}
	for _, table := range bulkWriteSurfaceTables {
		var n int64
		if err := db.QueryRow(t.Context(), "SELECT count(*) FROM truss."+table).Scan(&n); err != nil {
			t.Fatalf("count %s: %v", table, err)
		}
		counts[table] = n
	}
	return counts
}

// bulkWritingFlag reads the copy-state gate: false once no load is in flight.
func bulkWritingFlag(t *testing.T, db *pgx.Conn) bool {
	t.Helper()
	var writing bool
	if err := db.QueryRow(t.Context(), "SELECT writing FROM truss.graph_copy_state").Scan(&writing); err != nil {
		t.Fatalf("read copy state: %v", err)
	}
	return writing
}

// bulkSurfaceShape snapshots every index and constraint definition over the
// written tables, compared by definition rather than by name alone, so a rebuild
// that restored a different shape would not compare equal.
func bulkSurfaceShape(t *testing.T, db *pgx.Conn) []string {
	t.Helper()
	in := "'" + strings.Join(bulkWriteSurfaceTables[:len(bulkWriteSurfaceTables)-1], "','") + "'"
	rows, err := db.Query(t.Context(), `
        SELECT conrelid::regclass::text || ':' || conname || ':' || pg_get_constraintdef(oid)
        FROM pg_catalog.pg_constraint
        WHERE connamespace = 'truss'::regnamespace AND conrelid::regclass::text IN (`+in+`)
        UNION ALL
        SELECT c.relname || ':' || i.indexrelid::regclass::text
        FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class c ON c.oid = i.indrelid
        WHERE c.relnamespace = 'truss'::regnamespace
          AND c.relname IN (`+in+`)
          AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_constraint pc WHERE pc.conindid = i.indexrelid)
        ORDER BY 1`)
	if err != nil {
		t.Fatalf("snapshot write surface: %v", err)
	}
	defer rows.Close()
	var shape []string
	for rows.Next() {
		var item string
		if err := rows.Scan(&item); err != nil {
			t.Fatalf("scan surface: %v", err)
		}
		shape = append(shape, item)
	}
	sort.Strings(shape)
	return shape
}

// bulkRefusalReason extracts the named refusal reason, failing on any other error.
func bulkRefusalReason(t *testing.T, err error) string {
	t.Helper()
	var refusal *BulkLoadRefusal
	if !errors.As(err, &refusal) {
		t.Fatalf("want a named bulk refusal, got %v", err)
	}
	return refusal.Reason
}

// bulkLoadTestInput assembles a validated request from the shared guests and records.
func bulkLoadTestInput(loader *BulkLoaderHost, prepared *UMFHost, rev string,
	resources map[string]string, records []json.RawMessage, batchSize int) BulkLoadInput {
	return BulkLoadInput{Records: records, BatchSize: batchSize, Loader: loader, Prepared: prepared,
		UMFMarkerCommit: rev, UMFResources: resources}
}

// @covers ADR-014-V1
func TestGoBulkLoadParity(t *testing.T) {
	ctx := t.Context()
	loader, prepared, rev, resources := bulkLoadGuests(t)
	c, db := bulkLoadFixture(t, "go_bulk_parity")
	before := bulkSurfaceShape(t, db)

	records := bulkChainRecords(6, 5, 0)
	in := bulkLoadTestInput(loader, prepared, rev, resources, records, 2)
	report, err := BulkLoad(ctx, db, in)
	if err != nil {
		t.Fatalf("BulkLoad: %v", err)
	}
	if report.XID == "" || report.Rows <= 0 {
		t.Fatalf("report carries no publishing frame: %+v", report)
	}

	counts := bulkTableCounts(t, db)
	for table, receipt := range report.Receipts {
		if counts[table] != receipt.Rows {
			t.Errorf("%s: committed %d rows, receipt claims %d", table, counts[table], receipt.Rows)
		}
		if receipt.Rows <= 0 {
			t.Errorf("%s streamed nothing", table)
		}
	}
	// The chain renders one object, one key bucket and one copy item per record,
	// plus one edge per link; the reservation bucket stays untouched by a load.
	want := map[string]int64{"object": 11, "edge": 5, "object_key_bucket": 11, "graph_copy_item": 11}
	for table, expected := range want {
		if counts[table] != expected {
			t.Errorf("%s: %d rows, want %d", table, counts[table], expected)
		}
	}
	if counts["object_key_reservation_bucket"] != 0 {
		t.Errorf("reservation bucket holds %d rows after a clean load", counts["object_key_reservation_bucket"])
	}
	var guard int64
	if err := db.QueryRow(ctx, "SELECT count(*) FROM truss.key_bucket_guard").Scan(&guard); err != nil {
		t.Fatal(err)
	}
	if guard != 11 {
		t.Errorf("key_bucket_guard holds %d rows, want one per distinct key (11)", guard)
	}
	var writing bool
	if err := db.QueryRow(ctx, "SELECT writing FROM truss.graph_copy_state").Scan(&writing); err != nil {
		t.Fatal(err)
	}
	if writing {
		t.Error("copy state still writes after commit")
	}
	var items int64
	if err := db.QueryRow(ctx, "SELECT count(*) FROM truss.graph_copy_item WHERE xid = $1::xid8", report.XID).Scan(&items); err != nil {
		t.Fatal(err)
	}
	if items != 11 {
		t.Errorf("graph_copy_item scoping: %d items carry xid %s, want 11", items, report.XID)
	}
	if got := bulkSurfaceShape(t, db); strings.Join(got, "\n") != strings.Join(before, "\n") {
		t.Errorf("write surface was not restored:\nbefore %v\nafter  %v", before, got)
	}

	// Sequence reservations landed past the run's high-water marks.
	var idSeq, bucketSeq int64
	if err := db.QueryRow(ctx, "SELECT last_value FROM truss.id_seq").Scan(&idSeq); err != nil {
		t.Fatal(err)
	}
	if err := db.QueryRow(ctx, "SELECT last_value FROM truss.key_storage_row_seq").Scan(&bucketSeq); err != nil {
		t.Fatal(err)
	}
	if idSeq < report.IDHighWater || bucketSeq < report.KeyStorageHighWater {
		t.Errorf("sequences (%d, %d) below high-water marks (%d, %d)", idSeq, bucketSeq, report.IDHighWater, report.KeyStorageHighWater)
	}

	// Parity with the prepared ABI: every stored key bucket byte-for-byte equals
	// a fresh EncodeKey derivation through the G1b guest -- the same encoder
	// family that rendered the rows and the SQL-side canary legs.
	rows, err := db.Query(ctx, `SELECT o.id, b.key_bytes FROM truss.object o
        JOIN truss.object_key_bucket b ON b.object_id = o.id AND b.type_id = o.type_id ORDER BY o.id`)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	identities := map[int64]string{}
	for rows.Next() {
		var id int64
		var keyBytes []byte
		if err := rows.Scan(&id, &keyBytes); err != nil {
			t.Fatal(err)
		}
		identities[id] = hex.EncodeToString(keyBytes)
	}
	// Every record -- nodes and association records alike -- stores one keyed
	// bucket row, so eleven keyed objects back the six-node chain.
	if len(identities) != 11 {
		t.Fatalf("stored keyed objects: %d, want 11", len(identities))
	}
	preparedHost, err := NewUMFHost(umfTestArtifact(t), "", UMFOptions{})
	if err != nil {
		t.Fatal(err)
	}
	// The canary leg re-derives each stored key through G1b's prepared key ABI;
	// the prepared guest carries the five schemas as parsed objects.
	scope, err := preparedHost.Prepared(ctx, UMFPrepareInput{Source: umfTestSource(t), Resources: umfTestResources(t)})
	if err != nil {
		t.Fatalf("prepare canary scope: %v", err)
	}
	defer scope.Close()
	for i := 1; i <= 6; i++ {
		id := int64(i)
		keyValues := fmt.Sprintf(`[{"string":"p"},{"string":"doc-%03d"}]`, i)
		key, err := scope.EncodeKey(ctx, []byte(`{"module":"docs","element":"Document","key":"document-key"}`), []byte(keyValues))
		if err != nil {
			t.Fatalf("EncodeKey doc-%03d: %v", i, err)
		}
		// The bucket stores the canonical transport spelling
		// `umf-key-tuple-v1:hex:<tuple>` (catalog-key-backfill.sql), so compare
		// the prepared encoder's tuple bytes wrapped the same way.
		want := hex.EncodeToString([]byte("umf-key-tuple-v1:hex:" + key))
		if identities[id] != want {
			t.Errorf("object %d stored key %s, prepared encoder derives %s", id, identities[id], want)
		}
	}

	// The committed store feeds normal reads and writes: the change feed replays
	// the loaded graph and an ordinary Replace commits above the reserved ids.
	cfg := db.Config()
	cfg.User = "truss_local_graph"
	cfg.RuntimeParams["timezone"] = "UTC"
	person, err := pgx.ConnectConfig(ctx, cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer person.Close(ctx)
	g := NewGraph(c)
	read, err := person.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	var seen int
	pos, err := g.Changes(ctx, read, "", func(item Change) error { seen++; return nil })
	if err != nil {
		t.Fatalf("feed after bulk load: %v", err)
	}
	read.Rollback(ctx)
	if pos == "" || seen == 0 {
		t.Errorf("feed replayed %d changes at position %q", seen, pos)
	}
	write, err := person.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	result, err := g.Replace(ctx, write, []Scope{{Name: "p", Nodes: []Node{
		{Ref: Ref{NodeType{"docs", "docs", "Document"}, []Value{String("p"), String("doc-new")}}},
	}}}, ReplaceOptions{})
	if err != nil {
		t.Fatalf("normal write after bulk load: %v", err)
	}
	// Replace is a whole-store replacement: the loaded eleven objects go and the
	// single carried document is created from ids drawn above the reserved marks.
	if *result != (ReplaceResult{Created: 1, Deleted: 11}) {
		t.Fatalf("normal write result: %+v", result)
	}
	if err := write.Commit(ctx); err != nil {
		t.Fatal(err)
	}
}

// @covers ADR-014-V1
func TestGoBulkLoadRefusals(t *testing.T) {
	ctx := t.Context()
	loader, prepared, rev, resources := bulkLoadGuests(t)
	clean := func(t *testing.T, name string) (*pgx.Conn, BulkLoadInput) {
		t.Helper()
		_, db := bulkLoadFixture(t, name)
		return db, bulkLoadTestInput(loader, prepared, rev, resources, bulkChainRecords(2, 1, 0), 0)
	}
	empty := func(t *testing.T, db *pgx.Conn) {
		t.Helper()
		for table, n := range bulkTableCounts(t, db) {
			if n != 0 {
				t.Errorf("refusal left %d rows in %s", n, table)
			}
		}
		if bulkWritingFlag(t, db) {
			t.Error("refusal left the copy state writing")
		}
	}

	t.Run("busy_writer", func(t *testing.T) {
		db, in := clean(t, "go_bulk_busy")
		rival, err := pgx.ConnectConfig(ctx, db.Config())
		if err != nil {
			t.Fatal(err)
		}
		defer rival.Close(ctx)
		held, err := rival.Begin(ctx)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := held.Exec(ctx, "SELECT pg_advisory_xact_lock($1, $2)", bulkWriterLockClass, bulkWriterLockKey); err != nil {
			t.Fatal(err)
		}
		_, err = BulkLoad(ctx, db, in)
		if reason := bulkRefusalReason(t, err); reason != "BULK_WRITER_BUSY" {
			t.Fatalf("want BULK_WRITER_BUSY, got %q (%v)", reason, err)
		}
		if err := held.Rollback(ctx); err != nil {
			t.Fatal(err)
		}
		empty(t, db)
		// Idle again: the very same request loads cleanly.
		if _, err := BulkLoad(ctx, db, in); err != nil {
			t.Fatalf("load after the rival left: %v", err)
		}
	})

	t.Run("open_transaction", func(t *testing.T) {
		db, in := clean(t, "go_bulk_open_tx")
		open, err := db.Begin(ctx)
		if err != nil {
			t.Fatal(err)
		}
		_, err = BulkLoad(ctx, db, in)
		if reason := bulkRefusalReason(t, err); reason != "BULK_CONNECTION_IN_TRANSACTION" {
			t.Fatalf("want BULK_CONNECTION_IN_TRANSACTION, got %q (%v)", reason, err)
		}
		if err := open.Rollback(ctx); err != nil {
			t.Fatal(err)
		}
		empty(t, db)
		if _, err := BulkLoad(ctx, db, in); err != nil {
			t.Fatalf("load after the open transaction closed: %v", err)
		}
	})

	t.Run("non_empty_graph", func(t *testing.T) {
		db, in := clean(t, "go_bulk_nonempty")
		first, err := BulkLoad(ctx, db, in)
		if err != nil {
			t.Fatal(err)
		}
		before := bulkTableCounts(t, db)
		_, err = BulkLoad(ctx, db, in)
		if reason := bulkRefusalReason(t, err); reason != "BULK_GRAPH_NOT_EMPTY" {
			t.Fatalf("want BULK_GRAPH_NOT_EMPTY, got %q (%v)", reason, err)
		}
		after := bulkTableCounts(t, db)
		for table, n := range before {
			if after[table] != n {
				t.Errorf("refusal changed %s: %d -> %d", table, n, after[table])
			}
		}
		if first.Rows <= 0 {
			t.Fatal("first load carried no rows")
		}
	})

	t.Run("tampered_document_digest", func(t *testing.T) {
		db, in := clean(t, "go_bulk_tampered")
		// Catalog history is immutable, so stand in for a corrupted store by adding a
		// newer revision whose document no longer matches its recorded digest.
		if _, err := db.Exec(ctx, "INSERT INTO truss.schema_rev (rev) VALUES (99)"); err != nil {
			t.Fatal(err)
		}
		if _, err := db.Exec(ctx, `
            INSERT INTO truss.schema_doc (rev, ord, doc_id, doc_revision, umf_version,
                                          content_sha256, document, validation)
            SELECT 99, ord, doc_id, doc_revision, umf_version, repeat('0', 64), document, validation
            FROM truss.schema_doc`); err != nil {
			t.Fatal(err)
		}
		_, err := BulkLoad(ctx, db, in)
		if reason := bulkRefusalReason(t, err); reason != "stored_document_digest_mismatch" {
			t.Fatalf("want stored_document_digest_mismatch, got %q (%v)", reason, err)
		}
		empty(t, db)
	})

	t.Run("missing_installation_marker", func(t *testing.T) {
		db, in := clean(t, "go_bulk_no_marker")
		// The installation record sits behind the catalog immutability guard; stand the
		// triggers down to fabricate a store whose installation attestation is gone.
		statements := []string{
			"ALTER TABLE truss.runtime_initialization_custody DISABLE TRIGGER runtime_initialization_custody_immutable",
			"ALTER TABLE truss.catalog_registration_request DISABLE TRIGGER catalog_immutable",
			"ALTER TABLE truss.catalog_runtime_installation DISABLE TRIGGER catalog_immutable",
			"DELETE FROM truss.runtime_initialization_custody",
			"DELETE FROM truss.catalog_registration_request",
			"DELETE FROM truss.catalog_runtime_installation",
		}
		for _, statement := range statements {
			if _, err := db.Exec(ctx, statement); err != nil {
				t.Fatal(err)
			}
		}
		_, err := BulkLoad(ctx, db, in)
		if reason := bulkRefusalReason(t, err); reason != "BULK_INSTALLATION_MARKER_INVALID" {
			t.Fatalf("want BULK_INSTALLATION_MARKER_INVALID, got %q (%v)", reason, err)
		}
		empty(t, db)
	})

	t.Run("loader_pin_skew", func(t *testing.T) {
		db, in := clean(t, "go_bulk_pin_skew")
		in.UMFMarkerCommit = umfFlipHex(in.UMFMarkerCommit)
		_, err := BulkLoad(ctx, db, in)
		if reason := bulkRefusalReason(t, err); reason != "BULK_UMF_PIN_SKEW" {
			t.Fatalf("want BULK_UMF_PIN_SKEW, got %q (%v)", reason, err)
		}
		empty(t, db)
	})

	t.Run("nul_in_record", func(t *testing.T) {
		_, db := bulkLoadFixture(t, "go_bulk_nul")
		in := bulkLoadTestInput(loader, prepared, rev, resources,
			[]json.RawMessage{bulkNodeRecord(1, "p", "doc-001", "bad\u0000title")}, 0)
		_, err := BulkLoad(ctx, db, in)
		if reason := bulkRefusalReason(t, err); reason != "LOADER_NUL_REFUSED" {
			t.Fatalf("want LOADER_NUL_REFUSED, got %q (%v)", reason, err)
		}
		empty(t, db)
	})

	t.Run("unsupported_cell_family", func(t *testing.T) {
		_, db := bulkLoadFixture(t, "go_bulk_family")
		record := json.RawMessage(`{"id":1,"module":"docs","element":"Document","values":[
            {"field":{"module":"docs","element":"Document-project"},"state":"present","value":{"string":"p"}},
            {"field":{"module":"docs","element":"Document-id"},"state":"present","value":{"string":"doc-001"}},
            {"field":{"module":"docs","element":"Document-title"},"state":"present","value":{"date":"2026-02-14"}}]}`)
		in := bulkLoadTestInput(loader, prepared, rev, resources, []json.RawMessage{record}, 0)
		_, err := BulkLoad(ctx, db, in)
		reason := bulkRefusalReason(t, err)
		if reason != "LOADER_CELL_FAMILY_UNSUPPORTED" && reason != "LOADER_RECORD_REFUSED" {
			t.Fatalf("want a named cell/refusal code, got %q (%v)", reason, err)
		}
		empty(t, db)
	})

	t.Run("unknown_table_never_streams", func(t *testing.T) {
		// The transport raises BULK_TABLE_UNKNOWN before any write when a segment
		// names a table outside the written surface.
		_, db := bulkLoadFixture(t, "go_bulk_unknown_table")
		_, err := bulkStreamSegment(ctx, db, "not_a_written_table", []string{"row\n"})
		if reason := bulkRefusalReason(t, err); reason != "BULK_TABLE_UNKNOWN" {
			t.Fatalf("want BULK_TABLE_UNKNOWN, got %q (%v)", reason, err)
		}
		empty(t, db)
	})
}

// @covers ADR-014-V1
func TestGoBulkLoadInterruptedRestoresStore(t *testing.T) {
	ctx := t.Context()
	loader, prepared, rev, resources := bulkLoadGuests(t)
	_, db := bulkLoadFixture(t, "go_bulk_interrupted")
	adminURL := os.Getenv("TRUSS_TEST_DATABASE_URL")

	// A wide streaming window: enough payload that the COPY phase outlasts the
	// poller's sight of it, so cancellation lands mid-stream rather than at a gate.
	records := bulkChainRecords(200, 0, 24*1024)
	cut, cancel := context.WithCancel(ctx)
	done := make(chan error, 1)
	go func() {
		report, err := BulkLoad(cut, db, bulkLoadTestInput(loader, prepared, rev, resources, records, 25))
		_ = report
		done <- err
	}()

	admin, err := pgx.Connect(ctx, adminURL)
	if err != nil {
		cancel()
		t.Fatal(err)
	}
	defer admin.Close(ctx)
	deadline := time.Now().Add(60 * time.Second)
	// waitForCopy reports whether the poller sighted the COPY phase before the
	// load settled, plus any error the load finished with first.
	waitForCopy := func() (sighted bool, earlyErr error) {
		for time.Now().Before(deadline) {
			select {
			case err := <-done:
				return false, err
			case <-time.After(time.Millisecond):
			}
			var copying int
			if err := admin.QueryRow(ctx, `SELECT count(*) FROM pg_stat_activity
            WHERE state <> 'idle' AND usename = current_user AND query ILIKE 'COPY truss.%'`).Scan(&copying); err == nil && copying > 0 {
				cancel()
				return true, nil
			}
		}
		return false, nil
	}
	sighted, earlyErr := waitForCopy()
	if !sighted && earlyErr != nil {
		// The load finished before the poller saw its COPY: not an interruption.
		t.Fatalf("load failed before any interruption: %v", earlyErr)
	}
	if !sighted {
		t.Log("no COPY window observed within the deadline; load ran to completion")
	}
	err = <-done
	interrupted := sighted
	if interrupted {
		if err == nil {
			t.Fatal("cancellation during COPY still reported a committed load")
		}
		// pgx retires a connection whose context died mid-COPY; verify through a fresh one.
		_ = db.Close(context.Background())
		target, err := url.Parse(adminURL)
		if err != nil {
			t.Fatal(err)
		}
		target.Path = "/go_bulk_interrupted"
		q := target.Query()
		q.Del("dbname")
		q.Del("database")
		target.RawQuery = q.Encode()
		fresh, err := pgx.Connect(ctx, target.String())
		if err != nil {
			t.Fatal(err)
		}
		defer fresh.Close(context.Background())
		for table, n := range bulkTableCounts(t, fresh) {
			if n != 0 {
				t.Errorf("interrupted load left %d rows in %s", n, table)
			}
		}
		if bulkWritingFlag(t, fresh) {
			t.Error("interrupted load left the copy state writing")
		}
		// The store is reusable: a small clean load commits right behind it.
		small := bulkChainRecords(3, 2, 0)
		report, err := BulkLoad(ctx, fresh, bulkLoadTestInput(loader, prepared, rev, resources, small, 0))
		if err != nil {
			t.Fatalf("reload after interruption: %v", err)
		}
		if report.Receipts["object"].Rows != 5 || report.Receipts["edge"].Rows != 2 {
			t.Fatalf("reload receipts wrong: %+v", report.Receipts)
		}
	} else if err != nil {
		t.Fatalf("uninterrupted load failed: %v", err)
	}
}

// @covers ADR-014-V1
func TestGoBulkLoadFeedAfterCommit(t *testing.T) {
	ctx := t.Context()
	loader, prepared, rev, resources := bulkLoadGuests(t)
	c, db := bulkLoadFixture(t, "go_bulk_feed")

	records := bulkChainRecords(4, 3, 0)
	report, err := BulkLoad(ctx, db, bulkLoadTestInput(loader, prepared, rev, resources, records, 1))
	if err != nil {
		t.Fatalf("BulkLoad: %v", err)
	}
	if bulkWritingFlag(t, db) {
		t.Fatal("copy state still writes after commit")
	}

	// Every loaded record reaches the feed exactly once under the load's xid, and
	// the journal-side counters agree with the streamed receipts.
	var items, nodes, links int64
	rows, err := db.Query(ctx, "SELECT kind, count(*) FROM truss.graph_copy_item WHERE xid = $1::xid8 GROUP BY kind", report.XID)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	for rows.Next() {
		var kind string
		var n int64
		if err := rows.Scan(&kind, &n); err != nil {
			t.Fatal(err)
		}
		switch kind {
		case "node":
			nodes += n
		case "link":
			links += n
		default:
			t.Errorf("unexpected item kind %q", kind)
		}
		items += n
	}
	if nodes != 4 || links != 3 || items != 7 {
		t.Errorf("item scoping: %d nodes, %d links, %d total; want 4/3/7", nodes, links, items)
	}
	if report.Receipts["graph_copy_item"].Rows != items {
		t.Errorf("receipt claims %d items, store holds %d", report.Receipts["graph_copy_item"].Rows, items)
	}

	cfg := db.Config()
	cfg.User = "truss_local_graph"
	cfg.RuntimeParams["timezone"] = "UTC"
	person, err := pgx.ConnectConfig(ctx, cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer person.Close(ctx)
	g := NewGraph(c)
	read, err := person.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	var nodeKeys, linkKeys []string
	pos, err := g.Changes(ctx, read, "", func(item Change) error {
		if item.Node != nil {
			nodeKeys = append(nodeKeys, fmt.Sprint(item.Node.Ref.Key))
		}
		if item.Link != nil {
			linkKeys = append(linkKeys, fmt.Sprint(item.Link.LinkRef))
		}
		return nil
	})
	if err != nil {
		t.Fatalf("feed after bulk load: %v", err)
	}
	read.Rollback(ctx)
	if pos == "" {
		t.Fatal("feed reports no position after a committed load")
	}
	if len(nodeKeys) < 4 || len(linkKeys) < 3 {
		t.Errorf("feed replayed %d nodes and %d links, want at least 4 and 3", len(nodeKeys), len(linkKeys))
	}

	// Normal writes continue above the reserved high-water marks: the next
	// allocation cannot collide with any loaded id.
	var nextID, maxObject int64
	if err := db.QueryRow(ctx, "SELECT nextval('truss.id_seq')").Scan(&nextID); err != nil {
		t.Fatal(err)
	}
	if err := db.QueryRow(ctx, "SELECT coalesce(max(id), 0) FROM truss.object").Scan(&maxObject); err != nil {
		t.Fatal(err)
	}
	if nextID <= maxObject || nextID <= report.IDHighWater {
		t.Errorf("next allocation %d collides below high-water %d / max object %d", nextID, report.IDHighWater, maxObject)
	}
	write, err := person.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	result, err := g.Replace(ctx, write, []Scope{{Name: "p", Nodes: []Node{
		{Ref: Ref{NodeType{"docs", "docs", "Document"}, []Value{String("p"), String("doc-after")}}},
	}}}, ReplaceOptions{})
	if err != nil {
		t.Fatalf("normal write after committed load: %v", err)
	}
	// Whole-store replacement again: the seven loaded objects go, one comes.
	if *result != (ReplaceResult{Created: 1, Deleted: 7}) {
		t.Fatalf("normal write result: %+v", result)
	}
	if err := write.Commit(ctx); err != nil {
		t.Fatal(err)
	}
}
