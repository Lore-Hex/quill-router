package store

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

// strictFields reads the fields of one stored JSON object under record's
// strict rules. It keeps the first thing found wrong in err, after which every
// read returns a zero value, so a caller reads all it needs and checks err once.
type strictFields struct {
	raw map[string]json.RawMessage
	err error
}

// readStrict decodes body, one JSON object. A key that differs from a known one
// only in case is refused: encoding/json would take it for that field. The
// opaque keys' values are only checked to be JSON.
func readStrict(body []byte, known []string, opaque ...string) *strictFields {
	f := &strictFields{}
	f.raw, f.err = record.ScanStrictObject(body, opaque...)
	for key := range f.raw {
		for _, k := range known {
			f.require(key == k || !strings.EqualFold(key, k), "field %q has the wrong case", key)
		}
	}
	return f
}

// noNulls refuses a null in any of the keys, which encoding/json would take
// for an absent field.
func (f *strictFields) noNulls(keys []string) {
	for _, k := range keys {
		f.require(string(f.raw[k]) != "null", "field %q is null", k)
	}
}

func (f *strictFields) require(ok bool, format string, args ...any) {
	if !ok && f.err == nil {
		f.err = fmt.Errorf(format, args...)
	}
}

// has reports whether any of the keys is present.
func (f *strictFields) has(keys ...string) bool {
	for _, k := range keys {
		if _, ok := f.raw[k]; ok {
			return true
		}
	}
	return false
}

// field decodes a field that must be present.
func field[R ~[]byte, T any](f *strictFields, key string, decode func(R) (T, error)) T {
	var v T
	raw, ok := f.raw[key]
	f.require(ok, "missing %q", key)
	if f.err != nil {
		return v
	}
	v, err := decode(R(raw))
	f.require(err == nil, "%s: %w", key, err)
	return v
}

func (f *strictFields) num(key string) int64   { return field(f, key, record.ParseStrictUint63) }
func (f *strictFields) text(key string) string { return field(f, key, record.DecodeStrictString) }

func (f *strictFields) bytes(key string) []byte {
	return field(f, key, func(raw json.RawMessage) ([]byte, error) {
		s, err := record.DecodeStrictString(raw)
		if err != nil {
			return nil, err
		}
		return base64.StdEncoding.DecodeString(s)
	})
}

func (f *strictFields) time(key string) time.Time {
	return field(f, key, func(raw json.RawMessage) (t time.Time, err error) {
		s, err := record.DecodeStrictString(raw)
		if err == nil {
			err = t.UnmarshalText([]byte(s))
		}
		if err == nil && t.IsZero() {
			err = errors.New("zero timestamp")
		}
		return t, err
	})
}

// bound is the most a reap may charge: its ceiling, which must be past the
// estimate, when it carries one, else the estimate.
func (f *strictFields) bound(estimate int64) int64 {
	if !f.has("ceil") {
		return estimate
	}
	ceiling := f.num("ceil")
	f.require(ceiling > estimate, "ceil is not past est")
	return ceiling
}

// snapshot reads the owner sequence of the heartbeat a reap charged at, 0 when
// it names none, and that heartbeat's counts and endpoint, which come together
// or not at all.
func (f *strictFields) snapshot(charge int64) (int64, *record.ReapSnapshot) {
	var seq int64
	if f.has("snap") {
		seq = f.num("snap")
		f.require(seq > 0, "snap is an explicit zero")
	}
	f.require(f.has("counts") == f.has("endpoint"), "counts and endpoint are not paired")
	if !f.has("counts") {
		return seq, nil
	}
	return seq, &record.ReapSnapshot{Counts: field(f, "counts", record.DecodeCounts),
		Endpoint: field(f, "endpoint", record.DecodeStrictEndpoint), Charge: charge}
}
