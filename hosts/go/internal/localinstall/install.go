// SPDX-License-Identifier: MIT OR Apache-2.0

// Package localinstall connects local to the private Truss installer.
package localinstall

import (
	"context"

	"github.com/jackc/pgx/v5"
)

type Binding struct {
	Catalog         any
	Release, Bundle [32]byte
	Install, Reset  func(context.Context, pgx.Tx) error
	Warm            func()
}

// Bind is installed when the truss package initializes. The catalog is opaque
// here to avoid an import cycle.
var Bind func(catalog any, cache string) (Binding, error)
