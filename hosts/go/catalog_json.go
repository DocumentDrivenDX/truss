// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

import (
	"bytes"
	"encoding/json"
	"strings"
	"unicode/utf8"
)

// encoding/json otherwise accepts duplicate members and replaces malformed
// Unicode. Keep number tokens exact in source documents and owner evidence.
func catalogObject(raw []byte, members, nodes int) object {
	if !utf8.Valid(raw) || !json.Valid(raw) {
		return nil
	}
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	var read func(int) (any, bool)
	read = func(depth int) (any, bool) {
		nodes--
		if depth > 128 || nodes < 0 {
			return nil, false
		}
		start := d.InputOffset()
		token, err := d.Token()
		if err != nil {
			return nil, false
		}
		switch token {
		case json.Delim('{'):
			m := object{}
			for d.More() {
				key, ok := read(depth + 1)
				k, isString := key.(string)
				if _, exists := m[k]; !ok || !isString || exists || len(m) >= members {
					return nil, false
				}
				child, ok := read(depth + 1)
				if !ok {
					return nil, false
				}
				m[k] = child
			}
			_, err = d.Token()
			return m, err == nil
		case json.Delim('['):
			a := []any{}
			for d.More() {
				child, ok := read(depth + 1)
				if !ok || len(a) >= members {
					return nil, false
				}
				a = append(a, child)
			}
			_, err = d.Token()
			return a, err == nil
		}
		if s, ok := token.(string); ok && strings.ContainsRune(s, utf8.RuneError) {
			// An unmatched surrogate escape also decodes to U+FFFD.
			encoded := bytes.ReplaceAll(raw[start:d.InputOffset()], []byte(`\\`), nil)
			legitimate := bytes.Count(encoded, []byte("�")) + bytes.Count(bytes.ToLower(encoded), []byte(`\ufffd`))
			if strings.Count(s, "�") != legitimate {
				return nil, false
			}
		}
		if n, ok := token.(json.Number); ok && len(n) > 512 {
			return nil, false
		}
		return token, true
	}
	value, ok := read(0)
	if !ok {
		return nil
	}
	m, _ := value.(object)
	return m
}
