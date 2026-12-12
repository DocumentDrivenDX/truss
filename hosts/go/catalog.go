// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"bytes"
	"crypto/sha256"
	"embed"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"reflect"
	"strings"
	"unicode/utf8"
)

//go:embed all:release
var release embed.FS

// ErrCatalogOutdated means a well-framed bundle targets a different runtime release.
var ErrCatalogOutdated = errors.New("truss: catalog prepared for another release")

// Catalog owns the prepared input and ordered original sources for one release.
type Catalog struct {
	releaseDigest, bundleDigest [sha256.Size]byte
	prepared                    []byte
	documents                   [][]byte
	weft                        *weftModule
}

const catalogFormat = "TRUSS-CATALOG/1\n"

// OpenCatalog checks a CONTRACT-015 bundle without opening a database.
func OpenCatalog(bundle []byte, o CatalogOptions) (*Catalog, error) {
	invalid := func(reason string) (*Catalog, error) {
		return nil, &OutcomeError{Outcome: Outcome{Outcome: "refused", Code: "invalid_input", Message: reason}}
	}
	if !bytes.HasPrefix(bundle, []byte(catalogFormat)) || len(bundle) < len(catalogFormat)+2*sha256.Size+16 {
		return invalid("unknown or truncated catalog header")
	}
	body := bundle[:len(bundle)-sha256.Size]
	digest := sha256.Sum256(body)
	if !bytes.Equal(digest[:], bundle[len(body):]) {
		return invalid("bundle digest mismatch")
	}
	raw := body[len(catalogFormat):]
	target, rest := raw[:sha256.Size], raw[sha256.Size:]
	block := func() []byte {
		if len(rest) < 8 {
			return nil
		}
		n := binary.BigEndian.Uint64(rest)
		rest = rest[8:]
		if n > uint64(len(rest)) {
			return nil
		}
		data := rest[:n]
		rest = rest[n:]
		return data
	}
	prepared := block()
	if prepared == nil || len(rest) < 8 {
		return invalid("truncated prepared input or document count")
	}
	count := binary.BigEndian.Uint64(rest)
	rest = rest[8:]
	if count == 0 || count > 512 || count > uint64(len(rest)/8) {
		return invalid("invalid document count")
	}
	docs := make([][]byte, count)
	for i := range docs {
		doc := block()
		if doc == nil {
			return invalid("truncated document")
		}
		docs[i] = doc
	}
	if len(rest) != 0 {
		return invalid("trailing bytes after documents")
	}
	manifest, err := release.ReadFile("release/_catalog_runtime/manifest.json")
	if err != nil {
		return nil, err
	}
	current := sha256.Sum256(manifest)
	if !bytes.Equal(target, current[:]) {
		return nil, ErrCatalogOutdated
	}
	if o.WeftMemory != 0 && (o.WeftMemory < 64<<20 || o.WeftMemory > 1<<32) {
		return invalid("WeftMemory must be zero or between 64 MiB and 4 GiB")
	}
	if reason := checkPreparation(prepared, docs); reason != "" {
		return invalid(reason)
	}
	for i, doc := range docs {
		docs[i] = bytes.Clone(doc)
	}
	w := defaultWeft
	if o.WeftMemory != 0 {
		w = newWeft(o, "")
	}
	return &Catalog{releaseDigest: current, bundleDigest: digest, prepared: bytes.Clone(prepared), documents: docs, weft: w}, nil
}

type object = map[string]any

func checkPreparation(raw []byte, docs [][]byte) string {
	// Preserve both producer outputs verbatim for catalog.accept.
	raw, prefix := bytes.CutPrefix(raw, []byte(`{"input":`))
	raw, suffix := bytes.CutSuffix(raw, []byte("}"))
	input, evidence, split := bytes.Cut(raw, []byte(`,"reportEvidence":`))
	if !prefix || !suffix || !split || len(input) > 16<<20 || len(evidence) > 8<<20 {
		return "malformed or oversized preparation envelope"
	}
	in := catalogObject(input, 4096, 100000)
	report := catalogObject(evidence, 4096, 1000000)
	if in["interfaceVersion"] != "truss-acceptance-input/0.2.0" || report["interfaceVersion"] != "truss-registration-preparation/2.0" || len(report) != 2 {
		return "invalid acceptance input or evidence version"
	}
	pins, _ := in["documents"].([]any)
	entries, _ := report["documents"].([]any)
	delete(in, "interfaceVersion")
	delete(in, "documents")
	settings, err := release.ReadFile("release/_catalog_runtime/installation.json")
	if err != nil || !reflect.DeepEqual(in, catalogObject(settings, 4096, 100000)["settings"]) {
		return "acceptance settings differ from the release"
	}
	if len(pins) != len(docs) || len(entries) != len(docs) {
		return "document, pin and evidence counts differ"
	}
	seen := map[string]bool{}
	total := 0
	for i, doc := range docs {
		total += len(doc)
		if len(doc) > 4<<20 || total > 16<<20 {
			return "document size limit exceeded"
		}
		pin, _ := pins[i].(object)
		id, _ := pin["documentId"].(string)
		rev, _ := pin["documentRevision"].(string)
		if !pinText(id) || !pinText(rev) || seen[id] {
			return "duplicate document or invalid identity or revision"
		}
		seen[id] = true
		sum := sha256.Sum256(doc)
		hash := hex.EncodeToString(sum[:])
		want := object{
			"documentId": id, "documentRevision": rev,
			"artifact":   object{"identity": id, "sha256": hash},
			"umfProfile": in["validatorProfile"], "ingress": object{"kind": "native"},
		}
		if !reflect.DeepEqual(pin, want) {
			return "document pin or SHA-256 mismatch"
		}
		if !validEvidence(entries[i], id, hash, in["validatorProfile"]) {
			return "invalid document evidence"
		}
		source := catalogObject(doc, 65536, 1000000)
		if source["id"] != id || source["umf"] != "0.10.0" {
			return "invalid document JSON, identity or UMF version"
		}
	}
	return ""
}

func pinText(s string) bool {
	return s != "" && utf8.RuneCountInString(s) <= 4096 && !strings.ContainsRune(s, 0)
}

func validEvidence(value any, id, hash string, validator any) bool {
	entry, _ := value.(object)
	if entry["documentId"] != id || entry["contentSha256"] != hash {
		return false
	}
	if len(entry) == 5 {
		profile, _ := validator.(object)
		ddd := object{"identity": "umf-ddd-document-validation", "version": profile["version"], "sha256": profile["sha256"]}
		if !reflect.DeepEqual(entry["dddProfile"], ddd) || !validValidation(entry["dddValidation"]) {
			return false
		}
	} else if len(entry) != 3 {
		return false
	}
	return validValidation(entry["validation"])
}

func validValidation(value any) bool {
	v, _ := value.(object)
	_, complete := v["complete"].(bool)
	_, diagnostics := v["diagnostics"].([]any)
	return v["valid"] == true && complete && diagnostics
}
