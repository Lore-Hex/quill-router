package billingv1

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"reflect"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"
)

// Error is a stable failure class with optional field detail. Code matches the
// frozen fixture's invalid_* classes or exact semantic/exclusion reason. Kind
// distinguishes string_type errors without discarding the enclosing class.
type Error struct{ Code, Field, Kind string }

func (e *Error) Error() string  { return e.Code + ": " + e.Field + " " + e.Kind }
func failure(code string) error { return &Error{Code: code} }

var identityPattern = regexp.MustCompile(`^[A-Za-z0-9_./:@+\-]+$`)
var noncePattern = regexp.MustCompile(`^[A-Za-z0-9_-]+$`)
var digestPattern = regexp.MustCompile(`^[0-9a-f]{64}$`)

const maxCollectionLen = 64

type decodeCounts struct {
	sliceElements int
	objectFields  int
}

// validateWireBytes rejects invalid UTF-8, BOM, NUL bytes and lone surrogates
// before any JSON structure is decoded.
func validateWireBytes(raw []byte) error {
	if !utf8.Valid(raw) || bytes.HasPrefix(raw, []byte{0xef, 0xbb, 0xbf}) || bytes.IndexByte(raw, 0) >= 0 {
		return failure("invalid_encoding")
	}
	return validateStringEscapes(raw)
}

// decodeJSON preserves numeric spelling and rejects duplicate keys at every
// depth, trailing documents, non-UTF-8 encodings, excessive nesting and
// collections past maxCollectionLen while decoding.
func decodeJSON(raw []byte) (any, error) {
	return decodeJSONCounted(raw, nil)
}

func decodeJSONCounted(raw []byte, counts *decodeCounts) (any, error) {
	if err := validateWireBytes(raw); err != nil {
		return nil, err
	}
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	v, err := readValue(d, 0, counts)
	if err != nil {
		return nil, err
	}
	if _, err = d.Token(); err != io.EOF {
		return nil, fmt.Errorf("trailing JSON: %v", err)
	}
	return v, nil
}

// Scan the original JSON before decoding strings:
// encoding/json replaces lone surrogate escapes with U+FFFD. Escaped backslashes
// are skipped, and a high surrogate must immediately precede a low surrogate.
// Scanning the whole document includes keys and unknown fields at every depth.
func validateStringEscapes(raw []byte) error {
	for i := 0; i < len(raw); i++ {
		if raw[i] != '\\' {
			continue
		}
		u, ok := unicodeEscape(raw[i:])
		if !ok {
			i++
			continue
		}
		i += 5
		if u >= 0xd800 && u <= 0xdbff {
			low, paired := unicodeEscape(raw[i+1:])
			if !paired || low < 0xdc00 || low > 0xdfff {
				return failure("invalid_string")
			}
			i += 6
		} else if u >= 0xdc00 && u <= 0xdfff {
			return failure("invalid_string")
		}
	}
	return nil
}

func unicodeEscape(raw []byte) (uint64, bool) {
	if len(raw) < 6 || raw[0] != '\\' || raw[1] != 'u' {
		return 0, false
	}
	u, err := strconv.ParseUint(string(raw[2:6]), 16, 16)
	return u, err == nil
}
func readValue(d *json.Decoder, depth int, counts *decodeCounts) (any, error) {
	if depth > 64 {
		return nil, fmt.Errorf("JSON nesting limit")
	}
	token, err := d.Token()
	if err != nil {
		return nil, err
	}
	delim, ok := token.(json.Delim)
	if !ok {
		return token, nil
	}
	switch delim {
	case '{':
		result := map[string]any{}
		for d.More() {
			if len(result) >= maxCollectionLen {
				return nil, fmt.Errorf("collection bounds")
			}
			keyToken, e := d.Token()
			if e != nil {
				return nil, e
			}
			key, ok := keyToken.(string)
			if !ok {
				return nil, fmt.Errorf("object key")
			}
			if _, exists := result[key]; exists {
				return nil, fmt.Errorf("duplicate JSON key")
			}
			if counts != nil {
				counts.objectFields++
			}
			value, e := readValue(d, depth+1, counts)
			if e != nil {
				return nil, e
			}
			result[key] = value
		}
		if _, err = d.Token(); err != nil {
			return nil, err
		}
		return result, nil
	case '[':
		result := []any{}
		for d.More() {
			if len(result) >= maxCollectionLen {
				return nil, fmt.Errorf("collection bounds")
			}
			if counts != nil {
				counts.sliceElements++
			}
			value, e := readValue(d, depth+1, counts)
			if e != nil {
				return nil, e
			}
			result = append(result, value)
		}
		if _, err = d.Token(); err != nil {
			return nil, err
		}
		return result, nil
	default:
		return nil, fmt.Errorf("unexpected delimiter")
	}
}

