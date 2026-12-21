// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

// Experimental Go port of the guarded single-transaction bulk-load driver
// (packages/python/src/truss/_bulk_load_driver.py, slice H1), running the
// procedure of graph-bulk-load.md with ADR-014 Part A guards on. This is a
// development-path driver for one pinned loader guest over one host connection:
// it makes no throughput claim, ships no fast mode and carries no release
// surface. Parity targets are PR 99's supported cells and refusals.
//
// The procedure, in one transaction on an idle connection: take the writer
// lock, preflight the installed store (installation marker, stored catalog,
// stored-document digests, per-type canary keys derived through the prepared
// UMF key ABI and both installed SQL derivations, the loader guest's compiled
// UMF pin), verify the graph is empty, call runtime_graph_copy_begin, drop the
// write surface, stream the loader's COPY-text segments over STDIN, reserve
// the allocation sequences past the run's high-water marks, rebuild indexes
// and constraints, ANALYZE, call runtime_graph_copy_end and commit. DDL is
// transactional, so any refusal or failure rolls the whole load back to the
// empty graph with no recovery code.
//
// Validation lives app-side exactly once per record: the loader guest runs the
// UMF record evaluator over every record before rendering its rows (ADR-014
// Part A item 5), and the driver never re-implements UMF semantics. ApplyBatch
// remains the bulk fallback; nothing here adds server parity to the critical
// path.

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strings"

	"github.com/jackc/pgx/v5"
)

const (
	// bulkWriterLockClass/Key is the same writer lock ApplyBatch and Replace
	// take (graph-apply-batch.sql).
	bulkWriterLockClass = 1953658227
	bulkWriterLockKey   = 1735549296

	// bulkCanaryString renders string-family canary cells; truncated to the
	// admitted length when a facet bounds it.
	bulkCanaryString = "truss-canary"

	// bulkContextTimestamp is a placeholder timestamp: the loader validates its
	// shape but a canary renders and reserves nothing, so no wall-clock value
	// ever reaches the database.
	bulkContextTimestamp = "2026-02-14T09:00:00+00:00"

	// bulkDocUMFVersion is the only stored document revision the load admits.
	bulkDocUMFVersion = "0.10.0"

	bulkDefaultBatchSize = 256
	bulkMaxBatchSize     = 1024
)

// bulkWrittenTables names the five tables the loader writes; the emptiness
// guard also watches the reservation bucket below.
var bulkWrittenTables = []string{"object", "edge", "key_bucket_guard", "object_key_bucket", "graph_copy_item"}

// bulkReservationTable is the sixth table the emptiness check guards.
const bulkReservationTable = "object_key_reservation_bucket"

// bulkLoadColumns fixes each written table's COPY column order, mirroring the
// transport's LOAD_COLUMNS and the loader's rendered row frames.
var bulkLoadColumns = map[string][]string{
	"object":            {"id", "type_id", "props", "retained", "root_id", "root_type", "rev", "ver", "created_at", "updated_at"},
	"key_bucket_guard":  {"namespace_sha256", "key_sha256", "generation"},
	"object_key_bucket": {"storage_row_id", "type_id", "key_num", "object_id", "namespace_bytes", "key_bytes", "original_context_bytes"},
	"graph_copy_item":   {"kind", "type_id", "key_bytes", "live", "object_id", "edge_id", "version", "xid", "item"},
	"edge":              {"id", "rel_type_id", "source_id", "source_type", "target_id", "target_type", "order_key", "rev"},
}

// BulkLoadRefusal is a named refusal. Reason identifies the refusing gate
// (BULK_*, LOADER_* or a canary/catalog/document gate) or ABI capacity limit.
type BulkLoadRefusal struct {
	Reason string
	Detail string
}

func (e *BulkLoadRefusal) Error() string {
	if e.Detail == "" {
		return e.Reason
	}
	return e.Reason + ": " + e.Detail
}

// bulkRefusal maps an error onto a named refusal: guest LOADER_* codes carry
// through as reasons, existing refusals pass unchanged, and anything else stays
// a plain error (which still rolls the transaction back).
func bulkRefusal(err error) error {
	var refusal *BulkLoadRefusal
	if errors.As(err, &refusal) {
		return refusal
	}
	var guestErr *UMFError
	if errors.As(err, &guestErr) && guestErr.Code != "" {
		return &BulkLoadRefusal{Reason: guestErr.Code, Detail: guestErr.Message}
	}
	return err
}

// BulkCopyReceipt reports rows and payload bytes one streamed run delivered to
// one table: what reached STDIN, not what committed; the commit is the driver's.
type BulkCopyReceipt struct {
	Table  string
	Rows   int64
	NBytes int64
}

// BulkLoadReport is what one committed load delivered: the publishing xid, the
// per-table receipts and the whole-run report frame the sequences were reserved
// against.
type BulkLoadReport struct {
	XID                 string
	Receipts            map[string]BulkCopyReceipt
	Rows                int64
	IDHighWater         int64
	KeyStorageHighWater int64
}

// BulkLoadInput carries one guarded load request.
type BulkLoadInput struct {
	// Records are the UMF record documents in node-before-link order. Each
	// record is one JSON object carrying its caller-chosen integer id plus
	// module, element, values and -- for association records -- source and
	// target end carriers, exactly the shape the loader guest parses.
	Records []json.RawMessage
	// BatchSize caps the record count per guest batch, up to 1024 records.
	// Nonpositive values use 256. The driver reduces the count when an ABI
	// span cannot fit.
	BatchSize int
	// Loader is the pinned bulk-loader guest host rendering rows for these
	// records under the truss.loader-abi/1 profile.
	Loader *BulkLoaderHost
	// Prepared is the prepared-evaluator host whose key ABI renders the canary
	// leg (ADR-014 Part A item 3): the same Rust encoder family the rows' key
	// bytes come from, reached through umf.prepared-abi/1.
	Prepared *UMFHost
	// UMFMarkerCommit is the revision this release was qualified against. It
	// lands in the loader context's umf_marker and must equal the revision the
	// loader guest reports compiling; a skew refuses BULK_UMF_PIN_SKEW inside
	// the locked transaction, before copy_begin.
	UMFMarkerCommit string
	// UMFResources maps the five engine-resource members to the exact text of
	// each pinned-revision spec file. Exactly these five members are required;
	// both guests are pinned to this one set of texts.
	UMFResources map[string]string
}

