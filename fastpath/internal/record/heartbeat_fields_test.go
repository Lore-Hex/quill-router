package record

import (
	"bytes"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
	"unicode"
)

func testAllZeroCounts() Counts { return Counts{} }

func testMaxCounts() Counts {
	return Counts{
		CacheCreationInputTokens: math.MaxInt64,
		CacheReadInputTokens:     math.MaxInt64,
		InputTokens:              math.MaxInt64,
		OutputTokens:             math.MaxInt64,
		PriceTierInputTokens:     math.MaxInt64,
		ReasoningTokens:          math.MaxInt64,
	}
}

func testCountsJSON(c Counts) string {
	b, err := json.Marshal(c)
	if err != nil {
		panic(err)
	}
	return string(b)
}

func makeHeartbeatWithPair(counts *Counts, endpoint string, usage []byte) Record {
	r := one()[Heartbeat]
	s := *r.Snapshot
	s.Usage = usage
	s.Counts = counts.Clone()
	s.Endpoint = endpoint
	r.Snapshot = &s
	return r
}

func makeHandoffWithPair(counts *Counts, endpoint string, usage []byte) Record {
	r := one()[Handoff]
	r.Holds = append([]HeldHold(nil), r.Holds...)
	s := *r.Holds[0].Snapshot
	s.Usage = usage
	s.Counts = counts.Clone()
	s.Endpoint = endpoint
	r.Holds[0].Snapshot = &s
	return r
}

// TestBaselineRecordsByteIdentical proves records without the new fields encode
// byte-identically to the bytes captured from the unmodified encoder prior to
// adding Counts and Endpoint (testdata/baseline_records_v1.json).
func TestBaselineRecordsByteIdentical(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("testdata", "baseline_records_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Version         int               `json:"version"`
		Records         map[string]string `json:"records"`
		HoldsDigestsHex map[string]string `json:"holds_digests_hex"`
		HeldHolds       map[string]string `json:"held_holds"`
		Snapshots       map[string]string `json:"snapshots"`
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Version != 1 || len(fixture.Records) != 15 {
		t.Fatalf("unexpected baseline fixture version=%d records=%d", fixture.Version, len(fixture.Records))
	}

	all := one()
	oth := others()
	hbFirstBoot := Record{
		Version: Version, Lease: "l", Epoch: 1, Seq: 1, Kind: Heartbeat, Auth: "a", Estimate: 10,
		Snapshot: &Snapshot{
			GatewaySeq: 1, Hash: make([]byte, DigestSize), Usage: []byte(`{"tokens":1}`),
			Running: 1, Deadline: time.Unix(0, 0).UTC(),
		},
		First: true, Basis: []byte("terms"), Boot: []byte("boot-1"),
	}
	hbCeil := all[Heartbeat]
	hbCeilSnap := *hbCeil.Snapshot
	hbCeilSnap.Running = 700
	hbCeilSnap.ReapDeadline = deadline.Add(4 * time.Minute)
	hbCeilSnap.Usage = []byte(`{"tokens":42}`)
	hbCeil.Ceiling = 800
	hbCeil.Snapshot = &hbCeilSnap

	hbZero := all[Heartbeat]
	hbZeroSnap := *hbZero.Snapshot
	hbZeroSnap.Running = 0
	hbZeroSnap.Usage = []byte(`{"tokens":0}`)
	hbZero.Snapshot = &hbZeroSnap

	hoCeil := all[Handoff]
	hoCeil.Holds = append([]HeldHold(nil), hoCeil.Holds...)
	hoCeilSnap := *hoCeil.Holds[0].Snapshot
	hoCeilSnap.Running = 700
	hoCeilSnap.ReapDeadline = deadline.Add(4 * time.Minute)
	hoCeilSnap.Usage = []byte(`{"tokens":42}`)
	hoCeil.Holds[0].Ceiling = 800
	hoCeil.Holds[0].Snapshot = &hoCeilSnap

	recs := map[string]Record{
		"hb":                         all[Heartbeat],
		"settle":                     all[Settle],
		"refund":                     all[Refund],
		"reap":                       all[Reap],
		"release":                    all[Release],
		"ckpt":                       all[Checkpoint],
		"handoff":                    all[Handoff],
		"manifest":                   all[Manifest],
		"tick":                       all[Tick],
		"later_hb":                   oth["a later heartbeat"],
		"final_ckpt":                 oth["a final checkpoint"],
		"hb_first_boot":              hbFirstBoot,
		"hb_ceiling_reap_floor":      hbCeil,
		"hb_zero_usage":              hbZero,
		"handoff_ceiling_reap_floor": hoCeil,
	}
	if len(recs) != len(fixture.Records) {
		t.Fatalf("record count mismatch: %d vs %d", len(recs), len(fixture.Records))
	}
	for name, r := range recs {
		want, ok := fixture.Records[name]
		if !ok {
			t.Fatalf("missing baseline fixture for %s", name)
		}
		got, err := Encode(r)
		if err != nil {
			t.Fatalf("Encode(%s): %v", name, err)
		}
		if string(got) != want {
			t.Errorf("%s bytes drifted:\ngot:  %s\nwant: %s", name, got, want)
		}
		decoded, err := Decode([]byte(want))
		if err != nil {
			t.Errorf("Decode(baseline %s): %v", name, err)
		}
		if !reflect.DeepEqual(decoded, r) {
			t.Errorf("Decode(baseline %s) mismatch:\ngot:  %+v\nwant: %+v", name, decoded, r)
		}
	}

	for name, holds := range map[string][]HeldHold{
		"handoff":                    all[Handoff].Holds,
		"handoff_ceiling_reap_floor": hoCeil.Holds,
	} {
		sum, err := HoldsDigest(holds)
		if err != nil {
			t.Fatalf("HoldsDigest(%s): %v", name, err)
		}
		if got := hex.EncodeToString(sum); got != fixture.HoldsDigestsHex[name] {
			t.Errorf("HoldsDigest(%s) = %s, want %s", name, got, fixture.HoldsDigestsHex[name])
		}
	}

	hashOne := func(h HeldHold) string {
		d := NewHoldsHasher()
		b, err := d.Add(h)
		if err != nil {
			t.Fatal(err)
		}
		return string(b)
	}
	for name, h := range map[string]HeldHold{
		"handoff_0":         all[Handoff].Holds[0],
		"handoff_1":         all[Handoff].Holds[1],
		"handoff_ceiling_0": hoCeil.Holds[0],
	} {
		if got := hashOne(h); got != fixture.HeldHolds[name] {
			t.Errorf("HeldHold(%s) drifted:\ngot:  %s\nwant: %s", name, got, fixture.HeldHolds[name])
		}
	}

	for name, s := range map[string]*Snapshot{
		"plain":           snapshot(),
		"with_reap_floor": hbCeil.Snapshot,
	} {
		got, err := json.Marshal(s)
		if err != nil {
			t.Fatal(err)
		}
		if string(got) != fixture.Snapshots[name] {
			t.Errorf("Snapshot(%s) drifted:\ngot:  %s\nwant: %s", name, got, fixture.Snapshots[name])
		}
		var back Snapshot
		if err := json.Unmarshal([]byte(fixture.Snapshots[name]), &back); err != nil {
			t.Errorf("Unmarshal(baseline snapshot %s): %v", name, err)
		}
		if !reflect.DeepEqual(&back, s) {
			t.Errorf("Unmarshal(baseline snapshot %s) mismatch", name)
		}
	}
}

func TestHeartbeatAndHandoffRoundTripWithFields(t *testing.T) {
	zero := testAllZeroCounts()
	maxC := testMaxCounts()
	cases := []struct {
		name     string
		counts   Counts
		endpoint string
		usage    string
	}{
		{"all_zero_ascii", zero, "ep-1", `{"tokens":0}`},
		{"max_int64_ascii", maxC, "ep-max", fmt.Sprintf(`{"tokens":%d}`, math.MaxInt64)},
		{"four_byte_utf8_128_runes_512_bytes", maxC, strings.Repeat("\U0001F600", 128), `{"tokens":12}`},
		{"interior_space", zero, "ep one two", `{"tokens":1}`},
		{"interior_nul", zero, "a\x00b", `{"tokens":1}`},
		{"interior_lf", zero, "a\nb", `{"tokens":1}`},
		{"interior_tab", zero, "a\tb", `{"tokens":1}`},
		{"interior_del", zero, "a\x7fb", `{"tokens":1}`},
		{"trailing_fs_0x1c", zero, "a\x1c", `{"tokens":1}`},
		{"all_fs_0x1c_128", maxC, strings.Repeat("\x1c", 128), `{"tokens":1}`},
		{"interior_u2028", zero, "a" + strings.Repeat("\u2028", 126) + "a", `{"tokens":1}`},
		{"interior_u2029", zero, "a" + strings.Repeat("\u2029", 126) + "a", `{"tokens":1}`},
		{"128_lt_html_escaped", zero, strings.Repeat("<", 128), `{"tokens":1}`},
		{"raw_utf8_non_bmp", zero, string([]byte{0xf0, 0x9f, 0x98, 0x80}), `{"tokens":1}`},
		{"genuine_fffd_rune", zero, "\uFFFD", `{"tokens":1}`},
		{"genuine_fffd_raw_utf8", zero, string([]byte{0xef, 0xbf, 0xbd}), `{"tokens":1}`},
		{"literal_backslash_uD800", zero, `\uD800`, `{"tokens":1}`},
		{"ascii_128", zero, strings.Repeat("z", 128), `{"tokens":5}`},
	}

	if got := len(`,"counts":` + testCountsJSON(zero)); got != 155 {
		t.Fatalf("all-zero counts field length = %d, want 155", got)
	}
	if got := len(`,"counts":` + testCountsJSON(maxC)); got != 263 {
		t.Fatalf("max counts field length = %d, want 263", got)
	}
	wantZeroJSON := `{"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"input_tokens":0,"output_tokens":0,"price_tier_input_tokens":0,"reasoning_tokens":0}`
	if got := testCountsJSON(zero); got != wantZeroJSON {
		t.Fatalf("all-zero counts JSON = %s, want %s", got, wantZeroJSON)
	}
	ltEncoded, err := json.Marshal(strings.Repeat("<", 128))
	if err != nil {
		t.Fatal(err)
	}
	if got := len(`,"endpoint":`) + len(ltEncoded); got != 782 {
		t.Fatalf("128 '<' endpoint field length = %d, want 782", got)
	}
	lsEncoded, err := json.Marshal("a" + strings.Repeat("\u2028", 126) + "a")
	if err != nil {
		t.Fatal(err)
	}
	if got := len(`,"endpoint":`) + len(lsEncoded); got != 772 {
		t.Fatalf("a+126*u2028+a endpoint field length = %d, want 772", got)
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			c := tc.counts
			for _, pair := range []struct {
				kind string
				rec  Record
			}{
				{"hb", makeHeartbeatWithPair(&c, tc.endpoint, []byte(tc.usage))},
				{"handoff", makeHandoffWithPair(&c, tc.endpoint, []byte(tc.usage))},
			} {
				raw, err := Encode(pair.rec)
				if err != nil {
					t.Fatalf("%s Encode: %v", pair.kind, err)
				}
				got, err := Decode(raw)
				if err != nil {
					t.Fatalf("%s Decode: %v", pair.kind, err)
				}
				if !reflect.DeepEqual(got, pair.rec) {
					t.Fatalf("%s round-trip mismatch:\ngot:  %+v\nwant: %+v", pair.kind, got, pair.rec)
				}
				var gotSnap *Snapshot
				if pair.kind == "hb" {
					gotSnap = got.Snapshot
				} else {
					gotSnap = got.Holds[0].Snapshot
					if _, err := HoldsDigest(pair.rec.Holds); err != nil {
						t.Fatalf("HoldsDigest: %v", err)
					}
					// Exercise the tr_lease_handoff.holds JSON path (json.Unmarshal into []HeldHold).
					chunkBytes, err := json.Marshal(pair.rec.Holds)
					if err != nil {
						t.Fatal(err)
					}
					var chunkHolds []HeldHold
					if err := json.Unmarshal(chunkBytes, &chunkHolds); err != nil {
						t.Fatalf("unmarshal handoff chunk: %v", err)
					}
					if !reflect.DeepEqual(chunkHolds, pair.rec.Holds) {
						t.Fatalf("handoff chunk round-trip mismatch")
					}
				}
				if gotSnap.Counts == nil || *gotSnap.Counts != tc.counts || gotSnap.Endpoint != tc.endpoint {
					t.Fatalf("%s decoded pair = (%+v, %q), want (%+v, %q)", pair.kind, gotSnap.Counts, gotSnap.Endpoint, tc.counts, tc.endpoint)
				}
			}
		})
	}
}

