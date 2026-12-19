package record

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"unicode/utf8"
)

const (
	// MaxEndpoint is the maximum endpoint length in Unicode scalar values,
	// matching the gateway heartbeat schema and STRING(128) storage.
	MaxEndpoint = 128
	// MaxEndpointBytes is the bounded pre-lock UTF-8 byte length for an endpoint.
	MaxEndpointBytes = MaxEndpoint * utf8.UTFMax
	// HoldUsageMagic is the reserved leading byte of a wrapped snapshot_usage
	// cell; no JSON text starts with 0x01.
	HoldUsageMagic byte = 0x01
	// HoldUsageVersion is the current wrapper payload version byte.
	HoldUsageVersion byte = 0x01
	// MaxWrappedUsageBytes is the exact byte length of the largest canonical
	// no-HTML-escape wrapped snapshot_usage cell (2-byte prefix plus 1075-byte
	// holdUsageV1 JSON).
	MaxWrappedUsageBytes = 1077
)

// Counts holds the closed set of six non-negative heartbeat token counts.
// Field order is alphabetical to match sorted compact JSON. No field uses
// omitempty so all-zero counts serialize all six keys and stay distinct from nil.
type Counts struct {
	CacheCreationInputTokens int64 `json:"cache_creation_input_tokens"`
	CacheReadInputTokens     int64 `json:"cache_read_input_tokens"`
	InputTokens              int64 `json:"input_tokens"`
	OutputTokens             int64 `json:"output_tokens"`
	PriceTierInputTokens     int64 `json:"price_tier_input_tokens"`
	ReasoningTokens          int64 `json:"reasoning_tokens"`
}

// Valid reports whether all six token counts are non-negative.
func (c Counts) Valid() bool {
	return c.CacheCreationInputTokens >= 0 &&
		c.CacheReadInputTokens >= 0 &&
		c.InputTokens >= 0 &&
		c.OutputTokens >= 0 &&
		c.PriceTierInputTokens >= 0 &&
		c.ReasoningTokens >= 0
}

// Clone returns a shallow copy of c, or nil if c is nil.
func (c *Counts) Clone() *Counts {
	if c == nil {
		return nil
	}
	cp := *c
	return &cp
}

// UnmarshalJSON decodes Counts using DecodeCounts.
func (c *Counts) UnmarshalJSON(data []byte) error {
	got, err := DecodeCounts(data)
	if err != nil {
		return err
	}
	*c = got
	return nil
}

// ReapSnapshot carries the snapshot fields returned on a snapshot reap answer.
type ReapSnapshot struct {
	Counts   Counts `json:"counts"`
	Endpoint string `json:"endpoint"`
	Charge   int64  `json:"charge"`
}

// Clone returns a shallow copy of s, or nil if s is nil.
func (s *ReapSnapshot) Clone() *ReapSnapshot {
	if s == nil {
		return nil
	}
	cp := *s
	return &cp
}

// UnmarshalJSON decodes a ReapSnapshot strictly, requiring the exact three
// lowercase keys counts, endpoint and charge with no duplicates, nulls,
// missing, extra or wrong-case keys.
func (s *ReapSnapshot) UnmarshalJSON(data []byte) error {
	fields, err := DecodeStrictObject(data)
	if err != nil {
		return err
	}
	if len(fields) != 3 {
		return errors.New("record: reap snapshot must have exactly 3 fields")
	}
	rawCounts, ok := fields["counts"]
	if !ok {
		return errors.New(`record: reap snapshot missing "counts"`)
	}
	rawEndpoint, ok := fields["endpoint"]
	if !ok {
		return errors.New(`record: reap snapshot missing "endpoint"`)
	}
	rawCharge, ok := fields["charge"]
	if !ok {
		return errors.New(`record: reap snapshot missing "charge"`)
	}
	counts, err := DecodeCounts(rawCounts)
	if err != nil {
		return err
	}
	endpoint, err := DecodeStrictEndpoint(rawEndpoint)
	if err != nil {
		return err
	}
	charge, err := ParseStrictUint63(rawCharge)
	if err != nil {
		return err
	}
	*s = ReapSnapshot{Counts: counts, Endpoint: endpoint, Charge: charge}
	return nil
}