func parseModel(raw []byte, target any, code string) error {
	return parseModelCounted(raw, target, code, nil)
}

// parseModelCounted decodes raw directly into target so slice bounds, unknown
// fields, duplicate keys and type checks stop decoding before extra elements
// or members are allocated.
func parseModelCounted(raw []byte, target any, code string, counts *decodeCounts) error {
	if err := validateWireBytes(raw); err != nil {
		return err
	}
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	err := decodeValue(d, reflect.ValueOf(target).Elem(), "", "", counts)
	if err != nil {
		if e, ok := err.(*Error); ok {
			return &Error{Code: code, Field: e.Field, Kind: e.Kind}
		}
		return &Error{Code: code, Kind: err.Error()}
	}
	if _, err = d.Token(); err != io.EOF {
		return &Error{Code: code, Kind: fmt.Sprintf("trailing JSON: %v", err)}
	}
	return nil
}

func sliceBounds(tag reflect.StructTag) (int, int) {
	if raw := tag.Get("bounds"); raw != "" {
		lo, hi, ok := strings.Cut(raw, ",")
		if ok {
			minN, err1 := strconv.Atoi(lo)
			maxN, err2 := strconv.Atoi(hi)
			if err1 == nil && err2 == nil {
				return minN, maxN
			}
		}
	}
	return 0, maxCollectionLen
}

func structFieldIndex(typ reflect.Type, name string) int {
	for i := 0; i < typ.NumField(); i++ {
		if typ.Field(i).Tag.Get("json") == name {
			return i
		}
	}
	return -1
}

// decodeValue reads one value of dst's type. It needs no nesting limit of its
// own: it goes only as deep as the type does, and a value deeper than its
// type fails where the type has a number, a string or a boolean.
func decodeValue(d *json.Decoder, dst reflect.Value, tag reflect.StructTag, path string, counts *decodeCounts) error {
	tok, err := d.Token()
	if err != nil {
		return err
	}
	return decodeToken(d, tok, dst, tag, path, counts)
}

