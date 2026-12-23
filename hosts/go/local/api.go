// SPDX-License-Identifier: MIT OR Apache-2.0

package local

import (
	"errors"

	"github.com/DocumentDrivenDX/truss/hosts/go"
)

type Options struct {
	Dir     string
	Catalog *truss.Catalog
	Cache   string
}

type RefusedError struct{ Reason, Path string }

func (e *RefusedError) Error() string {
	return "truss local: " + e.Reason + ": " + e.Path
}

func refuse(reason, path string) error {
	return &RefusedError{Reason: reason, Path: path}
}

var ErrLifecycleTimeout = errors.New("truss local: lifecycle timeout")