func (in BulkLoadInput) validate() error {
	if in.Loader == nil {
		return errors.New("bulk load needs a pinned loader guest host")
	}
	if in.Prepared == nil {
		return errors.New("bulk load needs the prepared UMF host for the canary leg")
	}
	if in.UMFMarkerCommit == "" {
		return errors.New("bulk load needs the qualified UMF revision marker")
	}
	if len(in.UMFResources) != loaderResourceCount {
		return fmt.Errorf("bulk load resources must carry exactly %d members, got %d", loaderResourceCount, len(in.UMFResources))
	}
	for _, member := range []string{"coreSchema", "referenceSchema", "packageSchema", "constraints", "domainPolicy"} {
		if strings.TrimSpace(in.UMFResources[member]) == "" {
			return fmt.Errorf("bulk load resource %q is missing or empty", member)
		}
	}
	return nil
}

// bulkResourceText marshals the caller's resource set into the JSON object the
// loader guest consumes: member names exactly the five RESOURCE_MEMBERS, each
// carrying the exact text of one pinned-revision spec file as a JSON string.
// The loader digest-checks those texts against its build-time embeds.
func (in BulkLoadInput) bulkResourceText() ([]byte, error) {
	resources := make(map[string]string, loaderResourceCount)
	for member, text := range in.UMFResources {
		resources[member] = text
	}
	return json.Marshal(resources)
}

// bulkPreparedResourceText marshals the same five texts for the G1b prepared
// evaluator, whose ABI carries each member as the parsed schema itself rather
// than as its text. Same payloads, same pins -- only the carrier encoding
// differs between the two guest ABIs.
func (in BulkLoadInput) bulkPreparedResourceText() ([]byte, error) {
	resources := make(map[string]json.RawMessage, loaderResourceCount)
	for member, text := range in.UMFResources {
		resources[member] = json.RawMessage(text)
	}
	return json.Marshal(resources)
}

// BulkLoad runs the whole guarded load procedure in one transaction on conn and
// commits when it completes. It refuses with *BulkLoadRefusal on a named gate --
// an open transaction, a busy writer, an unverified installed store, a loader
// pin skew, a non-empty graph, a loader rejection -- and every other failure
// rolls the transaction back to the empty graph. COPY streaming goes through
// the connection's raw protocol path; it joins this session's open transaction,
// so the DDL, the rows and the commit share one atomic unit.
func BulkLoad(ctx context.Context, conn *pgx.Conn, in BulkLoadInput) (*BulkLoadReport, error) {
	if err := in.validate(); err != nil {
		return nil, err
	}
	// A load needs its own transaction; an open one would nest the procedure's
	// commit into a savepoint, so the report would claim a commit that has not
	// happened yet. Refuse any connection with an open transaction instead.
	if status := conn.PgConn().TxStatus(); status != 'I' {
		name := "UNKNOWN"
		switch status {
		case 'T':
			name = "INTRANS"
		case 'E':
			name = "INERROR"
		}
		return nil, &BulkLoadRefusal{Reason: "BULK_CONNECTION_IN_TRANSACTION",
			Detail: fmt.Sprintf("connection is in transaction state %s; commit or roll back the open transaction first", name)}
	}
	tx, err := conn.Begin(ctx)
	if err != nil {
		return nil, err
	}
	// Any refusal or failure after this point rolls the whole load back; the
	// deferred rollback is a no-op once the commit below succeeds.
	defer func() { _ = tx.Rollback(context.Background()) }()
	if _, err := tx.Exec(ctx, "SET LOCAL search_path TO truss, pg_catalog, pg_temp"); err != nil {
		return nil, err
	}
	if err := bulkTakeWriterLock(ctx, tx); err != nil {
		return nil, err
	}
	// The canary context reads through the installation, so its attestation
	// comes first, then the stored catalog, documents, canary legs and the
	// guest pin -- everything the COPY stream trusts, verified inside the
	// locked transaction and before copy_begin.
	if err := bulkVerifyInstallationMarker(ctx, tx); err != nil {
		return nil, err
	}
	catalog, err := bulkReadCatalog(ctx, tx)
	if err != nil {
		return nil, err
	}
	documents, err := bulkReadStoredDocuments(ctx, tx, catalog)
	if err != nil {
		return nil, err
	}
	resourcesText, err := in.bulkResourceText()
	if err != nil {
		return nil, err
	}
	preparedResources, err := in.bulkPreparedResourceText()
	if err != nil {
		return nil, err
	}
	preparedDocs, err := bulkPrepareCanaryDocs(ctx, in.Prepared, documents, preparedResources)
	if err != nil {
		return nil, err
	}
	defer func() {
		for _, prepared := range preparedDocs {
			_ = prepared.Close()
		}
	}()
	if err := bulkVerifyCanaryKeys(ctx, tx, catalog, preparedDocs); err != nil {
		return nil, err
	}
	revisions, err := in.Loader.Revisions(ctx)
	if err != nil {
		return nil, bulkRefusal(err)
	}
	if revisions.UmfRev != in.UMFMarkerCommit {
		return nil, &BulkLoadRefusal{Reason: "BULK_UMF_PIN_SKEW",
			Detail: fmt.Sprintf("installation marker pins %q, the loader guest compiles UMF %q", in.UMFMarkerCommit, revisions.UmfRev)}
	}
	if err := bulkVerifyEmptyGraph(ctx, tx); err != nil {
		return nil, err
	}
	var xid string
	if err := tx.QueryRow(ctx, "SELECT truss.runtime_graph_copy_begin()::text").Scan(&xid); err != nil {
		return nil, err
	}
	plan, err := bulkCaptureWriteSurface(ctx, tx)
	if err != nil {
		return nil, err
	}
	if err := bulkDropWriteSurface(ctx, tx, plan); err != nil {
		return nil, err
	}
	report, receipts, err := bulkLoadSegments(ctx, conn, tx, in, catalog, documents, resourcesText, xid)
	if err != nil {
		return nil, err
	}
	// Reserve the allocation sequences past the run's high-water marks before
	// rebuilding: setval marks the value used, GREATEST keeps a sequence that
	// already runs ahead where it is, and sequences never roll back -- a skipped
	// id is harmless, a redrawn loaded id would collide.
	if err := bulkReserveSequences(ctx, tx, report); err != nil {
		return nil, err
	}
	if err := bulkBuildWriteSurface(ctx, tx, plan); err != nil {
		return nil, err
	}
	if err := bulkVerifyMultiplicity(ctx, tx); err != nil {
		return nil, err
	}
	if _, err := tx.Exec(ctx, "SELECT truss.runtime_graph_copy_end()"); err != nil {
		return nil, err
	}
	if err := tx.Commit(ctx); err != nil {
		return nil, err
	}
	return &BulkLoadReport{XID: xid, Receipts: receipts, Rows: report.Rows,
		IDHighWater: report.IDHighWater, KeyStorageHighWater: report.KeyStorageHighWater}, nil
}

