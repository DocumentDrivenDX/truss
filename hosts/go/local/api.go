// SPDX-License-Identifier: MIT OR Apache-2.0

// Package local runs a private PostgreSQL for a rebuildable Truss graph.
package local

import (
	"errors"

	"github.com/DocumentDrivenDX/truss/hosts/go"
)

// Options identifies the store directory, catalog and optional shared cache.
type Options struct {
	Dir     string
	Catalog *truss.Catalog
	Cache   string
}

// RefusedError reports a failed lifecycle prerequisite or an unproved state.
type RefusedError struct{ Reason, Path string }

func (e *RefusedError) Error() string {
	return "truss local: " + e.Reason + ": " + e.Path
}

func refuse(reason, path string) error {
	return &RefusedError{Reason: reason, Path: path}
}

// ErrLifecycleTimeout means a private server lifecycle wait expired.
var ErrLifecycleTimeout = errors.New("truss local: lifecycle timeout")
