// SPDX-License-Identifier: MIT OR Apache-2.0

//go:build !(linux && (amd64 || arm64)) && !(darwin && arm64)

package local

import (
	"context"

	"github.com/DocumentDrivenDX/truss/hosts/go"
	"github.com/jackc/pgx/v5"
)

type Store struct{}

func Open(_ context.Context, o Options) (*Store, error)        { return nil, refuse("platform", o.Dir) }
func Stop(_ context.Context, dir string) error                 { return refuse("platform", dir) }
func (*Store) Graph() *truss.Graph                             { return nil }
func (*Store) Read(context.Context, func(pgx.Tx) error) error  { return refuse("platform", "") }
func (*Store) Write(context.Context, func(pgx.Tx) error) error { return refuse("platform", "") }
func (*Store) Close() error                                    { return nil }