// bulkVerifyMultiplicity requires the loaded rows to satisfy every installed
// relationship's multiplicity. It counts edge rows per endpoint node -- not distinct
// neighbours -- against the same limits graph-replace.sql applies over each
// non-retired relationship's source and target bounds, then refuses BULK_MULTIPLICITY
// before copy_end so a violating load rolls the whole transaction back.
func bulkVerifyMultiplicity(ctx context.Context, tx pgx.Tx) error {
	const query = `WITH side_counts AS (
  SELECT e.rel_type_id, e.source_type AS node_type, e.source_id AS node_key,
         true AS outgoing, count(*) AS size
  FROM truss.edge e GROUP BY 1, 2, 3, 4
  UNION ALL
  SELECT e.rel_type_id, e.target_type, e.target_id, false, count(*)
  FROM truss.edge e GROUP BY 1, 2, 3, 4
), limits AS (
  -- Graph Replace and ApplyBatch agree: outgoing edges are bounded by
  -- the target multiplicity, incoming edges by the source one.
  SELECT DISTINCT ep.rel_type_id, ep.source_type AS node_type, true AS outgoing,
         r.target_min AS lower, r.target_max AS upper
  FROM truss.rel_endpoint ep JOIN truss.rel_def r USING (rel_type_id)
  WHERE r.retired_rev IS NULL
  UNION ALL
  SELECT DISTINCT ep.rel_type_id, ep.target_type, false,
         r.source_min, r.source_max
  FROM truss.rel_endpoint ep JOIN truss.rel_def r USING (rel_type_id)
  WHERE r.retired_rev IS NULL
)
SELECT EXISTS (
  SELECT 1 FROM truss.object o
  JOIN limits l ON l.node_type = o.type_id
  LEFT JOIN side_counts c
    ON (c.rel_type_id, c.node_type, c.node_key, c.outgoing)
     = (l.rel_type_id, o.type_id, o.id, l.outgoing)
  WHERE coalesce(c.size, 0) < l.lower
     OR (l.upper IS NOT NULL AND coalesce(c.size, 0) > l.upper))`
	var violated bool
	if err := tx.QueryRow(ctx, query).Scan(&violated); err != nil {
		return err
	}
	if violated {
		return &BulkLoadRefusal{Reason: "BULK_MULTIPLICITY",
			Detail: "the loaded rows leave an endpoint outside its relationship's catalog multiplicity"}
	}
	return nil
}

// bulkTakeWriterLock takes the transaction-scoped writer gate and refuses when
// another writer holds it.
func bulkTakeWriterLock(ctx context.Context, tx pgx.Tx) error {
	var got bool
	if err := tx.QueryRow(ctx, "SELECT pg_catalog.pg_try_advisory_xact_lock($1, $2)", bulkWriterLockClass, bulkWriterLockKey).Scan(&got); err != nil {
		return err
	}
	if !got {
		return &BulkLoadRefusal{Reason: "BULK_WRITER_BUSY", Detail: "another writer holds the graph lock"}
	}
	return nil
}

// bulkVerifyInstallationMarker requires the catalog runtime installation record
// every install leaves behind (runtime.sql) to attest this store.
func bulkVerifyInstallationMarker(ctx context.Context, tx pgx.Tx) error {
	var installationID string
	err := tx.QueryRow(ctx, "SELECT installation_id::text FROM truss.catalog_runtime_installation WHERE singleton").Scan(&installationID)
	if errors.Is(err, pgx.ErrNoRows) {
		return &BulkLoadRefusal{Reason: "BULK_INSTALLATION_MARKER_INVALID", Detail: "no installed catalog runtime attests this store"}
	}
	return err
}

// bulkVerifyEmptyGraph requires the five written tables and the reservation
// bucket to hold no rows.
func bulkVerifyEmptyGraph(ctx context.Context, tx pgx.Tx) error {
	occupied := []string{}
	for _, table := range append(append([]string{}, bulkWrittenTables...), bulkReservationTable) {
		var exists bool
		if err := tx.QueryRow(ctx, fmt.Sprintf("SELECT EXISTS (SELECT 1 FROM truss.%s)", bulkQuoteIdent(table))).Scan(&exists); err != nil {
			return err
		}
		if exists {
			occupied = append(occupied, "truss."+table)
		}
	}
	if len(occupied) > 0 {
		return &BulkLoadRefusal{Reason: "BULK_GRAPH_NOT_EMPTY", Detail: strings.Join(occupied, ", ")}
	}
	return nil
}

// bulkQuoteIdent quotes one SQL identifier, doubling any embedded quote.
func bulkQuoteIdent(name string) string {
	return `"` + strings.ReplaceAll(name, `"`, `""`) + `"`
}