func decodeToken(d *json.Decoder, tok json.Token, dst reflect.Value, tag reflect.StructTag, path string, counts *decodeCounts) error {
	if dst.Kind() == reflect.Pointer {
		if tok == nil {
			dst.SetZero()
			return nil
		}
		dst.Set(reflect.New(dst.Type().Elem()))
		return decodeToken(d, tok, dst.Elem(), tag, path, counts)
	}
	if tag.Get("check") == "null" {
		if tok != nil {
			return invalid(path, "null required")
		}
		return nil
	}
	switch dst.Kind() {
	case reflect.Int64:
		return validateInt64(tok, dst, tag, path)
	case reflect.String:
		return validateString(tok, dst, tag, path)
	case reflect.Bool:
		return validateBool(tok, dst, path)
	case reflect.Slice:
		if delim, ok := tok.(json.Delim); !ok || delim != '[' {
			return invalid(path, "array required")
		}
		minimum, maximum := sliceBounds(tag)
		items := reflect.MakeSlice(dst.Type(), 0, 0)
		for d.More() {
			if items.Len() >= maximum {
				return invalid(path, "collection bounds")
			}
			if counts != nil {
				counts.sliceElements++
			}
			elem := reflect.New(dst.Type().Elem()).Elem()
			if err := decodeValue(d, elem, "", fmt.Sprintf("%s[%d]", path, items.Len()), counts); err != nil {
				return err
			}
			items = reflect.Append(items, elem)
		}
		end, err := d.Token()
		if err != nil {
			return err
		}
		if delim, ok := end.(json.Delim); !ok || delim != ']' {
			return fmt.Errorf("unexpected delimiter")
		}
		if items.Len() < minimum {
			return invalid(path, "collection bounds")
		}
		dst.Set(items)
	case reflect.Struct:
		if delim, ok := tok.(json.Delim); !ok || delim != '{' {
			return invalid(path, "object required")
		}
		typ := dst.Type()
		seen := make([]bool, typ.NumField())
		for d.More() {
			keyToken, err := d.Token()
			if err != nil {
				return err
			}
			key, ok := keyToken.(string)
			if !ok {
				return fmt.Errorf("object key")
			}
			idx := structFieldIndex(typ, key)
			if idx < 0 {
				return invalid(joinPath(path, key), "unknown field")
			}
			if seen[idx] {
				return fmt.Errorf("duplicate JSON key")
			}
			seen[idx] = true
			if counts != nil {
				counts.objectFields++
			}
			field := typ.Field(idx)
			if err := decodeValue(d, dst.Field(idx), field.Tag, joinPath(path, key), counts); err != nil {
				return err
			}
		}
		end, err := d.Token()
		if err != nil {
			return err
		}
		if delim, ok := end.(json.Delim); !ok || delim != '}' {
			return fmt.Errorf("unexpected delimiter")
		}
		for i := 0; i < typ.NumField(); i++ {
			if seen[i] {
				continue
			}
			field := typ.Field(i)
			name := field.Tag.Get("json")
			def, has := field.Tag.Lookup("default")
			if !has {
				return invalid(joinPath(path, name), "required")
			}
			dd := json.NewDecoder(strings.NewReader(def))
			dd.UseNumber()
			if err := decodeValue(dd, dst.Field(i), field.Tag, joinPath(path, name), nil); err != nil {
				return err
			}
		}
		if err := validateSemantics(dst.Interface()); err != nil {
			return invalid(path, err.Error())
		}
	default:
		return invalid(path, "unsupported type")
	}
	return nil
}

func invalid(path, kind string) error { return &Error{Code: "invalid_type", Field: path, Kind: kind} }

func validateInt64(input any, dst reflect.Value, tag reflect.StructTag, path string) error {
	n, ok := input.(json.Number)
	if !ok {
		return invalid(path, "strict integer required")
	}
	value, err := strconv.ParseInt(string(n), 10, 64)
	if err != nil || value < 0 {
		return invalid(path, "integer outside int64 domain")
	}
	if lit := tag.Get("literal"); lit != "" && string(n) != lit {
		return invalid(path, "unknown literal")
	}
	dst.SetInt(value)
	return nil
}

func validateString(input any, dst reflect.Value, tag reflect.StructTag, path string) error {
	s, ok := input.(string)
	if !ok {
		return invalid(path, "string_type")
	}
	if lit := tag.Get("literal"); lit != "" {
		found := false
		for _, x := range strings.Split(lit, "|") {
			if s == x {
				found = true
			}
		}
		if !found {
			return invalid(path, "unknown literal")
		}
	}
	switch tag.Get("check") {
	case "identity":
		if len(s) > 512 || !identityPattern.MatchString(s) {
			return invalid(path, "invalid identity")
		}
	case "nonce":
		if len(s) > 64 || !noncePattern.MatchString(s) {
			return invalid(path, "invalid nonce")
		}
	case "digest":
		if !digestPattern.MatchString(s) {
			return invalid(path, "invalid digest")
		}
	}
	dst.SetString(s)
	return nil
}

