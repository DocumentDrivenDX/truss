// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"bytes"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
)

// testCatalogBundle prepares the checked catalog the Go tests install and
// returns its source document for the reference comparison.
func testCatalogBundle(t *testing.T) (*Catalog, string) {
	t.Helper()
	ctx := t.Context()
	path := filepath.Join(t.TempDir(), "docs.json")
	src, err := os.ReadFile("testdata/docs.umf.json")
	if err != nil {
		t.Fatal(err)
	}
	src = bytes.Replace(src, []byte(`"vocabularies": {}`), []byte(`"vocabularies": {"truss.graph":{"version":"0.1.0"}}`), 1)
	src = bytes.Replace(src, []byte(`"extensions": {}}`), []byte(`"extensions": {"truss.graph":{"scope":{"module":"docs","element":"Document-project"}}}}`), 1)
	src = bytes.Replace(src, []byte(`"targetMultiplicity": {"min": 0, "max": "*"}`), []byte(`"targetMultiplicity": {"min": 0, "max": 1}`), 1)
	if err := os.WriteFile(path, src, 0600); err != nil {
		t.Fatal(err)
	}
	cmd := exec.CommandContext(ctx, "python3", "../../scripts/build-go-catalog.py", "-o", path+".bundle", "--document", "r1", path)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("%s: %v", out, err)
	}
	raw, err := os.ReadFile(path + ".bundle")
	if err != nil {
		t.Fatal(err)
	}
	c, err := OpenCatalog(raw, CatalogOptions{})
	if err != nil {
		t.Fatal(err)
	}
	return c, path
}

func TestInstall(t *testing.T) {
	ctx := t.Context()
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	c, path := testCatalogBundle(t)
	url := databaseURL(t, "go_install", "ALTER DATABASE go_install SET timezone='US/Eastern'")
	db, err := pgx.Connect(ctx, url)
	must(err)
	defer db.Close(ctx)
	tx, err := db.Begin(ctx)
	must(err)
	defer tx.Rollback(ctx)
	absent := func() {
		t.Helper()
		var ok bool
		must(tx.QueryRow(ctx, "SELECT to_regnamespace('truss') IS NULL AND NOT EXISTS (SELECT FROM pg_roles WHERE rolname LIKE 'truss_local_%')").Scan(&ok))
		if !ok {
			t.Fatal("partial installation survived")
		}
	}
	refusal := func(err error, code string) {
		t.Helper()
		var e *OutcomeError
		if !errors.As(err, &e) || e.Outcome.Code != code {
			t.Fatalf("want %s, got %v", code, err)
		}
		if code == "incompatible" && !strings.Contains(err.Error(), "Python installer") {
			t.Fatal(err)
		}
		absent()
	}
	_, err = tx.Exec(ctx, "SET LOCAL DateStyle = 'German, DMY'")
	must(err)
	start := time.Now()
	must(c.install(ctx, tx, "allow"))
	t.Log("first install, accept and grant", time.Since(start))
	var zone string
	must(tx.QueryRow(ctx, "SHOW TimeZone").Scan(&zone))
	if zone != "US/Eastern" {
		t.Fatal(zone)
	}
	var style string
	must(tx.QueryRow(ctx, "SHOW DateStyle").Scan(&style))
	if style != "German, DMY" {
		t.Fatal(style)
	}
	must(tx.Rollback(ctx))
	tx, err = db.Begin(ctx)
	must(err)
	defer tx.Rollback(ctx)
	absent()
	_, err = tx.Exec(ctx, "CREATE ROLE outsider; GRANT CONNECT ON DATABASE go_install TO outsider")
	must(err)
	refusal(c.install(ctx, tx, "allow"), "incompatible")
	_, err = tx.Exec(ctx, "REVOKE CONNECT ON DATABASE go_install FROM outsider; DROP ROLE outsider")
	must(err)
	for reason, setup := range map[string]string{
		"role membership": "CREATE ROLE observer; GRANT pg_read_all_data TO observer",
		"event trigger": `CREATE FUNCTION public.observe() RETURNS event_trigger LANGUAGE plpgsql AS $$ BEGIN END $$;
            CREATE EVENT TRIGGER observe ON ddl_command_end EXECUTE FUNCTION public.observe()`,
	} {
		sp, err := tx.Begin(ctx)
		must(err)
		_, err = sp.Exec(ctx, setup)
		must(err)
		err = c.install(ctx, sp, "allow")
		refusal(err, "incompatible")
		if !strings.Contains(strings.ToLower(err.Error()), reason) {
			t.Fatalf("want %s, got %v", reason, err)
		}
		must(sp.Rollback(ctx))
	}
	broken := *c
	broken.prepared = []byte("{}")
	refusal(broken.install(ctx, tx, "forbid"), "invalid_input")
	must(c.install(ctx, tx, "allow"))
	must(tx.Commit(ctx))
	defer func() {
		must(db.Close(ctx))
		admin, err := pgx.Connect(ctx, os.Getenv("TRUSS_TEST_DATABASE_URL"))
		must(err)
		defer admin.Close(ctx)
		_, err = admin.Exec(ctx, "DROP DATABASE go_install")
		must(err)
		_, err = admin.Exec(ctx, "DROP ROLE truss_local_graph,truss_local_registrar,truss_local_reader,truss_local_writer,truss_local_owner,truss_local_registration")
		must(err)
	}()
	if out, err := exec.Command("python3", "testdata/compare_install.py", url, path).CombinedOutput(); err != nil {
		t.Fatalf("%s: %v", out, err)
	}
	t.Run("Graph", func(t *testing.T) { testCopy(t, c, db.Config()) })
}