func TestCloneHelpers(t *testing.T) {
	var nilCounts *Counts
	if nilCounts.Clone() != nil {
		t.Fatal("nil Counts.Clone() should be nil")
	}
	c := &Counts{InputTokens: 7}
	cc := c.Clone()
	if cc == c || *cc != *c {
		t.Fatal("Counts.Clone() did not return independent equal copy")
	}
	cc.InputTokens = 99
	if c.InputTokens != 7 {
		t.Fatal("mutating cloned Counts changed original")
	}

	var nilSnap *ReapSnapshot
	if nilSnap.Clone() != nil {
		t.Fatal("nil ReapSnapshot.Clone() should be nil")
	}
	rs := &ReapSnapshot{Counts: *c, Endpoint: "ep", Charge: 42}
	rc := rs.Clone()
	if rc == rs || *rc != *rs {
		t.Fatal("ReapSnapshot.Clone() did not return independent equal copy")
	}
	rc.Counts.InputTokens = 88
	rc.Charge = 1
	if rs.Counts.InputTokens != 7 || rs.Charge != 42 {
		t.Fatal("mutating cloned ReapSnapshot changed original")
	}
}

func TestCanonicalEscapeDistinction(t *testing.T) {
	for _, tc := range []struct {
		raw  string
		want string
	}{
		{`"\uD83D\uDE00"`, "\U0001F600"},
		{`"\ud83d\ude00"`, "\U0001F600"},
		{`"\uD800\uDC00"`, "\U00010000"},
		{`"\uDBFF\uDFFF"`, "\U0010FFFF"},
		{"\"\xf0\x9f\x98\x80\"", "\U0001F600"},
		{`"\uFFFD"`, "\uFFFD"},
		{"\"\xef\xbf\xbd\"", "\uFFFD"},
		{`"\\uD800"`, `\uD800`},
		{`"a\u003cb"`, "a<b"},
		{" \t\"ep\"\r\n", "ep"},
	} {
		got, err := DecodeStrictEndpoint(json.RawMessage(tc.raw))
		if err != nil || got != tc.want {
			t.Errorf("DecodeStrictEndpoint(%s) = (%q, %v), want (%q, nil)", tc.raw, got, err, tc.want)
		}
	}

	c := testAllZeroCounts()
	rawEmoji := string([]byte{0xf0, 0x9f, 0x98, 0x80})
	for _, kind := range []string{"hb", "handoff"} {
		var rec Record
		if kind == "hb" {
			rec = makeHeartbeatWithPair(&c, rawEmoji, []byte(`{"tokens":1}`))
		} else {
			rec = makeHandoffWithPair(&c, rawEmoji, []byte(`{"tokens":1}`))
		}
		canon, err := Encode(rec)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := Decode(canon); err != nil {
			t.Fatalf("%s raw UTF-8 emoji rejected: %v", kind, err)
		}
		escaped := bytes.Replace(canon, []byte(rawEmoji), []byte(`\uD83D\uDE00`), 1)
		if bytes.Equal(escaped, canon) {
			t.Fatalf("%s expected raw UTF-8 emoji in canonical bytes", kind)
		}
		if _, err := Decode(escaped); err == nil {
			t.Errorf("%s record.Decode accepted non-canonical escaped surrogate pair", kind)
		}
	}

	// Direct Snapshot.UnmarshalJSON uses DecodeStrictEndpoint and accepts a valid surrogate pair.
	snapBytes, err := json.Marshal(makeHeartbeatWithPair(&c, rawEmoji, []byte(`{"tokens":1}`)).Snapshot)
	if err != nil {
		t.Fatal(err)
	}
	snapEscaped := bytes.Replace(snapBytes, []byte(rawEmoji), []byte(`\uD83D\uDE00`), 1)
	var snap Snapshot
	if err := json.Unmarshal(snapEscaped, &snap); err != nil || snap.Endpoint != rawEmoji {
		t.Fatalf("Snapshot.UnmarshalJSON escaped surrogate pair = (%q, %v), want (%q, nil)", snap.Endpoint, err, rawEmoji)
	}

	// record.Encode HTML-escapes '<'; raw '<' is rejected as non-canonical by record.Decode,
	// whereas HoldUsage keeps '<' unescaped and rejects '\u003c'.
	hbLT := makeHeartbeatWithPair(&c, "a<b", []byte(`{"tokens":1}`))
	canonLT, err := Encode(hbLT)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Contains(canonLT, []byte(`a\u003cb`)) {
		t.Fatalf("expected json.Marshal to escape '<' in record.Encode: %s", canonLT)
	}
	rawLT := bytes.Replace(canonLT, []byte(`a\u003cb`), []byte(`a<b`), 1)
	if _, err := Decode(rawLT); err == nil {
		t.Error("record.Decode accepted unescaped '<'")
	}
}

