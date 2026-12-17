// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// umfFlipHex changes the first hex digit so a pin or digest never matches.
func umfFlipHex(digest string) string {
	flip := byte('0')
	if digest[0] == '0' {
		flip = '1'
	}
	return string(flip) + digest[1:]
}

// The prepared evaluator guest is pinned out of tree: point UMF_PREPARED_WASM
// at a umf-prepared-wasm artifact built from a G1a-or-later umf checkout.
// Tests skip when it is unset so CI without the artifact stays green.

func umfTestArtifact(t *testing.T) []byte {
	t.Helper()
	path := os.Getenv("UMF_PREPARED_WASM")
	if path == "" {
		t.Skip("UMF_PREPARED_WASM not set; skipping UMF prepared evaluator tests")
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read %s: %v", path, err)
	}
	if len(raw) == 0 {
		t.Fatalf("%s is empty", path)
	}
	return raw
}

func umfTestResources(t *testing.T) []byte {
	t.Helper()
	dir := filepath.Join("..", "..", "packages", "python", "src", "truss", "_temporal_owner", "resources")
	resources := map[string]json.RawMessage{}
	for _, name := range []string{"coreSchema", "referenceSchema", "packageSchema", "constraints", "domainPolicy"} {
		raw, err := os.ReadFile(filepath.Join(dir, name+".json"))
		if err != nil {
			t.Fatalf("read resource %s: %v", name, err)
		}
		resources[name] = json.RawMessage(raw)
	}
	text, err := json.Marshal(resources)
	if err != nil {
		t.Fatalf("marshal resources: %v", err)
	}
	return text
}

func umfTestSource(t *testing.T) []byte {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("testdata", "docs.umf.json"))
	if err != nil {
		t.Fatalf("read testdata/docs.umf.json: %v", err)
	}
	return raw
}

func TestUMFPreparedFixture(t *testing.T) {
	wasm := umfTestArtifact(t)
	host, err := NewUMFHost(wasm, umfHexSHA256(wasm), UMFOptions{})
	if err != nil {
		t.Fatalf("NewUMFHost: %v", err)
	}
	source := umfTestSource(t)
	resources := umfTestResources(t)
	ctx := context.Background()
	prepared, err := host.Prepared(ctx, UMFPrepareInput{Source: source, Resources: resources})
	if err != nil {
		t.Fatalf("Prepared: %v", err)
	}
	defer prepared.Close()

	receipt := prepared.Receipt()
	if receipt.Handle == 0 {
		t.Fatalf("receipt carries no handle: %+v", receipt)
	}
	if receipt.SourceFormat != umfSourceFormat || receipt.KeyTupleProfile != umfKeyTupleProfile {
		t.Fatalf("unexpected receipt contract: %+v", receipt)
	}
	if receipt.SourceDigest != umfHexSHA256(source) || receipt.ResourcesDigest != umfHexSHA256(resources) {
		t.Fatalf("receipt digests do not match the pinned inputs: %+v", receipt)
	}

	identity := []byte(`{"module":"docs","element":"Document"}`)
	values := []byte(`[{"field":{"module":"docs","element":"Document-project"},"state":"present","value":{"string":"g1b"}},{"field":{"module":"docs","element":"Document-id"},"state":"present","value":{"string":"doc-1"}},{"field":{"module":"docs","element":"Document-title"},"state":"absent"}]`)
	result, err := prepared.Evaluate(ctx, identity, values)
	if err != nil {
		t.Fatalf("Evaluate: %v", err)
	}
	var admitted map[string]json.RawMessage
	if err := json.Unmarshal(result, &admitted); err != nil {
		t.Fatalf("evaluate result is not a JSON object: %v (%s)", err, result)
	}

	keyIdentity := []byte(`{"module":"docs","element":"Document","key":"document-key"}`)
	keyValues := []byte(`[{"string":"g1b"},{"string":"doc-1"}]`)
	key, err := prepared.EncodeKey(ctx, keyIdentity, keyValues)
	if err != nil {
		t.Fatalf("EncodeKey: %v", err)
	}
	if _, errhex := hex.DecodeString(key); errhex != nil || key == "" {
		t.Fatalf("EncodeKey returned non-hex key %q", key)
	}
	again, err := prepared.EncodeKey(ctx, keyIdentity, keyValues)
	if err != nil || again != key {
		t.Fatalf("EncodeKey is not deterministic: %q vs %q (err %v)", key, again, err)
	}
	other, err := prepared.EncodeKey(ctx, keyIdentity, []byte(`[{"string":"g1b"},{"string":"doc-2"}]`))
	if err != nil {
		t.Fatalf("EncodeKey second pair: %v", err)
	}
	if other == key {
		t.Fatal("distinct key fields encoded to the same key-tuple")
	}

	bad, err := prepared.Evaluate(ctx, []byte(`{"module":"docs","element":"Document-nope"}`), values)
	var refused *UMFError
	if !errors.As(err, &refused) || bad != nil {
		t.Fatalf("unknown element was not refused with a named error: %v (%s)", err, bad)
	}
	if refused.Code == "" || refused.Message == "" {
		t.Fatalf("refusal lost its named diagnostics: %+v", refused)
	}
	t.Logf("fixture admission result: %s", result)
	t.Logf("fixture refusal: %v", refused)

	// A wrong caller-supplied digest is refused by the guest itself.
	_, err = host.Prepared(ctx, UMFPrepareInput{Source: source, SourceDigest: umfFlipHex(umfHexSHA256(source)), Resources: resources})
	if !errors.As(err, &refused) || refused.Status != umfStatusDigestMismatch || refused.Code != "PREPARED_ABI_DIGEST" {
		t.Fatalf("wrong digest was not refused with DIGEST_MISMATCH: %v", err)
	}
}

