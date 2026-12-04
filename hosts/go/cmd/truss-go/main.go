// SPDX-License-Identifier: MIT OR Apache-2.0

// Command truss-go is the Go host's CONTRACT-015 command-line program:
//
//	truss-go <operation> [--database-url URL] [--input JSON]
//
// It runs one operation in its own transaction, commits on ok and rolls back
// otherwise, and prints the outcome envelope as one JSON line. Exit codes: 0
// ok, 1 error, 2 refused, 3 configuration or usage error.
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"strings"

	"github.com/jackc/pgx/v5"

	truss "github.com/DocumentDrivenDX/truss/hosts/go"
)

const usage = `usage: truss-go <operation> [--database-url URL] [--input JSON]
operations: inspect-installation
Without --database-url, the standard PG* environment variables are used.`

var operations = map[string]string{"inspect-installation": "installation.inspect"}

func usageError(message string) int {
	fmt.Fprintf(os.Stderr, "%s\n%s\n", message, usage)
	return 3
}

func emit(outcome truss.Outcome) int {
	encoded, err := json.Marshal(outcome)
	if err != nil {
		encoded = []byte(`{"outcome":"error","class":"execution_obligation","message":"Outcome encoding failed"}`)
		outcome.Outcome = "error"
	}
	fmt.Println(string(encoded))
	switch outcome.Outcome {
	case "ok":
		return 0
	case "refused":
		return 2
	}
	return 1
}

func run(args []string) int {
	var operation, url string
	rawInput := "{}"
	for i := 0; i < len(args); i++ {
		switch arg := args[i]; {
		case arg == "-h" || arg == "--help":
			fmt.Println(usage)
			return 0
		case arg == "--database-url" || arg == "--input":
			if i+1 >= len(args) {
				return usageError(arg + " requires a value")
			}
			i++
			if arg == "--database-url" {
				url = args[i]
			} else {
				rawInput = args[i]
			}
		case operation == "" && !strings.HasPrefix(arg, "-"):
			operation = arg
		default:
			return usageError("unexpected argument: " + arg)
		}
	}
	if operation == "" {
		return usageError("an operation is required")
	}
	name, known := operations[operation]
	if !known {
		return usageError("unknown operation: " + operation)
	}
	var input any
	if err := json.Unmarshal([]byte(rawInput), &input); err != nil {
		return usageError("--input must be JSON")
	}
	if url == "" && os.Getenv("PGHOST") == "" {
		return usageError("no database configured")
	}
	config, err := pgx.ParseConfig(url)
	if err != nil {
		return usageError("invalid --database-url")
	}
	ctx := context.Background()
	conn, err := pgx.ConnectConfig(ctx, config)
	if err != nil {
		return emit(truss.Outcome{Outcome: "error", Class: "connection_failed", Message: "Could not connect to the database"})
	}
	defer conn.Close(ctx)
	tx, err := conn.Begin(ctx)
	if err != nil {
		return emit(truss.Outcome{Outcome: "error", Class: "transport_lost", Message: "Could not begin a transaction"})
	}
	outcome := truss.RunOperation(ctx, tx, name, input)
	if outcome.Outcome == "ok" {
		err = tx.Commit(ctx)
	} else {
		err = tx.Rollback(ctx)
	}
	if err != nil {
		outcome = truss.Outcome{Outcome: "error", Class: "transport_lost", Message: "Transaction settlement unknown"}
	}
	return emit(outcome)
}

func main() { os.Exit(run(os.Args[1:])) }