func TestStrictEndpointAndStringRejections(t *testing.T) {
	badStrings := []string{
		"",
		"   ",
		"null",
		"123",
		"true",
		`""a`,
		`"a""b"`,
		`"a" "b"`,
		`"unterminated`,
		`"\"`,
		`"\x41"`,
		`"\U00000041"`,
		`"\u123"`,
		`"\u123g"`,
		`"\uD800"`,
		`"\uDBFF"`,
		`"\uD83D"`,
		`"a\uD800b"`,
		`"\uDC00"`,
		`"\uDFFF"`,
		`"\uDE00"`,
		`"\uDC00\uD800"`,
		`"\uD800\uD800\uDC00"`,
		`"\uD83D\\uDE00"`,
		`"\uD83D\u0041"`,
		`"\uD83D\uDC0"`,
		`"\\\uD800"`,
		"\"a\x00b\"",
		"\"a\nb\"",
		"\"\xff\"",
		"\"a\x80b\"",
		"\"\xed\xa0\x80\"",
		"\xef\xbb\xbf\"a\"",
		"\v\"a\"",
	}
	for _, raw := range badStrings {
		if got, err := DecodeStrictString(json.RawMessage(raw)); err == nil {
			t.Errorf("DecodeStrictString(%x) succeeded with %q", raw, got)
		}
		if got, err := DecodeStrictEndpoint(json.RawMessage(raw)); err == nil {
			t.Errorf("DecodeStrictEndpoint(%x) succeeded with %q", raw, got)
		}
	}

	badEndpoints := []string{
		"",
		" ",
		"   ",
		"\t",
		"\n",
		"\r",
		"\u2028",
		"\u2029",
		" a",
		"a ",
		"\u2028a",
		"a\u2028",
		"\u2029a",
		"a\u2029",
		"\u00a0a",
		"a\u3000",
		strings.Repeat("a", 129),
		strings.Repeat("\U0001F600", 128) + "a", // 513 bytes, 129 runes
		strings.Repeat("\U0001F600", 129),       // 516 bytes, 129 runes
		strings.Repeat("a", 513),
		"\xff",
		"a\xfe",
		"\xed\xa0\x80",
	}
	c := testAllZeroCounts()
	for _, ep := range badEndpoints {
		if ValidEndpoint(ep) {
			t.Errorf("ValidEndpoint(%x) = true, want false", ep)
		}
		if _, err := Encode(makeHeartbeatWithPair(&c, ep, []byte(`{"tokens":1}`))); err == nil {
			t.Errorf("Encode(hb, ep=%x) succeeded", ep)
		}
		if _, err := Encode(makeHandoffWithPair(&c, ep, []byte(`{"tokens":1}`))); err == nil {
			t.Errorf("Encode(handoff, ep=%x) succeeded", ep)
		}
		if _, err := EncodeHoldUsage(&Snapshot{Usage: []byte(`{"tokens":1}`), Counts: &c, Endpoint: ep}); err == nil {
			t.Errorf("EncodeHoldUsage(ep=%x) succeeded", ep)
		}
		if raw, err := json.Marshal(ep); err == nil && ep != "\xff" && ep != "a\xfe" && ep != "\xed\xa0\x80" {
			if _, err := DecodeStrictEndpoint(raw); err == nil {
				t.Errorf("DecodeStrictEndpoint(%s) succeeded", raw)
			}
		}
	}
}

func TestUnicodeIsSpaceMatchesExact25CodePoints(t *testing.T) {
	want := map[rune]bool{
		0x0009: true, 0x000a: true, 0x000b: true, 0x000c: true, 0x000d: true,
		0x0020: true, 0x0085: true, 0x00a0: true, 0x1680: true,
		0x2000: true, 0x2001: true, 0x2002: true, 0x2003: true, 0x2004: true,
		0x2005: true, 0x2006: true, 0x2007: true, 0x2008: true, 0x2009: true,
		0x200a: true, 0x2028: true, 0x2029: true, 0x202f: true, 0x205f: true,
		0x3000: true,
	}
	if len(want) != 25 {
		t.Fatalf("expected 25 code points, got %d", len(want))
	}
	for r := rune(0); r <= unicode.MaxRune; r++ {
		if unicode.IsSpace(r) != want[r] {
			t.Errorf("unicode.IsSpace(U+%04X) = %v, want %v", r, unicode.IsSpace(r), want[r])
		}
	}
	for r := range want {
		s := string(r)
		if ValidEndpoint(s) || ValidEndpoint(s+"a") || ValidEndpoint("a"+s) {
			t.Errorf("ValidEndpoint accepted leading/trailing/only U+%04X", r)
		}
		if !ValidEndpoint("a" + s + "b") {
			t.Errorf("ValidEndpoint rejected interior U+%04X", r)
		}
	}
	for r := rune(0x1c); r <= 0x1f; r++ {
		if !ValidEndpoint("a" + string(r)) {
			t.Errorf("ValidEndpoint rejected trailing U+%04X", r)
		}
	}
}

func TestParseStrictUint63(t *testing.T) {
	for _, tc := range []struct {
		raw  string
		want int64
	}{
		{"0", 0},
		{" 0\r\n", 0},
		{"1", 1},
		{"42", 42},
		{"9007199254740993", (1 << 53) + 1},
		{"9223372036854775807", math.MaxInt64},
	} {
		got, err := ParseStrictUint63(json.RawMessage(tc.raw))
		if err != nil || got != tc.want {
			t.Errorf("ParseStrictUint63(%q) = (%d, %v), want (%d, nil)", tc.raw, got, err, tc.want)
		}
	}
	for _, raw := range []string{
		"", " ", "-0", "-1", "+0", "+1", "00", "01", "1.0", "0.0", "-0.0",
		"1e2", "1E2", "1e0", "9223372036854775808", "99999999999999999999",
		"null", "true", "false", `"0"`, `"1"`, "NaN", "Infinity", "1 0", "\v1", "\f1", "1_0",
	} {
		if got, err := ParseStrictUint63(json.RawMessage(raw)); err == nil {
			t.Errorf("ParseStrictUint63(%q) = %d, want error", raw, got)
		}
	}
}

