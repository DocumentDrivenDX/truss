// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"

	"github.com/DocumentDrivenDX/weft/bindings/go"
	"github.com/tetratelabs/wazero"
	"github.com/tetratelabs/wazero/api"
)

// CatalogOptions controls Weft for one catalog.
type CatalogOptions struct {
	// WeftMemory limits linear memory per instance in bytes. Zero selects 512 MiB.
	// Other limits must be between 64 MiB and 4 GiB inclusive.
	WeftMemory int64
}

var defaultWeft = newWeft(CatalogOptions{}, "")

type weftModule struct {
	engine atomic.Pointer[weftEngine]
	idle   chan api.Module
}

type weftEngine struct {
	start    func()
	ready    chan struct{}
	runtime  wazero.Runtime
	compiled wazero.CompiledModule
	err      error
	limit    int64
	cache    string
}

func newWeft(o CatalogOptions, root string) *weftModule {
	if root == "" {
		if dir, err := os.UserCacheDir(); err == nil {
			root = filepath.Join(dir, "truss")
		}
	}
	if root != "" {
		// Give this build a private directory so failed entries can be discarded.
		root = filepath.Join(root, "weft", fmt.Sprintf("%x", sha256.Sum256(weft.Bytes())))
	}
	w := &weftModule{idle: make(chan api.Module, 2)}
	w.engine.Store(newEngine(o.WeftMemory, root))
	return w
}

func newEngine(limit int64, cache string) *weftEngine {
	e := &weftEngine{ready: make(chan struct{}), limit: limit, cache: cache}
	// A cancelled caller can leave without interrupting shared compilation.
	e.start = sync.OnceFunc(func() {
		go func() {
			defer close(e.ready)
			e.err = e.compile()
		}()
	})
	return e
}

func startupError(err *error) {
	if v := recover(); v != nil {
		*err = fmt.Errorf("Weft startup failed: %v", v)
	}
}

// wazero checks the machine code but not the entire entry header. Check
// every entry in this build's private cache before wazero reads any of it.
func cacheDigests(root string, write bool) error {
	return filepath.WalkDir(root, func(path string, d os.DirEntry, err error) error {
		if err != nil || d.IsDir() || strings.HasSuffix(path, ".sha256") {
			return err
		}
		sidecar := path + ".sha256"
		expected, err := os.ReadFile(sidecar)
		if write && err == nil {
			return nil
		}
		raw, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		digest := sha256.Sum256(raw)
		if write {
			return os.WriteFile(sidecar, digest[:], 0600)
		}
		if !bytes.Equal(expected, digest[:]) {
			if err := os.Remove(path); err != nil {
				return err
			}
			if err := os.Remove(sidecar); err != nil && !os.IsNotExist(err) {
				return err
			}
		}
		return nil
	})
}

func (e *weftEngine) compile() (err error) {
	defer startupError(&err)
	limit := e.limit
	if limit == 0 {
		limit = 512 << 20
	}
	if limit < 1<<16 || limit > 1<<32 {
		return errors.New("invalid Weft memory limit")
	}
	config := wazero.NewRuntimeConfig().WithCloseOnContextDone(true).WithMemoryLimitPages(uint32(limit >> 16))
	if e.cache != "" {
		cache, err := wazero.NewCompilationCacheWithDir(e.cache)
		if err != nil {
			return err
		}
		if err := cacheDigests(e.cache, false); err != nil {
			return err
		}
		config = config.WithCompilationCache(cache)
	}
	ctx := context.Background()
	e.runtime = wazero.NewRuntimeWithConfig(ctx, config)
	e.compiled, err = e.runtime.CompileModule(ctx, weft.Bytes())
	if err == nil && e.cache != "" {
		err = cacheDigests(e.cache, true)
	}
	return err
}

func (e *weftEngine) instantiate(ctx context.Context) (instance api.Module, err error) {
	defer startupError(&err)
	e.start()
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-e.ready:
		if e.err != nil {
			return nil, e.err
		}
	}
	instance, err = e.runtime.InstantiateModule(ctx, e.compiled, wazero.NewModuleConfig().WithName(""))
	if err != nil {
		return nil, err
	}
	result, err := instance.ExportedFunction("weft_truss_host_protocol").Call(ctx)
	if err == nil {
		var version []byte
		version, err = readText(instance.Memory(), uint32(result[0]))
		if err == nil && string(version) != Protocol {
			err = fmt.Errorf("expected Weft protocol %s, got %q", Protocol, version)
		}
	}
	if err != nil {
		instance.Close(context.Background())
		return nil, err
	}
	return instance, nil
}

