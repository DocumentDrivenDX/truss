// SPDX-License-Identifier: MIT OR Apache-2.0

// Package truss is the Go host for Truss (ADR-010, CONTRACT-015).
//
// It runs the statements Weft emits, inside an operation savepoint on the
// caller's pgx transaction, and returns Weft's outcome. It holds no data SQL,
// planning or decoding of its own, and never commits or rolls back the
// caller's transaction.
package truss

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

// Protocol is the truss-host protocol this host implements.
const Protocol = "truss-host/0.3"

const textOID = 25

// Outcome is a CONTRACT-015 terminal outcome.
type Outcome struct {
	TransactionUnusable bool            `json:"transaction_unusable,omitempty"`
	Outcome             string          `json:"outcome"`
	Value               json.RawMessage `json:"value,omitempty"`
	Code                string          `json:"code,omitempty"`
	Class               string          `json:"class,omitempty"`
	SQLState            string          `json:"sqlstate,omitempty"`
	Message             string          `json:"message,omitempty"`
	Detail              json.RawMessage `json:"detail,omitempty"`
}

// OutcomeError is returned for refused and error outcomes.
type OutcomeError struct{ Outcome Outcome }

func (e *OutcomeError) Error() string {
	if e.Outcome.Outcome == "refused" {
		message := "truss: refused: " + e.Outcome.Code
		detail := struct{ Message string }{e.Outcome.Message}
		_ = json.Unmarshal(e.Outcome.Detail, &detail)
		if detail.Message != "" {
			message += ": " + detail.Message
		}
		return message
	}
	return fmt.Sprintf("truss: %s: %s", e.Outcome.Class, e.Outcome.Message)
}

// ErrTransactionUnusable means savepoint cleanup could not be confirmed.
var ErrTransactionUnusable = errors.New("truss: caller must roll back")

func (e *OutcomeError) Is(target error) bool {
	return target == ErrTransactionUnusable && e.Outcome.TransactionUnusable
}

func (e *OutcomeError) Unwrap() error {
	switch e.Outcome.Class {
	case "cancelled":
		return context.Canceled
	case "deadline":
		return context.DeadlineExceeded
	}
	return nil
}

type statement struct {
	SQL    string `json:"sql"`
	Params []struct {
		Family string `json:"family"`
		Value  string `json:"value"`
	} `json:"params"`
	Columns int `json:"columns"`
}

type program struct {
	Setup       *statement  `json:"setup"`
	MaxRounds   int         `json:"max_rounds"`
	Obligations []string    `json:"obligations"`
	Statements  []statement `json:"statements"`
}

func obligationError(message string) Outcome {
	return Outcome{Outcome: "error", Class: "execution_obligation", Message: message}
}

func databaseError(err error) Outcome {
	out := Outcome{Outcome: "error", Message: err.Error()}
	var pg *pgconn.PgError
	switch {
	case errors.As(err, &pg):
		out.Class = "native"
		out.SQLState = pg.Code
	case errors.Is(err, context.Canceled):
		out.Class = "cancelled"
	case errors.Is(err, context.DeadlineExceeded):
		out.Class = "deadline"
	default:
		out.Class = "transport_lost"
	}
	return out
}

// PostgreSQL shadows an outer savepoint with the same name until RELEASE.
func savepoint(ctx context.Context, tx pgx.Tx, fn func() Outcome) Outcome {
	if _, err := tx.Exec(ctx, "SAVEPOINT truss_host"); err != nil {
		return databaseError(err)
	}
	out := fn()
	cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer cancel()
	if out.Outcome == "ok" {
		if ctx.Err() != nil {
			out = databaseError(ctx.Err())
		} else if _, err := tx.Exec(cleanup, "RELEASE SAVEPOINT truss_host"); err == nil {
			return out
		} else {
			out = Outcome{Outcome: "error", Class: "transport_lost", Message: "Savepoint release failed: " + err.Error()}
		}
	}
	if _, err := tx.Exec(cleanup, "ROLLBACK TO SAVEPOINT truss_host"); err != nil {
		// pgx closes the connection on cancellation. Only a live session
		// could still commit the unconfirmed write.
		if !tx.Conn().IsClosed() {
			out = Outcome{Outcome: "error", Class: "transport_lost", Message: "Savepoint rollback failed after " + (&OutcomeError{out}).Error()}
		}
		out.TransactionUnusable = true
	} else if _, err := tx.Exec(cleanup, "RELEASE SAVEPOINT truss_host"); err != nil {
		out.TransactionUnusable = true
	}
	return out
}