func TestScanAndDecodeStrictObject(t *testing.T) {
	// Empty object and nested syntax preservation.
	empty, err := DecodeStrictObject([]byte(" \t{\r\n} "))
	if err != nil || len(empty) != 0 {
		t.Fatalf("empty object: %v %v", empty, err)
	}
	fields, err := DecodeStrictObject([]byte(`{"a": [1, 2, true, false, null, -0.5e+2], "b": {"x": "y"}, "\uD83D\uDE00": 1}`))
	if err != nil {
		t.Fatalf("valid object: %v", err)
	}
	if string(fields["a"]) != `[1, 2, true, false, null, -0.5e+2]` || string(fields["b"]) != `{"x": "y"}` || string(fields["\U0001F600"]) != `1` {
		t.Fatalf("unexpected raw slices: %+v", fields)
	}

	// Opaque value keys allow raw invalid UTF-8 while keeping balanced RFC 8259 syntax and strict keys.
	opaqueInput := []byte("{\"a\":\"ok\",\"work\":{\"endpoint\":\"\xff\"},\"extra\":\"\\uD800\"}")
	if _, err := DecodeStrictObject(opaqueInput); err == nil {
		t.Fatal("DecodeStrictObject accepted raw 0xff")
	}
	if _, err := ScanStrictObject(opaqueInput); err == nil {
		t.Fatal("ScanStrictObject without opaque keys accepted raw 0xff")
	}
	got, err := ScanStrictObject(opaqueInput, "work")
	if err != nil {
		t.Fatalf("ScanStrictObject with opaque work: %v", err)
	}
	if !bytes.Equal(got["work"], []byte("{\"endpoint\":\"\xff\"}")) {
		t.Fatalf("opaque work bytes mutated: %x", got["work"])
	}
	if string(got["extra"]) != `"\uD800"` {
		t.Fatalf("non-opaque ASCII-escaped lone surrogate should pass raw UTF-8 check: %s", got["extra"])
	}

	// Nested winners opaque slice (as used by store decodePackStrict).
	packInput := []byte("{\"v\":1,\"winners\":[{\"a\":\"gwa-1\",\"work\":\"\xff\"}]}")
	if _, err := DecodeStrictObject(packInput); err == nil {
		t.Fatal("DecodeStrictObject accepted raw 0xff in winners")
	}
	if _, err := ScanStrictObject(packInput, "winners"); err != nil {
		t.Fatalf("ScanStrictObject(winners): %v", err)
	}
	// An opaque value keeps its exact bytes, nested duplicate keys included.
	dupInput := []byte(`{"\u0061":1,"work":{"k":1,"k":2}}`)
	dupInner, err := ScanStrictObject(dupInput, "work")
	if err != nil {
		t.Fatalf("ScanStrictObject escaped key and nested dup in opaque work: %v", err)
	}
	if string(dupInner["a"]) != "1" || string(dupInner["work"]) != `{"k":1,"k":2}` {
		t.Fatalf("unexpected dupInner: %+v", dupInner)
	}
	// Writing past a value's end leaves the input as it was.
	_ = append(dupInner["work"], "overwritten"...)
	if string(dupInput) != `{"\u0061":1,"work":{"k":1,"k":2}}` {
		t.Fatalf("appending to a value changed the input: %s", dupInput)
	}

	bad := [][]byte{
		nil,
		{},
		[]byte("null"),
		[]byte("[]"),
		[]byte(`"x"`),
		[]byte("1"),
		[]byte("true"),
		[]byte("\xef\xbb\xbf{}"),
		[]byte("{}{}"),
		[]byte("{}}"),
		[]byte("{} a"),
		[]byte("{a:1}"),
		[]byte(`{"a":1,}`),
		[]byte(`{"a":[1,]}`),
		[]byte(`{"a":}`),
		[]byte(`{"a" 1}`),
		[]byte(`{"a":1`),
		[]byte(`{"a":01}`),
		[]byte(`{"a":1.}`),
		[]byte(`{"a":1e}`),
		[]byte(`{"a":1e+}`),
		[]byte(`{"a":-}`),
		[]byte(`{"a":+1}`),
		[]byte(`{"a":NaN}`),
		[]byte(`{"a":tru}`),
		[]byte(`{"a":truex}`),
		[]byte(`{"a":fals}`),
		[]byte(`{"a":nul}`),
		[]byte(`{"a":1,"a":2}`),
		[]byte(`{"a":1,"\u0061":2}`),
		[]byte("{\"\\uD83D\\uDE00\":1,\"\xf0\x9f\x98\x80\":2}"),
		[]byte("{\"\xff\":1}"),
		[]byte(`{"\uD800":1}`),
		[]byte(`{"\uDC00":1}`),
		[]byte(`{"\uDC00\uD800":1}`),
		[]byte("{\"work\":\"\xff\",\"work\":\"ok\"}"),
		[]byte("{\"work\":{"),
		[]byte("{\"work\":\"\xff\x00\"}"),
		[]byte("{\"work\":\xff1}"),
		[]byte(`{"work":{"k":1,}}`),
		[]byte("{\"other\":\"\xff\"}"),
		[]byte("{\"other\":{\"nested\":\"\xff\"}}"),
		[]byte("{\"other\":[\"\xff\"]}"),
		append([]byte(`{"work":`), append(bytes.Repeat([]byte("["), 10000+5), append(bytes.Repeat([]byte("]"), 10000+5), '}')...)...),
	}
	for _, raw := range bad {
		if _, err := ScanStrictObject(raw, "work"); err == nil {
			t.Errorf("ScanStrictObject(%q) succeeded, want error", raw)
		}
		if _, err := DecodeStrictObject(raw); err == nil {
			t.Errorf("DecodeStrictObject(%q) succeeded, want error", raw)
		}
	}
}

func TestCountsAndReapSnapshotValidation(t *testing.T) {
	// Counts.Valid rejects any negative field.
	for i := 0; i < 6; i++ {
		c := testMaxCounts()
		switch i {
		case 0:
			c.CacheCreationInputTokens = -1
		case 1:
			c.CacheReadInputTokens = -1
		case 2:
			c.InputTokens = -1
		case 3:
			c.OutputTokens = -1
		case 4:
			c.PriceTierInputTokens = -1
		case 5:
			c.ReasoningTokens = -1
		}
		if c.Valid() {
			t.Errorf("Counts.Valid() = true for negative field %d", i)
		}
		if _, err := Encode(makeHeartbeatWithPair(&c, "ep", []byte(`{"tokens":1}`))); err == nil {
			t.Errorf("Encode(hb) accepted negative count field %d", i)
		}
		if _, err := Encode(makeHandoffWithPair(&c, "ep", []byte(`{"tokens":1}`))); err == nil {
			t.Errorf("Encode(handoff) accepted negative count field %d", i)
		}
	}

	validCounts := testCountsJSON(testAllZeroCounts())
	keys := []string{
		"cache_creation_input_tokens", "cache_read_input_tokens", "input_tokens",
		"output_tokens", "price_tier_input_tokens", "reasoning_tokens",
	}
	badCounts := []string{
		"null", "[]", "{}", "\xef\xbb\xbf" + validCounts, validCounts + " {}",
		validCounts[:len(validCounts)-1] + `,"extra":0}`,
		validCounts[:len(validCounts)-1] + `,"input_tokens":0}`,
		strings.Replace(validCounts, `"input_tokens"`, `"Input_Tokens"`, 1),
		strings.Replace(validCounts, `"input_tokens"`, `"input_token\u017f"`, 1),
		strings.Replace(validCounts, `"input_tokens"`, `"input_to\u212aens"`, 1),
		strings.Replace(validCounts, `"input_tokens":0`, `"input_tokens":-1`, 1),
		strings.Replace(validCounts, `"input_tokens":0`, `"input_tokens":-0`, 1),
		strings.Replace(validCounts, `"input_tokens":0`, `"input_tokens":1.0`, 1),
		strings.Replace(validCounts, `"input_tokens":0`, `"input_tokens":1e2`, 1),
		strings.Replace(validCounts, `"input_tokens":0`, `"input_tokens":01`, 1),
		strings.Replace(validCounts, `"input_tokens":0`, `"input_tokens":+1`, 1),
		strings.Replace(validCounts, `"input_tokens":0`, `"input_tokens":9223372036854775808`, 1),
		strings.Replace(validCounts, `"input_tokens":0`, `"input_tokens":null`, 1),
		strings.Replace(validCounts, `"input_tokens":0`, `"input_tokens":"0"`, 1),
		strings.Replace(validCounts, `"input_tokens":0`, `"input_tokens":true`, 1),
		strings.Replace(validCounts, `"input_tokens"`, `"\uD800"`, 1),
		strings.Replace(validCounts, `"input_tokens"`, "\"\xff\"", 1),
	}
	for _, k := range keys {
		// Remove one key.
		m := map[string]int64{}
		for _, kk := range keys {
			if kk != k {
				m[kk] = 0
			}
		}
		b, _ := json.Marshal(m)
		badCounts = append(badCounts, string(b))
	}
	for _, raw := range badCounts {
		if _, err := DecodeCounts([]byte(raw)); err == nil {
			t.Errorf("DecodeCounts(%q) succeeded", raw)
		}
		sentinel := Counts{InputTokens: 123}
		if err := sentinel.UnmarshalJSON([]byte(raw)); err == nil {
			t.Errorf("Counts.UnmarshalJSON(%q) succeeded", raw)
		}
		if sentinel.InputTokens != 123 {
			t.Errorf("Counts.UnmarshalJSON(%q) mutated receiver on error", raw)
		}
	}

	// DecodeCounts accepts any key order (canonical order is enforced by record.Decode and DecodeHoldUsage).
	reorderedCounts := `{"reasoning_tokens":6,"price_tier_input_tokens":5,"output_tokens":4,"input_tokens":3,"cache_read_input_tokens":2,"cache_creation_input_tokens":1}`
	gotCounts, err := DecodeCounts([]byte(reorderedCounts))
	if err != nil || gotCounts != (Counts{1, 2, 3, 4, 5, 6}) {
		t.Fatalf("DecodeCounts(reordered) = (%+v, %v)", gotCounts, err)
	}

	// ReapSnapshot round-trip, key-order acceptance on decode, and canonical marshal with charge 0.
	validRS := fmt.Sprintf(`{"counts":%s,"endpoint":"ep-1","charge":0}`, validCounts)
	var rs ReapSnapshot
	if err := json.Unmarshal([]byte(validRS), &rs); err != nil || rs.Endpoint != "ep-1" || rs.Charge != 0 {
		t.Fatalf("ReapSnapshot valid decode: %+v %v", rs, err)
	}
	marshaledRS, err := json.Marshal(rs)
	if err != nil || string(marshaledRS) != validRS {
		t.Fatalf("ReapSnapshot marshal = (%s, %v), want %s", marshaledRS, err, validRS)
	}
	reorderedRS := fmt.Sprintf(`{"charge":7,"endpoint":"ep-2","counts":%s}`, reorderedCounts)
	var rs2 ReapSnapshot
	if err := json.Unmarshal([]byte(reorderedRS), &rs2); err != nil || rs2.Charge != 7 || rs2.Endpoint != "ep-2" || rs2.Counts != (Counts{1, 2, 3, 4, 5, 6}) {
		t.Fatalf("ReapSnapshot reordered decode = (%+v, %v)", rs2, err)
	}
	badRS := []string{
		"null", "[]", "{}", "\xef\xbb\xbf" + validRS,
		fmt.Sprintf(`{"counts":%s,"endpoint":"ep-1"}`, validCounts),
		fmt.Sprintf(`{"counts":%s,"charge":0}`, validCounts),
		`{"endpoint":"ep-1","charge":0}`,
		validRS[:len(validRS)-1] + `,"extra":1}`,
		validRS[:len(validRS)-1] + `,"charge":0}`,
		strings.Replace(validRS, `"charge"`, `"Charge"`, 1),
		strings.Replace(validRS, `"counts"`, `"count\u017f"`, 1),
		strings.Replace(validRS, `"endpoint"`, `"Endpoint"`, 1),
		`{"counts":null,"endpoint":"ep-1","charge":0}`,
		fmt.Sprintf(`{"counts":%s,"endpoint":null,"charge":0}`, validCounts),
		fmt.Sprintf(`{"counts":%s,"endpoint":"ep-1","charge":null}`, validCounts),
		fmt.Sprintf(`{"counts":%s,"endpoint":"","charge":0}`, validCounts),
		fmt.Sprintf(`{"counts":%s,"endpoint":"\uD800","charge":0}`, validCounts),
		fmt.Sprintf(`{"counts":%s,"endpoint":"`+"\xff"+`","charge":0}`, validCounts),
		fmt.Sprintf(`{"counts":%s,"endpoint":"ep-1","charge":-0}`, validCounts),
		fmt.Sprintf(`{"counts":%s,"endpoint":"ep-1","charge":-1}`, validCounts),
		fmt.Sprintf(`{"counts":%s,"endpoint":"ep-1","charge":1.0}`, validCounts),
		fmt.Sprintf(`{"counts":%s,"endpoint":"ep-1","charge":01}`, validCounts),
		fmt.Sprintf(`{"counts":%s,"endpoint":"ep-1","charge":9223372036854775808}`, validCounts),
	}
	for _, raw := range badRS {
		sentinel := ReapSnapshot{Endpoint: "keep", Charge: 9}
		if err := sentinel.UnmarshalJSON([]byte(raw)); err == nil {
			t.Errorf("ReapSnapshot.UnmarshalJSON(%q) succeeded", raw)
		}
		if sentinel.Endpoint != "keep" || sentinel.Charge != 9 {
			t.Errorf("ReapSnapshot.UnmarshalJSON(%q) mutated receiver on error", raw)
		}
	}
}

