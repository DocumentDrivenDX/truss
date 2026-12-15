// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

// CONTRACT-015 integration tests. Requires TRUSS_TEST_DATABASE_URL
// (see scripts/with-host-test-cluster.py).

import (
	"context"
	"errors"
	"net/url"
	"os"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
)

func databaseURL(t *testing.T, name, setup string) string {
	t.Helper()
	admin := os.Getenv("TRUSS_TEST_DATABASE_URL")
	if admin == "" {
		t.Fatal("TRUSS_TEST_DATABASE_URL is required; run under scripts/with-host-test-cluster.py")
	}
	ctx := context.Background()
	conn, err := pgx.Connect(ctx, admin)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(ctx)
	for _, sql := range []string{"DROP DATABASE IF EXISTS " + name, "CREATE DATABASE " + name} {
		if _, err := conn.Exec(ctx, sql); err != nil {
			t.Fatal(err)
		}
	}
	target, err := url.Parse(admin)
	if err != nil {
		t.Fatal(err)
	}
	target.Path = "/" + name
	q := target.Query()
	// A query parameter such as dbname= would override the rewritten path.
	q.Del("dbname")
	q.Del("database")
	target.RawQuery = q.Encode()
	url := target.String()
	cfg, err := pgx.ParseConfig(url)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Database != name {
		t.Fatalf("database URL targets %q, want %q", cfg.Database, name)
	}
	if setup != "" {
		db, err := pgx.Connect(ctx, url)
		if err != nil {
			t.Fatal(err)
		}
		defer db.Close(ctx)
		if _, err := db.Exec(ctx, setup); err != nil {
			t.Fatal(err)
		}
	}
	return url
}

func inspect(t *testing.T, url string) *InstallationObservation {
	t.Helper()
	ctx := context.Background()
	conn, err := pgx.Connect(ctx, url)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(ctx)
	tx, err := conn.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback(ctx)
	observation, err := InspectInstallation(ctx, tx)
	if err != nil {
		t.Fatal(err)
	}
	return observation
}

// @covers CONTRACT-015-AC1
func TestInspectEmptyDatabase(t *testing.T) {
	for name, setup := range map[string]string{
		"go_empty": "",
		"go_decoy": "CREATE SCHEMA other; CREATE TABLE other.schema_head ()",
	} {
		observation := inspect(t, databaseURL(t, name, setup))
		if observation.NamespacePresent || len(observation.Relations) != 6 {
			t.Fatalf("%s: %+v", name, observation)
		}
		for _, relation := range observation.Relations {
			if relation.Kind != nil {
				t.Fatalf("%s: %+v", name, relation)
			}
		}
	}
}

// @covers CONTRACT-015-AC2
func TestInspectPartialInstallation(t *testing.T) {
	url := databaseURL(t, "go_partial",
		"CREATE SCHEMA truss; CREATE TABLE truss.schema_head (); CREATE VIEW truss.object AS SELECT 1 AS x")
	observation := inspect(t, url)
	if !observation.NamespacePresent {
		t.Fatal("namespace expected")
	}
	kinds := map[string]string{}
	for _, relation := range observation.Relations {
		if relation.Kind != nil {
			kinds[relation.Name] = *relation.Kind
		}
	}
	if len(kinds) != 2 || kinds["schema_head"] != "r" || kinds["object"] != "v" {
		t.Fatalf("unexpected kinds %v", kinds)
	}
}

// @covers CONTRACT-015-AC5
func TestInspectPreservesCallerTransaction(t *testing.T) {
	ctx := context.Background()
	conn, err := pgx.Connect(ctx, databaseURL(t, "go_custody", ""))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(ctx)
	tx, err := conn.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := tx.Exec(ctx, "CREATE TEMP TABLE prior (x int); INSERT INTO prior VALUES (7)"); err != nil {
		t.Fatal(err)
	}
	var before, after int64
	_ = tx.QueryRow(ctx, "SELECT txid_current()").Scan(&before)
	if _, err := InspectInstallation(ctx, tx); err != nil {
		t.Fatal(err)
	}
	_ = tx.QueryRow(ctx, "SELECT txid_current()").Scan(&after)
	var x int
	if err := tx.QueryRow(ctx, "SELECT x FROM prior").Scan(&x); err != nil || x != 7 || before != after {
		t.Fatalf("custody broken: x=%d err=%v before=%d after=%d", x, err, before, after)
	}
	if err := tx.Rollback(ctx); err != nil {
		t.Fatal(err)
	}
	var count int
	_ = conn.QueryRow(ctx, "SELECT count(*) FROM pg_class WHERE relname = 'prior' AND relpersistence = 't'").Scan(&count)
	if count != 0 {
		t.Fatal("temp table survived the caller's rollback")
	}
}