// ValidEndpoint reports whether id is a non-empty, valid UTF-8, already-trimmed
// endpoint identifier of at most MaxEndpoint Unicode scalar values.
// strings.TrimSpace uses unicode.IsSpace, matching the 25 Unicode White_Space
// code points stripped on ingress. Control characters are intentionally allowed.
func ValidEndpoint(id string) bool {
	return id != "" &&
		len(id) <= MaxEndpointBytes &&
		utf8.ValidString(id) &&
		strings.TrimSpace(id) == id &&
		utf8.RuneCountInString(id) <= MaxEndpoint
}

// DecodeCounts decodes a strict JSON object containing exactly the six
// lowercase count keys, each holding a canonical uint63 integer.
func DecodeCounts(data []byte) (Counts, error) {
	fields, err := DecodeStrictObject(data)
	if err != nil {
		return Counts{}, err
	}
	if len(fields) != 6 {
		return Counts{}, errors.New("record: counts must have exactly 6 fields")
	}
	var c Counts
	targets := [...]struct {
		key string
		dst *int64
	}{
		{"cache_creation_input_tokens", &c.CacheCreationInputTokens},
		{"cache_read_input_tokens", &c.CacheReadInputTokens},
		{"input_tokens", &c.InputTokens},
		{"output_tokens", &c.OutputTokens},
		{"price_tier_input_tokens", &c.PriceTierInputTokens},
		{"reasoning_tokens", &c.ReasoningTokens},
	}
	for _, t := range targets {
		raw, ok := fields[t.key]
		if !ok {
			return Counts{}, fmt.Errorf("record: counts missing %q", t.key)
		}
		n, err := ParseStrictUint63(raw)
		if err != nil {
			return Counts{}, fmt.Errorf("record: counts field %q: %w", t.key, err)
		}
		*t.dst = n
	}
	return c, nil
}

// DecodeStrictObject validates that data is valid UTF-8 and scans it as a
// single strict JSON object with no opaque keys.
func DecodeStrictObject(data []byte) (map[string]json.RawMessage, error) {
	if !utf8.Valid(data) {
		return nil, errors.New("record: invalid UTF-8 in JSON object")
	}
	return ScanStrictObject(data)
}

