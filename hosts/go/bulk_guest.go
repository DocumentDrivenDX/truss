// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"

	"github.com/tetratelabs/wazero"
)

const (
	loaderProfile       = "truss.loader-abi/1"
	loaderGuest         = "truss-bulk-loader"
	loaderResourceCount = 5
	loaderDefaultOutCap = 4 << 20
	loaderOutOfSpace    = "LOADER_OUT_OF_SPACE"
)

type BulkRevisions struct {
	Guest           string   `json:"guest"`
	GuestVersion    string   `json:"guestVersion"`
	AbiProfile      string   `json:"abiProfile"`
	Convention      string   `json:"convention"`
	UmfRev          string   `json:"umfRev"`
	ResourceDigests []string `json:"resourceDigests"`
	EngineResources []string `json:"engineResources"`
}

type BulkSegment struct {
	Table string `json:"table"`
	Chunk string `json:"chunk"`
}

type BulkBatchReport struct {
	Rows                int64            `json:"rows"`
	IDHighWater         int64            `json:"id_high_water"`
	KeyStorageHighWater int64            `json:"key_storage_high_water"`
	Tables              map[string]int64 `json:"tables"`
}

func composeBulkReports(reports []BulkBatchReport) BulkBatchReport {
	whole := BulkBatchReport{Tables: map[string]int64{}}
	for _, report := range reports {
		whole.Rows += report.Rows
		if report.IDHighWater > whole.IDHighWater {
			whole.IDHighWater = report.IDHighWater
		}
		if report.KeyStorageHighWater > whole.KeyStorageHighWater {
			whole.KeyStorageHighWater = report.KeyStorageHighWater
		}
		for table, rows := range report.Tables {
			whole.Tables[table] += rows
		}
	}
	return whole
}

type BulkLoaderHost struct {
	wasm   []byte
	digest string
	engine *umfEngine
	cap    int64
}

func NewBulkLoaderHost(wasm []byte, pin string, o UMFOptions) (*BulkLoaderHost, error) {
	if len(wasm) == 0 {
		return nil, errors.New("bulk loader wasm artifact is empty")
	}
	digest := umfHexSHA256(wasm)
	if pin != "" && !strings.EqualFold(pin, digest) {
		return nil, fmt.Errorf("%w: expected %s, artifact digest is %s", ErrUMFPin, strings.ToLower(pin), digest)
	}
	capacity := o.OutCapacity
	if capacity == 0 {
		capacity = loaderDefaultOutCap
	}
	if capacity < 0 || capacity > umfMaxSpan {
		return nil, errors.New("invalid bulk loader output capacity")
	}
	artifact := append([]byte(nil), wasm...)
	h := &BulkLoaderHost{wasm: artifact, digest: digest, cap: capacity}
	h.engine = newUMFEngine(o.Memory, artifact)
	return h, nil
}

func (h *BulkLoaderHost) Digest() string { return h.digest }

func (h *BulkLoaderHost) Revisions(ctx context.Context) (*BulkRevisions, error) {
	instance, revisions, err := h.instantiate(ctx)
	if err != nil {
		return nil, err
	}
	_ = instance.module.Close(context.Background())
	return revisions, nil
}

func (h *BulkLoaderHost) instantiate(ctx context.Context) (_ *umfInstance, _ *BulkRevisions, err error) {
	defer umfStartupError(&err)
	e := h.engine
	e.start()
	select {
	case <-ctx.Done():
		return nil, nil, ctx.Err()
	case <-e.ready:
		if e.err != nil {
			return nil, nil, e.err
		}
	}
	module, ierr := e.runtime.InstantiateModule(ctx, e.compiled, wazero.NewModuleConfig().WithName(""))
	if ierr != nil {
		if module != nil {
			_ = module.Close(context.Background())
		}
		return nil, nil, ierr
	}
	instance := &umfInstance{module: module, arena: umfArena{memory: module.Memory()}}
	_, out, gerr := instance.arena.layout(nil, umfSmallCap)
	var results []uint64
	var revisions BulkRevisions
	if gerr == nil {
		results, gerr = umfCallExport(ctx, module, "loader_guest_revisions", []uint64{uint64(out), umfSmallCap})
	}
	if gerr == nil {
		var buffer []byte
		buffer, gerr = instance.arena.read(out, umfSmallCap)
		if gerr != nil {
			_ = module.Close(context.Background())
			return nil, nil, gerr
		}
		var envelope *umfEnvelope
		var uerr error
		envelope, uerr = bulkOutcome(int(int32(results[0])), buffer)
		if uerr != nil {
			gerr = uerr
		} else {
			if uerr = json.Unmarshal(envelope.Result, &revisions); uerr != nil {
				gerr = fmt.Errorf("bulk loader revisions envelope is not decodable: %w", uerr)
			} else if revisions.Guest != loaderGuest || revisions.AbiProfile != loaderProfile ||
				revisions.Convention != umfProfile || len(revisions.ResourceDigests) != loaderResourceCount ||
				revisions.UmfRev == "" {
				gerr = fmt.Errorf("bulk loader guest revisions incompatible: guest %q profile %q convention %q umf rev %q",
					revisions.Guest, revisions.AbiProfile, revisions.Convention, revisions.UmfRev)
			}
		}
	}
	if gerr != nil {
		_ = module.Close(context.Background())
		return nil, nil, gerr
	}
	return instance, &revisions, nil
}

