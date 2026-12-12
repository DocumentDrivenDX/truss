// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build (linux && (amd64 || arm64)) || (darwin && arm64)

package local

import (
	"context"
	"errors"
	"testing"

	"github.com/jackc/pgx/v5/pgconn"
)

func proofQueryFailure(t *testing.T, ctx context.Context, o Options) *Store {
	t.Helper()
	s, err := openTestStore(ctx, o)
	must(t, err)
	defer s.Close()
	conn, err := connect(ctx, s.launch, database, admin, s.pid, true)
	must(t, err)
	defer closeConn(conn)
	_, err = conn.Exec(ctx, "ALTER TABLE truss.graph_copy_state RENAME TO review_temporary")
	must(t, err)
	got, proofErr := openTestStore(ctx, o)
	_, err = conn.Exec(ctx, "ALTER TABLE truss.review_temporary RENAME TO graph_copy_state")
	must(t, err)
	if got != nil {
		must(t, got.Close())
	}
	var serverErr *pgconn.PgError
	if !errors.As(proofErr, &serverErr) || serverErr.Code != "42P01" {
		t.Errorf("expected the native proof query error, got %v", proofErr)
	}
	must(t, s.Close())
	return s
}

func TestLifecycleDeadline(t *testing.T) {
	ctx, cancel := context.WithTimeoutCause(t.Context(), 0, ErrLifecycleTimeout)
	defer cancel()
	if err := lifecycleError(ctx, ctx.Err()); err != ErrLifecycleTimeout {
		t.Fatalf("internal deadline returned %v", err)
	}
	caller, cancel := context.WithTimeout(t.Context(), 0)
	defer cancel()
	if err := lifecycleError(caller, caller.Err()); err != context.DeadlineExceeded {
		t.Fatalf("caller deadline returned %v", err)
	}
}