// ScanStrictObject decodes data, one JSON object and nothing after it, into its
// keys and each value's exact bytes. Every key goes through DecodeStrictString,
// since json.Decoder would turn its invalid UTF-8 and unpaired surrogates into
// U+FFFD, and a key may appear once. A value must be valid UTF-8 unless its key
// is in opaqueValueKeys, whose values are only checked to be JSON.
func ScanStrictObject(data []byte, opaqueValueKeys ...string) (map[string]json.RawMessage, error) {
	if !json.Valid(data) {
		return nil, errors.New("record: not one JSON value")
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	if open, err := dec.Token(); err != nil || open != json.Delim('{') {
		return nil, errors.New("record: not a JSON object")
	}
	fields := map[string]json.RawMessage{}
	for dec.More() {
		start := dec.InputOffset()
		if _, err := dec.Token(); err != nil {
			return nil, errors.New("record: invalid JSON object")
		}
		// The key's own bytes: what Token read, less the comma and space
		// before it.
		key, err := DecodeStrictString(bytes.TrimLeft(data[start:dec.InputOffset()], ", \t\r\n"))
		if err != nil {
			return nil, err
		}
		if _, dup := fields[key]; dup {
			return nil, errors.New("record: duplicate JSON object key")
		}
		var value json.RawMessage
		if err := dec.Decode(&value); err != nil {
			return nil, errors.New("record: invalid JSON object")
		}
		if !slices.Contains(opaqueValueKeys, key) && !utf8.Valid(value) {
			return nil, errors.New("record: invalid UTF-8 in JSON value")
		}
		fields[key] = value
	}
	return fields, nil
}

// DecodeStrictString decodes one JSON string, refusing the two things
// json.Unmarshal would replace with U+FFFD: raw invalid UTF-8 and an unpaired
// surrogate escape. A surrogate pair and U+FFFD itself are accepted.
func DecodeStrictString(raw json.RawMessage) (string, error) {
	b := trimJSONSpace(raw)
	if !utf8.Valid(b) {
		return "", errors.New("record: invalid UTF-8 in JSON string")
	}
	var s string
	if len(b) == 0 || b[0] != '"' || json.Unmarshal(b, &s) != nil {
		return "", errors.New("record: invalid JSON string")
	}
	if !surrogatesPaired(b) {
		return "", errors.New("record: unpaired surrogate in JSON string")
	}
	return s, nil
}

// surrogatesPaired reports whether b, a valid JSON string, escapes surrogates
// only as a high one with a low one right after it. The closing quote is the
// unit after the last escape, so a high one there is caught like any other.
func surrogatesPaired(b []byte) bool {
	high := false
	for i := 0; i < len(b); {
		var unit uint64
		size := 1
		if b[i] == '\\' {
			size = 2
			if b[i+1] == 'u' {
				size = 6
				unit, _ = strconv.ParseUint(string(b[i+2:i+6]), 16, 16)
			}
		}
		if low := unit >= 0xDC00 && unit <= 0xDFFF; low != high {
			return false
		}
		high = unit >= 0xD800 && unit <= 0xDBFF
		i += size
	}
	return true
}

// DecodeStrictEndpoint decodes raw via DecodeStrictString and checks ValidEndpoint.
func DecodeStrictEndpoint(raw json.RawMessage) (string, error) {
	s, err := DecodeStrictString(raw)
	if err != nil {
		return "", err
	}
	if !ValidEndpoint(s) {
		return "", errors.New("record: invalid endpoint")
	}
	return s, nil
}

// ParseStrictUint63 trims outer ASCII JSON whitespace and accepts only "0" or
// [1-9][0-9]* representing an integer in [0, math.MaxInt64].
func ParseStrictUint63(raw json.RawMessage) (int64, error) {
	b := trimJSONSpace(raw)
	if len(b) == 0 {
		return 0, errors.New("record: empty integer")
	}
	if len(b) == 1 && b[0] == '0' {
		return 0, nil
	}
	if b[0] < '1' || b[0] > '9' {
		return 0, errors.New("record: integer is not canonical")
	}
	for _, c := range b[1:] {
		if c < '0' || c > '9' {
			return 0, errors.New("record: integer is not canonical")
		}
	}
	n, err := strconv.ParseInt(string(b), 10, 64)
	if err != nil {
		return 0, errors.New("record: integer out of range")
	}
	return n, nil
}

// ValidateLogicalUsage checks the logical usage bytes carried in
// Snapshot.Usage. It rejects empty slices and any 0x01-prefixed wrapper (even a
// valid canonical wrapper). When hasPair is false it accepts any non-empty
// slice starting with '{'; when hasPair is true it requires canonical
// {"tokens":<strict uint63>} with no extra keys or whitespace.
func ValidateLogicalUsage(raw []byte, hasPair bool) error {
	_, err := validateLogicalUsage(raw, hasPair)
	return err
}

func validateLogicalUsage(raw []byte, hasPair bool) (int64, error) {
	if len(raw) == 0 {
		return 0, errors.New("record: empty snapshot usage")
	}
	if raw[0] == HoldUsageMagic {
		return 0, errors.New("record: wrapped usage is not allowed in logical snapshot")
	}
	if hasPair {
		return parseCanonicalTokensUsage(raw)
	}
	if raw[0] != '{' {
		return 0, errors.New("record: legacy snapshot usage must start with '{'")
	}
	return 0, nil
}

func parseCanonicalTokensUsage(raw []byte) (int64, error) {
	const prefix = `{"tokens":`
	if len(raw) < len(prefix)+2 || !bytes.HasPrefix(raw, []byte(prefix)) || raw[len(raw)-1] != '}' {
		return 0, errors.New("record: snapshot usage must be canonical tokens object")
	}
	tokens, err := ParseStrictUint63(raw[len(prefix) : len(raw)-1])
	if err != nil || !bytes.Equal(fmt.Appendf(nil, `{"tokens":%d}`, tokens), raw) {
		return 0, errors.New("record: snapshot usage must be canonical tokens object")
	}
	return tokens, nil
}

type holdUsageV1 struct {
	Counts   Counts `json:"counts"`
	Endpoint string `json:"endpoint"`
	Tokens   int64  `json:"tokens"`
}

func marshalNoEscape(v any) ([]byte, error) {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(v); err != nil {
		return nil, err
	}
	b := buf.Bytes()
	if len(b) > 0 && b[len(b)-1] == '\n' {
		b = b[:len(b)-1]
	}
	return b, nil
}

// ValidateStoredHoldUsage checks the bytes stored in
// tr_lease_hold.snapshot_usage. It accepts an empty slice (callers that
// distinguish SQL NULL from non-nil empty []byte{} reject []byte{} separately),
// legacy bytes starting with '{', or a valid canonical no-HTML-escape 0x01 0x01
// wrapper.
func ValidateStoredHoldUsage(raw []byte) error {
	_, _, _, err := DecodeHoldUsage(raw)
	return err
}

// EncodeHoldUsage encodes s into the bytes stored in
// tr_lease_hold.snapshot_usage. A nil snapshot returns nil, nil. A snapshot
// without Counts requires an empty Endpoint and valid legacy logical usage, and
// returns s.Usage unchanged. A snapshot with Counts requires canonical
// {"tokens":N} logical usage, valid Counts and a valid Endpoint, and returns
// [0x01, 0x01] followed by canonical compact JSON encoded without HTML escaping.
func EncodeHoldUsage(s *Snapshot) ([]byte, error) {
	if s == nil {
		return nil, nil
	}
	if s.Counts == nil {
		if s.Endpoint != "" {
			return nil, errors.New("record: snapshot counts and endpoint must be paired")
		}
		if err := ValidateLogicalUsage(s.Usage, false); err != nil {
			return nil, err
		}
		return s.Usage, nil
	}
	tokens, err := validateLogicalUsage(s.Usage, true)
	if err != nil {
		return nil, err
	}
	if !s.Counts.Valid() || !ValidEndpoint(s.Endpoint) {
		return nil, errors.New("record: snapshot counts or endpoint is invalid")
	}
	body, err := marshalNoEscape(holdUsageV1{Counts: *s.Counts, Endpoint: s.Endpoint, Tokens: tokens})
	if err != nil {
		return nil, err
	}
	out := make([]byte, 2+len(body))
	out[0], out[1] = HoldUsageMagic, HoldUsageVersion
	copy(out[2:], body)
	return out, nil
}

// DecodeHoldUsage decodes tr_lease_hold.snapshot_usage. Empty bytes return
// (nil, nil, "", nil). Legacy bytes starting with '{' return (raw, nil, "", nil).
// A 0x01 0x01 wrapper is validated strictly and must match its canonical
// no-HTML-escape encoding byte for byte; anything else fails closed.
func DecodeHoldUsage(raw []byte) (usage []byte, counts *Counts, endpoint string, err error) {
	if len(raw) == 0 {
		return nil, nil, "", nil
	}
	if raw[0] == '{' {
		return raw, nil, "", nil
	}
	if raw[0] != HoldUsageMagic {
		return nil, nil, "", errors.New("record: unrecognized hold usage prefix")
	}
	if len(raw) < 2 || raw[1] != HoldUsageVersion {
		return nil, nil, "", errors.New("record: unsupported hold usage version")
	}
	// Longer than any canonical cell: refused before it is parsed.
	if len(raw) > MaxWrappedUsageBytes {
		return nil, nil, "", errors.New("record: wrapped hold usage exceeds maximum size")
	}
	// The canonical encoding of what was read must be the bytes read, which
	// rules out any key missing, unknown, repeated, misspelled or null, any
	// other spelling of a number or string, and invalid UTF-8.
	body := raw[2:]
	var h holdUsageV1
	if err := json.Unmarshal(body, &h); err != nil {
		return nil, nil, "", errors.New("record: wrapped hold usage is not valid JSON")
	}
	if h.Tokens < 0 || !ValidEndpoint(h.Endpoint) {
		return nil, nil, "", errors.New("record: wrapped hold usage is invalid")
	}
	canonical, err := marshalNoEscape(h)
	if err != nil || !bytes.Equal(canonical, body) {
		return nil, nil, "", errors.New("record: wrapped hold usage is not canonical")
	}
	return fmt.Appendf(nil, `{"tokens":%d}`, h.Tokens), &h.Counts, h.Endpoint, nil
}

func trimJSONSpace(b []byte) []byte {
	return bytes.Trim(b, " \t\r\n")
}
