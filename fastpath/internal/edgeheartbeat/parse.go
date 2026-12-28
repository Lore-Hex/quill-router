// Package edgeheartbeat ports Python's pre-owner heartbeat parsing, canonical
// hashing, row validation, pricing, token budget, and prompt-overrun checks
// (src/trusted_router/routes/internal/gateway.py, storage_gcp_stage_d.py,
// stage_d.py, catalog.py, provider_contracts.py, fastpath_heartbeat.py).
package edgeheartbeat

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"math/big"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
)

// MaxStartedAtMS is the largest non-negative integer started_at_ms accepted by
// Python 3.12's datetime.fromtimestamp(started_at_ms / 1000, tz=UTC) on 64-bit
// IEEE-754 platforms (9999-12-31T23:59:59.998993Z). At 253402300800000 the
// float64 quotient rounds to year 10000 and raises ValueError.
const MaxStartedAtMS int64 = 253402300799999

const maxIdentityRunes = 128

var (
	bigZero           = big.NewInt(0)
	bigOne            = big.NewInt(1)
	bigMaxInt64       = big.NewInt(math.MaxInt64)
	bigMaxStartedAtMS = big.NewInt(MaxStartedAtMS)
)

// RawUsage holds the optional non-negative integer fields of
// GatewayHeartbeatUsage (src/trusted_router/schemas.py). Nil means absent or
// explicitly null in the wire body (both are dropped by exclude_none=True).
type RawUsage struct {
	ActualInputTokens        *big.Int
	ActualOutputTokens       *big.Int
	InputTokens              *big.Int
	OutputTokens             *big.Int
	CacheReadInputTokens     *big.Int
	CacheCreationInputTokens *big.Int
	PriceTierInputTokens     *big.Int
	ReasoningTokens          *big.Int
}

// Request is a strictly validated GatewayHeartbeatRequest with its canonical
// JSON body (model_dump(exclude_none=True), sorted keys, compact ASCII) and
// SHA-256 digest matching fastpath_heartbeat.heartbeat_digest.
type Request struct {
	AuthorizationID    string
	Seq                *big.Int
	StartedAtMS        *big.Int
	SelectedEndpointID string
	Usage              RawUsage
	ElapsedMS          *big.Int
	Stream             bool
	CanonicalBody      []byte
	Digest             [sha256.Size]byte
}

// BigCounts holds the six canonical usage counts before counts_fit checks that
// they fit signed 64-bit integers.
type BigCounts struct {
	InputTokens              *big.Int
	OutputTokens             *big.Int
	CacheReadInputTokens     *big.Int
	CacheCreationInputTokens *big.Int
	PriceTierInputTokens     *big.Int
	ReasoningTokens          *big.Int
}

// IntCounts holds the six canonical usage counts after counts_fit succeeds.
type IntCounts struct {
	InputTokens              int64
	OutputTokens             int64
	CacheReadInputTokens     int64
	CacheCreationInputTokens int64
	PriceTierInputTokens     int64
	ReasoningTokens          int64
}