func validateBool(input any, dst reflect.Value, path string) error {
	b, ok := input.(bool)
	if !ok {
		return invalid(path, "strict boolean required")
	}
	dst.SetBool(b)
	return nil
}

func validateValue(input any, dst reflect.Value, tag reflect.StructTag, path string) error {
	if dst.Kind() == reflect.Pointer {
		if input == nil {
			dst.SetZero()
			return nil
		}
		dst.Set(reflect.New(dst.Type().Elem()))
		return validateValue(input, dst.Elem(), tag, path)
	}
	if tag.Get("check") == "null" {
		if input != nil {
			return invalid(path, "null required")
		}
		return nil
	}
	switch dst.Kind() {
	case reflect.Int64:
		return validateInt64(input, dst, tag, path)
	case reflect.String:
		return validateString(input, dst, tag, path)
	case reflect.Bool:
		return validateBool(input, dst, path)
	case reflect.Slice:
		values, ok := input.([]any)
		if !ok {
			return invalid(path, "array required")
		}
		minimum, maximum := sliceBounds(tag)
		if len(values) < minimum || len(values) > maximum {
			return invalid(path, "collection bounds")
		}
		dst.Set(reflect.MakeSlice(dst.Type(), len(values), len(values)))
		for i, value := range values {
			if err := validateValue(value, dst.Index(i), "", fmt.Sprintf("%s[%d]", path, i)); err != nil {
				return err
			}
		}
	case reflect.Struct:
		obj, ok := input.(map[string]any)
		if !ok {
			return invalid(path, "object required")
		}
		typ := dst.Type()
		known := map[string]bool{}
		for i := 0; i < typ.NumField(); i++ {
			field := typ.Field(i)
			name := field.Tag.Get("json")
			known[name] = true
			value, exists := obj[name]
			if !exists {
				def, has := field.Tag.Lookup("default")
				if !has {
					return invalid(joinPath(path, name), "required")
				}
				var err error
				value, err = decodeJSON([]byte(def))
				if err != nil {
					return err
				}
			}
			if err := validateValue(value, dst.Field(i), field.Tag, joinPath(path, name)); err != nil {
				return err
			}
		}
		for name := range obj {
			if !known[name] {
				return invalid(joinPath(path, name), "unknown field")
			}
		}
		if err := validateSemantics(dst.Interface()); err != nil {
			return invalid(path, err.Error())
		}
	default:
		return invalid(path, "unsupported type")
	}
	return nil
}
func joinPath(path, name string) string {
	if path == "" {
		return name
	}
	return path + "." + name
}

// PromptConvention is the one statement of whose input count leaves out its
// cached tokens: anthropic's own endpoints, and the anthropic/ models of the
// two resellers whose streams the enclave relays in Anthropic's own format
// (amazon-bedrock and google-vertex; see llm.InvokeStreaming). Every other
// candidate, including those resellers' other models, is priced with an input
// count that includes them. The router's settle path applies the same rule.
//
// Azure uses Anthropic's wire for the two qualified Foundry 5.6 IDs.
// Other native relays remain outside the rule: zero-g for a claude- upstream id or
// an anthropic/ model (llm/zero_g.go, zeroGUsesAnthropicFormat), and the
// legacy vertex slug reaches the native gcpClient (llm/multi.go). The catalog
// has no such Credits endpoint, and the router's
// tests/test_resold_claude_cache_accounting.py
// (test_the_rule_is_the_enclaves_dispatch_over_the_whole_catalog) fails if one
// appears; that is when the rule must grow, here and in the router together.
// Until then the settle path refuses to price asynchronously a stream whose
// own convention disagrees with the frozen candidate's (trustedrouter
// buildAsyncSettlement).
func PromptConvention(provider, modelID string) string {
	if provider == "azure" && (modelID == "anthropic/claude-opus-5.6" || modelID == "anthropic/claude-sonnet-5.6") {
		return "excludes_cache"
	}
	if provider == "anthropic" {
		return "excludes_cache"
	}
	if (provider == "amazon-bedrock" || provider == "google-vertex") && strings.HasPrefix(modelID, "anthropic/") {
		return "excludes_cache"
	}
	return "includes_cache"
}

