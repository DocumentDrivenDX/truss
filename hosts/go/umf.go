// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"

	"github.com/tetratelabs/wazero"
	"github.com/tetratelabs/wazero/api"
)

const (
	umfProfile         = "umf.prepared-abi/1"
	umfGuest           = "umf-prepared-wasm"
	umfSourceFormat    = "0.10.0"
	umfKeyTupleProfile = "v1"

	umfMaxSpan       = 32 << 20
	umfPageBytes     = 1 << 16
	umfMinMemory     = 47 * umfPageBytes
	umfMaxMemory     = 1 << 32
	umfSmallCap      = 8 << 10
	umfDefaultOutCap = 1 << 20
)

const (
	umfStatusOK             = 0
	umfStatusBadArgument    = 1
	umfStatusDigestMismatch = 2
	umfStatusOutOfSpace     = 3
	umfStatusEngineError    = 4
	umfStatusInvalidHandle  = 5
)

var (
	errUMFMemory      = errors.New("umf wasm memory access out of range")
	errUMFMemoryLimit = fmt.Errorf("umf wasm memory limit reached: %w", errUMFMemory)
	errUMFClosed      = errors.New("umf prepared scope is closed")
	ErrUMFPin         = errors.New("umf wasm artifact does not match its SHA-256 pin")
)

type UMFOptions struct {
	Memory      int64
	OutCapacity int64
}

type UMFReceipt struct {
	Handle          uint64 `json:"handle"`
	SourceDigest    string `json:"sourceDigest"`
	ResourcesDigest string `json:"resourcesDigest"`
	SourceFormat    string `json:"sourceFormat"`
	KeyTupleProfile string `json:"keyTupleProfile"`
}

type UMFPrepareInput struct {
	Source          []byte
	SourceDigest    string
	Resources       []byte
	ResourcesDigest string
}

type UMFError struct {
	Status  int
	Code    string
	Path    string
	Message string
}

func (e *UMFError) Error() string {
	if e.Code == "" {
		return fmt.Sprintf("umf prepared evaluator refused the call (status %d)", e.Status)
	}
	at := ""
	if e.Path != "" {
		at = " at " + e.Path
	}
	return fmt.Sprintf("umf prepared evaluator refused the call (status %d): %s%s: %s", e.Status, e.Code, at, e.Message)
}

type umfEnvelope struct {
	Profile string          `json:"profile"`
	Status  string          `json:"status"`
	Result  json.RawMessage `json:"result"`
	Code    string          `json:"code"`
	Path    string          `json:"path"`
	Message string          `json:"message"`
}

func umfOutcome(status int, buffer []byte) (*umfEnvelope, error) {
	var envelope umfEnvelope
	if status != umfStatusOutOfSpace {
		if err := json.NewDecoder(bytes.NewReader(buffer)).Decode(&envelope); err != nil || envelope.Profile != umfProfile {
			envelope = umfEnvelope{}
		}
	}
	if status == umfStatusOK {
		if envelope.Status == "ok" {
			return &envelope, nil
		}
		return nil, &UMFError{Status: status}
	}
	return nil, &UMFError{Status: status, Code: envelope.Code, Path: envelope.Path, Message: envelope.Message}
}

type UMFHost struct {
	wasm   []byte
	digest string
	idle   chan *umfInstance
	engine atomic.Pointer[umfEngine]
	limit  int64
	cap    int64
}

func NewUMFHost(wasm []byte, pin string, o UMFOptions) (*UMFHost, error) {
	if len(wasm) == 0 {
		return nil, errors.New("umf wasm artifact is empty")
	}
	digest := umfHexSHA256(wasm)
	if pin != "" && !strings.EqualFold(pin, digest) {
		return nil, fmt.Errorf("%w: expected %s, artifact digest is %s", ErrUMFPin, strings.ToLower(pin), digest)
	}
	capacity := o.OutCapacity
	if capacity == 0 {
		capacity = umfDefaultOutCap
	}
	if capacity < 0 || capacity > umfMaxSpan {
		return nil, errors.New("invalid UMF output capacity")
	}
	h := &UMFHost{
		wasm:   append([]byte(nil), wasm...),
		digest: digest,
		idle:   make(chan *umfInstance, 2),
		limit:  o.Memory,
		cap:    capacity,
	}
	h.engine.Store(newUMFEngine(h.limit, h.wasm))
	return h, nil
}

