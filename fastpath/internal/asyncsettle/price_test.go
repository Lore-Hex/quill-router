package asyncsettle

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"

	"github.com/Lore-Hex/quill-router/fastpath/internal/billingv1"
)

type vectorKey struct {
	Kid       string `json:"kid"`
	PublicKey string `json:"public_key"`
	Issuer    string `json:"issuer"`
	Audience  string `json:"audience"`
}

type vectorRules struct {
	Keys          []vectorKey `json:"keys"`
	JournalRegion string      `json:"journal_region"`
	Epoch         int64       `json:"epoch"`
	Decide        bool        `json:"decide"`
}

type vectorSettle struct {
	AuthorizationID string                    `json:"authorization_id"`
	GenerationID    string                    `json:"generation_id"`
	WorkspaceID     string                    `json:"workspace_id"`
	KeyHash         string                    `json:"key_hash"`
	ReservationID   string                    `json:"reservation_id"`
	InvocationNonce string                    `json:"invocation_nonce"`
	Endpoint        string                    `json:"endpoint"`
	Model           string                    `json:"model"`
	Provider        string                    `json:"provider"`
	RouteType       string                    `json:"route_type"`
	Streamed        bool                      `json:"streamed"`
	Usage           billingv1.NormalizedUsage `json:"usage"`
	Charge          int64                     `json:"charge"`
	PayloadHash     string                    `json:"payload_hash"`
	Expires         int64                     `json:"expires"`
}

type vectorCase struct {
	Name    string        `json:"name"`
	Body    *string       `json:"body"`
	BodyB64 *string       `json:"body_b64"`
	Rules   vectorRules   `json:"rules"`
	Now     int64         `json:"now"`
	Settle  *vectorSettle `json:"settle"`
	Refused string        `json:"refused"`
}

var pythonCheckToReason = map[string]Reason{
	"":                 ReasonNone,
	"parse":            ReasonBody,
	"ticket_form":      ReasonTicketForm,
	"ticket_signature": ReasonTicketSig,
	"ticket_claims":    ReasonTicketClaims,
	"ticket_audience":  ReasonAudience,
	"refund":           ReasonRefund,
	"ticket_binding":   ReasonTicketBinding,
	"snapshot_hash":    ReasonSnapshotHash,
	"exclusion":        ReasonExcluded,
	"decide_off":       ReasonDecideOff,
	"price":            ReasonPrice,
	"usage":            ReasonUsage,
	"ticket_expired":   ReasonExpired,
	"ticket_epoch":     ReasonEpoch,
	"journal_region":   ReasonJournalRegion,
}

func loadVectors(t testing.TB) []vectorCase {
	t.Helper()
	path := filepath.Join("..", "..", "testdata", "async_settle_bodies_v1.json")
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var cases []vectorCase
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases) == 0 {
		t.Fatal("empty vector file")
	}
	return cases
}

func (c vectorCase) rawBody(t testing.TB) []byte {
	t.Helper()
	if (c.Body == nil) == (c.BodyB64 == nil) {
		t.Fatalf("%s: expected exactly one of body and body_b64", c.Name)
	}
	if c.Body != nil {
		return []byte(*c.Body)
	}
	raw, err := base64.StdEncoding.DecodeString(*c.BodyB64)
	if err != nil {
		t.Fatalf("%s: bad body_b64: %v", c.Name, err)
	}
	return raw
}

func (r vectorRules) toRules() Rules {
	keys := make([]Key, len(r.Keys))
	for i, k := range r.Keys {
		keys[i] = Key(k)
	}
	return Rules{
		Keys:          keys,
		JournalRegion: r.JournalRegion,
		Epoch:         r.Epoch,
		Decide:        r.Decide,
	}
}

func (s vectorSettle) toSettle() Settle {
	return Settle{
		AuthorizationID: s.AuthorizationID,
		GenerationID:    s.GenerationID,
		WorkspaceID:     s.WorkspaceID,
		KeyHash:         s.KeyHash,
		ReservationID:   s.ReservationID,
		InvocationNonce: s.InvocationNonce,
		Endpoint:        s.Endpoint,
		Model:           s.Model,
		Provider:        s.Provider,
		RouteType:       s.RouteType,
		Streamed:        s.Streamed,
		Usage:           s.Usage,
		Charge:          s.Charge,
		PayloadHash:     s.PayloadHash,
		Expires:         s.Expires,
	}
}

