// SPDX-License-Identifier: MIT OR Apache-2.0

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

var Bind func(catalog any, cache string) (Binding, error)