// bulkLoadSegments probes the allocation sequences, opens the loader run against
// real bases, streams every batch's segments over STDIN and composes the
// whole-run report frame.
func bulkLoadSegments(ctx context.Context, conn *pgx.Conn, tx pgx.Tx, in BulkLoadInput, catalog *bulkCatalog, documents map[string]string, resourcesText []byte, xid string) (BulkBatchReport, map[string]BulkCopyReceipt, error) {
	var idDraw, bucketDraw int64
	if err := tx.QueryRow(ctx, "SELECT nextval('truss.id_seq')").Scan(&idDraw); err != nil {
		return BulkBatchReport{}, nil, err
	}
	if err := tx.QueryRow(ctx, "SELECT nextval('truss.key_storage_row_seq')").Scan(&bucketDraw); err != nil {
		return BulkBatchReport{}, nil, err
	}
	// Edge ids draw above every explicit record id as well as above the drawn
	// sequence value, so no loaded id collides with a later normal write; bucket
	// ids start one above the drawn storage-row sequence value.
	var maxRecord int64
	for _, record := range in.Records {
		var frame struct {
			ID int64 `json:"id"`
		}
		if err := json.Unmarshal(record, &frame); err == nil && frame.ID > maxRecord {
			maxRecord = frame.ID
		}
	}
	contextText, err := bulkLoaderContext(ctx, tx, catalog, in.UMFMarkerCommit, bucketDraw+1, max(idDraw, maxRecord)+1)
	if err != nil {
		return BulkBatchReport{}, nil, err
	}
	sourcesText, err := json.Marshal(documents)
	if err != nil {
		return BulkBatchReport{}, nil, err
	}
	run, err := in.Loader.Open(ctx, contextText, resourcesText, sourcesText)
	if err != nil {
		return BulkBatchReport{}, nil, bulkRefusal(err)
	}
	defer run.Close()

	receipts := map[string]BulkCopyReceipt{}
	reports := make([]BulkBatchReport, 0, 8)
	size := min(in.BatchSize, bulkMaxBatchSize)
	if size <= 0 {
		size = bulkDefaultBatchSize
	}
	for start := 0; start < len(in.Records); {
		count := min(size, len(in.Records)-start)
		end := start + count
		recordsText, err := json.Marshal(in.Records[start:end])
		if err != nil {
			return BulkBatchReport{}, nil, err
		}
		if len(recordsText) > umfMaxSpan {
			if count == 1 {
				return BulkBatchReport{}, nil, &BulkLoadRefusal{Reason: loaderOutOfSpace,
					Detail: fmt.Sprintf("record %d exceeds the %d-byte input span", start+1, umfMaxSpan)}
			}
			size = count / 2
			continue
		}
		segments, batchReport, err := run.Batch(ctx, xid, recordsText)
		if err != nil {
			var refusal *BulkLoadRefusal
			if count > 1 && errors.As(err, &refusal) && refusal.Reason == loaderOutOfSpace {
				// The guest rolls back its reservations when the response
				// does not fit. Retry from the same record with fewer rows.
				size = count / 2
				continue
			}
			return BulkBatchReport{}, nil, bulkRefusal(err)
		}
		reports = append(reports, batchReport)
		for _, segment := range segments {
			receipt, serr := bulkStreamSegment(ctx, conn, segment.Table, []string{segment.Chunk})
			if serr != nil {
				return BulkBatchReport{}, nil, serr
			}
			prior := receipts[receipt.Table]
			receipts[receipt.Table] = BulkCopyReceipt{receipt.Table, receipt.Rows + prior.Rows, receipt.NBytes + prior.NBytes}
		}
		start = end
	}
	return composeBulkReports(reports), receipts, nil
}

// bulkStreamSegment streams one table's COPY-text chunks over STDIN on the
// connection's raw protocol path and counts what reached the wire. Raises the
// named BULK_TABLE_UNKNOWN or LOADER_NUL_REFUSED before any write.
func bulkStreamSegment(ctx context.Context, conn *pgx.Conn, table string, chunks []string) (BulkCopyReceipt, error) {
	columns, ok := bulkLoadColumns[table]
	if !ok {
		return BulkCopyReceipt{}, &BulkLoadRefusal{Reason: "BULK_TABLE_UNKNOWN", Detail: table}
	}
	quoted := make([]string, len(columns))
	for i, column := range columns {
		quoted[i] = bulkQuoteIdent(column)
	}
	statement := fmt.Sprintf("COPY truss.%s (%s) FROM STDIN", bulkQuoteIdent(table), strings.Join(quoted, ", "))
	readers := make([]io.Reader, 0, len(chunks))
	var nbytes int64
	for _, data := range chunks {
		if len(data) == 0 {
			continue // an empty chunk delivers nothing
		}
		if strings.IndexByte(data, 0) >= 0 {
			// The loader refuses NUL before rendering (L3b); the transport checks
			// again because COPY text cannot carry it either way and a silent
			// truncation would lose meaning.
			return BulkCopyReceipt{}, &BulkLoadRefusal{Reason: "LOADER_NUL_REFUSED", Detail: table}
		}
		readers = append(readers, strings.NewReader(data))
		nbytes += int64(len(data))
	}
	if nbytes == 0 {
		return BulkCopyReceipt{Table: table}, nil
	}
	tag, err := conn.PgConn().CopyFrom(ctx, io.MultiReader(readers...), statement)
	if err != nil {
		return BulkCopyReceipt{}, err
	}
	return BulkCopyReceipt{Table: table, Rows: tag.RowsAffected(), NBytes: nbytes}, nil
}

// bulkReserveSequences advances truss.id_seq and truss.key_storage_row_seq past
// the run's high-water marks, inside the load transaction and before copy_end.
func bulkReserveSequences(ctx context.Context, tx pgx.Tx, report BulkBatchReport) error {
	for _, pair := range []struct {
		sequence string
		mark     int64
	}{
		{"id_seq", report.IDHighWater},
		{"key_storage_row_seq", report.KeyStorageHighWater},
	} {
		if pair.mark <= 0 {
			continue
		}
		statement := fmt.Sprintf("SELECT setval(%s::regclass, GREATEST(COALESCE((SELECT last_value FROM %s), 0), $1))",
			bulkQuoteLiteral("truss."+pair.sequence), bulkQuoteIdent("truss")+"."+bulkQuoteIdent(pair.sequence))
		if _, err := tx.Exec(ctx, statement, pair.mark); err != nil {
			return err
		}
	}
	return nil
}

// bulkQuoteLiteral quotes one SQL string literal, doubling any embedded quote.
func bulkQuoteLiteral(text string) string {
	return "'" + strings.ReplaceAll(text, "'", "''") + "'"
}

// bulkCatalogKey is one installed key definition; KeyID names it, KeyNum orders
// keys within a type and PropIDs lists its members.
type bulkCatalogKey struct {
	KeyID   string
	KeyNum  int64
	PropIDs []int64
	Primary bool
}

// bulkCatalogProperty is one declared property of a record type.
type bulkCatalogProperty struct {
	PropID  int64
	Element string
	Name    string
}

// bulkCatalogType is one live record type with its keys and properties.
type bulkCatalogType struct {
	TypeID     int64
	DocumentID string
	Module     string
	Element    string
	Keys       []bulkCatalogKey
	Properties []bulkCatalogProperty
}

// canaryKey picks one canary key per type: the primary key, else the lowest key
// number.
func (t bulkCatalogType) canaryKey() *bulkCatalogKey {
	best := -1
	for i, key := range t.Keys {
		if best < 0 || (!t.Keys[best].Primary && key.Primary) ||
			(t.Keys[best].Primary == key.Primary && key.KeyNum < t.Keys[best].KeyNum) {
			best = i
		}
	}
	if best < 0 {
		return nil
	}
	return &t.Keys[best]
}