func (h *UMFHost) Digest() string { return h.digest }

func (h *UMFHost) Prepared(ctx context.Context, in UMFPrepareInput) (*UMFPrepared, error) {
	sourceDigest, err := umfDigestOrCompute(in.Source, in.SourceDigest)
	if err != nil {
		return nil, err
	}
	resourcesDigest, err := umfDigestOrCompute(in.Resources, in.ResourcesDigest)
	if err != nil {
		return nil, err
	}
	instance, err := h.take(ctx)
	if err != nil {
		return nil, err
	}
	p := &UMFPrepared{
		host:     h,
		instance: instance,
		outCap:   uint32(h.cap),
	}
	receipt, err := p.prepare(ctx, in.Source, sourceDigest, in.Resources, resourcesDigest)
	if err != nil {
		p.discard()
		return nil, err
	}
	p.receipt = receipt
	return p, nil
}

func (h *UMFHost) take(ctx context.Context) (*umfInstance, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	select {
	case instance := <-h.idle:
		return instance, nil
	default:
	}
	return h.engine.Load().instantiate(ctx)
}

func (h *UMFHost) recycle(instance *umfInstance) {
	select {
	case h.idle <- instance:
	default:
		_ = instance.module.Close(context.Background())
	}
}

type umfInstance struct {
	module api.Module
	arena  umfArena
}

type umfEngine struct {
	wasm     []byte
	start    func()
	ready    chan struct{}
	runtime  wazero.Runtime
	compiled wazero.CompiledModule
	err      error
	limit    int64
}

func newUMFEngine(limit int64, wasm []byte) *umfEngine {
	e := &umfEngine{ready: make(chan struct{}), limit: limit, wasm: wasm}
	e.start = sync.OnceFunc(func() {
		go func() {
			defer close(e.ready)
			e.err = e.compile()
		}()
	})
	return e
}

func (e *umfEngine) compile() (err error) {
	defer umfStartupError(&err)
	limit := e.limit
	if limit == 0 {
		limit = 512 << 20
	}
	if limit < umfMinMemory || limit > umfMaxMemory {
		return fmt.Errorf("invalid UMF memory limit %d bytes: must be between %d bytes (guest minimum) and %d bytes", limit, umfMinMemory, umfMaxMemory)
	}
	config := wazero.NewRuntimeConfig().WithCloseOnContextDone(true).WithMemoryLimitPages(uint32(limit / umfPageBytes))
	ctx := context.Background()
	e.runtime = wazero.NewRuntimeWithConfig(ctx, config)
	e.compiled, err = e.runtime.CompileModule(ctx, e.wasm)
	return err
}

func (e *umfEngine) instantiate(ctx context.Context) (_ *umfInstance, err error) {
	defer umfStartupError(&err)
	e.start()
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-e.ready:
		if e.err != nil {
			return nil, e.err
		}
	}
	module, err := e.runtime.InstantiateModule(ctx, e.compiled, wazero.NewModuleConfig().WithName(""))
	if err != nil {
		if module != nil {
			_ = module.Close(context.Background())
		}
		return nil, err
	}
	instance := &umfInstance{module: module, arena: umfArena{memory: module.Memory()}}
	arena := &instance.arena
	_, out, gerr := arena.layout(nil, umfSmallCap)
	var results []uint64
	if gerr == nil {
		results, gerr = umfCallExport(ctx, module, "umf_prepared_revisions", []uint64{uint64(out), umfSmallCap})
	}
	if gerr == nil {
		var buffer []byte
		buffer, gerr = arena.read(out, umfSmallCap)
		var envelope *umfEnvelope
		var uerr error
		envelope, uerr = umfOutcome(int(int32(results[0])), buffer)
		if uerr != nil {
			gerr = uerr
		} else {
			var revisions struct {
				Guest           string `json:"guest"`
				GuestVersion    string `json:"guestVersion"`
				Profile         string `json:"profile"`
				SourceFormat    string `json:"sourceFormat"`
				KeyTupleProfile string `json:"keyTupleProfile"`
			}
			if uerr = json.Unmarshal(envelope.Result, &revisions); uerr != nil {
				gerr = fmt.Errorf("umf revisions envelope is not decodable: %w", uerr)
			} else if revisions.Guest != umfGuest || revisions.Profile != umfProfile ||
				revisions.SourceFormat != umfSourceFormat || revisions.KeyTupleProfile != umfKeyTupleProfile {
				gerr = fmt.Errorf("umf guest revisions incompatible: guest %q profile %q source format %q key tuple profile %q",
					revisions.Guest, revisions.Profile, revisions.SourceFormat, revisions.KeyTupleProfile)
			}
		}
	}
	if gerr != nil {
		_ = module.Close(context.Background())
		return nil, gerr
	}
	return instance, nil
}

