// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"context"
	_ "embed"
	"encoding/json"
	"fmt"
	"strings"

	"github.com/jackc/pgx/v5"
)

//go:embed bootstrap.sql
var bootstrap string

const runtimeDir = "release/_catalog_runtime/"

func (c *Catalog) operation(ctx context.Context, tx pgx.Tx, name string, input object, each func([]json.RawMessage) bool) Outcome {
	manifest, err := release.ReadFile(runtimeDir + "manifest.json")
	if err != nil {
		return obligationError(err.Error())
	}
	input["release"] = object{"manifest_base64": manifest}
	return c.weft.run(ctx, tx, Protocol, name, input, each)
}

// install bootstraps a fresh private cluster in the caller's transaction.
func (c *Catalog) install(ctx context.Context, tx pgx.Tx, keyReuse string) error {
	files := map[string]string{}
	entries, err := release.ReadDir(strings.TrimSuffix(runtimeDir, "/"))
	if err != nil {
		return err
	}
	for _, entry := range entries {
		name := entry.Name()
		if strings.HasSuffix(name, ".sql") || strings.HasSuffix(name, "person-entrypoints.json") || name == "installation.json" {
			data, err := release.ReadFile(runtimeDir + name)
			if err != nil {
				return err
			}
			files[name] = string(data)
		}
	}
	profiles, err := release.ReadFile(runtimeDir + "capability-profiles.json")
	if err != nil {
		return err
	}
	var grants []object
	for _, doc := range c.documents {
		var d struct {
			ID      string
			Modules []struct{ ID string }
		}
		if err := json.Unmarshal(doc, &d); err != nil {
			return err
		}
		for _, m := range d.Modules {
			grants = append(grants, object{"document_id": d.ID, "module_id": m.ID, "reader_role": "truss_local_reader", "writer_role": "truss_local_writer"})
		}
	}
	result := savepoint(ctx, tx, func() Outcome {
		out := c.operation(ctx, tx, "installation.install", object{"files": files, "key_reuse": keyReuse, "owner_role": "truss_local_owner", "registrar_role": "truss_local_registration"}, nil)
		if out.Outcome != "ok" {
			return out
		}
		if _, err := tx.Exec(ctx, bootstrap); err != nil {
			return databaseError(err)
		}
		out = c.operation(ctx, tx, "catalog.accept", object{"prepared_base64": c.prepared, "documents_base64": c.documents, "capability_profiles_base64": profiles, "request_key": "setup"}, nil)
		if out.Outcome != "ok" {
			return out
		}
		// Run the deferred acceptance check while the registrar is still the session user.
		if _, err := tx.Exec(ctx, "SET CONSTRAINTS truss.catalog_completion IMMEDIATE; SET CONSTRAINTS truss.catalog_completion DEFERRED"); err != nil {
			return databaseError(err)
		}
		if _, err := tx.Exec(ctx, "SET LOCAL SESSION AUTHORIZATION DEFAULT"); err != nil {
			return databaseError(err)
		}
		return c.operation(ctx, tx, "module_access.grant", object{"installation_base64": []byte(files["installation.json"]), "grants": grants}, nil)
	})
	if result.Outcome != "ok" {
		failure := &OutcomeError{result}
		if result.Code == "incompatible" && !strings.Contains(failure.Error(), "Python installer") {
			return fmt.Errorf("%w. Use Truss's Python installer", failure)
		}
		return failure
	}
	return nil
}