// bulkCatalogRelationship is one relationship with its assoc type and admitted
// endpoint pairs.
type bulkCatalogRelationship struct {
	RelTypeID   int64
	DocumentID  string
	Module      string
	RelID       string
	AssocTypeID *int64
	Endpoints   [][2]int64
}

// bulkCatalog is everything the load reads from the installed catalog.
type bulkCatalog struct {
	Revision      int64
	Types         []bulkCatalogType
	Relationships []bulkCatalogRelationship
}

// bulkReadCatalog reads types, keys, properties and relationships from the
// installed catalog, refusing an empty or incomplete one by name. Every result
// set is drained and closed before the next query starts: pgx forbids issuing
// a new query on a connection while earlier Rows are still open.
func bulkReadCatalog(ctx context.Context, tx pgx.Tx) (*bulkCatalog, error) {
	catalog := &bulkCatalog{}
	if err := tx.QueryRow(ctx, "SELECT rev FROM truss.schema_head WHERE id=1").Scan(&catalog.Revision); err != nil {
		return nil, err
	}
	typeRows, err := tx.Query(ctx, "SELECT type_id, document_id, module, element FROM truss.type_def WHERE kind='record' AND retired_rev IS NULL AND NOT provisional ORDER BY type_id")
	if err != nil {
		return nil, err
	}
	byID := map[int64]int{}
	for typeRows.Next() {
		selected := bulkCatalogType{}
		if err := typeRows.Scan(&selected.TypeID, &selected.DocumentID, &selected.Module, &selected.Element); err != nil {
			typeRows.Close()
			return nil, err
		}
		byID[selected.TypeID] = len(catalog.Types)
		catalog.Types = append(catalog.Types, selected)
	}
	if err := typeRows.Err(); err != nil {
		typeRows.Close()
		return nil, err
	}
	typeRows.Close()
	if len(catalog.Types) == 0 {
		return nil, &BulkLoadRefusal{Reason: "catalog_empty", Detail: "installed catalog holds no record type"}
	}
	keyRows, err := tx.Query(ctx, "SELECT type_id, key_id, key_num, prop_ids, is_primary FROM truss.key_def WHERE retired_rev IS NULL ORDER BY type_id, key_num")
	if err != nil {
		return nil, err
	}
	for keyRows.Next() {
		var key bulkCatalogKey
		var typeID int64
		if err := keyRows.Scan(&typeID, &key.KeyID, &key.KeyNum, &key.PropIDs, &key.Primary); err != nil {
			keyRows.Close()
			return nil, err
		}
		if idx, ok := byID[typeID]; ok {
			catalog.Types[idx].Keys = append(catalog.Types[idx].Keys, key)
		}
	}
	if err := keyRows.Err(); err != nil {
		keyRows.Close()
		return nil, err
	}
	keyRows.Close()
	propRows, err := tx.Query(ctx, "SELECT type_id, prop_id, element, name FROM truss.prop_def WHERE retired_rev IS NULL ORDER BY type_id, prop_id")
	if err != nil {
		return nil, err
	}
	for propRows.Next() {
		var property bulkCatalogProperty
		var typeID int64
		if err := propRows.Scan(&typeID, &property.PropID, &property.Element, &property.Name); err != nil {
			propRows.Close()
			return nil, err
		}
		if idx, ok := byID[typeID]; ok {
			catalog.Types[idx].Properties = append(catalog.Types[idx].Properties, property)
		}
	}
	if err := propRows.Err(); err != nil {
		propRows.Close()
		return nil, err
	}
	propRows.Close()
	live := map[int64]bool{}
	for i := range catalog.Types {
		selected := &catalog.Types[i]
		known := map[int64]bool{}
		for _, property := range selected.Properties {
			known[property.PropID] = true
		}
		for _, key := range selected.Keys {
			for _, propID := range key.PropIDs {
				if !known[propID] {
					return nil, &BulkLoadRefusal{Reason: "catalog_incomplete", Detail: selected.Element + "/" + key.KeyID + " references missing properties"}
				}
			}
		}
		live[selected.TypeID] = true
	}
	relRows, err := tx.Query(ctx, "SELECT rel_type_id, document_id, module, rel_id, assoc_type_id FROM truss.rel_def WHERE retired_rev IS NULL ORDER BY rel_type_id")
	if err != nil {
		return nil, err
	}
	rels := map[int64]int{}
	for relRows.Next() {
		relationship := bulkCatalogRelationship{}
		if err := relRows.Scan(&relationship.RelTypeID, &relationship.DocumentID, &relationship.Module, &relationship.RelID, &relationship.AssocTypeID); err != nil {
			relRows.Close()
			return nil, err
		}
		rels[relationship.RelTypeID] = len(catalog.Relationships)
		catalog.Relationships = append(catalog.Relationships, relationship)
	}
	if err := relRows.Err(); err != nil {
		relRows.Close()
		return nil, err
	}
	relRows.Close()
	endpointRows, err := tx.Query(ctx, "SELECT rel_type_id, source_type, target_type FROM truss.rel_endpoint ORDER BY rel_type_id, source_type, target_type")
	if err != nil {
		return nil, err
	}
	for endpointRows.Next() {
		var pair [2]int64
		var relTypeID int64
		if err := endpointRows.Scan(&relTypeID, &pair[0], &pair[1]); err != nil {
			endpointRows.Close()
			return nil, err
		}
		if idx, ok := rels[relTypeID]; ok {
			catalog.Relationships[idx].Endpoints = append(catalog.Relationships[idx].Endpoints, pair)
		}
	}
	if err := endpointRows.Err(); err != nil {
		endpointRows.Close()
		return nil, err
	}
	endpointRows.Close()
	for i := range catalog.Relationships {
		relationship := &catalog.Relationships[i]
		if len(relationship.Endpoints) == 0 {
			return nil, &BulkLoadRefusal{Reason: "catalog_incomplete", Detail: "relationship " + relationship.RelID + " binds a missing type"}
		}
		for _, pair := range relationship.Endpoints {
			if !live[pair[0]] || !live[pair[1]] {
				return nil, &BulkLoadRefusal{Reason: "catalog_incomplete", Detail: "relationship " + relationship.RelID + " binds a missing type"}
			}
		}
	}
	return catalog, nil
}