func vectorNamed(t testing.TB, name string) vectorCase {
	t.Helper()
	for _, tc := range loadVectors(t) {
		if tc.Name == name {
			return tc
		}
	}
	t.Fatalf("missing vector case %q", name)
	return vectorCase{}
}

func TestReadVectors(t *testing.T) {
	cases := loadVectors(t)
	seenReasons := map[Reason]int{}
	for _, tc := range cases {
		tc := tc
		t.Run(tc.Name, func(t *testing.T) {
			wantReason, ok := pythonCheckToReason[tc.Refused]
			if !ok {
				t.Fatalf("unknown Python refusal %q", tc.Refused)
			}
			body := tc.rawBody(t)
			got, reason := Read(body, tc.Rules.toRules(), tc.Now)
			if reason != wantReason {
				t.Fatalf("reason = %q, want %q (settle=%+v)", reason, wantReason, got)
			}
			if wantReason == ReasonNone {
				if got == nil || tc.Settle == nil {
					t.Fatalf("expected non-nil settle, got=%+v want=%+v", got, tc.Settle)
				}
				want := tc.Settle.toSettle()
				if *got != want {
					t.Fatalf("settle mismatch:\ngot:  %+v\nwant: %+v", *got, want)
				}
				// Verify ValidateEnvelope agrees on every accepted body.
				outer, ok := parseOuter(body)
				if !ok {
					t.Fatal("accepted body did not re-parse")
				}
				snap, err := billingv1.ParseSnapshot(outer.snapshot)
				if err != nil {
					t.Fatal(err)
				}
				env, err := billingv1.ParseEnvelope(outer.terminal)
				if err != nil {
					t.Fatal(err)
				}
				if err := billingv1.ValidateEnvelope(snap, env); err != nil {
					t.Fatalf("ValidateEnvelope disagreed with Read: %v", err)
				}
			} else if got != nil {
				t.Fatalf("expected nil settle on refusal %q, got %+v", reason, got)
			}
		})
		if wantReason, ok := pythonCheckToReason[tc.Refused]; ok {
			seenReasons[wantReason]++
		}
	}
	for check, reason := range pythonCheckToReason {
		if seenReasons[reason] == 0 {
			t.Errorf("reason %q (Python check %q) was not exercised by any vector", reason, check)
		}
	}
}

// directReasonTests lists every Reason that is not produced by any generated
// vector fixture, naming the Go test (and subtest) that covers it directly.
var directReasonTests = map[Reason]string{
	ReasonNoProviderName: "TestComposeGoBoundaryRules/provider_display_name",
	ReasonUnrecordable:   "TestComposeGoBoundaryRules/unrecordable_settle_fields",
	ReasonRecordTooLarge: "TestComposeGoBoundaryRules/full_record_max_bytes_exact_boundary",
}

func declaredReasons(t *testing.T) map[Reason]string {
	t.Helper()
	fset := token.NewFileSet()
	file, err := parser.ParseFile(fset, "reason.go", nil, 0)
	if err != nil {
		t.Fatalf("parse reason.go: %v", err)
	}
	found := map[Reason]string{}
	for _, decl := range file.Decls {
		gen, ok := decl.(*ast.GenDecl)
		if !ok || gen.Tok != token.CONST {
			continue
		}
		for _, spec := range gen.Specs {
			vs, ok := spec.(*ast.ValueSpec)
			if !ok {
				continue
			}
			for i, ident := range vs.Names {
				if i >= len(vs.Values) {
					t.Fatalf("reason.go: const %s has no explicit value", ident.Name)
				}
				lit, ok := vs.Values[i].(*ast.BasicLit)
				if !ok || lit.Kind != token.STRING {
					if call, ok := vs.Values[i].(*ast.CallExpr); ok && len(call.Args) == 1 {
						lit, ok = call.Args[0].(*ast.BasicLit)
					}
					if !ok || lit == nil || lit.Kind != token.STRING {
						t.Fatalf("reason.go: const %s is not a string literal", ident.Name)
					}
				}
				val, err := strconv.Unquote(lit.Value)
				if err != nil {
					t.Fatalf("reason.go: unquote %s: %v", ident.Name, err)
				}
				r := Reason(val)
				if prev, dup := found[r]; dup {
					t.Fatalf("reason.go: duplicate reason value %q for %s and %s", r, prev, ident.Name)
				}
				found[r] = ident.Name
			}
		}
	}
	if len(found) == 0 {
		t.Fatal("no Reason constants found in reason.go")
	}
	return found
}

