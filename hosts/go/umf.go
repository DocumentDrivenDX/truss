// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

// Go wazero binding for the UMF prepared record-value evaluator guest
// (G1a ABI, envelope profile umf.prepared-abi/1). The binding wraps exactly
// one caller-supplied artifact whose SHA-256 pin may be asserted up front; it
// owns neither release embedding nor operation driving (those belong to G2).
//
// Memory protocol. The guest exports no allocator and retains nothing across
// calls, so this host places every input span and the output span directly in
// guest linear memory and grows memory itself when a reservation does not fit.
// Each call lays its buffers out at least one input-total plus one guard page
// above both the previously used top and the currently mapped size, which
// keeps the guest's copy phase (the ABI copies every input span before doing
// any other allocation) from ever overlapping input the guest has not copied
// yet, and keeps intermediate guest-heap traffic from reaching the output span
// the guest writes last. A trapped call poisons its instance, which is
// discarded and never recycled, per the ABI panic contract.
//
// Lifetime. One UMFPrepared is one caller scope: a single guest instance
// owning one prepared handle until Close. Guests are single-threaded by
// design; methods serialize on a mutex so concurrent Close resolves cleanly.
// Very long-lived scopes should be recycled (Close and re-Prepare) by their
// driver so the guest heap high-water mark cannot creep toward reserved host
// space; reservations here stay monotonically above mapped memory, which
// bounds that risk per call.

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

	// umfMaxSpan mirrors the guest MAX_SPAN_BYTES bound on individual spans.
	umfMaxSpan = 32 << 20
	// umfGuard separates host buffers from guest heap growth by one page.
	umfGuard = 1 << 16
	// umfSmallCap covers the revisions response and prepare receipts, which
	// are tiny fixed-shape envelopes.
	umfSmallCap = 8 << 10
	// umfDefaultOutCap defaults the evaluate/encode-key output capacity.
	umfDefaultOutCap = 1 << 20
)

// ABI status codes returned by every guest export.
const (
	umfStatusOK             = 0
	umfStatusBadArgument    = 1
	umfStatusDigestMismatch = 2
	umfStatusOutOfSpace     = 3
	umfStatusEngineError    = 4
	umfStatusInvalidHandle  = 5
)

var (
	errUMFMemory = errors.New("umf wasm memory access out of range")
	errUMFClosed = errors.New("umf prepared scope is closed")
	// ErrUMFPin reports an artifact whose SHA-256 differs from its pin.
	ErrUMFPin = errors.New("umf wasm artifact does not match its SHA-256 pin")
)

// UMFOptions controls one prepared-evaluator host.
type UMFOptions struct {
	// Memory limits linear memory per instance in bytes. Zero selects 512 MiB.
	// Other limits must be between 64 MiB and 4 GiB inclusive.
	Memory int64
	// OutCapacity sizes the output span handed to evaluate and encode-key
	// calls. Zero selects 1 MiB; larger values must not exceed 32 MiB.
	OutCapacity int64
}

// UMFReceipt is the prepare receipt delivered inside the guest's OK envelope.
type UMFReceipt struct {
	Handle          uint64 `json:"handle"`
	SourceDigest    string `json:"sourceDigest"`
	ResourcesDigest string `json:"resourcesDigest"`
	SourceFormat    string `json:"sourceFormat"`
	KeyTupleProfile string `json:"keyTupleProfile"`
}

// UMFPrepareInput carries one digest-pinned prepare request. Digests are hex
// SHA-256 in either case; an empty digest is computed from the supplied bytes,
// while a wrong digest is refused by the guest with DIGEST_MISMATCH exactly as
// the ABI defines it.
type UMFPrepareInput struct {
	Source          []byte // UMF core document JSON text
	SourceDigest    string // hex SHA-256 of Source; computed when empty
	Resources       []byte // five-resource object JSON text
	ResourcesDigest string // hex SHA-256 of Resources; computed when empty
}

// UMFError reports a named guest refusal. Status is the raw ABI status code;
// Code, Path and Message carry the guest's named error envelope when one was
// delivered, and are empty when the guest wrote nothing readable.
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

// umfEnvelope is the shared shape of every guest response envelope: OK
// responses carry Result, refusals carry the named Code/Path/Message triple.
type umfEnvelope struct {
	Profile string          `json:"profile"`
	Status  string          `json:"status"`
	Result  json.RawMessage `json:"result"`
	Code    string          `json:"code"`
	Path    string          `json:"path"`
	Message string          `json:"message"`
}