// ParseRequest strictly decodes and validates a GatewayHeartbeatRequest JSON
// body, trimming authorization_id and selected_endpoint_id with unicode.IsSpace
// (matching Pydantic's str_strip_whitespace=True), computing the canonical JSON
// bytes with absent and null usage fields dropped, and hashing them with SHA-256.
// Bodies that use lax coercions or violate the schema return an error so the
// edge passes them through to Python rather than guessing.
func ParseRequest(body []byte) (*Request, error) {
	if len(body) == 0 {
		return nil, errors.New("edgeheartbeat: empty body")
	}
	tree, err := pyjson.Decode(body)
	if err != nil {
		return nil, err
	}
	obj, ok := tree.(pyjson.Object)
	if !ok {
		return nil, errors.New("edgeheartbeat: body must be a JSON object")
	}

	const (
		bitAuth uint8 = 1 << iota
		bitSeq
		bitStartedAt
		bitEndpoint
		bitUsage
		bitElapsed
		bitStream
		allTop = bitAuth | bitSeq | bitStartedAt | bitEndpoint | bitUsage | bitElapsed | bitStream
	)

	var (
		req  Request
		seen uint8
	)
	for _, m := range obj {
		switch m.Key {
		case "authorization_id":
			s, ok := parseTrimmedIdentity(m.Value)
			if !ok {
				return nil, errors.New("edgeheartbeat: invalid authorization_id")
			}
			req.AuthorizationID = s
			seen |= bitAuth
		case "seq":
			n, ok := parseStrictBigInt(m.Value)
			if !ok || n.Cmp(bigOne) < 0 {
				return nil, errors.New("edgeheartbeat: invalid seq")
			}
			req.Seq = n
			seen |= bitSeq
		case "started_at_ms":
			n, ok := parseStrictBigInt(m.Value)
			if !ok || n.Sign() < 0 {
				return nil, errors.New("edgeheartbeat: invalid started_at_ms")
			}
			req.StartedAtMS = n
			seen |= bitStartedAt
		case "selected_endpoint_id":
			s, ok := parseTrimmedIdentity(m.Value)
			if !ok {
				return nil, errors.New("edgeheartbeat: invalid selected_endpoint_id")
			}
			req.SelectedEndpointID = s
			seen |= bitEndpoint
		case "usage":
			u, err := parseUsage(m.Value)
			if err != nil {
				return nil, err
			}
			req.Usage = u
			seen |= bitUsage
		case "elapsed_ms":
			n, ok := parseStrictBigInt(m.Value)
			if !ok || n.Sign() < 0 {
				return nil, errors.New("edgeheartbeat: invalid elapsed_ms")
			}
			req.ElapsedMS = n
			seen |= bitElapsed
		case "stream":
			b, ok := m.Value.(bool)
			if !ok {
				return nil, errors.New("edgeheartbeat: invalid stream")
			}
			req.Stream = b
			seen |= bitStream
		default:
			return nil, errors.New("edgeheartbeat: unknown top-level field")
		}
	}
	if seen != allTop {
		return nil, errors.New("edgeheartbeat: missing required top-level field")
	}

	canonical, err := canonicalHeartbeatJSON(&req)
	if err != nil {
		return nil, err
	}
	req.CanonicalBody = canonical
	req.Digest = sha256.Sum256(canonical)
	return &req, nil
}

func parseTrimmedIdentity(v any) (string, bool) {
	s, ok := v.(string)
	if !ok {
		return "", false
	}
	trimmed := strings.TrimFunc(s, unicode.IsSpace)
	n := utf8.RuneCountInString(trimmed)
	if n < 1 || n > maxIdentityRunes {
		return "", false
	}
	return trimmed, true
}

func parseStrictBigInt(v any) (*big.Int, bool) {
	n, ok := v.(json.Number)
	if !ok {
		return nil, false
	}
	raw := n.String()
	if strings.ContainsAny(raw, ".eE") {
		return nil, false
	}
	out, ok := new(big.Int).SetString(raw, 10)
	if !ok {
		return nil, false
	}
	return out, true
}

func parseUsage(v any) (RawUsage, error) {
	obj, ok := v.(pyjson.Object)
	if !ok {
		return RawUsage{}, errors.New("edgeheartbeat: usage must be a JSON object")
	}
	var u RawUsage
	for _, m := range obj {
		var dst **big.Int
		switch m.Key {
		case "actual_input_tokens":
			dst = &u.ActualInputTokens
		case "actual_output_tokens":
			dst = &u.ActualOutputTokens
		case "input_tokens":
			dst = &u.InputTokens
		case "output_tokens":
			dst = &u.OutputTokens
		case "cache_read_input_tokens":
			dst = &u.CacheReadInputTokens
		case "cache_creation_input_tokens":
			dst = &u.CacheCreationInputTokens
		case "price_tier_input_tokens":
			dst = &u.PriceTierInputTokens
		case "reasoning_tokens":
			dst = &u.ReasoningTokens
		default:
			return RawUsage{}, errors.New("edgeheartbeat: unknown usage field")
		}
		if m.Value == nil {
			continue
		}
		n, ok := parseStrictBigInt(m.Value)
		if !ok || n.Sign() < 0 {
			return RawUsage{}, errors.New("edgeheartbeat: invalid usage count")
		}
		*dst = n
	}
	return u, nil
}