// bulkReadStoredDocuments reads each referenced stored document once and refuses
// a missing row, another umf revision or a digest that disagrees with the stored
// receipt.
func bulkReadStoredDocuments(ctx context.Context, tx pgx.Tx, catalog *bulkCatalog) (map[string]string, error) {
	documents := map[string]string{}
	for _, selected := range catalog.Types {
		if _, done := documents[selected.DocumentID]; done {
			continue
		}
		var document, contentSHA256, umfVersion string
		err := tx.QueryRow(ctx, "SELECT document, content_sha256, umf_version FROM truss.schema_doc WHERE doc_id=$1 ORDER BY rev DESC LIMIT 1", selected.DocumentID).
			Scan(&document, &contentSHA256, &umfVersion)
		if errors.Is(err, pgx.ErrNoRows) {
			return nil, &BulkLoadRefusal{Reason: "stored_document_missing", Detail: selected.DocumentID}
		}
		if err != nil {
			return nil, err
		}
		if umfVersion != bulkDocUMFVersion {
			return nil, &BulkLoadRefusal{Reason: "stored_document_umf_version", Detail: selected.DocumentID + " at " + umfVersion}
		}
		if umfHexSHA256([]byte(document)) != contentSHA256 {
			return nil, &BulkLoadRefusal{Reason: "stored_document_digest_mismatch", Detail: selected.DocumentID}
		}
		documents[selected.DocumentID] = document
	}
	return documents, nil
}

// bulkPrepareCanaryDocs prepares one evaluator scope per distinct stored
// document; the prepared scopes render the canary leg's key bytes through G1b's
// prepared key ABI -- the same Rust encoder family the rows' key bytes come from.
func bulkPrepareCanaryDocs(ctx context.Context, host *UMFHost, documents map[string]string, resourcesText []byte) (map[string]*UMFPrepared, error) {
	prepared := map[string]*UMFPrepared{}
	for documentID, document := range documents {
		scope, err := host.Prepared(ctx, UMFPrepareInput{Source: []byte(document), Resources: resourcesText})
		if err != nil {
			for _, opened := range prepared {
				_ = opened.Close()
			}
			return nil, fmt.Errorf("prepared evaluator refused document %s: %w", documentID, err)
		}
		prepared[documentID] = scope
	}
	return prepared, nil
}

// bulkLoaderContext builds the loader guest's context read from the installed
// catalog: every live record type with its canary key, namespace bytes and
// declared properties, every relationship with its assoc type and admitted
// endpoint pairs, and the marker pinning the compiled UMF revision. The id bases
// are the probed real ones, not placeholders.
func bulkLoaderContext(ctx context.Context, tx pgx.Tx, catalog *bulkCatalog, commit string, bucketBase, edgeBase int64) ([]byte, error) {
	byID := map[int64]bulkCatalogType{}
	for _, selected := range catalog.Types {
		byID[selected.TypeID] = selected
	}
	end := func(typeID *int64) (map[string]string, error) {
		if typeID == nil {
			return nil, &BulkLoadRefusal{Reason: "catalog_incomplete", Detail: "relationship binds no endpoint type"}
		}
		selected, ok := byID[*typeID]
		if !ok {
			return nil, &BulkLoadRefusal{Reason: "catalog_incomplete", Detail: fmt.Sprintf("relationship binds missing type %d", *typeID)}
		}
		return map[string]string{"module": selected.Module, "element": selected.Element}, nil
	}
	types := make([]map[string]any, 0, len(catalog.Types))
	for _, selected := range catalog.Types {
		key := selected.canaryKey()
		if key == nil {
			return nil, &BulkLoadRefusal{Reason: "catalog_incomplete", Detail: selected.Element + " declares no key"}
		}
		var namespace []byte
		if err := tx.QueryRow(ctx, "SELECT truss.runtime_graph_copy_key_namespace($1, $2)", selected.TypeID, key.KeyNum).Scan(&namespace); err != nil {
			return nil, err
		}
		properties := make([]map[string]any, 0, len(selected.Properties))
		for _, property := range selected.Properties {
			properties = append(properties, map[string]any{"prop_id": property.PropID, "element": property.Element, "name": property.Name})
		}
		types = append(types, map[string]any{
			"type_id":       selected.TypeID,
			"document_id":   selected.DocumentID,
			"module":        selected.Module,
			"element":       selected.Element,
			"namespace_hex": hex.EncodeToString(namespace),
			"key":           map[string]any{"key_id": key.KeyID, "key_num": key.KeyNum, "prop_ids": key.PropIDs},
			"props":         properties,
		})
	}
	rels := make([]map[string]any, 0, len(catalog.Relationships))
	for _, relationship := range catalog.Relationships {
		assoc, err := end(relationship.AssocTypeID)
		if err != nil {
			return nil, err
		}
		endpoints := make([]map[string]any, 0, len(relationship.Endpoints))
		for _, pair := range relationship.Endpoints {
			source, err := end(&pair[0])
			if err != nil {
				return nil, err
			}
			target, err := end(&pair[1])
			if err != nil {
				return nil, err
			}
			endpoints = append(endpoints, map[string]any{"source": source, "target": target})
		}
		rels = append(rels, map[string]any{
			"rel_type_id": relationship.RelTypeID,
			"document_id": relationship.DocumentID,
			"module":      relationship.Module,
			"element":     relationship.RelID,
			"assoc":       assoc,
			"endpoints":   endpoints,
		})
	}
	return json.Marshal(map[string]any{
		"rev":            catalog.Revision,
		"timestamp":      bulkContextTimestamp,
		"bucket_id_base": bucketBase,
		"edge_id_base":   edgeBase,
		"types":          types,
		"rels":           rels,
		"umf_marker":     map[string]string{"commit": commit},
	})
}

// bulkCarrierFamily maps one truss scalar family onto the UMF dataset-value
// carrier key its text travels under.
var bulkCarrierFamily = map[string]string{"string": "string", "integer": "integerToken", "decimal": "decimalToken", "binary": "binaryHex"}