func TestUMFPreparedWrongPin(t *testing.T) {
	wasm := umfTestArtifact(t)
	digest := umfHexSHA256(wasm)
	if _, err := NewUMFHost(wasm, umfFlipHex(digest), UMFOptions{}); !errors.Is(err, ErrUMFPin) {
		t.Fatalf("wrong pin was accepted: %v", err)
	}
	host, err := NewUMFHost(wasm, strings.ToUpper(digest), UMFOptions{})
	if err != nil {
		t.Fatalf("upper-case pin rejected: %v", err)
	}
	if host.Digest() != digest {
		t.Fatalf("Digest reports %q, want %q", host.Digest(), digest)
	}
}

func TestUMFPreparedCloseAndCancel(t *testing.T) {
	wasm := umfTestArtifact(t)
	host, err := NewUMFHost(wasm, "", UMFOptions{})
	if err != nil {
		t.Fatalf("NewUMFHost: %v", err)
	}
	in := UMFPrepareInput{Source: umfTestSource(t), Resources: umfTestResources(t)}

	cancelled, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := host.Prepared(cancelled, in); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled prepare did not report context.Canceled: %v", err)
	}

	ctx := context.Background()
	prepared, err := host.Prepared(ctx, in)
	if err != nil {
		t.Fatalf("Prepared: %v", err)
	}
	cut, cutCancel := context.WithCancel(ctx)
	cutCancel()
	if _, err := prepared.Evaluate(cut, []byte(`{"module":"docs","element":"Document"}`), []byte(`[]`)); err == nil {
		t.Fatal("evaluate through a cancelled context succeeded")
	}
	if err := prepared.Close(); err != nil {
		t.Fatalf("Close: %v", err)
	}
	if err := prepared.Close(); err != nil {
		t.Fatalf("second Close: %v", err)
	}
	if _, err := prepared.Evaluate(ctx, []byte(`{"module":"docs","element":"Document"}`), []byte(`[]`)); !errors.Is(err, errUMFClosed) {
		t.Fatalf("evaluate after Close reported %v, want errUMFClosed", err)
	}
	// A recycled host still serves fresh scopes after a clean Close.
	reused, err := host.Prepared(ctx, in)
	if err != nil {
		t.Fatalf("Prepared after Close: %v", err)
	}
	if err := reused.Close(); err != nil {
		t.Fatalf("reused Close: %v", err)
	}
}