func packageTestExists(t *testing.T, target string) bool {
	t.Helper()
	funcName, subtest, hasSub := strings.Cut(target, "/")
	if !strings.HasPrefix(funcName, "Test") {
		return false
	}
	matches, err := filepath.Glob("*_test.go")
	if err != nil {
		t.Fatalf("glob test files: %v", err)
	}
	fset := token.NewFileSet()
	for _, path := range matches {
		file, err := parser.ParseFile(fset, path, nil, 0)
		if err != nil {
			t.Fatalf("parse %s: %v", path, err)
		}
		for _, decl := range file.Decls {
			fn, ok := decl.(*ast.FuncDecl)
			if !ok || fn.Recv != nil || fn.Name.Name != funcName || fn.Body == nil || !isTestingTFunc(fn) {
				continue
			}
			if !hasSub {
				return true
			}
			foundSub := false
			ast.Inspect(fn.Body, func(n ast.Node) bool {
				call, ok := n.(*ast.CallExpr)
				if !ok || len(call.Args) < 2 {
					return true
				}
				sel, ok := call.Fun.(*ast.SelectorExpr)
				if !ok || sel.Sel.Name != "Run" {
					return true
				}
				lit, ok := call.Args[0].(*ast.BasicLit)
				if !ok || lit.Kind != token.STRING {
					return true
				}
				name, err := strconv.Unquote(lit.Value)
				if err == nil && name == subtest {
					foundSub = true
					return false
				}
				return true
			})
			if foundSub {
				return true
			}
		}
	}
	return false
}

func isTestingTFunc(fn *ast.FuncDecl) bool {
	if fn.Type.Params == nil || len(fn.Type.Params.List) != 1 || fn.Type.Results != nil {
		return false
	}
	param := fn.Type.Params.List[0]
	if len(param.Names) > 1 {
		return false
	}
	star, ok := param.Type.(*ast.StarExpr)
	if !ok {
		return false
	}
	sel, ok := star.X.(*ast.SelectorExpr)
	if !ok {
		return false
	}
	pkg, ok := sel.X.(*ast.Ident)
	return ok && pkg.Name == "testing" && sel.Sel.Name == "T"
}

func TestDeclaredReasonsCovered(t *testing.T) {
	declared := declaredReasons(t)
	coveredByVectors := map[Reason]bool{}

	for _, tc := range loadVectors(t) {
		r, ok := pythonCheckToReason[tc.Refused]
		if !ok {
			t.Fatalf("unknown Python check %q in async_settle_bodies_v1.json", tc.Refused)
		}
		coveredByVectors[r] = true
	}
	for _, c := range loadSettleCases(t) {
		if c.Expect.Ask != nil {
			coveredByVectors[ReasonNone] = true
			continue
		}
		if c.Expect.Refusal != nil {
			coveredByVectors[Reason(c.Expect.Refusal.Reason)] = true
		}
	}

	for r, constName := range declared {
		if coveredByVectors[r] {
			continue
		}
		testName, ok := directReasonTests[r]
		if !ok {
			t.Errorf("declared reason %s (%q) is not covered by any generated vector or directReasonTests", constName, r)
			continue
		}
		if !packageTestExists(t, testName) {
			t.Errorf("directReasonTests[%s] names %q, which does not exist in package tests", constName, testName)
		}
	}
	for r, testName := range directReasonTests {
		if _, ok := declared[r]; !ok {
			t.Errorf("directReasonTests lists undeclared reason %q", r)
		}
		if coveredByVectors[r] {
			t.Errorf("directReasonTests lists %q, which is already covered by generated vectors", r)
		}
		if !packageTestExists(t, testName) {
			t.Errorf("directReasonTests[%q] names %q, which does not exist in package tests", r, testName)
		}
	}
}