// bulkCanaryCell renders one exact canary cell per admitted key family; unknown
// domains refuse by name. An admitted literal's first value wins when the codec
// metadata carries one, otherwise the canonical member of the family renders.
func bulkCanaryCell(field map[string]any, facet any) (map[string]any, error) {
	family, _ := field["scalarType"].(string)
	allowed, _ := field["allowedValues"].([]any)
	if len(allowed) > 0 {
		literal, _ := allowed[0].(map[string]any)
		carrierKey, ok := bulkCarrierFamily[family]
		token := ""
		if ok && literal != nil {
			token, _ = literal[carrierKey].(string)
		}
		if family == "boolean" {
			if value, ok := literal["boolean"].(bool); ok {
				return map[string]any{"kind": "boolean", "value": value}, nil
			}
			return nil, &BulkLoadRefusal{Reason: "canary_key_domain", Detail: "admitted literal outside " + family}
		}
		if token == "" || !ok {
			return nil, &BulkLoadRefusal{Reason: "canary_key_domain", Detail: "admitted literal outside " + family}
		}
		if family == "binary" {
			raw, err := hex.DecodeString(token)
			if err != nil {
				return nil, &BulkLoadRefusal{Reason: "canary_key_domain", Detail: "admitted literal outside " + family}
			}
			token = base64.StdEncoding.EncodeToString(raw)
		}
		return map[string]any{"kind": family, "text": token}, nil
	}
	limit := -1.0
	hasLimit := false
	if family == "string" || family == "binary" {
		if facets, ok := facet.(map[string]any); ok {
			if length, ok := facets["length"].(map[string]any); ok {
				if max, ok := length["max"].(float64); ok {
					limit, hasLimit = max, true
				}
			}
		}
	}
	if hasLimit && limit < 1 {
		return nil, &BulkLoadRefusal{Reason: "canary_key_domain", Detail: "empty admitted length for " + family}
	}
	switch family {
	case "string":
		text := bulkCanaryString
		if hasLimit && int(limit) < len(text) {
			text = text[:int(limit)]
		}
		return map[string]any{"kind": "string", "text": text}, nil
	case "integer":
		return map[string]any{"kind": "integer", "text": "1"}, nil
	case "decimal":
		return map[string]any{"kind": "decimal", "text": "0"}, nil
	case "boolean":
		return map[string]any{"kind": "boolean", "value": true}, nil
	case "binary":
		return map[string]any{"kind": "binary", "text": base64.StdEncoding.EncodeToString([]byte{0})}, nil
	default:
		return nil, &BulkLoadRefusal{Reason: "canary_key_domain", Detail: "key family " + family + " outside admitted scalars"}
	}
}

// bulkCellCarrier converts one truss scalar cell back to the UMF dataset-value
// carrier shape the prepared encoder consumes (records hand it their “values“
// entries as-is).
func bulkCellCarrier(cell map[string]any) (map[string]any, error) {
	kind, _ := cell["kind"].(string)
	switch kind {
	case "boolean":
		return map[string]any{"boolean": cell["value"]}, nil
	case "binary":
		text, _ := cell["text"].(string)
		raw, err := base64.StdEncoding.DecodeString(text)
		if err != nil {
			return nil, err
		}
		return map[string]any{"binaryHex": hex.EncodeToString(raw)}, nil
	default:
		carrierKey, ok := bulkCarrierFamily[kind]
		if !ok {
			return nil, fmt.Errorf("canary cell kind %q outside admitted scalars", kind)
		}
		text, _ := cell["text"].(string)
		return map[string]any{carrierKey: text}, nil
	}
}

// bulkVerifyCanaryKeys derives one canary key per type through the prepared key
// ABI and both installed SQL derivations; refuses whenever they differ or none
// of them runs.
func bulkVerifyCanaryKeys(ctx context.Context, tx pgx.Tx, catalog *bulkCatalog, preparedDocs map[string]*UMFPrepared) error {
	for _, selected := range catalog.Types {
		key := selected.canaryKey()
		if key == nil {
			continue
		}
		scope, ok := preparedDocs[selected.DocumentID]
		if !ok {
			return &BulkLoadRefusal{Reason: "stored_document_missing", Detail: selected.DocumentID}
		}
		var metadataRaw []byte
		if err := tx.QueryRow(ctx, "SELECT truss.runtime_owned_key_codec_metadata($1, $2)", selected.TypeID, key.KeyNum).Scan(&metadataRaw); err != nil {
			return err
		}
		var metadata struct {
			Fields []map[string]any `json:"fields"`
			Facets []any            `json:"facets"`
		}
		if err := json.Unmarshal(metadataRaw, &metadata); err != nil {
			return fmt.Errorf("codec metadata is not decodable: %w", err)
		}
		identity, err := json.Marshal(map[string]string{"module": selected.Module, "element": selected.Element, "key": key.KeyID})
		if err != nil {
			return err
		}
		cells := make([]map[string]any, 0, len(metadata.Fields))
		carriers := make([]map[string]any, 0, len(metadata.Fields))
		for i, field := range metadata.Fields {
			var facet any
			if i < len(metadata.Facets) {
				facet = metadata.Facets[i]
			}
			cell, cerr := bulkCanaryCell(field, facet)
			if cerr != nil {
				return cerr
			}
			carrier, cerr := bulkCellCarrier(cell)
			if cerr != nil {
				return cerr
			}
			cells = append(cells, cell)
			carriers = append(carriers, carrier)
		}
		cellsJSON, err := json.Marshal(cells)
		if err != nil {
			return err
		}
		facetsJSON, err := json.Marshal(metadata.Facets)
		if err != nil {
			return err
		}
		carriersJSON, err := json.Marshal(carriers)
		if err != nil {
			return err
		}
		type producer struct {
			name    string
			produce func() ([]byte, error)
		}
		producers := []producer{
			{"umf", func() ([]byte, error) {
				hexKey, err := scope.EncodeKey(ctx, identity, carriersJSON)
				if err != nil {
					return nil, err
				}
				return hex.DecodeString(hexKey)
			}},
			{"sql", func() ([]byte, error) {
				var raw []byte
				err := tx.QueryRow(ctx, "SELECT truss.encode_umf_scalar_key_tuple($1::jsonb, $2::jsonb)", cellsJSON, facetsJSON).Scan(&raw)
				return raw, err
			}},
			{"catalog", func() ([]byte, error) {
				var raw []byte
				err := tx.QueryRow(ctx, "SELECT truss.derive_catalog_key_tuple($1, $2, $3::jsonb)", selected.TypeID, key.KeyNum, cellsJSON).Scan(&raw)
				return raw, err
			}},
		}
		realizations := map[string][]byte{}
		failures := []string{}
		for _, p := range producers {
			raw, err := p.produce()
			if err != nil {
				failures = append(failures, p.name+": "+err.Error())
				continue
			}
			realizations[p.name] = raw
		}
		ref := selected.Element + "/" + key.KeyID
		if len(realizations) == 0 {
			return &BulkLoadRefusal{Reason: "canary_key_domain", Detail: ref + ": " + strings.Join(failures, "; ")}
		}
		if len(realizations) != len(producers) {
			return &BulkLoadRefusal{Reason: "canary_key_mismatch", Detail: ref}
		}
		first := realizations["umf"]
		for _, raw := range realizations {
			if !bytes.Equal(first, raw) {
				return &BulkLoadRefusal{Reason: "canary_key_mismatch", Detail: ref}
			}
		}
	}
	return nil
}