type UMFPrepared struct {
	host     *UMFHost
	instance *umfInstance
	handle   uint64
	receipt  UMFReceipt
	outCap   uint32
	mu       sync.Mutex
	closed   bool
	dead     bool
}

func (p *UMFPrepared) Receipt() UMFReceipt {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.receipt
}

func (p *UMFPrepared) Evaluate(ctx context.Context, identity, values []byte) (json.RawMessage, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.closed {
		return nil, errUMFClosed
	}
	if p.dead {
		return nil, errors.New("umf prepared instance was discarded")
	}
	result, err := p.exportLocked(ctx, "umf_prepared_evaluate", []uint64{p.handle}, [][]byte{identity, values}, p.outCap)
	if err != nil {
		return nil, err
	}
	envelope, uerr := umfOutcome(result.status, result.buffer)
	if uerr != nil {
		return nil, uerr
	}
	return envelope.Result, nil
}

func (p *UMFPrepared) EncodeKey(ctx context.Context, identity, values []byte) (string, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.closed {
		return "", errUMFClosed
	}
	if p.dead {
		return "", errors.New("umf prepared instance was discarded")
	}
	result, err := p.exportLocked(ctx, "umf_prepared_encode_key", []uint64{p.handle}, [][]byte{identity, values}, p.outCap)
	if err != nil {
		return "", err
	}
	envelope, uerr := umfOutcome(result.status, result.buffer)
	if uerr != nil {
		return "", uerr
	}
	var key string
	if uerr = json.Unmarshal(envelope.Result, &key); uerr != nil {
		return "", fmt.Errorf("umf key-tuple result is not a JSON string: %w", uerr)
	}
	return key, nil
}

func (p *UMFPrepared) Close() error {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.closed {
		return nil
	}
	p.closed = true
	if !p.dead && p.handle != 0 {
		results, err := umfCallExport(context.Background(), p.instance.module, "umf_prepared_drop", []uint64{p.handle})
		if err == nil && len(results) == 1 && int(int32(results[0])) == umfStatusOK {
			p.host.recycle(p.instance)
			return nil
		}
	}
	p.closeInstanceLocked()
	return nil
}

func (p *UMFPrepared) discard() {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.closeInstanceLocked()
}

func (p *UMFPrepared) closeInstanceLocked() {
	_ = p.instance.module.Close(context.Background())
}

func (p *UMFPrepared) poisonLocked() {
	if !p.dead {
		p.dead = true
		p.closeInstanceLocked()
	}
}

type umfCallResult struct {
	status int
	buffer []byte
}

func (p *UMFPrepared) exportLocked(ctx context.Context, name string, head []uint64, ins [][]byte, outCap uint32) (umfCallResult, error) {
	ptrs, out, err := p.instance.arena.layout(ins, outCap)
	if err != nil {
		if errors.Is(err, errUMFMemory) {
			p.poisonLocked()
		}
		return umfCallResult{}, err
	}
	args := make([]uint64, 0, len(head)+2*len(ins)+2)
	args = append(args, head...)
	for i, span := range ins {
		args = append(args, uint64(ptrs[i]), uint64(len(span)))
	}
	args = append(args, uint64(out), uint64(outCap))
	results, cerr := umfCallExport(ctx, p.instance.module, name, args)
	if cerr != nil {
		p.poisonLocked()
		if ctx.Err() != nil {
			return umfCallResult{}, ctx.Err()
		}
		return umfCallResult{}, fmt.Errorf("umf prepared evaluator trapped: %w", cerr)
	}
	buffer, rerr := p.instance.arena.read(out, outCap)
	if rerr != nil {
		p.poisonLocked()
		return umfCallResult{}, rerr
	}
	return umfCallResult{status: int(int32(results[0])), buffer: buffer}, nil
}