func TestReadJSONForms(t *testing.T) {
	base := vectorNamed(t, "route_chat_completions_plain")
	baseBytes := base.rawBody(t)
	baseText := string(baseBytes)
	baseRules := base.Rules.toRules()
	baseNow := base.Now
	wantSettle := base.Settle.toSettle()

	// Find exact substrings in baseText so replacements fail loudly if not found.
	mustReplace := func(old, repl string) []byte {
		t.Helper()
		if !strings.Contains(baseText, old) {
			t.Fatalf("base body does not contain %q", old)
		}
		return []byte(strings.Replace(baseText, old, repl, 1))
	}

	var parsedBase map[string]json.RawMessage
	if err := json.Unmarshal(baseBytes, &parsedBase); err != nil {
		t.Fatal(err)
	}
	var ticketStr string
	if err := json.Unmarshal(parsedBase["settlement_ticket"], &ticketStr); err != nil {
		t.Fatal(err)
	}
	escapedTicket := `\u0065` + ticketStr[1:]
	if ticketStr[0] != 'e' {
		t.Fatalf("expected ticket starting with 'e', got %q", ticketStr[:1])
	}

	tests := []struct {
		name   string
		body   []byte
		reason Reason
	}{
		// Accepted forms matching Python.
		{"compact_valid", baseBytes, ReasonNone},
		{"json_whitespace", append(append([]byte(" \t\r\n"), bytes.Replace(baseBytes, []byte(`":`), []byte(`" : `), 1)...), []byte(" \r\n\t")...), ReasonNone},
		{"neg_zero_raw_usage", mustReplace(`"cache_read_tokens":0`, `"cache_read_tokens":-0`), ReasonNone},
		{"neg_zero_request_fee", mustReplace(`"request_fee_micro":0`, `"request_fee_micro":-0`), ReasonNone},
		{"escaped_outer_key", mustReplace(`"observed":`, `"\u006fbserved":`), ReasonNone},
		{"escaped_ticket_char", mustReplace(`"`+ticketStr+`"`, `"`+escapedTicket+`"`), ReasonNone},

		// Valid JSON accepted by parse, then refused by a later check.
		{"non_ascii_observed_usage_type", mustReplace(`"observed":{`, `"observed":{"usage_type":"caf\u00e9",`), ReasonExcluded},
		{"non_ascii_utf8_observed_usage_type", mustReplace(`"observed":{`, `"observed":{"usage_type":"café",`), ReasonExcluded},
		{"valid_surrogate_pair_observed", mustReplace(`"observed":{`, `"observed":{"usage_type":"\ud83d\ude00",`), ReasonExcluded},
		{"escaped_nul_observed", mustReplace(`"observed":{`, `"observed":{"usage_type":"\u0000",`), ReasonExcluded},
		{"escaped_backslash_before_ud800", mustReplace(`"observed":{`, `"observed":{"usage_type":"\\ud800",`), ReasonExcluded},
		{"escaped_nul_ticket", mustReplace(`"`+ticketStr+`"`, `"\u0000"`), ReasonTicketForm},
		{"non_ascii_ticket", mustReplace(`"`+ticketStr+`"`, `"café"`), ReasonTicketForm},

		// Refused body shapes.
		{"empty_body", []byte(""), ReasonBody},
		{"whitespace_only", []byte(" \t\r\n "), ReasonBody},
		{"root_array", []byte("[]"), ReasonBody},
		{"root_null", []byte("null"), ReasonBody},
		{"root_number", []byte("123"), ReasonBody},
		{"root_string", []byte(`"hello"`), ReasonBody},
		{"root_bool", []byte("true"), ReasonBody},
		{"trailing_object", append(bytes.Clone(baseBytes), []byte(" {}")...), ReasonBody},
		{"trailing_number", append(bytes.Clone(baseBytes), []byte(" 1")...), ReasonBody},
		{"trailing_comma", append(bytes.Clone(baseBytes[:len(baseBytes)-1]), []byte(",}")...), ReasonBody},

		// Encoding and BOM.
		{"utf8_bom", append([]byte{0xef, 0xbb, 0xbf}, baseBytes...), ReasonBody},
		{"utf16_le_bom", append([]byte{0xff, 0xfe}, baseBytes...), ReasonBody},
		{"bomless_utf16_nul", []byte{'{', 0, '}', 0}, ReasonBody},
		{"raw_nul_suffix", append(bytes.Clone(baseBytes), 0), ReasonBody},
		{"raw_nul_in_ticket", mustReplace(`"`+ticketStr+`"`, "\"a\x00b\""), ReasonBody},
		{"invalid_utf8_ff", append([]byte{0xff}, baseBytes...), ReasonBody},
		{"invalid_utf8_in_ticket", mustReplace(`"`+ticketStr+`"`, "\"a\xffb\""), ReasonBody},
		{"invalid_utf8_surrogate_bytes", mustReplace(`"observed":{`, `"observed":{"usage_type":"\xed\xa0\x80",`), ReasonBody},

		// Non-JSON whitespace.
		{"form_feed_ws", append([]byte{0x0c}, baseBytes...), ReasonBody},
		{"vertical_tab_ws", append([]byte{0x0b}, baseBytes...), ReasonBody},
		{"nbsp_ws", append([]byte("\u00a0"), baseBytes...), ReasonBody},
		{"line_sep_ws", append([]byte("\u2028"), baseBytes...), ReasonBody},

		// Duplicate members at every depth.
		{"dup_outer_plain", append(bytes.Clone(baseBytes[:len(baseBytes)-1]), []byte(`,"observed":{}}`)...), ReasonBody},
		{"dup_outer_escaped", append(bytes.Clone(baseBytes[:len(baseBytes)-1]), []byte(`,"\u006fbserved":{}}`)...), ReasonBody},
		{"dup_snapshot_top", mustReplace(`"v":1`, `"v":1,"v":1`), ReasonBody},
		{"dup_snapshot_rates", mustReplace(`"input_micro_per_million":1000000`, `"input_micro_per_million":1000000,"input_micro_per_million":1000000`), ReasonBody},
		{"dup_terminal_top", mustReplace(`"charge_micro":1400`, `"charge_micro":1400,"charge_micro":1400`), ReasonBody},
		{"dup_terminal_usage", mustReplace(`"uncached_input_tokens":1000`, `"uncached_input_tokens":1000,"uncached_input_tokens":1000`), ReasonBody},
		{"dup_raw_usage", mustReplace(`"input_tokens":1000`, `"input_tokens":1000,"input_tokens":1000`), ReasonBody},
		{"dup_observed", mustReplace(`"observed":{`, `"observed":{"typed":true,"typed":true,`), ReasonBody},

		// Numbers: floats, exponents, non-finite, leading zero, plus, bool/string coercions, huge ints.
		{"float_1_0_raw_usage", mustReplace(`"input_tokens":1000`, `"input_tokens":1000.0`), ReasonBody},
		{"float_1e0_raw_usage", mustReplace(`"input_tokens":1000`, `"input_tokens":1e0`), ReasonBody},
		{"float_1e3_raw_usage", mustReplace(`"input_tokens":1000`, `"input_tokens":1e3`), ReasonBody},
		{"float_neg_zero_raw_usage", mustReplace(`"cache_read_tokens":0`, `"cache_read_tokens":-0.0`), ReasonBody},
		{"float_1e500_raw_usage", mustReplace(`"input_tokens":1000`, `"input_tokens":1e500`), ReasonBody},
		{"float_1_0_snapshot_v", mustReplace(`"v":1`, `"v":1.0`), ReasonBody},
		{"float_1_0_terminal_charge", mustReplace(`"charge_micro":1400`, `"charge_micro":1400.0`), ReasonBody},
		{"nan_raw_usage", mustReplace(`"input_tokens":1000`, `"input_tokens":NaN`), ReasonBody},
		{"inf_raw_usage", mustReplace(`"input_tokens":1000`, `"input_tokens":Infinity`), ReasonBody},
		{"neg_inf_raw_usage", mustReplace(`"input_tokens":1000`, `"input_tokens":-Infinity`), ReasonBody},
		{"plus_sign_int", mustReplace(`"input_tokens":1000`, `"input_tokens":+1000`), ReasonBody},
		{"leading_zero_int", mustReplace(`"cache_read_tokens":0`, `"cache_read_tokens":00`), ReasonBody},
		{"true_for_int_raw_usage", mustReplace(`"input_tokens":1000`, `"input_tokens":true`), ReasonBody},
		{"true_for_int_snapshot_v", mustReplace(`"v":1`, `"v":true`), ReasonBody},
		{"false_for_int_terminal_epoch", mustReplace(`"epoch":1`, `"epoch":false`), ReasonBody},
		{"int_for_bool_observed", mustReplace(`"observed":{`, `"observed":{"typed":1,`), ReasonBody},
		{"int_for_bool_terminal", mustReplace(`"streamed":false`, `"streamed":0`), ReasonBody},
		{"string_for_int_raw_usage", mustReplace(`"input_tokens":1000`, `"input_tokens":"1000"`), ReasonBody},
		{"negative_int_raw_usage", mustReplace(`"input_tokens":1000`, `"input_tokens":-1`), ReasonBody},
		{"int64_overflow", mustReplace(`"input_tokens":1000`, `"input_tokens":9223372036854775808`), ReasonBody},
		{"huge_int_5000_digits", mustReplace(`"input_tokens":1000`, `"input_tokens":`+strings.Repeat("9", 5000)), ReasonBody},

		// Lone surrogates and raw control characters.
		{"lone_high_surrogate_ticket", mustReplace(`"`+ticketStr+`"`, `"\ud800"`), ReasonBody},
		{"lone_high_surrogate_upper_ticket", mustReplace(`"`+ticketStr+`"`, `"\uDBFF"`), ReasonBody},
		{"lone_low_surrogate_ticket", mustReplace(`"`+ticketStr+`"`, `"\udc00"`), ReasonBody},
		{"lone_low_surrogate_upper_ticket", mustReplace(`"`+ticketStr+`"`, `"\uDFFF"`), ReasonBody},
		{"two_high_surrogates", mustReplace(`"`+ticketStr+`"`, `"\ud800\ud800"`), ReasonBody},
		{"high_x_low_surrogate", mustReplace(`"`+ticketStr+`"`, `"\ud800x\udc00"`), ReasonBody},
		{"high_escaped_backslash_low", mustReplace(`"`+ticketStr+`"`, `"\ud800\\udc00"`), ReasonBody},
		{"reversed_surrogate_pair", mustReplace(`"`+ticketStr+`"`, `"\udc00\ud800"`), ReasonBody},
		{"pair_plus_lone_low", mustReplace(`"`+ticketStr+`"`, `"\ud800\udc00\udfff"`), ReasonBody},
		{"escaped_backslash_hex_then_lone", mustReplace(`"`+ticketStr+`"`, `"\u005c\ud800"`), ReasonBody},
		{"lone_surrogate_outer_key", mustReplace(`"observed":`, `"\ud800":`), ReasonBody},
		{"lone_surrogate_observed_value", mustReplace(`"observed":{`, `"observed":{"usage_type":"\ud800",`), ReasonBody},
		{"raw_newline_in_string", mustReplace(`"observed":{`, "\"observed\":{\"usage_type\":\"a\nb\","), ReasonBody},

		// Excessive nesting depth.
		{"depth_70_snapshot", mustReplace(`"billing_snapshot":{`, `"billing_snapshot":`+strings.Repeat("[", 70)+strings.Repeat("]", 70)+`,"unused":{`), ReasonBody},
		{"depth_70_only_snapshot", []byte(`{"billing_snapshot":` + strings.Repeat("[", 70) + strings.Repeat("]", 70) + `,"settlement_ticket":"a","raw_usage":{},"observed":{},"terminal":{}}`), ReasonBody},
		{"depth_2000_only_snapshot", []byte(`{"billing_snapshot":` + strings.Repeat("[", 2000) + strings.Repeat("]", 2000) + `,"settlement_ticket":"a","raw_usage":{},"observed":{},"terminal":{}}`), ReasonBody},

		// Non-string settlement_ticket values.
		{"ticket_null", mustReplace(`"`+ticketStr+`"`, `null`), ReasonBody},
		{"ticket_bool", mustReplace(`"`+ticketStr+`"`, `true`), ReasonBody},
		{"ticket_array", mustReplace(`"`+ticketStr+`"`, `[]`), ReasonBody},
		{"ticket_object", mustReplace(`"`+ticketStr+`"`, `{}`), ReasonBody},
	}

	for _, tc := range tests {
		tc := tc
		t.Run(tc.name, func(t *testing.T) {
			got, reason := Read(tc.body, baseRules, baseNow)
			if reason != tc.reason {
				t.Fatalf("reason = %q, want %q", reason, tc.reason)
			}
			if tc.reason == ReasonNone {
				if got == nil || *got != wantSettle {
					t.Fatalf("accepted settle differed:\ngot:  %+v\nwant: %+v", got, wantSettle)
				}
			} else if got != nil {
				t.Fatalf("expected nil settle on %q, got %+v", reason, got)
			}
		})
	}
}

