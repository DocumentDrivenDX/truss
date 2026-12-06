// SPDX-License-Identifier: MIT OR Apache-2.0

// Package truss is the Go host for Truss (ADR-010, CONTRACT-015).
//
// It runs the statements Weft emits, inside an operation savepoint on the
// caller's pgx transaction, and returns Weft's outcome. It holds no SQL,
// planning or decoding of its own, and never commits or rolls back the
// caller's transaction.
package truss

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

// Protocol is the truss-host protocol this host implements.
const Protocol = "truss-host/0.1"

const textOID = 25

var knownObligations = map[string]bool{"text_results": true, "operation_savepoint": true}

// Outcome is a CONTRACT-015 terminal outcome.
type Outcome struct {
	Outcome  string          `json:"outcome"`
	Value    json.RawMessage `json:"value,omitempty"`
	Code     string          `json:"code,omitempty"`
	Class    string          `json:"class,omitempty"`
	SQLState string          `json:"sqlstate,omitempty"`
	Message  string          `json:"message,omitempty"`
	Detail   json.RawMessage `json:"detail,omitempty"`
}

// OutcomeError is returned for refused and error outcomes.
type OutcomeError struct{ Outcome Outcome }

func (e *OutcomeError) Error() string {
	if e.Outcome.Outcome == "refused" {
		return "truss: refused: " + e.Outcome.Code
	}
	return fmt.Sprintf("truss: %s: %s", e.Outcome.Class, e.Outcome.Message)
}

type statement struct {
	SQL     string `json:"sql"`
	Params  []struct {
		Family string `json:"family"`
		Value  string `json:"value"`
	} `json:"params"`
	Columns int `json:"columns"`
}

type program struct {
	Obligations []string    `json:"obligations"`
	Statements  []statement `json:"statements"`
}

func obligationError(message string) Outcome {
	return Outcome{Outcome: "error", Class: "execution_obligation", Message: message}
}

func statementError(err error) map[string]any {
	var pgErr *pgconn.PgError
	if errors.As(err, &pgErr) {
		return map[string]any{"error": map[string]any{"class": "native", "sqlstate": pgErr.Code}}
	}
	if errors.Is(err, context.Canceled) {
		return map[string]any{"error": map[string]any{"class": "cancelled"}}
	}
	if errors.Is(err, context.DeadlineExceeded) {
		return map[string]any{"error": map[string]any{"class": "deadline"}}
	}
	// No SQLSTATE: the statement's outcome is unknown, never success.
	return map[string]any{"error": map[string]any{"class": "transport_lost"}}
}

// execute runs the program inside a savepoint and returns the results object.
func execute(ctx context.Context, tx pgx.Tx, raw json.RawMessage) (map[string]any, *Outcome) {
	var p program
	if err := json.Unmarshal(raw, &p); err != nil {
		o := obligationError("Invalid program")
		return nil, &o
	}
	for _, obligation := range p.Obligations {
		if !knownObligations[obligation] {
			o := obligationError("Unknown program obligation")
			return nil, &o
		}
	}
	savepoint, err := tx.Begin(ctx)
	if err != nil {
		o := Outcome{Outcome: "error", Class: "transport_lost", Message: "Operation savepoint failed"}
		return nil, &o
	}
	results := make([]any, 0, len(p.Statements))
	failed := false
	for _, s := range p.Statements {
		args := []any{pgx.QueryExecModeExec, pgx.QueryResultFormats{pgx.TextFormatCode}}
		for _, param := range s.Params {
			args = append(args, param.Value)
		}
		rows, err := savepoint.Query(ctx, s.SQL, args...)
		if err != nil {
			results = append(results, statementError(err))
			failed = true
			break
		}
		out := [][]any{}
		for rows.Next() {
			fields := rows.FieldDescriptions()
			if len(fields) != s.Columns {
				rows.Close()
				_ = savepoint.Rollback(ctx)
				o := obligationError("Result columns differ from the program")
				return nil, &o
			}
			cells := make([]any, len(fields))
			for i, value := range rows.RawValues() {
				if fields[i].DataTypeOID != textOID {
					rows.Close()
					_ = savepoint.Rollback(ctx)
					o := obligationError("Result columns differ from the program")
					return nil, &o
				}
				if value == nil {
					cells[i] = nil
				} else {
					cells[i] = string(value)
				}
			}
			out = append(out, cells)
		}
		rows.Close()
		if err := rows.Err(); err != nil {
			results = append(results, statementError(err))
			failed = true
			break
		}
		results = append(results, map[string]any{"rows": out})
	}
	if failed {
		_ = savepoint.Rollback(ctx)
	} else if err := savepoint.Commit(ctx); err != nil {
		o := Outcome{Outcome: "error", Class: "transport_lost", Message: "Savepoint release failed"}
		return nil, &o
	}
	return map[string]any{"statements": results}, nil
}

// RunOperation runs one CONTRACT-015 operation on the caller's transaction.
func RunOperation(ctx context.Context, tx pgx.Tx, operation string, input any) Outcome {
	stem := strings.ReplaceAll(operation, ".", "_")
	request, _ := json.Marshal(map[string]any{"protocol": Protocol, "operation": operation, "input": input})
	response := weftCall("compile_truss_"+stem+"_json", request)
	for {
		var envelope struct {
			Program json.RawMessage `json:"program"`
		}
		if err := json.Unmarshal(response, &envelope); err != nil {
			return obligationError("Weft returned invalid JSON")
		}
		if envelope.Program == nil {
			var outcome Outcome
			if err := json.Unmarshal(response, &outcome); err != nil {
				return obligationError("Weft returned invalid JSON")
			}
			return outcome
		}
		results, failure := execute(ctx, tx, envelope.Program)
		if failure != nil {
			return *failure
		}
		checkInput, _ := json.Marshal(map[string]any{"program": envelope.Program, "results": results})
		response = weftCall("check_truss_"+stem+"_json", checkInput)
	}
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