func command(ctx context.Context, tx pgx.Tx, sql string) Outcome {
	results := tx.Conn().PgConn().Exec(ctx, sql)
	unexpected := false
	for results.NextResult() {
		r := results.ResultReader()
		for r.NextRow() {
			unexpected = true
		}
		r.Close()
	}
	err := results.Close()
	if unexpected {
		return obligationError("Unexpected row from command")
	}
	if err != nil {
		return databaseError(err)
	}
	return Outcome{Outcome: "ok"}
}

func (w *weftModule) execute(ctx context.Context, tx pgx.Tx, raw json.RawMessage, s statement, each func([]json.RawMessage) bool) (object, Outcome) {
	if s.Columns == 0 {
		if len(s.Params) != 0 {
			return nil, obligationError("Command with parameters")
		}
		return object{"rows": [][]any{}}, command(ctx, tx, s.SQL)
	}
	args := []any{pgx.QueryExecModeExec, pgx.QueryResultFormats{pgx.TextFormatCode}}
	for _, param := range s.Params {
		args = append(args, param.Value)
	}
	queryCtx := ctx
	if each != nil {
		// pgx normally closes the connection when the query context ends.
		// Cancel the server statement instead and drain before savepoint cleanup.
		var abort context.CancelFunc
		queryCtx, abort = context.WithCancel(context.WithoutCancel(ctx))
		defer abort()
		conn := tx.Conn().PgConn()
		done := make(chan struct{})
		stop := context.AfterFunc(ctx, func() {
			defer close(done)
			timeout, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			// A cancel arriving before the query starts has no effect.
			// Bound that race even if the server acknowledges the request.
			time.AfterFunc(5*time.Second, abort)
			if err := conn.CancelRequest(timeout); err != nil {
				abort()
			}
		})
		defer func() {
			if !stop() {
				<-done
			}
		}()
	}
	rows, err := tx.Query(queryCtx, s.SQL, args...)
	if err != nil {
		if ctx.Err() != nil {
			return nil, databaseError(ctx.Err())
		}
		return nil, databaseError(err)
	}
	defer rows.Close()
	var state json.RawMessage
	out := [][]any{}
	for rows.Next() {
		fields := rows.FieldDescriptions()
		if len(fields) != s.Columns {
			return nil, obligationError("Wrong column count")
		}
		cells := make([]any, len(fields))
		for i, value := range rows.RawValues() {
			if fields[i].DataTypeOID != textOID {
				return nil, obligationError("Expected text")
			}
			if value != nil {
				cells[i] = string(value)
			}
		}
		if each == nil {
			out = append(out, cells)
			continue
		}
		request, _ := wireJSON(object{"program": raw, "state": state, "row": cells})
		row := w.call(ctx, "check_truss_graph_changes_row_json", request)
		if row.State == nil {
			return nil, row.Outcome
		}
		if !each(row.Items) {
			if ctx.Err() != nil {
				return nil, databaseError(ctx.Err())
			}
			return nil, obligationError("Change callback stopped")
		}
		state = row.State
	}
	if ctx.Err() != nil {
		return nil, databaseError(ctx.Err())
	}
	if err := rows.Err(); err != nil {
		return nil, databaseError(err)
	}
	if len(rows.FieldDescriptions()) != s.Columns {
		return nil, obligationError("Wrong column count")
	}
	if each != nil {
		return object{"stream": state}, Outcome{Outcome: "ok"}
	}
	return object{"rows": out}, Outcome{Outcome: "ok"}
}