func TestReadCheckOrderAndKeyHandling(t *testing.T) {
	base := vectorNamed(t, "route_chat_completions_plain")
	baseRules := base.Rules.toRules()
	baseBytes := base.rawBody(t)
	baseNow := base.Now

	// A broken sibling key with a different kid must not interfere with the matching key.
	withBrokenSibling := baseRules
	withBrokenSibling.Keys = []Key{
		{Kid: "broken-unused-kid", PublicKey: "not-valid-base64==", Issuer: "x", Audience: "y"},
		baseRules.Keys[0],
	}
	got, reason := Read(baseBytes, withBrokenSibling, baseNow)
	if reason != ReasonNone || got == nil || *got != base.Settle.toSettle() {
		t.Fatalf("broken sibling key broke valid settle: got=%+v reason=%q", got, reason)
	}

	// Verify check precedence when two rules are violated at once.
	mutBody := func(fn func(map[string]any)) []byte {
		var m map[string]any
		if err := json.Unmarshal(baseBytes, &m); err != nil {
			t.Fatal(err)
		}
		fn(m)
		raw, err := json.Marshal(m)
		if err != nil {
			t.Fatal(err)
		}
		return raw
	}

	// Body shape beats ticket form.
	if _, r := Read([]byte(`{"settlement_ticket":"bad"}`), baseRules, baseNow); r != ReasonBody {
		t.Fatalf("body before ticket form: got %q", r)
	}
	// Ticket form beats ticket signature, including payload bytes with a backslash
	// before signature verification (detached_jws._json_bytes).
	if _, r := Read(mutBody(func(m map[string]any) { m["settlement_ticket"] = "not.a.valid.jws" }), Rules{}, baseNow); r != ReasonTicketForm {
		t.Fatalf("ticket form before signature: got %q", r)
	}
	var baseMap map[string]any
	if err := json.Unmarshal(baseBytes, &baseMap); err != nil {
		t.Fatal(err)
	}
	parts := strings.Split(baseMap["settlement_ticket"].(string), ".")
	badPayload := base64.RawURLEncoding.EncodeToString([]byte(`{"a":"\u0061"}`))
	if _, r := Read(mutBody(func(m map[string]any) { m["settlement_ticket"] = parts[0] + "." + badPayload + "." + parts[2] }), baseRules, baseNow); r != ReasonTicketForm {
		t.Fatalf("payload backslash before signature: got %q", r)
	}
	// Ticket signature beats expired/epoch/region.
	badSig := vectorNamed(t, "refuse_ticket_bad_signature")
	if _, r := Read(badSig.rawBody(t), Rules{Keys: baseRules.Keys, JournalRegion: "wrong", Epoch: 999}, baseNow+9999); r != ReasonTicketSig {
		t.Fatalf("signature before expiry/epoch/region: got %q", r)
	}
	// Ticket claims (future iat) beat refund and binding.
	if _, r := Read(mutBody(func(m map[string]any) {
		term := m["terminal"].(map[string]any)
		term["terminal_kind"] = "refund"
		term["charge_micro"] = 0
	}), baseRules, baseNow-1000); r != ReasonTicketClaims {
		t.Fatalf("future iat before refund: got %q", r)
	}
	// Audience beats refund and binding.
	wrongAud := vectorNamed(t, "refuse_audience_claim_wrong")
	if _, r := Read(wrongAud.rawBody(t), Rules{Keys: baseRules.Keys, JournalRegion: "wrong", Epoch: 999}, baseNow+9999); r != ReasonAudience {
		t.Fatalf("audience before expiry/epoch/region: got %q", r)
	}
	// Refund beats terminal binding and snapshot hash.
	if _, r := Read(mutBody(func(m map[string]any) {
		term := m["terminal"].(map[string]any)
		term["terminal_kind"] = "refund"
		term["charge_micro"] = 0
		term["workspace_id"] = "ws-other"
	}), baseRules, baseNow); r != ReasonRefund {
		t.Fatalf("refund before binding: got %q", r)
	}
	// Terminal binding beats snapshot hash.
	if _, r := Read(mutBody(func(m map[string]any) {
		m["terminal"].(map[string]any)["workspace_id"] = "ws-other"
		cands := m["billing_snapshot"].(map[string]any)["candidates"].([]any)
		cands[0].(map[string]any)["rates"].(map[string]any)["input_micro_per_million"] = 999
	}), baseRules, baseNow); r != ReasonTicketBinding {
		t.Fatalf("binding before snapshot hash: got %q", r)
	}
	// Snapshot hash beats exclusion.
	if _, r := Read(mutBody(func(m map[string]any) {
		cands := m["billing_snapshot"].(map[string]any)["candidates"].([]any)
		cands[0].(map[string]any)["rates"].(map[string]any)["input_micro_per_million"] = 999
		m["observed"].(map[string]any)["typed"] = false
	}), baseRules, baseNow); r != ReasonSnapshotHash {
		t.Fatalf("snapshot hash before exclusion: got %q", r)
	}
	// Exclusion beats decide off and price.
	decideCase := vectorNamed(t, "route_decide_plain")
	var decMap map[string]any
	if err := json.Unmarshal(decideCase.rawBody(t), &decMap); err != nil {
		t.Fatal(err)
	}
	decMap["observed"].(map[string]any)["app_markup"] = 1
	decBytes, err := json.Marshal(decMap)
	if err != nil {
		t.Fatal(err)
	}
	if _, r := Read(decBytes, Rules{Keys: baseRules.Keys, JournalRegion: baseRules.JournalRegion, Epoch: baseRules.Epoch, Decide: false}, baseNow); r != ReasonExcluded {
		t.Fatalf("exclusion before decide off: got %q", r)
	}
	// Decide off beats price.
	decMap["observed"].(map[string]any)["app_markup"] = 0
	decMap["terminal"].(map[string]any)["charge_micro"] = 999999
	decBytes, err = json.Marshal(decMap)
	if err != nil {
		t.Fatal(err)
	}
	if _, r := Read(decBytes, Rules{Keys: baseRules.Keys, JournalRegion: baseRules.JournalRegion, Epoch: baseRules.Epoch, Decide: false}, baseNow); r != ReasonDecideOff {
		t.Fatalf("decide off before price: got %q", r)
	}
	// Price mismatch beats usage mismatch.
	if _, r := Read(mutBody(func(m map[string]any) {
		m["terminal"].(map[string]any)["charge_micro"] = 999999
		m["raw_usage"].(map[string]any)["reasoning_tokens"] = 10
	}), baseRules, baseNow); r != ReasonPrice {
		t.Fatalf("price before usage: got %q", r)
	}
	// Usage mismatch beats expired ticket.
	if _, r := Read(mutBody(func(m map[string]any) {
		m["raw_usage"].(map[string]any)["reasoning_tokens"] = 10
	}), baseRules, base.Settle.Expires); r != ReasonUsage {
		t.Fatalf("usage before expired: got %q", r)
	}
	// Endpoint length bound (intent) beats expired ticket.
	longEP := vectorNamed(t, "refuse_body_endpoint_over_128")
	if _, r := Read(longEP.rawBody(t), longEP.Rules.toRules(), base.Settle.Expires); r != ReasonBody {
		t.Fatalf("endpoint over 128 before expired: got %q", r)
	}
	// Expired ticket beats epoch and journal region.
	if _, r := Read(baseBytes, Rules{Keys: baseRules.Keys, JournalRegion: "wrong", Epoch: 999}, base.Settle.Expires); r != ReasonExpired {
		t.Fatalf("expired before epoch: got %q", r)
	}
	// Epoch beats journal region.
	if _, r := Read(baseBytes, Rules{Keys: baseRules.Keys, JournalRegion: "wrong", Epoch: 999}, baseNow); r != ReasonEpoch {
		t.Fatalf("epoch before journal region: got %q", r)
	}
}

func BenchmarkRead(b *testing.B) {
	for _, name := range []string{"route_chat_completions_plain", "multi_candidate_middle", "tier_at_boundary"} {
		tc := vectorNamed(b, name)
		body := tc.rawBody(b)
		rules := tc.Rules.toRules()
		now := tc.Now
		b.Run(name, func(b *testing.B) {
			b.ReportAllocs()
			b.ResetTimer()
			for i := 0; i < b.N; i++ {
				got, reason := Read(body, rules, now)
				if reason != ReasonNone || got == nil {
					b.Fatalf("unexpected refusal %q", reason)
				}
			}
		})
	}
}