func (p *UMFPrepared) prepare(ctx context.Context, source []byte, sourceDigest string, resources []byte, resourcesDigest string) (UMFReceipt, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	ins := [][]byte{source, []byte(sourceDigest), resources, []byte(resourcesDigest)}
	ptrs, out, err := p.instance.arena.layout(ins, umfSmallCap)
	if err != nil {
		if errors.Is(err, errUMFMemory) {
			p.poisonLocked()
		}
		return UMFReceipt{}, err
	}
	args := make([]uint64, 0, 10)
	for i, span := range ins {
		args = append(args, uint64(ptrs[i]), uint64(len(span)))
	}
	args = append(args, uint64(out), umfSmallCap)
	results, cerr := umfCallExport(ctx, p.instance.module, "umf_prepared_prepare", args)
	if cerr != nil {
		p.poisonLocked()
		if ctx.Err() != nil {
			return UMFReceipt{}, ctx.Err()
		}
		return UMFReceipt{}, fmt.Errorf("umf prepared evaluator trapped: %w", cerr)
	}
	buffer, rerr := p.instance.arena.read(out, umfSmallCap)
	if rerr != nil {
		p.poisonLocked()
		return UMFReceipt{}, rerr
	}
	envelope, uerr := umfOutcome(int(int32(results[0])), buffer)
	if uerr != nil {
		return UMFReceipt{}, uerr
	}
	var receipt UMFReceipt
	if uerr = json.Unmarshal(envelope.Result, &receipt); uerr != nil {
		return UMFReceipt{}, fmt.Errorf("umf prepare receipt is not decodable: %w", uerr)
	}
	if receipt.Handle == 0 {
		return UMFReceipt{}, errors.New("umf prepare receipt carries no valid handle")
	}
	p.handle = receipt.Handle
	return receipt, nil
}

type umfArena struct {
	memory api.Memory
	start  uint64
	end    uint64
}

func (a *umfArena) layout(ins [][]byte, outCap uint32) ([]uint32, uint32, error) {
	required := uint64(outCap)
	for _, span := range ins {
		if len(span) > umfMaxSpan {
			return nil, 0, fmt.Errorf("umf input span exceeds the %d-byte bound", umfMaxSpan)
		}
		required += uint64(len(span))
	}
	if required > a.end-a.start {
		pages, _ := a.memory.Grow(0)
		size := uint64(pages) * umfPageBytes
		start := a.start
		if a.end != size {
			start = size
		}
		end := (start + required + umfPageBytes - 1) &^ (umfPageBytes - 1)
		if end > umfMaxMemory {
			return nil, 0, errUMFMemoryLimit
		}
		if _, ok := a.memory.Grow(uint32((end - size) / umfPageBytes)); !ok {
			return nil, 0, errUMFMemoryLimit
		}
		a.start, a.end = start, end
	}
	ptrs := make([]uint32, 0, len(ins))
	offset := uint32(a.start)
	for _, span := range ins {
		if !a.memory.Write(offset, span) {
			return nil, 0, errUMFMemory
		}
		ptrs = append(ptrs, offset)
		offset += uint32(len(span))
	}
	if outCap > 0 && !a.memory.WriteByte(offset, 0) {
		return nil, 0, errUMFMemory
	}
	return ptrs, offset, nil
}

func (a *umfArena) read(ptr uint32, size uint32) ([]byte, error) {
	raw, ok := a.memory.Read(ptr, size)
	if !ok {
		return nil, errUMFMemory
	}
	return bytes.Clone(raw), nil
}

func umfCallExport(ctx context.Context, instance api.Module, name string, args []uint64) ([]uint64, error) {
	fn := instance.ExportedFunction(name)
	if fn == nil {
		return nil, fmt.Errorf("umf guest does not export %q", name)
	}
	results, err := fn.Call(ctx, args...)
	if err != nil {
		return nil, err
	}
	if len(results) != 1 {
		return nil, fmt.Errorf("umf export %q returned %d results, expected 1", name, len(results))
	}
	return results, nil
}

func umfHexSHA256(raw []byte) string {
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

func umfDigestOrCompute(raw []byte, digest string) (string, error) {
	if digest == "" {
		return umfHexSHA256(raw), nil
	}
	if len(digest) != 64 {
		return "", errors.New("umf digest must be exactly 64 ASCII hex digits")
	}
	if _, err := hex.DecodeString(digest); err != nil {
		return "", fmt.Errorf("umf digest is not hex SHA-256: %q", digest)
	}
	return digest, nil
}

func umfStartupError(err *error) {
	if v := recover(); v != nil {
		*err = fmt.Errorf("UMF startup failed: %v", v)
	}
}
