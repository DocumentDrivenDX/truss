// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

// CONTRACT-015 integration tests. Requires TRUSS_TEST_DATABASE_URL
// (see scripts/with-host-test-cluster.py).

import (
	"context"
	"os"
	"strings"
	"testing"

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
	prefix, rest, _ := strings.Cut(admin, ":@/")
	_, query, _ := strings.Cut(rest, "?")
	url := prefix + ":@/" + name + "?" + query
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
	// The C binding reports its newest protocol. The installation requests
	// exercised above use the supported 0.1 protocol.
	if got := WeftProtocol(); got != "truss-host/0.3" {
		t.Fatalf("linked Weft protocol %q", got)
	}
}