func TestSnapshotAndRecordStrictRejections(t *testing.T) {
	c := testAllZeroCounts()
	// Half-set pairs in Go structs.
	for _, bad := range []struct {
		name string
		rec  Record
	}{
		{"hb_counts_only", makeHeartbeatWithPair(&c, "", []byte(`{"tokens":1}`))},
		{"hb_endpoint_only", makeHeartbeatWithPair(nil, "ep", []byte(`{"tokens":1}`))},
		{"handoff_counts_only", makeHandoffWithPair(&c, "", []byte(`{"tokens":1}`))},
		{"handoff_endpoint_only", makeHandoffWithPair(nil, "ep", []byte(`{"tokens":1}`))},
	} {
		if _, err := Encode(bad.rec); err == nil {
			t.Errorf("Encode(%s) succeeded", bad.name)
		}
		if bad.rec.Kind == Handoff {
			if _, err := HoldsDigest(bad.rec.Holds); err == nil {
				t.Errorf("HoldsDigest(%s) succeeded", bad.name)
			}
		}
	}

	// Snapshot.UnmarshalJSON all 8 knownKeys (wrong-case) and all 8 noNullKeys (null).
	baseSnap := makeHeartbeatWithPair(&c, "ep-1", []byte(`{"tokens":1}`)).Snapshot
	baseSnap.ReapDeadline = deadline.Add(time.Minute)
	baseJSON, err := json.Marshal(baseSnap)
	if err != nil {
		t.Fatal(err)
	}
	baseStr := string(baseJSON)

	// Verify receiver is replaced cleanly (clearing optional fields when omitted).
	plainJSON, err := json.Marshal(snapshot())
	if err != nil {
		t.Fatal(err)
	}
	reused := *baseSnap
	if err := json.Unmarshal(plainJSON, &reused); err != nil {
		t.Fatalf("unmarshal plain over reused: %v", err)
	}
	if reused.Counts != nil || reused.Endpoint != "" || !reused.ReapDeadline.IsZero() {
		t.Fatalf("reused snapshot retained stale optional fields: %+v", reused)
	}

	badSnaps := []string{
		"null",
		"[]",
		"\xef\xbb\xbf" + baseStr,
		baseStr + " {}",
		baseStr[:len(baseStr)-1] + `,"extra":1}`,
		baseStr[:len(baseStr)-1] + `,"endpoint":"ep-2"}`,
		strings.Replace(baseStr, `"gseq":3`, `"gseq":-0`, 1),
		strings.Replace(baseStr, `"gseq":3`, `"gseq":03`, 1),
		strings.Replace(baseStr, `"gseq":3`, `"gseq":3.0`, 1),
		strings.Replace(baseStr, `"run":120`, `"run":-0`, 1),
		strings.Replace(baseStr, `"run":120`, `"run":1.2e2`, 1),
		strings.Replace(baseStr, `"run":120`, `"run":+120`, 1),
		strings.Replace(baseStr, `,"endpoint":"ep-1"`, "", 1),
		strings.Replace(baseStr, `,"counts":`+testCountsJSON(c), "", 1),
		strings.Replace(baseStr, `"endpoint":"ep-1"`, `"endpoint":""`, 1),
		strings.Replace(baseStr, `"endpoint":"ep-1"`, `"endpoint":"\uD800"`, 1),
		strings.Replace(baseStr, `"endpoint":"ep-1"`, "\"endpoint\":\"\xff\"", 1),
		strings.Replace(baseStr, `"endpoint":"ep-1"`, `"endpoint":" ep-1"`, 1),
		strings.Replace(baseStr, `"gseq"`, `"Gseq"`, 1),
		strings.Replace(baseStr, `"gseq"`, `"g\u017feq"`, 1),
		strings.Replace(baseStr, `"hash"`, `"ha\u017fh"`, 1),
		strings.Replace(baseStr, `"usage"`, `"u\u017fage"`, 1),
		strings.Replace(baseStr, `"run"`, `"Run"`, 1),
		strings.Replace(baseStr, `"deadline"`, `"Deadline"`, 1),
		strings.Replace(baseStr, `"reap_deadline"`, `"Reap_Deadline"`, 1),
		strings.Replace(baseStr, `"counts"`, `"count\u017f"`, 1),
		strings.Replace(baseStr, `"endpoint"`, `"Endpoint"`, 1),
		strings.Replace(baseStr, `"gseq":3`, `"gseq":null`, 1),
		strings.Replace(baseStr, `"hash":"zc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc0="`, `"hash":null`, 1),
		strings.Replace(baseStr, `"usage":"eyJ0b2tlbnMiOjF9"`, `"usage":null`, 1),
		strings.Replace(baseStr, `"run":120`, `"run":null`, 1),
		strings.Replace(baseStr, `"deadline":"2026-10-08T02:20:00Z"`, `"deadline":null`, 1),
		strings.Replace(baseStr, `"reap_deadline":"2026-10-08T02:21:00Z"`, `"reap_deadline":null`, 1),
		strings.Replace(baseStr, `"counts":`+testCountsJSON(c), `"counts":null`, 1),
		strings.Replace(baseStr, `"endpoint":"ep-1"`, `"endpoint":null`, 1),
		strings.Replace(baseStr, `"gseq"`, `"\uD800"`, 1),
		strings.Replace(baseStr, `"gseq"`, "\"\xff\"", 1),
	}
	for _, raw := range badSnaps {
		if raw == baseStr {
			t.Fatalf("test replacement was a no-op")
		}
		sentinel := Snapshot{GatewaySeq: 77, Endpoint: "keep"}
		if err := sentinel.UnmarshalJSON([]byte(raw)); err == nil {
			t.Errorf("Snapshot.UnmarshalJSON(%q) succeeded", raw)
		}
		if sentinel.GatewaySeq != 77 || sentinel.Endpoint != "keep" {
			t.Errorf("Snapshot.UnmarshalJSON(%q) mutated receiver on error", raw)
		}
	}

	// tr_lease_handoff.holds chunk unmarshal rejects bad nested Snapshot.
	for _, rawSnap := range []string{
		strings.Replace(baseStr, `"counts":`+testCountsJSON(c), `"counts":null`, 1),
		strings.Replace(baseStr, `,"endpoint":"ep-1"`, "", 1),
		strings.Replace(baseStr, `"gseq"`, `"g\u017feq"`, 1),
		strings.Replace(baseStr, `"endpoint":"ep-1"`, `"endpoint":"\uD800"`, 1),
		strings.Replace(baseStr, `"endpoint":"ep-1"`, "\"endpoint\":\"\xff\"", 1),
	} {
		chunk := fmt.Sprintf(`[{"a":"gwa-5","est":500,"deadline":"2026-10-08T02:20:00Z","boot":"Ym9vdA==","hb":%s,"snap":1,"basis":"eyJtb2RlbCI6Im0ifQ=="}]`, rawSnap)
		var holds []HeldHold
		if err := json.Unmarshal([]byte(chunk), &holds); err == nil {
			t.Errorf("handoff chunk unmarshal accepted invalid snapshot: %s", rawSnap)
		}
	}

	// record.Decode rejects non-canonical key order, BOM, null/dup/wrong-case/missing/extra on hb and handoff.
	countsJSON := testCountsJSON(c)
	swappedCounts := strings.Replace(countsJSON, `"input_tokens":0,"output_tokens":0`, `"output_tokens":0,"input_tokens":0`, 1)
	for _, rec := range []Record{
		makeHeartbeatWithPair(&c, "ep-1", []byte(`{"tokens":1}`)),
		makeHandoffWithPair(&c, "ep-1", []byte(`{"tokens":1}`)),
	} {
		canon, err := Encode(rec)
		if err != nil {
			t.Fatal(err)
		}
		cs := string(canon)
		pair := `"counts":` + countsJSON + `,"endpoint":"ep-1"`
		swappedPair := `"endpoint":"ep-1","counts":` + countsJSON
		for name, mut := range map[string]string{
			"bom":                 "\xef\xbb\xbf" + cs,
			"swapped_pair_order":  strings.Replace(cs, pair, swappedPair, 1),
			"swapped_counts":      strings.Replace(cs, countsJSON, swappedCounts, 1),
			"null_counts":         strings.Replace(cs, `"counts":`+countsJSON, `"counts":null`, 1),
			"null_endpoint":       strings.Replace(cs, `"endpoint":"ep-1"`, `"endpoint":null`, 1),
			"empty_endpoint":      strings.Replace(cs, `"endpoint":"ep-1"`, `"endpoint":""`, 1),
			"missing_run":         strings.Replace(cs, `"run":120,`, "", 1),
			"extra_snap_field":    strings.Replace(cs, `"endpoint":"ep-1"`, `"endpoint":"ep-1","z":1`, 1),
			"dup_endpoint":        strings.Replace(cs, `"endpoint":"ep-1"`, `"endpoint":"ep-1","endpoint":"ep-1"`, 1),
			"wrong_case_endpoint": strings.Replace(cs, `"endpoint":"ep-1"`, `"Endpoint":"ep-1"`, 1),
			"fold_case_gseq":      strings.Replace(cs, `"gseq":3`, `"g\u017feq":3`, 1),
			"fold_case_counts":    strings.Replace(cs, `"counts":`, `"count\u017f":`, 1),
			"neg_zero_count":      strings.Replace(cs, `"input_tokens":0`, `"input_tokens":-0`, 1),
			"null_hb":             strings.Replace(cs, `"hb":{`, `"hb":null,"hb":{`, 1),
		} {
			if mut == cs {
				t.Fatalf("%s/%s: replacement was a no-op", rec.Kind, name)
			}
			if _, err := Decode([]byte(mut)); err == nil {
				t.Errorf("Decode(%s/%s) succeeded", rec.Kind, name)
			}
		}
	}
	// Handoff hold without snapshot must reject explicit "hb":null.
	hoPlain, err := Encode(one()[Handoff])
	if err != nil {
		t.Fatal(err)
	}
	hoNullHB := bytes.Replace(hoPlain, []byte(`"a":"gwa-6",`), []byte(`"a":"gwa-6","hb":null,`), 1)
	if _, err := Decode(hoNullHB); err == nil {
		t.Error("Decode(handoff) accepted explicit null hb on held hold")
	}
	// ReapDeadline combined with Counts/Endpoint round-trips cleanly.
	both := makeHeartbeatWithPair(&c, "ep-1", []byte(`{"tokens":1}`))
	both.Snapshot.ReapDeadline = deadline.Add(time.Minute)
	if b, err := Encode(both); err != nil {
		t.Fatal(err)
	} else if got, err := Decode(b); err != nil || !reflect.DeepEqual(got, both) {
		t.Fatalf("ReapDeadline+pair round-trip: %+v %v", got, err)
	}
}