// umfOutcome maps a transport status plus output span onto either the decoded
// OK envelope or a named *UMFError. Only OUT_OF_SPACE can leave the span
// untouched, so every other status reads whatever the guest wrote; a stale or
// foreign envelope degrades to a bare status error rather than lying.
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

// UMFHost compiles one pinned artifact once and hands out prepared instances.
type UMFHost struct {
	wasm   []byte
	digest string
	idle   chan api.Module
	engine atomic.Pointer[umfEngine]
	limit  int64
	cap    int64
}

// NewUMFHost pins one artifact. When pin is non-empty it must equal the
// artifact's SHA-256 hex digest (either case); compilation stays lazy until
// the first Prepared call.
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
		idle:   make(chan api.Module, 2),
		limit:  o.Memory,
		cap:    capacity,
	}
	h.engine.Store(newUMFEngine(h.limit, h.wasm))
	return h, nil
}

// Digest reports the pinned artifact's SHA-256 hex digest.
func (h *UMFHost) Digest() string { return h.digest }

// Prepared prepares one caller scope from digest-pinned inputs. The instance
// is gated on the exact ABI revision contract before any handle exists, so an
// incompatible artifact fails closed here.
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
		arena:    &umfArena{memory: instance.Memory()},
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

func (h *UMFHost) take(ctx context.Context) (api.Module, error) {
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

func (h *UMFHost) recycle(instance api.Module) {
	select {
	case h.idle <- instance:
	default:
		_ = instance.Close(context.Background())
	}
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
	// A cancelled caller can leave without interrupting shared compilation.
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
	if limit < 1<<16 || limit > 1<<32 {
		return errors.New("invalid UMF memory limit")
	}
	config := wazero.NewRuntimeConfig().WithCloseOnContextDone(true).WithMemoryLimitPages(uint32(limit >> 16))
	ctx := context.Background()
	e.runtime = wazero.NewRuntimeWithConfig(ctx, config)
	e.compiled, err = e.runtime.CompileModule(ctx, e.wasm)
	return err
}

// instantiate gates a fresh instance on the exact ABI revision contract so an
// incompatible artifact fails closed before any handle exists.
func (e *umfEngine) instantiate(ctx context.Context) (instance api.Module, err error) {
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
	instance, err = e.runtime.InstantiateModule(ctx, e.compiled, wazero.NewModuleConfig().WithName(""))
	if err != nil {
		_ = instance.Close(context.Background())
		return nil, err
	}
	arena := &umfArena{memory: instance.Memory()}
	_, out, gerr := arena.layout(nil, umfSmallCap)
	var results []uint64
	if gerr == nil {
		results, gerr = umfCallExport(ctx, instance, "umf_prepared_revisions", []uint64{uint64(out), umfSmallCap})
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
		_ = instance.Close(context.Background())
		return nil, gerr
	}
	return instance, nil
}

// UMFPrepared is one prepared caller scope bound to one guest instance and
// one prepared handle until Close.
type UMFPrepared struct {
	host     *UMFHost
	instance api.Module
	arena    *umfArena
	handle   uint64
	receipt  UMFReceipt
	outCap   uint32
	mu       sync.Mutex
	closed   bool
	dead     bool
}

// Receipt reports the prepare receipt of this scope.
func (p *UMFPrepared) Receipt() UMFReceipt {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.receipt
}

// Evaluate admits one identity/values pair through the prepared record-values
// evaluator and returns the OK envelope's result member verbatim.
func (p *UMFPrepared) Evaluate(ctx context.Context, identity, values []byte) (json.RawMessage, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.closed {
		return nil, errUMFClosed
	}
	if p.dead {
		return nil, errors.New("umf prepared instance trapped and was discarded")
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

// EncodeKey encodes one identity/values pair through the prepared key-tuple
// encoder and returns the exact hex string of the v1 encoded key-tuple bytes.
func (p *UMFPrepared) EncodeKey(ctx context.Context, identity, values []byte) (string, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.closed {
		return "", errUMFClosed
	}
	if p.dead {
		return "", errors.New("umf prepared instance trapped and was discarded")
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

// Close drops the prepared handle and releases the instance back to the host
// pool when the instance is still healthy. Close is idempotent and never
// fails; a trapped or cancelled instance is simply discarded.
func (p *UMFPrepared) Close() error {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.closed {
		return nil
	}
	p.closed = true
	if !p.dead && p.handle != 0 {
		results, err := umfCallExport(context.Background(), p.instance, "umf_prepared_drop", []uint64{p.handle})
		if err == nil && len(results) == 1 && int(int32(results[0])) == umfStatusOK {
			p.host.recycle(p.instance)
			return nil
		}
	}
	p.closeInstanceLocked()
	return nil
}

// discard drops a scope whose prepare never completed; the instance cannot
// carry a handle and is closed without recycling.
func (p *UMFPrepared) discard() {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.closeInstanceLocked()
}

func (p *UMFPrepared) closeInstanceLocked() {
	_ = p.instance.Close(context.Background())
}

// poisonLocked marks a trapped instance unusable; it is never recycled.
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

// exportLocked places every input span plus one output span, invokes one
// handle-taking export, and reads the output span back.
func (p *UMFPrepared) exportLocked(ctx context.Context, name string, head []uint64, ins [][]byte, outCap uint32) (umfCallResult, error) {
	ptrs, out, err := p.arena.layout(ins, outCap)
	if err != nil {
		// Refusals before any write leave the instance healthy; a failed
		// memory write mid-layout poisons it like a trap would.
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
	results, cerr := umfCallExport(ctx, p.instance, name, args)
	if cerr != nil {
		p.poisonLocked()
		if ctx.Err() != nil {
			return umfCallResult{}, ctx.Err()
		}
		return umfCallResult{}, fmt.Errorf("umf prepared evaluator trapped: %w", cerr)
	}
	buffer, rerr := p.arena.read(out, outCap)
	if rerr != nil {
		p.poisonLocked()
		return umfCallResult{}, rerr
	}
	return umfCallResult{status: int(int32(results[0])), buffer: buffer}, nil
}

// prepare places the four pinned input spans plus one small output span and
// commits the returned handle only once the guest delivered its receipt.
func (p *UMFPrepared) prepare(ctx context.Context, source []byte, sourceDigest string, resources []byte, resourcesDigest string) (UMFReceipt, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	ins := [][]byte{source, []byte(sourceDigest), resources, []byte(resourcesDigest)}
	ptrs, out, err := p.arena.layout(ins, umfSmallCap)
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
	results, cerr := umfCallExport(ctx, p.instance, "umf_prepared_prepare", args)
	if cerr != nil {
		p.poisonLocked()
		if ctx.Err() != nil {
			return UMFReceipt{}, ctx.Err()
		}
		return UMFReceipt{}, fmt.Errorf("umf prepared evaluator trapped: %w", cerr)
	}
	buffer, rerr := p.arena.read(out, umfSmallCap)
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

// umfArena places host buffers monotonically above mapped guest memory. The
// guest never exports an allocator and only ever writes memory it allocated
// itself, so staying above the mapped top with a guard page keeps calls from
// interleaving with guest heap traffic. Size() wraps to zero at the WebAssembly
// maximum of 65536 pages; treat that as the hard limit.
type umfArena struct {
	memory api.Memory
	top    uint32
}

func (a *umfArena) layout(ins [][]byte, outCap uint32) ([]uint32, uint32, error) {
	total := 0
	for _, span := range ins {
		if len(span) > umfMaxSpan {
			return nil, 0, fmt.Errorf("umf input span exceeds the %d-byte bound", umfMaxSpan)
		}
		total += len(span)
	}
	size := uint64(a.memory.Size())
	if size == 0 {
		return nil, 0, errors.New("umf wasm memory limit reached")
	}
	base := size
	if uint64(a.top) > base {
		base = uint64(a.top)
	}
	start := base + uint64(total) + umfGuard
	end := start + uint64(total) + uint64(outCap)
	// Round the reservation up to a page so later bases stay aligned.
	end = (end + 65535) &^ 65535
	if end > 1<<32 || end > uint64(65536)*65536 {
		return nil, 0, errors.New("umf wasm memory limit reached")
	}
	if end > size {
		pages := uint32((end - size + 65535) / 65536)
		if _, ok := a.memory.Grow(pages); !ok {
			return nil, 0, errors.New("umf wasm memory limit reached")
		}
	}
	ptrs := make([]uint32, 0, len(ins))
	offset := uint32(start)
	for _, span := range ins {
		if !a.memory.Write(offset, span) {
			return nil, 0, errUMFMemory
		}
		ptrs = append(ptrs, offset)
		offset += uint32(len(span))
	}
	a.top = uint32(end)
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