// RunOperation runs one CONTRACT-015 slice 1 operation on the caller's transaction.
func RunOperation(ctx context.Context, tx pgx.Tx, operation string, input any) Outcome {
	return defaultWeft.runOperation(ctx, tx, "truss-host/0.1", operation, input)
}

func (w *weftModule) runOperation(ctx context.Context, tx pgx.Tx, protocol, operation string, input any) Outcome {
	return w.run(ctx, tx, protocol, operation, input, nil)
}

func (w *weftModule) run(ctx context.Context, tx pgx.Tx, protocol, operation string, input any, each func([]json.RawMessage) bool) Outcome {
	stem := strings.ReplaceAll(operation, ".", "_")
	request, err := wireJSON(object{"protocol": protocol, "operation": operation, "input": input})
	if err != nil {
		return obligationError(err.Error())
	}
	response := w.call(ctx, "compile_truss_"+stem+"_json", request)
	if response.Program == nil {
		return response.Outcome
	}
	var p program
	decode := func() bool {
		p = program{}
		if json.Unmarshal(response.Program, &p) != nil {
			return false
		}
		var setup, stream bool
		for _, o := range p.Obligations {
			switch o {
			case "text_results", "operation_savepoint", "checked_savepoint":
			case "stream_rows":
				stream = true
			case "transaction_setup":
				setup = true
			default:
				return false
			}
		}
		return setup == (p.Setup != nil) && stream == (each != nil)
	}
	if !decode() {
		return obligationError("Invalid program or unknown obligation")
	}
	if p.Setup != nil {
		if p.Setup.Columns != 1 {
			return obligationError("Invalid setup")
		}
		setup := savepoint(ctx, tx, func() Outcome {
			_, out := w.execute(ctx, tx, nil, *p.Setup, nil)
			return out
		})
		if setup.Outcome != "ok" {
			return setup
		}
	}
	return savepoint(ctx, tx, func() Outcome {
		for remaining := p.MaxRounds; remaining > 0; remaining-- {
			results := []object{}
			round := savepoint(ctx, tx, func() Outcome {
				for _, s := range p.Statements {
					if s.Columns == 0 && operation != "installation.install" && operation != "module_access.grant" && operation != "catalog.accept" {
						return obligationError("Command outside installation")
					}
					result, out := w.execute(ctx, tx, response.Program, s, each)
					if out.Outcome != "ok" {
						return out
					}
					results = append(results, result)
				}
				return Outcome{Outcome: "ok"}
			})
			if round.Outcome != "ok" {
				if round.TransactionUnusable || round.Class != "native" {
					return round
				}
				results = append(results, object{"error": object{"class": "native", "sqlstate": round.SQLState}})
			}
			check, _ := json.Marshal(object{"program": response.Program, "results": object{"statements": results}})
			response = w.call(ctx, "check_truss_"+stem+"_json", check)
			if response.Program == nil {
				return response.Outcome
			}
			if !decode() || p.Setup != nil {
				return obligationError("Invalid continuation")
			}
		}
		return obligationError("Too many rounds")
	})
}

// InstallationRelation is one relation of the installation footprint.
type InstallationRelation struct {
	Name string  `json:"name"`
	Kind *string `json:"kind"`
}

// InstallationObservation is the installation.inspect value.
type InstallationObservation struct {
	NamespacePresent bool                   `json:"namespace_present"`
	Relations        []InstallationRelation `json:"relations"`
	Readiness        string                 `json:"readiness"`
	Scope            string                 `json:"scope"`
}

// InspectInstallation runs installation.inspect (CONTRACT-015 slice 1).
func InspectInstallation(ctx context.Context, tx pgx.Tx) (*InstallationObservation, error) {
	outcome := RunOperation(ctx, tx, "installation.inspect", map[string]any{})
	if outcome.Outcome != "ok" {
		return nil, &OutcomeError{Outcome: outcome}
	}
	var observation InstallationObservation
	if err := json.Unmarshal(outcome.Value, &observation); err != nil {
		return nil, &OutcomeError{Outcome: obligationError("Invalid outcome value")}
	}
	return &observation, nil
}