func TestWeftProtocol(t *testing.T) {
	ctx := t.Context()
	instance, err := defaultWeft.take(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer instance.Close(ctx)
	result, err := instance.ExportedFunction("weft_truss_host_protocol").Call(ctx)
	if err != nil {
		t.Fatal(err)
	}
	protocol, err := readText(instance.Memory(), uint32(result[0]))
	if err != nil || string(protocol) != Protocol {
		t.Fatalf("embedded Weft protocol %q, err %v", protocol, err)
	}
}

// Exercise the real check with a statement that writes and returns invalid text.
type writingTx struct{ pgx.Tx }

func (tx writingTx) Begin(ctx context.Context) (pgx.Tx, error) {
	sp, err := tx.Tx.Begin(ctx)
	return writingTx{sp}, err
}

func (tx writingTx) Query(ctx context.Context, _ string, args ...any) (pgx.Rows, error) {
	return tx.Tx.Query(ctx, "INSERT INTO prior VALUES (2) RETURNING 'bad'::text,NULL::text,NULL::text,NULL::text,NULL::text,NULL::text,NULL::text", args...)
}

func TestFailedCheckUndoesWrite(t *testing.T) {
	ctx := t.Context()
	conn, err := pgx.Connect(ctx, databaseURL(t, "go_check", ""))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(ctx)
	tx, err := conn.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback(ctx)
	if _, err := tx.Exec(ctx, "CREATE TEMP TABLE prior(x int); INSERT INTO prior VALUES (1)"); err != nil {
		t.Fatal(err)
	}
	got := RunOperation(ctx, writingTx{tx}, "installation.inspect", map[string]any{})
	if got.Class != "execution_obligation" {
		t.Fatalf("check: %+v", got)
	}
	if err := tx.Commit(ctx); err != nil {
		t.Fatal(err)
	}
	var sum int
	if err := conn.QueryRow(ctx, "SELECT sum(x) FROM prior").Scan(&sum); err != nil || sum != 1 {
		t.Fatalf("after failed check sum=%d err=%v", sum, err)
	}
}

type slowTx struct {
	pgx.Tx
	cancel context.CancelFunc
}

func (tx slowTx) Begin(ctx context.Context) (pgx.Tx, error) {
	sp, err := tx.Tx.Begin(ctx)
	return slowTx{sp, tx.cancel}, err
}

func (tx slowTx) Query(ctx context.Context, _ string, _ ...any) (pgx.Rows, error) {
	if tx.cancel != nil {
		defer time.AfterFunc(50*time.Millisecond, tx.cancel).Stop()
	}
	return tx.Tx.Query(ctx, "SELECT pg_sleep(5)")
}

func TestStatementCancellation(t *testing.T) {
	url := databaseURL(t, "go_cancel", "")
	checkInspect(t, defaultWeft)
	for _, want := range []error{context.Canceled, context.DeadlineExceeded} {
		t.Run(want.Error(), func(t *testing.T) {
			db, err := pgx.Connect(t.Context(), url)
			if err != nil {
				t.Fatal(err)
			}
			defer db.Close(context.Background())
			tx, err := db.Begin(t.Context())
			if err != nil {
				t.Fatal(err)
			}
			defer tx.Rollback(context.Background())
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			slow := slowTx{tx, cancel}
			if want == context.DeadlineExceeded {
				ctx, cancel = context.WithTimeout(t.Context(), 100*time.Millisecond)
				defer cancel()
				slow.cancel = nil
			}
			_, err = InspectInstallation(ctx, slow)
			if !errors.Is(err, want) {
				t.Fatalf("want %v, got %v", want, err)
			}
		})
	}
}