// bulkWriteSurfacePlan is the DDL to drop before COPY and rebuild after.
type bulkWriteSurfacePlan struct {
	Constraints []struct{ RelName, ConName, ConDef string }
	Indexes     []struct{ IndexName, IndexDef string }
}

// bulkCaptureWriteSurface captures the constraints and standalone indexes to
// drop before COPY. Constraints are enumerated by either endpoint so foreign
// keys from other tables (edge_limit, the reservation bucket) are covered;
// foreign keys sort first because dropping a key constraint cascades to them.
func bulkCaptureWriteSurface(ctx context.Context, tx pgx.Tx) (*bulkWriteSurfacePlan, error) {
	tables := make([]string, len(bulkWrittenTables))
	for i, table := range bulkWrittenTables {
		tables[i] = bulkQuoteLiteral("truss."+table) + "::regclass"
	}
	tableList := strings.Join(tables, ", ")
	names := make([]string, len(bulkWrittenTables))
	for i, table := range bulkWrittenTables {
		names[i] = bulkQuoteLiteral(table)
	}
	plan := &bulkWriteSurfacePlan{}
	rows, err := tx.Query(ctx, fmt.Sprintf(`
        SELECT 'truss.' || tc.relname, c.conname, pg_catalog.pg_get_constraintdef(c.oid)
        FROM pg_catalog.pg_constraint c
        JOIN pg_catalog.pg_class tc ON tc.oid = c.conrelid
        WHERE c.contype IN ('p', 'u', 'f')
          AND (c.conrelid IN (%s) OR c.confrelid IN (%s))
        ORDER BY (c.contype <> 'f'), c.conname`, tableList, tableList))
	if err != nil {
		return nil, err
	}
	for rows.Next() {
		var item struct{ RelName, ConName, ConDef string }
		if err := rows.Scan(&item.RelName, &item.ConName, &item.ConDef); err != nil {
			rows.Close()
			return nil, err
		}
		plan.Constraints = append(plan.Constraints, item)
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return nil, err
	}
	rows.Close()
	indexRows, err := tx.Query(ctx, fmt.Sprintf(`
        SELECT 'truss.' || ic.relname, pg_catalog.pg_get_indexdef(i.indexrelid)
        FROM pg_catalog.pg_index i
        JOIN pg_catalog.pg_class tc ON tc.oid = i.indrelid AND tc.relnamespace = 'truss'::regnamespace
        JOIN pg_catalog.pg_class ic ON ic.oid = i.indexrelid
        WHERE tc.relname IN (%s)
          AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_constraint pc WHERE pc.conindid = i.indexrelid)
        ORDER BY 1`, strings.Join(names, ", ")))
	if err != nil {
		return nil, err
	}
	for indexRows.Next() {
		var item struct{ IndexName, IndexDef string }
		if err := indexRows.Scan(&item.IndexName, &item.IndexDef); err != nil {
			indexRows.Close()
			return nil, err
		}
		plan.Indexes = append(plan.Indexes, item)
	}
	if err := indexRows.Err(); err != nil {
		indexRows.Close()
		return nil, err
	}
	indexRows.Close()
	return plan, nil
}

// bulkDropWriteSurface drops the captured constraints then standalone indexes;
// the locks hold until commit.
func bulkDropWriteSurface(ctx context.Context, tx pgx.Tx, plan *bulkWriteSurfacePlan) error {
	for _, item := range plan.Constraints {
		schema, table, ok := strings.Cut(item.RelName, ".")
		if !ok {
			return fmt.Errorf("captured constraint relation %q is not schema-qualified", item.RelName)
		}
		statement := fmt.Sprintf("ALTER TABLE %s.%s DROP CONSTRAINT %s", bulkQuoteIdent(schema), bulkQuoteIdent(table), bulkQuoteIdent(item.ConName))
		if _, err := tx.Exec(ctx, statement); err != nil {
			return err
		}
	}
	for _, item := range plan.Indexes {
		schema, index, ok := strings.Cut(item.IndexName, ".")
		if !ok {
			return fmt.Errorf("captured index %q is not schema-qualified", item.IndexName)
		}
		statement := fmt.Sprintf("DROP INDEX %s.%s", bulkQuoteIdent(schema), bulkQuoteIdent(index))
		if _, err := tx.Exec(ctx, statement); err != nil {
			return err
		}
	}
	return nil
}

// bulkBuildWriteSurface fires the deferred commit checks, recreates indexes and
// constraints, and ANALYZEs the written tables. Capture lists foreign keys first
// (for drop); add them back last so their targets' keys already exist. Named
// constraints recreate their backing index under the captured name.
func bulkBuildWriteSurface(ctx context.Context, tx pgx.Tx, plan *bulkWriteSurfacePlan) error {
	// CREATE INDEX refuses while trigger events are pending, so fire them now.
	if _, err := tx.Exec(ctx, "SET CONSTRAINTS ALL IMMEDIATE"); err != nil {
		return err
	}
	for _, item := range plan.Indexes {
		if _, err := tx.Exec(ctx, item.IndexDef); err != nil {
			return err
		}
	}
	for i := len(plan.Constraints) - 1; i >= 0; i-- {
		item := plan.Constraints[i]
		schema, table, ok := strings.Cut(item.RelName, ".")
		if !ok {
			return fmt.Errorf("captured constraint relation %q is not schema-qualified", item.RelName)
		}
		statement := fmt.Sprintf("ALTER TABLE %s.%s ADD CONSTRAINT %s %s", bulkQuoteIdent(schema), bulkQuoteIdent(table), bulkQuoteIdent(item.ConName), item.ConDef)
		if _, err := tx.Exec(ctx, statement); err != nil {
			return err
		}
	}
	for _, table := range bulkWrittenTables {
		if _, err := tx.Exec(ctx, "ANALYZE truss."+bulkQuoteIdent(table)); err != nil {
			return err
		}
	}
	return nil
}