func (w *weftModule) take(ctx context.Context) (api.Module, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	select {
	case instance := <-w.idle:
		return instance, nil
	default:
	}
	e := w.engine.Load()
	instance, err := e.instantiate(ctx)
	if err == nil || ctx.Err() != nil || e.cache == "" {
		return instance, err
	}
	// Concurrent failures share a single retry, entirely independent of disk.
	if w.engine.CompareAndSwap(e, newEngine(e.limit, "")) {
		_ = os.RemoveAll(e.cache)
	}
	return w.engine.Load().instantiate(ctx)
}

type weftResponse struct {
	Outcome
	State   json.RawMessage   `json:"state"`
	Items   []json.RawMessage `json:"items"`
	Program json.RawMessage   `json:"program"`
}

func (w *weftModule) call(ctx context.Context, name string, input []byte) weftResponse {
	var response weftResponse
	instance, err := w.take(ctx)
	if err == nil {
		var output []byte
		output, err = callInstance(ctx, instance, name, input)
		if err == nil {
			err = json.Unmarshal(output, &response)
		}
		// Size wraps to zero at the WebAssembly maximum of 4 GiB.
		size := instance.Memory().Size()
		success := response.State != nil || response.Program != nil || response.Outcome.Outcome == "ok"
		if err == nil && ctx.Err() == nil && success && size > 0 && size <= 32<<20 {
			select {
			case w.idle <- instance:
				return response
			default:
			}
		}
		_ = instance.Close(context.Background())
	}
	switch ctx.Err() {
	case context.Canceled:
		return weftResponse{Outcome: Outcome{Outcome: "error", Class: "cancelled"}}
	case context.DeadlineExceeded:
		return weftResponse{Outcome: Outcome{Outcome: "error", Class: "deadline"}}
	}
	if err != nil {
		return weftResponse{Outcome: obligationError("Weft binding failed: " + err.Error())}
	}
	return response
}

var errWeftMemory = errors.New("weft wasm memory access out of range")

func callInstance(ctx context.Context, instance api.Module, name string, input []byte) ([]byte, error) {
	memory := instance.Memory()
	text := func(value []byte) (pointer, size uint64, err error) {
		size = uint64(len(value)) + 1
		if size > 1<<31-1 {
			return 0, 0, errors.New("Weft input exceeds 2147483646 bytes")
		}
		if bytes.IndexByte(value, 0) >= 0 {
			return 0, 0, errors.New("Weft input contains a NUL byte")
		}
		result, err := instance.ExportedFunction("weft_alloc").Call(ctx, size)
		if err != nil {
			return 0, 0, err
		}
		ptr := uint32(result[0])
		if ptr == 0 || !memory.Write(ptr, value) || !memory.WriteByte(ptr+uint32(len(value)), 0) {
			return 0, 0, errWeftMemory
		}
		return result[0], size, nil
	}
	namePointer, nameSize, err := text([]byte(name))
	if err != nil {
		return nil, err
	}
	inputPointer, inputSize, err := text(input)
	if err != nil {
		return nil, err
	}
	result, err := instance.ExportedFunction("weft_call").Call(ctx, namePointer, inputPointer)
	if err != nil {
		return nil, err
	}
	output, err := readText(memory, uint32(result[0]))
	if err != nil {
		return nil, err
	}
	if _, err := instance.ExportedFunction("weft_free").Call(ctx, result[0]); err != nil {
		return nil, err
	}
	for _, block := range [][2]uint64{{namePointer, nameSize}, {inputPointer, inputSize}} {
		if _, err := instance.ExportedFunction("weft_dealloc").Call(ctx, block[0], block[1]); err != nil {
			return nil, err
		}
	}
	return output, nil
}

// readText copies a NUL-terminated string out of the instance.
func readText(memory api.Memory, pointer uint32) ([]byte, error) {
	if pointer == 0 || pointer >= memory.Size() {
		return nil, errWeftMemory
	}
	raw, ok := memory.Read(pointer, memory.Size()-pointer)
	if !ok {
		return nil, errWeftMemory
	}
	end := bytes.IndexByte(raw, 0)
	if end < 0 {
		return nil, errWeftMemory
	}
	return bytes.Clone(raw[:end]), nil
}