func validateSemantics(v any) error {
	switch x := v.(type) {
	case Candidate:
		if x.RequestFeeMicro != 0 {
			return failure("request_fee")
		}
		// Every provider slug is accepted, and a provider may serve another
		// publisher's model; the convention follows PromptConvention exactly.
		if x.PromptConvention != PromptConvention(x.Provider, x.ModelID) {
			return failure("unsupported_adapter")
		}
		previous := int64(-1)
		for i, t := range x.Tiers {
			if t.MaxPromptTokens == nil {
				if i != len(x.Tiers)-1 {
					return failure("unbounded tier must be last")
				}
			} else {
				if *t.MaxPromptTokens <= previous {
					return failure("tier boundaries must increase")
				}
				previous = *t.MaxPromptTokens
			}
		}
	case snapshotData:
		for i := 1; i < len(x.Candidates); i++ {
			if x.Candidates[i-1].EndpointID >= x.Candidates[i].EndpointID {
				return failure("candidates must be unique and sorted")
			}
		}
	case NormalizedUsage:
		sum, err := checkedAdd(x.UncachedInputTokens, x.CacheReadTokens)
		if err != nil {
			return err
		}
		sum, err = checkedAdd(sum, x.CacheCreationTokens)
		if err != nil {
			return err
		}
		if sum != x.TotalPromptTokens || x.ReasoningTokens > x.OutputTokens {
			return failure("malformed_usage")
		}
	case TerminalEnvelope:
		if x.TerminalKind == "refund" && x.ChargeMicro != 0 {
			return failure("refund must be zero")
		}
	case AcceptanceOutcome:
		durable := x.Status == "accepted" || x.Status == "duplicate"
		if durable {
			if x.PayloadHash == nil || x.SettlementStatus == nil || *x.SettlementStatus != "pending" {
				return failure("durable outcome requires hash and pending status")
			}
		} else if x.PayloadHash != nil || x.SettlementStatus != nil {
			return failure("rejection cannot acknowledge durability")
		}
	}
	return nil
}

func ParseSnapshot(raw []byte) (Snapshot, error) {
	var data snapshotData
	err := parseModel(raw, &data, "invalid_snapshot")
	if err != nil {
		return Snapshot{}, err
	}
	return Snapshot{data: &data}, nil
}
func ParseRawUsage(raw []byte) (RawUsage, error) {
	var v RawUsage
	err := parseModel(raw, &v, "invalid_usage")
	return v, err
}
func ParseEligibility(raw []byte) (Eligibility, error) {
	var v Eligibility
	err := parseModel(raw, &v, "invalid_context")
	return v, err
}
func ParseEnvelope(raw []byte) (TerminalEnvelope, error) {
	var v TerminalEnvelope
	err := parseModel(raw, &v, "invalid_envelope")
	return v, err
}
func ParseAcceptance(raw []byte) (AcceptanceOutcome, error) {
	var v AcceptanceOutcome
	err := parseModel(raw, &v, "invalid_acceptance")
	return v, err
}
func DefaultEligibility() Eligibility {
	return Eligibility{Typed: true, UsageType: "Credits", Authority: "local", RouteType: "chat.completions"}
}

// validateGo applies the same checks to values constructed directly in Go.
func validateGo(v any, code string) error {
	raw, err := json.Marshal(v)
	if err != nil {
		return failure(code)
	}
	target := reflect.New(reflect.TypeOf(v)).Interface()
	return parseModel(raw, target, code)
}