type BulkLoaderRun struct {
	instance *umfInstance
	handle   uint64
	outCap   uint32
	mu       sync.Mutex
	closed   bool
}

func (h *BulkLoaderHost) Open(ctx context.Context, contextText, resourcesText, sourcesText []byte) (*BulkLoaderRun, error) {
	instance, _, err := h.instantiate(ctx)
	if err != nil {
		return nil, err
	}
	run := &BulkLoaderRun{instance: instance, outCap: uint32(h.cap)}
	ins := [][]byte{contextText, resourcesText, sourcesText}
	ptrs, out, lerr := instance.arena.layout(ins, umfSmallCap)
	if lerr != nil {
		run.discard()
		return nil, lerr
	}
	args := make([]uint64, 0, 8)
	for i, span := range ins {
		args = append(args, uint64(ptrs[i]), uint64(len(span)))
	}
	args = append(args, uint64(out), umfSmallCap)
	results, cerr := umfCallExport(ctx, instance.module, "loader_guest_open", args)
	if cerr != nil {
		run.discard()
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, fmt.Errorf("bulk loader trapped while opening: %w", cerr)
	}
	buffer, rerr := instance.arena.read(out, umfSmallCap)
	if rerr != nil {
		run.discard()
		return nil, rerr
	}
	envelope, uerr := bulkOutcome(int(int32(results[0])), buffer)
	if uerr != nil {
		run.discard()
		return nil, uerr
	}
	var opened struct {
		Handle uint64 `json:"handle"`
	}
	if uerr = json.Unmarshal(envelope.Result, &opened); uerr != nil {
		run.discard()
		return nil, fmt.Errorf("bulk loader open receipt is not decodable: %w", uerr)
	}
	if opened.Handle == 0 {
		run.discard()
		return nil, errors.New("bulk loader open receipt carries no valid handle")
	}
	run.handle = opened.Handle
	return run, nil
}

func (r *BulkLoaderRun) Batch(ctx context.Context, xid string, records []byte) ([]BulkSegment, BulkBatchReport, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.closed {
		return nil, BulkBatchReport{}, errUMFClosed
	}
	ins := [][]byte{[]byte(xid), records}
	ptrs, out, lerr := r.instance.arena.layout(ins, r.outCap)
	if lerr != nil {
		if errors.Is(lerr, errUMFMemory) {
			r.discard()
		}
		return nil, BulkBatchReport{}, lerr
	}
	args := make([]uint64, 0, 6)
	args = append(args, r.handle)
	for i, span := range ins {
		args = append(args, uint64(ptrs[i]), uint64(len(span)))
	}
	args = append(args, uint64(out), uint64(r.outCap))
	results, cerr := umfCallExport(ctx, r.instance.module, "loader_guest_batch", args)
	if cerr != nil {
		r.discard()
		if ctx.Err() != nil {
			return nil, BulkBatchReport{}, ctx.Err()
		}
		return nil, BulkBatchReport{}, fmt.Errorf("bulk loader trapped while batching: %w", cerr)
	}
	buffer, rerr := r.instance.arena.read(out, r.outCap)
	if rerr != nil {
		r.discard()
		return nil, BulkBatchReport{}, rerr
	}
	envelope, uerr := bulkOutcome(int(int32(results[0])), buffer)
	if uerr != nil {
		return nil, BulkBatchReport{}, uerr
	}
	var payload struct {
		Segments []BulkSegment   `json:"segments"`
		Report   BulkBatchReport `json:"report"`
	}
	if uerr = json.Unmarshal(envelope.Result, &payload); uerr != nil {
		return nil, BulkBatchReport{}, fmt.Errorf("bulk loader batch result is not decodable: %w", uerr)
	}
	return payload.Segments, payload.Report, nil
}

func (r *BulkLoaderRun) Close() error {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.closed {
		return nil
	}
	r.closed = true
	if r.handle != 0 {
		_, _ = umfCallExport(context.Background(), r.instance.module, "loader_guest_close", []uint64{r.handle})
	}
	return r.instance.module.Close(context.Background())
}

func (r *BulkLoaderRun) discard() {
	_ = r.instance.module.Close(context.Background())
	r.closed = true
}

func bulkOutcome(status int, buffer []byte) (*umfEnvelope, error) {
	if status == umfStatusOutOfSpace {
		return nil, &BulkLoadRefusal{Reason: loaderOutOfSpace, Detail: "guest response exceeds the output span"}
	}
	var envelope umfEnvelope
	if err := json.NewDecoder(bytes.NewReader(buffer)).Decode(&envelope); err != nil || envelope.Profile != loaderProfile {
		envelope = umfEnvelope{}
	}
	if status == umfStatusOK {
		if envelope.Status == "ok" {
			return &envelope, nil
		}
		return nil, &UMFError{Status: status}
	}
	return nil, &UMFError{Status: status, Code: envelope.Code, Path: envelope.Path, Message: envelope.Message}
}