func TestHoldUsageEncodeDecodeAndExactSizes(t *testing.T) {
	if MaxWrappedUsageBytes != 1077 {
		t.Fatalf("MaxWrappedUsageBytes = %d, want 1077", MaxWrappedUsageBytes)
	}
	if out, err := EncodeHoldUsage(nil); err != nil || out != nil {
		t.Fatalf("EncodeHoldUsage(nil) = (%v, %v), want (nil, nil)", out, err)
	}
	for _, empty := range [][]byte{nil, {}} {
		u, c, ep, err := DecodeHoldUsage(empty)
		if err != nil || u != nil || c != nil || ep != "" {
			t.Fatalf("DecodeHoldUsage(%#v) = (%v, %v, %q, %v)", empty, u, c, ep, err)
		}
	}

	// Legacy '{' bytes pass through unchanged, including > MaxWrappedUsageBytes.
	bigLegacy := []byte(`{"pad":"` + strings.Repeat("x", 1500) + `"}`)
	for _, legacy := range [][]byte{[]byte(`{}`), []byte(`{"tokens":5}`), []byte(`{"out":40}`), bigLegacy} {
		enc, err := EncodeHoldUsage(&Snapshot{Usage: legacy})
		if err != nil || !bytes.Equal(enc, legacy) {
			t.Fatalf("EncodeHoldUsage(legacy %d B) = (%d B, %v)", len(legacy), len(enc), err)
		}
		u, c, ep, err := DecodeHoldUsage(enc)
		if err != nil || !bytes.Equal(u, legacy) || c != nil || ep != "" {
			t.Fatalf("DecodeHoldUsage(legacy %d B) = (%d B, %v, %q, %v)", len(legacy), len(u), c, ep, err)
		}
	}

	// Exact byte-size assertions from the plan: 184 / 216 / 311 / 437 / 565 / 821 / 1077 B.
	zero := testAllZeroCounts()
	typical := Counts{
		CacheCreationInputTokens: 1,
		CacheReadInputTokens:     100,
		InputTokens:              500,
		OutputTokens:             500,
	}
	maxC := testMaxCounts()
	sizeCases := []struct {
		name     string
		counts   Counts
		endpoint string
		tokens   int64
		wantLen  int
	}{
		{"min_184", zero, "a", 0, 184},
		{"typical_216", typical, strings.Repeat("e", 24), 1000, 216},
		{"128_lt_zero_311", zero, strings.Repeat("<", 128), 0, 311},
		{"128_ascii_max_437", maxC, strings.Repeat("a", 128), math.MaxInt64, 437},
		{"128_lt_max_437", maxC, strings.Repeat("<", 128), math.MaxInt64, 437},
		{"128_gt_max_437", maxC, strings.Repeat(">", 128), math.MaxInt64, 437},
		{"128_amp_max_437", maxC, strings.Repeat("&", 128), math.MaxInt64, 437},
		{"128_quote_max_565", maxC, strings.Repeat(`"`, 128), math.MaxInt64, 565},
		{"128_backslash_max_565", maxC, strings.Repeat(`\`, 128), math.MaxInt64, 565},
		{"128_4b_utf8_max_821", maxC, strings.Repeat("\U0001F600", 128), math.MaxInt64, 821},
		{"128_c0_0x1c_max_1077", maxC, strings.Repeat("\x1c", 128), math.MaxInt64, 1077},
		{"128_c0_0x00_max_1077", maxC, strings.Repeat("\x00", 128), math.MaxInt64, 1077},
		{"interior_u2028_zero_941", zero, "a" + strings.Repeat("\u2028", 126) + "a", 0, 941},
	}
	for _, tc := range sizeCases {
		t.Run(tc.name, func(t *testing.T) {
			c := tc.counts
			usage := fmt.Appendf(nil, `{"tokens":%d}`, tc.tokens)
			wrapped, err := EncodeHoldUsage(&Snapshot{Usage: usage, Counts: &c, Endpoint: tc.endpoint})
			if err != nil {
				t.Fatalf("EncodeHoldUsage: %v", err)
			}
			if len(wrapped) != tc.wantLen {
				t.Fatalf("len = %d, want %d", len(wrapped), tc.wantLen)
			}
			if wrapped[0] != HoldUsageMagic || wrapped[1] != HoldUsageVersion {
				t.Fatalf("prefix = %x, want 0101", wrapped[:2])
			}
			if err := ValidateStoredHoldUsage(wrapped); err != nil {
				t.Fatalf("ValidateStoredHoldUsage: %v", err)
			}
			gotUsage, gotCounts, gotEP, err := DecodeHoldUsage(wrapped)
			if err != nil {
				t.Fatalf("DecodeHoldUsage: %v", err)
			}
			if !bytes.Equal(gotUsage, usage) || gotCounts == nil || *gotCounts != tc.counts || gotEP != tc.endpoint {
				t.Fatalf("round-trip mismatch: usage=%s counts=%+v ep=%q", gotUsage, gotCounts, gotEP)
			}
		})
	}

	// SetEscapeHTML(false): <, >, & stay 1 byte; \u003c and \uD83D\uDE00 rejected.
	htmlWrapped, err := EncodeHoldUsage(&Snapshot{Usage: []byte(`{"tokens":5}`), Counts: &zero, Endpoint: "a<b>&c"})
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Contains(htmlWrapped, []byte(`"a<b>&c"`)) || bytes.Contains(htmlWrapped, []byte(`\u003c`)) {
		t.Fatalf("wrapper escaped HTML: %s", htmlWrapped[2:])
	}
	for _, bad := range [][]byte{
		bytes.Replace(htmlWrapped, []byte(`<`), []byte(`\u003c`), 1),
		bytes.Replace(htmlWrapped, []byte(`>`), []byte(`\u003e`), 1),
		bytes.Replace(htmlWrapped, []byte(`&`), []byte(`\u0026`), 1),
		{0x01},
		{0x01, 0x02},
		{0x01, 0x01},
		[]byte("u"),
		{0x00},
		{0x02},
		append(append([]byte(nil), htmlWrapped...), '\n'),
	} {
		u, c, ep, err := DecodeHoldUsage(bad)
		if err == nil || u != nil || c != nil || ep != "" {
			t.Errorf("DecodeHoldUsage(%x) did not fail closed: (%v, %v, %q, %v)", bad, u, c, ep, err)
		}
	}
	emojiWrapped, err := EncodeHoldUsage(&Snapshot{Usage: []byte(`{"tokens":5}`), Counts: &zero, Endpoint: "\U0001F600"})
	if err != nil {
		t.Fatal(err)
	}
	emojiEscaped := bytes.Replace(emojiWrapped, []byte("\U0001F600"), []byte(`\uD83D\uDE00`), 1)
	if _, _, _, err := DecodeHoldUsage(emojiEscaped); err == nil {
		t.Error("DecodeHoldUsage accepted non-canonical escaped surrogate pair")
	}

	// 1078 bytes (MaxWrappedUsageBytes + 1) is rejected.
	maxWrapped, err := EncodeHoldUsage(&Snapshot{Usage: fmt.Appendf(nil, `{"tokens":%d}`, math.MaxInt64), Counts: &maxC, Endpoint: strings.Repeat("\x1c", 128)})
	if err != nil || len(maxWrapped) != MaxWrappedUsageBytes {
		t.Fatalf("maxWrapped len=%d err=%v", len(maxWrapped), err)
	}
	if _, _, _, err := DecodeHoldUsage(append(append([]byte(nil), maxWrapped...), '\n')); err == nil {
		t.Error("DecodeHoldUsage accepted 1078-byte wrapper")
	}

	// Half-set pair rejected by EncodeHoldUsage.
	if _, err := EncodeHoldUsage(&Snapshot{Usage: []byte(`{"tokens":1}`), Endpoint: "ep"}); err == nil {
		t.Error("EncodeHoldUsage accepted endpoint without counts")
	}
	if _, err := EncodeHoldUsage(&Snapshot{Usage: []byte(`{"tokens":1}`), Counts: &zero}); err == nil {
		t.Error("EncodeHoldUsage accepted counts without endpoint")
	}
}

func TestSharedHoldUsageCasesFixture(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "testdata", "hold_usage_cases_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Version int `json:"version"`
		Cases   []struct {
			Name                  string  `json:"name"`
			RawHex                *string `json:"raw_hex"`
			AcceptLogicalNoPair   bool    `json:"accept_logical_no_pair"`
			AcceptLogicalWithPair bool    `json:"accept_logical_with_pair"`
			AcceptStored          bool    `json:"accept_stored"`
			AcceptCommit          bool    `json:"accept_commit"`
			Reason                string  `json:"reason"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(data, &doc); err != nil {
		t.Fatal(err)
	}
	if doc.Version != 1 || len(doc.Cases) == 0 {
		t.Fatalf("unexpected fixture version=%d len=%d", doc.Version, len(doc.Cases))
	}

	seen := map[string]bool{}
	byName := map[string][]byte{}
	var sawWrapperSplit, sawEmptyNonNilSplit bool
	zero := testAllZeroCounts()

	for _, tc := range doc.Cases {
		if tc.Name == "" || tc.Reason == "" {
			t.Fatalf("case missing name or reason: %+v", tc)
		}
		if seen[tc.Name] {
			t.Fatalf("duplicate case name %q", tc.Name)
		}
		seen[tc.Name] = true

		// Subset invariants across domains.
		if tc.AcceptLogicalWithPair && !tc.AcceptLogicalNoPair {
			t.Errorf("%s: logical_with_pair implies logical_no_pair", tc.Name)
		}
		if tc.AcceptLogicalNoPair && (!tc.AcceptStored || !tc.AcceptCommit) {
			t.Errorf("%s: logical_no_pair implies stored and commit", tc.Name)
		}
		if tc.AcceptCommit && !tc.AcceptStored {
			t.Errorf("%s: commit implies stored", tc.Name)
		}

		var raw []byte
		if tc.RawHex != nil {
			if *tc.RawHex == "" {
				raw = []byte{}
			} else {
				raw, err = hex.DecodeString(*tc.RawHex)
				if err != nil {
					t.Fatalf("%s: bad hex: %v", tc.Name, err)
				}
			}
		}
		byName[tc.Name] = raw

		if tc.AcceptStored && !tc.AcceptLogicalNoPair && !tc.AcceptLogicalWithPair && len(raw) > 0 {
			sawWrapperSplit = true
		}
		if tc.Name == "empty_non_nil" && raw != nil && len(raw) == 0 && tc.AcceptStored && !tc.AcceptCommit {
			sawEmptyNonNilSplit = true
		}

		errNoPair := ValidateLogicalUsage(raw, false)
		if (errNoPair == nil) != tc.AcceptLogicalNoPair {
			t.Errorf("%s: ValidateLogicalUsage(false) err=%v, want accept=%v (%s)", tc.Name, errNoPair, tc.AcceptLogicalNoPair, tc.Reason)
		}
		errWithPair := ValidateLogicalUsage(raw, true)
		if (errWithPair == nil) != tc.AcceptLogicalWithPair {
			t.Errorf("%s: ValidateLogicalUsage(true) err=%v, want accept=%v (%s)", tc.Name, errWithPair, tc.AcceptLogicalWithPair, tc.Reason)
		}
		errStored := ValidateStoredHoldUsage(raw)
		if (errStored == nil) != tc.AcceptStored {
			t.Errorf("%s: ValidateStoredHoldUsage err=%v, want accept=%v (%s)", tc.Name, errStored, tc.AcceptStored, tc.Reason)
		}
		u, c, ep, errDec := DecodeHoldUsage(raw)
		if (errDec == nil) != tc.AcceptStored {
			t.Errorf("%s: DecodeHoldUsage err=%v, want accept=%v", tc.Name, errDec, tc.AcceptStored)
		}
		if errDec != nil && (u != nil || c != nil || ep != "") {
			t.Errorf("%s: DecodeHoldUsage did not fail closed", tc.Name)
		}

		// EncodeHoldUsage parity with ValidateLogicalUsage and ValidateStoredHoldUsage.
		encNoPair, errEncNoPair := EncodeHoldUsage(&Snapshot{Usage: raw})
		if (errEncNoPair == nil) != tc.AcceptLogicalNoPair {
			t.Errorf("%s: EncodeHoldUsage(no pair) err=%v, want accept=%v", tc.Name, errEncNoPair, tc.AcceptLogicalNoPair)
		}
		if errEncNoPair == nil {
			if !bytes.Equal(encNoPair, raw) {
				t.Errorf("%s: EncodeHoldUsage(no pair) altered legacy bytes", tc.Name)
			}
			if err := ValidateStoredHoldUsage(encNoPair); err != nil {
				t.Errorf("%s: EncodeHoldUsage(no pair) output rejected by ValidateStoredHoldUsage: %v", tc.Name, err)
			}
		}

		encWithPair, errEncWithPair := EncodeHoldUsage(&Snapshot{Usage: raw, Counts: &zero, Endpoint: "ep"})
		if (errEncWithPair == nil) != tc.AcceptLogicalWithPair {
			t.Errorf("%s: EncodeHoldUsage(with pair) err=%v, want accept=%v", tc.Name, errEncWithPair, tc.AcceptLogicalWithPair)
		}
		if errEncWithPair == nil {
			if err := ValidateStoredHoldUsage(encWithPair); err != nil {
				t.Errorf("%s: EncodeHoldUsage(with pair) output rejected by ValidateStoredHoldUsage: %v", tc.Name, err)
			}
			du, dc, dep, err := DecodeHoldUsage(encWithPair)
			if err != nil || !bytes.Equal(du, raw) || dc == nil || *dc != zero || dep != "ep" {
				t.Errorf("%s: EncodeHoldUsage(with pair) round-trip failed: (%s, %+v, %q, %v)", tc.Name, du, dc, dep, err)
			}
		}
	}

	if !sawWrapperSplit {
		t.Fatal("fixture did not cover a valid stored wrapper refused as logical usage")
	}
	if !sawEmptyNonNilSplit {
		t.Fatal("fixture did not cover empty_non_nil (stored=true, commit=false)")
	}

	// Verify valid wrapper fixtures match EncodeHoldUsage byte-for-byte.
	typical := Counts{CacheCreationInputTokens: 1, CacheReadInputTokens: 100, InputTokens: 500, OutputTokens: 500}
	maxC := testMaxCounts()
	for name, snap := range map[string]*Snapshot{
		"wrapper_valid_min":              {Usage: []byte(`{"tokens":0}`), Counts: &zero, Endpoint: "a"},
		"wrapper_valid_typical":          {Usage: []byte(`{"tokens":1000}`), Counts: &typical, Endpoint: strings.Repeat("e", 24)},
		"wrapper_valid_unescaped_html":   {Usage: []byte(`{"tokens":5}`), Counts: &zero, Endpoint: "a<b>&c"},
		"wrapper_valid_non_bmp_raw_utf8": {Usage: []byte(`{"tokens":5}`), Counts: &zero, Endpoint: "\U0001F600"},
		"wrapper_valid_max_size":         {Usage: fmt.Appendf(nil, `{"tokens":%d}`, math.MaxInt64), Counts: &maxC, Endpoint: strings.Repeat("\x1c", 128)},
	} {
		want, err := EncodeHoldUsage(snap)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if !bytes.Equal(byName[name], want) {
			t.Errorf("%s fixture bytes mismatch EncodeHoldUsage", name)
		}
	}

	// Every fixture case matches Encode and Decode on both Heartbeat and Handoff
	// (paired and unpaired), including rejecting a valid canonical 0x01 0x01
	// wrapper without Counts/Endpoint and rejecting non-canonical usage with a pair.
	hbPlainCanon, err := Encode(one()[Heartbeat])
	if err != nil {
		t.Fatal(err)
	}
	hoPlainCanon, err := Encode(one()[Handoff])
	if err != nil {
		t.Fatal(err)
	}
	hbPairCanon, err := Encode(makeHeartbeatWithPair(&zero, "ep", []byte(`{"tokens":1}`)))
	if err != nil {
		t.Fatal(err)
	}
	hoPairCanon, err := Encode(makeHandoffWithPair(&zero, "ep", []byte(`{"tokens":1}`)))
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range doc.Cases {
		raw := byName[tc.Name]
		b64 := base64.StdEncoding.EncodeToString(raw)
		for _, check := range []struct {
			label  string
			rec    Record
			canon  []byte
			oldB64 string
			wantOK bool
			isNil  bool
		}{
			{"hb/no_pair", makeHeartbeatWithPair(nil, "", raw), hbPlainCanon, "eyJvdXQiOjQwfQ==", tc.AcceptLogicalNoPair, raw == nil},
			{"ho/no_pair", makeHandoffWithPair(nil, "", raw), hoPlainCanon, "eyJvdXQiOjQwfQ==", tc.AcceptLogicalNoPair, raw == nil},
			{"hb/pair", makeHeartbeatWithPair(&zero, "ep", raw), hbPairCanon, "eyJ0b2tlbnMiOjF9", tc.AcceptLogicalWithPair, raw == nil},
			{"ho/pair", makeHandoffWithPair(&zero, "ep", raw), hoPairCanon, "eyJ0b2tlbnMiOjF9", tc.AcceptLogicalWithPair, raw == nil},
		} {
			if _, err := Encode(check.rec); (err == nil) != check.wantOK {
				t.Errorf("%s %s: Encode err=%v, wantOK=%v", tc.Name, check.label, err, check.wantOK)
			}
			var mut []byte
			if check.isNil {
				mut = bytes.Replace(check.canon, []byte(`"usage":"`+check.oldB64+`"`), []byte(`"usage":null`), 1)
			} else {
				mut = bytes.Replace(check.canon, []byte(`"usage":"`+check.oldB64+`"`), []byte(`"usage":"`+b64+`"`), 1)
			}
			if _, err := Decode(mut); (err == nil) != check.wantOK {
				t.Errorf("%s %s: Decode err=%v, wantOK=%v", tc.Name, check.label, err, check.wantOK)
			}
		}
	}
	// HoldsDigest also rejects a valid canonical wrapper without pair.
	if _, err := HoldsDigest(makeHandoffWithPair(nil, "", byName["wrapper_valid_min"]).Holds); err == nil {
		t.Error("HoldsDigest accepted smuggled canonical 0x01 0x01 wrapper without pair")
	}
}

func TestOldReaderCompatibility(t *testing.T) {
	type oldSnapshot struct {
		GatewaySeq   int64     `json:"gseq"`
		Hash         []byte    `json:"hash"`
		Usage        []byte    `json:"usage"`
		Running      int64     `json:"run"`
		Deadline     time.Time `json:"deadline"`
		ReapDeadline time.Time `json:"reap_deadline,omitzero"`
	}
	type oldHeldHold struct {
		Auth        string       `json:"a"`
		Estimate    int64        `json:"est"`
		Ceiling     int64        `json:"ceil,omitempty"`
		Deadline    time.Time    `json:"deadline"`
		Boot        []byte       `json:"boot"`
		Snapshot    *oldSnapshot `json:"hb,omitempty"`
		SnapshotSeq int64        `json:"snap,omitempty"`
		Basis       []byte       `json:"basis,omitempty"`
	}
	type oldRecord struct {
		Version     int           `json:"v"`
		Lease       string        `json:"lease"`
		Epoch       int64         `json:"epoch,omitempty"`
		Seq         int64         `json:"seq,omitempty"`
		Kind        Kind          `json:"kind"`
		Auth        string        `json:"a,omitempty"`
		Estimate    int64         `json:"est,omitempty"`
		Ceiling     int64         `json:"ceil,omitempty"`
		Charge      int64         `json:"charge,omitempty"`
		Shortfall   int64         `json:"sf,omitempty"`
		Digest      []byte        `json:"digest,omitempty"`
		Drain       string        `json:"drain,omitempty"`
		SnapshotSeq int64         `json:"snap,omitempty"`
		Boot        []byte        `json:"boot,omitempty"`
		First       bool          `json:"first,omitempty"`
		Basis       []byte        `json:"basis,omitempty"`
		TickNumber  int64         `json:"tick,omitempty"`
		TickAt      time.Time     `json:"at,omitzero"`
		Snapshot    *oldSnapshot  `json:"hb,omitempty"`
		Checkpoint  *CheckpointOf `json:"ckpt,omitempty"`
		Holds       []oldHeldHold `json:"holds,omitempty"`
		Manifest    *ManifestOf   `json:"manifest,omitempty"`
	}
	decodeOld := func(data []byte) error {
		dec := json.NewDecoder(bytes.NewReader(data))
		dec.DisallowUnknownFields()
		var r oldRecord
		return dec.Decode(&r)
	}

	c := testAllZeroCounts()
	for _, kind := range []string{"hb", "handoff"} {
		var plain, full Record
		if kind == "hb" {
			plain = one()[Heartbeat]
			full = makeHeartbeatWithPair(&c, "ep-1", []byte(`{"tokens":1}`))
		} else {
			plain = one()[Handoff]
			full = makeHandoffWithPair(&c, "ep-1", []byte(`{"tokens":1}`))
		}
		plainBytes, err := Encode(plain)
		if err != nil {
			t.Fatal(err)
		}
		fullBytes, err := Encode(full)
		if err != nil {
			t.Fatal(err)
		}
		if err := decodeOld(plainBytes); err != nil {
			t.Errorf("old reader rejected %s without new fields: %v", kind, err)
		}
		if err := decodeOld(fullBytes); err == nil {
			t.Errorf("old reader accepted %s with new fields", kind)
		}
		if _, err := Decode(plainBytes); err != nil {
			t.Errorf("new reader rejected %s without new fields: %v", kind, err)
		}
		if _, err := Decode(fullBytes); err != nil {
			t.Errorf("new reader rejected %s with new fields: %v", kind, err)
		}
	}
}
