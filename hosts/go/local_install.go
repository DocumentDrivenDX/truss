// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"context"
	"errors"

	"github.com/DocumentDrivenDX/truss/hosts/go/internal/localinstall"
	"github.com/jackc/pgx/v5"
)

func init() {
	localinstall.Bind = func(catalog any, cache string) (localinstall.Binding, error) {
		c, ok := catalog.(*Catalog)
		if !ok || c == nil || c.weft == nil {
			return localinstall.Binding{}, errors.New("truss local: a checked catalog is required")
		}
		configured := *c
		configured.weft = newWeft(CatalogOptions{WeftMemory: c.weft.engine.Load().limit}, cache)
		return localinstall.Binding{
			Catalog: &configured, Release: c.releaseDigest, Bundle: c.bundleDigest,
			Warm:    func() { configured.weft.engine.Load().start() },
			Install: func(ctx context.Context, tx pgx.Tx) error { return configured.install(ctx, tx, "allow") },
			Reset: func(ctx context.Context, tx pgx.Tx) error {
				return graphError(configured.operation(ctx, tx, "graph.reset_positions", object{}, nil), nil)
			},
		}, nil
	}
}