func canonicalHeartbeatJSON(req *Request) ([]byte, error) {
	usage := make(pyjson.Object, 0, 8)
	addOpt := func(key string, val *big.Int) {
		if val != nil {
			usage = append(usage, pyjson.Member{Key: key, Value: val})
		}
	}
	addOpt("actual_input_tokens", req.Usage.ActualInputTokens)
	addOpt("actual_output_tokens", req.Usage.ActualOutputTokens)
	addOpt("cache_creation_input_tokens", req.Usage.CacheCreationInputTokens)
	addOpt("cache_read_input_tokens", req.Usage.CacheReadInputTokens)
	addOpt("input_tokens", req.Usage.InputTokens)
	addOpt("output_tokens", req.Usage.OutputTokens)
	addOpt("price_tier_input_tokens", req.Usage.PriceTierInputTokens)
	addOpt("reasoning_tokens", req.Usage.ReasoningTokens)

	doc := pyjson.Object{
		{Key: "authorization_id", Value: req.AuthorizationID},
		{Key: "elapsed_ms", Value: req.ElapsedMS},
		{Key: "selected_endpoint_id", Value: req.SelectedEndpointID},
		{Key: "seq", Value: req.Seq},
		{Key: "started_at_ms", Value: req.StartedAtMS},
		{Key: "stream", Value: req.Stream},
		{Key: "usage", Value: usage},
	}
	return pyjson.Canonical(doc)
}

// DigestHex returns the lowercase hex SHA-256 digest of CanonicalBody.
func (r *Request) DigestHex() string {
	return hex.EncodeToString(r.Digest[:])
}

// StartedAtValid reports whether started_at_ms converts with Python's
// datetime.fromtimestamp(started_at_ms / 1000, tz=UTC).
func (r *Request) StartedAtValid() bool {
	return r.StartedAtMS != nil && r.StartedAtMS.Sign() >= 0 && r.StartedAtMS.Cmp(bigMaxStartedAtMS) <= 0
}

// CanonicalCounts returns the six canonical counts matching
// GatewayHeartbeatUsage.canonical_counts().
func (r *Request) CanonicalCounts() BigCounts {
	orZero := func(v *big.Int) *big.Int {
		if v == nil {
			return bigZero
		}
		return v
	}
	in := r.Usage.ActualInputTokens
	if in == nil {
		in = r.Usage.InputTokens
	}
	out := r.Usage.ActualOutputTokens
	if out == nil {
		out = r.Usage.OutputTokens
	}
	return BigCounts{
		InputTokens:              orZero(in),
		OutputTokens:             orZero(out),
		CacheReadInputTokens:     orZero(r.Usage.CacheReadInputTokens),
		CacheCreationInputTokens: orZero(r.Usage.CacheCreationInputTokens),
		PriceTierInputTokens:     orZero(r.Usage.PriceTierInputTokens),
		ReasoningTokens:          orZero(r.Usage.ReasoningTokens),
	}
}

// Fit matches fastpath_frontdoor.counts_fit: every canonical count and the sum
// of input, output, cache_read, and cache_creation must be non-negative and at
// most math.MaxInt64.
func (c BigCounts) Fit() (IntCounts, bool) {
	all := []*big.Int{
		c.InputTokens,
		c.OutputTokens,
		c.CacheReadInputTokens,
		c.CacheCreationInputTokens,
		c.PriceTierInputTokens,
		c.ReasoningTokens,
	}
	for _, v := range all {
		if v == nil || v.Sign() < 0 || v.Cmp(bigMaxInt64) > 0 {
			return IntCounts{}, false
		}
	}
	sum := new(big.Int).Add(c.InputTokens, c.OutputTokens)
	sum.Add(sum, c.CacheReadInputTokens)
	sum.Add(sum, c.CacheCreationInputTokens)
	if sum.Cmp(bigMaxInt64) > 0 {
		return IntCounts{}, false
	}
	return IntCounts{
		InputTokens:              c.InputTokens.Int64(),
		OutputTokens:             c.OutputTokens.Int64(),
		CacheReadInputTokens:     c.CacheReadInputTokens.Int64(),
		CacheCreationInputTokens: c.CacheCreationInputTokens.Int64(),
		PriceTierInputTokens:     c.PriceTierInputTokens.Int64(),
		ReasoningTokens:          c.ReasoningTokens.Int64(),
	}, true
}
