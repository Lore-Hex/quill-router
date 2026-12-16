package frontdoor

import (
	"bytes"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"flag"
	"math"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"unicode/utf16"
	"unicode/utf8"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

var updateAnswerVectors = flag.Bool("update", false, "rewrite generated heartbeat answer vector fixtures")

type answerVectorFile struct {
	Version     int                `json:"version"`
	Generator   string             `json:"generator"`
	Description string             `json:"description"`
	Cases       []answerVectorCase `json:"cases"`
}

type answerVectorCase struct {
	Name     string          `json:"name"`
	Type     string          `json:"type"`
	Source   string          `json:"source"`
	Wire     *string         `json:"wire,omitempty"`
	RawHex   *string         `json:"raw_hex,omitempty"`
	Accept   bool            `json:"accept"`
	Expected json.RawMessage `json:"expected,omitempty"`
	Reason   string          `json:"reason"`
}

type expectedTerminal struct {
	Status      string               `json:"status"`
	Kind        string               `json:"kind"`
	Charge      int64                `json:"charge"`
	Outcome     string               `json:"outcome"`
	Cost        int64                `json:"cost"`
	CostKnown   bool                 `json:"cost_known"`
	SnapshotSeq *int64               `json:"snapshot_seq"`
	Snapshot    *record.ReapSnapshot `json:"snapshot"`
}

type expectedDisposition struct {
	Status      string               `json:"status"`
	Outcome     string               `json:"outcome"`
	Cost        int64                `json:"cost"`
	CostKnown   bool                 `json:"cost_known"`
	SnapshotSeq *int64               `json:"snapshot_seq"`
	Snapshot    *record.ReapSnapshot `json:"snapshot"`
}

func strPtr(s string) *string { return &s }

func encodeUTF16(s string, order binary.AppendByteOrder, bom bool) []byte {
	units := utf16.Encode([]rune(s))
	out := make([]byte, 0, len(units)*2+2)
	if bom {
		out = order.AppendUint16(out, 0xFEFF)
	}
	for _, u := range units {
		out = order.AppendUint16(out, u)
	}
	return out
}

func encodeUTF32(s string, order binary.AppendByteOrder, bom bool) []byte {
	runes := []rune(s)
	out := make([]byte, 0, len(runes)*4+4)
	if bom {
		out = order.AppendUint32(out, 0xFEFF)
	}
	for _, r := range runes {
		out = order.AppendUint32(out, uint32(r))
	}
	return out
}

func mustMarshalCompact(v any) []byte {
	b, err := json.Marshal(v)
	if err != nil {
		panic(err)
	}
	return b
}

func renderVectorFile(doc answerVectorFile) []byte {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	enc.SetIndent("", "  ")
	if err := enc.Encode(doc); err != nil {
		panic(err)
	}
	return buf.Bytes()
}

func wireOrHex(raw []byte, forceHex bool) (*string, *string) {
	if forceHex || !utf8.Valid(raw) || bytes.HasPrefix(raw, []byte{0xEF, 0xBB, 0xBF}) {
		return nil, strPtr(hex.EncodeToString(raw))
	}
	return strPtr(string(raw)), nil
}

func termExpect(a TerminalAnswer) json.RawMessage {
	return mustMarshalCompact(expectedTerminal{
		Status:      string(a.Status),
		Kind:        string(a.Kind),
		Charge:      a.Charge,
		Outcome:     a.Outcome,
		Cost:        a.Cost,
		CostKnown:   a.CostKnown,
		SnapshotSeq: a.SnapshotSeq,
		Snapshot:    a.Snapshot,
	})
}

func dispExpect(a DispositionAnswer) json.RawMessage {
	return mustMarshalCompact(expectedDisposition{
		Status:      string(a.Status),
		Outcome:     a.Outcome,
		Cost:        a.Cost,
		CostKnown:   a.CostKnown,
		SnapshotSeq: a.SnapshotSeq,
		Snapshot:    a.Snapshot,
	})
}

func buildEncodingRejectCases(prefix, typ string, validASCII []byte) []answerVectorCase {
	s := string(validASCII)
	encodings := []struct {
		name   string
		raw    []byte
		reason string
	}{
		{"utf8_bom", append([]byte{0xEF, 0xBB, 0xBF}, validASCII...), "UTF-8 byte order mark is rejected."},
		{"utf16_le_bom", encodeUTF16(s, binary.LittleEndian, true), "UTF-16 little-endian with BOM is rejected."},
		{"utf16_be_bom", encodeUTF16(s, binary.BigEndian, true), "UTF-16 big-endian with BOM is rejected."},
		{"utf16_le_no_bom", encodeUTF16(s, binary.LittleEndian, false), "UTF-16 little-endian without BOM is rejected."},
		{"utf16_be_no_bom", encodeUTF16(s, binary.BigEndian, false), "UTF-16 big-endian without BOM is rejected."},
		{"utf32_le_bom", encodeUTF32(s, binary.LittleEndian, true), "UTF-32 little-endian with BOM is rejected."},
		{"utf32_be_bom", encodeUTF32(s, binary.BigEndian, true), "UTF-32 big-endian with BOM is rejected."},
		{"utf32_le_no_bom", encodeUTF32(s, binary.LittleEndian, false), "UTF-32 little-endian without BOM is rejected."},
		{"utf32_be_no_bom", encodeUTF32(s, binary.BigEndian, false), "UTF-32 big-endian without BOM is rejected."},
		{"empty_body", []byte{}, "Empty body is not a JSON object."},
		{"json_null", []byte("null"), "Top-level JSON null is not an object."},
		{"json_array", []byte("[]"), "Top-level JSON array is not an object."},
		{"trailing_token", append(append([]byte(nil), validASCII...), []byte(" {}")...), "Trailing JSON token after object is rejected."},
		{"invalid_utf8_status", []byte(`{"Status":"won` + "\xff" + `"}`), "Malformed UTF-8 byte in Status is rejected."},
		{"invalid_utf8_key", []byte(`{"` + "\xff" + `":"won"}`), "Malformed UTF-8 byte in object key is rejected."},
	}
	out := make([]answerVectorCase, 0, len(encodings))
	for _, enc := range encodings {
		w, h := wireOrHex(enc.raw, true)
		out = append(out, answerVectorCase{
			Name:   prefix + "_encoding_" + enc.name,
			Type:   typ,
			Source: "raw",
			Wire:   w,
			RawHex: h,
			Accept: false,
			Reason: enc.reason,
		})
	}
	return out
}

func buildPublicAnswerVectors() answerVectorFile {
	var cases []answerVectorCase
	add := func(c answerVectorCase) { cases = append(cases, c) }

	addMarshalTerm := func(name string, a TerminalAnswer, reason string) {
		raw := mustMarshalCompact(a)
		w, h := wireOrHex(raw, false)
		add(answerVectorCase{Name: name, Type: "TerminalAnswer", Source: "marshal", Wire: w, RawHex: h, Accept: true, Expected: termExpect(a), Reason: reason})
	}
	addMarshalDisp := func(name string, a DispositionAnswer, reason string) {
		raw := mustMarshalCompact(a)
		w, h := wireOrHex(raw, false)
		add(answerVectorCase{Name: name, Type: "DispositionAnswer", Source: "marshal", Wire: w, RawHex: h, Accept: true, Expected: dispExpect(a), Reason: reason})
	}
	addRawTerm := func(name string, raw []byte, forceHex bool, accept bool, want *TerminalAnswer, reason string) {
		w, h := wireOrHex(raw, forceHex)
		var exp json.RawMessage
		if accept {
			exp = termExpect(*want)
		}
		add(answerVectorCase{Name: name, Type: "TerminalAnswer", Source: "raw", Wire: w, RawHex: h, Accept: accept, Expected: exp, Reason: reason})
	}
	addRawDisp := func(name string, raw []byte, forceHex bool, accept bool, want *DispositionAnswer, reason string) {
		w, h := wireOrHex(raw, forceHex)
		var exp json.RawMessage
		if accept {
			exp = dispExpect(*want)
		}
		add(answerVectorCase{Name: name, Type: "DispositionAnswer", Source: "raw", Wire: w, RawHex: h, Accept: accept, Expected: exp, Reason: reason})
	}

	const above2p53 int64 = (1 << 53) + 1
	cSample := sampleCounts()
	cZero := record.Counts{}
	cAbove53 := record.Counts{
		CacheCreationInputTokens: above2p53,
		CacheReadInputTokens:     above2p53 + 1,
		InputTokens:              1 << 62,
		OutputTokens:             (1 << 62) - 1,
		PriceTierInputTokens:     above2p53 + 2,
		ReasoningTokens:          math.MaxInt64,
	}
	cAllMax := record.Counts{
		CacheCreationInputTokens: math.MaxInt64,
		CacheReadInputTokens:     math.MaxInt64,
		InputTokens:              math.MaxInt64,
		OutputTokens:             math.MaxInt64,
		PriceTierInputTokens:     math.MaxInt64,
		ReasoningTokens:          math.MaxInt64,
	}

	// Valid marshaled TerminalAnswer vectors.
	addMarshalTerm("terminal_won_snapshot_reap",
		TerminalAnswer{Status: Won, Kind: record.Reap, Charge: 31, SnapshotSeq: int64Ptr(2), Snapshot: &record.ReapSnapshot{Counts: cSample, Endpoint: "ep-1", Charge: 31}},
		"Won snapshot reap with matching charge and positive sequence.")
	addMarshalTerm("terminal_won_snapshot_reap_all_zero",
		TerminalAnswer{Status: Won, Kind: record.Reap, Charge: 0, SnapshotSeq: int64Ptr(1), Snapshot: &record.ReapSnapshot{Counts: cZero, Endpoint: "ep-zero", Charge: 0}},
		"Won snapshot reap with all-zero counts and explicit zero charge.")
	addMarshalTerm("terminal_won_snapshot_reap_above_2p53_max_sum",
		TerminalAnswer{Status: Won, Kind: record.Reap, Charge: above2p53, SnapshotSeq: int64Ptr(above2p53), Snapshot: &record.ReapSnapshot{Counts: cAbove53, Endpoint: "ep-big", Charge: above2p53}},
		"Won snapshot reap with integers above 2^53 and input plus output equal to MaxInt64.")
	addMarshalTerm("terminal_won_snapshot_reap_max_int64",
		TerminalAnswer{Status: Won, Kind: record.Reap, Charge: math.MaxInt64, SnapshotSeq: int64Ptr(math.MaxInt64), Snapshot: &record.ReapSnapshot{Counts: cAllMax, Endpoint: "ep-max", Charge: math.MaxInt64}},
		"Won snapshot reap with MaxInt64 counts, charge and sequence.")
	addMarshalTerm("terminal_settled_snapshot_reap",
		TerminalAnswer{Status: Settled, Outcome: outcomeReapedSnapshot, Cost: 31, CostKnown: true, SnapshotSeq: int64Ptr(4), Snapshot: &record.ReapSnapshot{Counts: cSample, Endpoint: "ep-1", Charge: 31}},
		"Settled snapshot reap with known matching cost.")
	addMarshalTerm("terminal_settled_zero_reap",
		TerminalAnswer{Status: Settled, Outcome: outcomeReapedSnapshot, Cost: 0, CostKnown: true, SnapshotSeq: int64Ptr(0)},
		"Settled zero reap emits literal SnapshotSeq 0 with explicit zero Cost.")
	addMarshalTerm("terminal_won_undecided_legacy_zero_charge",
		TerminalAnswer{Status: Won, Kind: record.Reap, Charge: 0},
		"Legacy won reap omits snapshot fields and stays undecided even when charge is 0.")
	addMarshalTerm("terminal_won_undecided_seq_only",
		TerminalAnswer{Status: Won, Kind: record.Reap, Charge: 31, SnapshotSeq: int64Ptr(2)},
		"Won reap with positive sequence and no snapshot stays undecided.")
	addMarshalTerm("terminal_settled_undecided_legacy_known_zero",
		TerminalAnswer{Status: Settled, Outcome: outcomeReapedSnapshot, Cost: 0, CostKnown: true},
		"Legacy settled reap with known zero cost and absent sequence stays undecided.")
	addMarshalTerm("terminal_settled_undecided_seq_only",
		TerminalAnswer{Status: Settled, Outcome: outcomeReapedSnapshot, Cost: 31, CostKnown: true, SnapshotSeq: int64Ptr(2)},
		"Settled reap with positive sequence and no snapshot stays undecided.")
	addMarshalTerm("terminal_settled_undecided_unknown_cost",
		TerminalAnswer{Status: Settled, Outcome: outcomeReapedSnapshot, Cost: 0, CostKnown: false},
		"Legacy settled reap with unknown cost and zero Cost.")
	addMarshalTerm("terminal_non_reap_won_settle",
		TerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55},
		"Non-reap won settle without snapshot fields.")
	addMarshalTerm("terminal_non_reap_won_with_outcome_settle",
		TerminalAnswer{Status: Won, Outcome: "settle"},
		"Non-reap won answer carrying outcome settle and neither reap marker stays accepted.")
	addMarshalTerm("terminal_non_reap_recorded",
		TerminalAnswer{Status: Recorded},
		"Recorded terminal answer.")
	addMarshalTerm("terminal_non_reap_failed",
		TerminalAnswer{Status: Failed},
		"Failed terminal answer.")
	addMarshalTerm("terminal_non_reap_invalid",
		TerminalAnswer{Status: Invalid},
		"Invalid terminal answer.")
	addMarshalTerm("terminal_non_reap_settled_pending",
		TerminalAnswer{Status: Settled, Outcome: "pending"},
		"Settled terminal answer with pending outcome.")

	// Valid marshaled DispositionAnswer vectors.
	addMarshalDisp("disposition_settled_snapshot_reap",
		DispositionAnswer{Status: Settled, Outcome: outcomeReapedSnapshot, Cost: 31, CostKnown: true, SnapshotSeq: int64Ptr(4), Snapshot: &record.ReapSnapshot{Counts: cSample, Endpoint: "ep-1", Charge: 31}},
		"Settled disposition snapshot reap with known matching cost.")
	addMarshalDisp("disposition_settled_snapshot_reap_omitted_zero_cost",
		DispositionAnswer{Status: Settled, Outcome: outcomeReapedSnapshot, Cost: 0, CostKnown: true, SnapshotSeq: int64Ptr(1), Snapshot: &record.ReapSnapshot{Counts: cZero, Endpoint: "ep-zero", Charge: 0}},
		"Disposition snapshot reap with zero charge omits Cost on the wire and stays accepted.")
	addMarshalDisp("disposition_settled_snapshot_reap_above_2p53",
		DispositionAnswer{Status: Settled, Outcome: outcomeReapedSnapshot, Cost: above2p53, CostKnown: true, SnapshotSeq: int64Ptr(above2p53), Snapshot: &record.ReapSnapshot{Counts: cAbove53, Endpoint: "ep-big", Charge: above2p53}},
		"Disposition snapshot reap with integers above 2^53.")
	addMarshalDisp("disposition_settled_zero_reap_omitted_cost",
		DispositionAnswer{Status: Settled, Outcome: outcomeReapedSnapshot, CostKnown: true, SnapshotSeq: int64Ptr(0)},
		"Disposition zero reap omits zero Cost and emits literal SnapshotSeq 0.")
	addMarshalDisp("disposition_settled_undecided_legacy_omitted_cost",
		DispositionAnswer{Status: Settled, Outcome: outcomeReapedSnapshot, CostKnown: true},
		"Legacy disposition reap with CostKnown true and omitted zero Cost.")
	addMarshalDisp("disposition_settled_undecided_seq_only",
		DispositionAnswer{Status: Settled, Outcome: outcomeReapedSnapshot, Cost: 31, CostKnown: true, SnapshotSeq: int64Ptr(3)},
		"Disposition reap with positive sequence and no snapshot stays undecided.")
	addMarshalDisp("disposition_settled_undecided_unknown_cost",
		DispositionAnswer{Status: Settled, Outcome: outcomeReapedSnapshot},
		"Legacy disposition reap with unknown cost.")
	addMarshalDisp("disposition_non_reap_released",
		DispositionAnswer{Status: Settled, Outcome: "released", CostKnown: true},
		"Released disposition with omitted zero Cost.")
	addMarshalDisp("disposition_non_reap_pending",
		DispositionAnswer{Status: Pending},
		"Pending disposition without outcome, cost or snapshot fields.")
	addMarshalDisp("disposition_non_reap_failed",
		DispositionAnswer{Status: Failed},
		"Failed disposition is returned rather than treated as a decode error.")
	addMarshalDisp("disposition_non_reap_invalid",
		DispositionAnswer{Status: Invalid},
		"Invalid disposition.")

	// Valid Unicode endpoints (marshaled from Go and raw escaped surrogate pair).
	for _, ep := range []struct {
		name   string
		val    string
		reason string
	}{
		{"non_bmp_4byte", "\U0001f600", "4-byte non-BMP Unicode scalar value in endpoint."},
		{"128_ascii", strings.Repeat("a", 128), "Maximum length 128 ASCII endpoint."},
		{"128_non_bmp", strings.Repeat("\U0001f600", 128), "Maximum length 128 four-byte non-BMP endpoint (512 UTF-8 bytes)."},
		{"128_less_than", strings.Repeat("<", 128), "128 less-than characters, HTML-escaped as \\u003c by Go encoding/json."},
		{"genuine_fffd", "\uFFFD", "Genuine U+FFFD replacement character is accepted."},
		{"literal_backslash_uD800", `\uD800`, "Escaped backslash before uD800 is literal text, not a surrogate."},
		{"interior_controls", "a\x00b\x07c\x7fd", "Interior C0/DEL control characters remain permitted."},
		{"trailing_file_separator", "ep\x1c", "Trailing U+001C is not in the 25 Unicode White_Space code points."},
		{"interior_line_para_sep", "a\u2028b\u2029c", "Interior U+2028 and U+2029 remain permitted."},
	} {
		a := TerminalAnswer{Status: Won, Kind: record.Reap, Charge: 31, SnapshotSeq: int64Ptr(2), Snapshot: &record.ReapSnapshot{Counts: cSample, Endpoint: ep.val, Charge: 31}}
		addMarshalTerm("terminal_endpoint_"+ep.name, a, ep.reason)
	}

	snap31 := sampleSnapshotObj(31)
	snap0 := sampleSnapshotObj(0)
	termWonBase := jsonObj{{"Status", `"won"`}, {"Kind", `"reap"`}, {"Charge", "31"}, {"Outcome", `""`}, {"Cost", "0"}, {"CostKnown", "false"}, {"SnapshotSeq", "2"}, {"Snapshot", string(snap31.bytes())}}
	termSettledBase := jsonObj{{"Status", `"settled"`}, {"Kind", `""`}, {"Charge", "0"}, {"Outcome", `"reaped_snapshot"`}, {"Cost", "31"}, {"CostKnown", "true"}, {"SnapshotSeq", "2"}, {"Snapshot", string(snap31.bytes())}}
	termZeroBase := jsonObj{{"Status", `"settled"`}, {"Kind", `""`}, {"Charge", "0"}, {"Outcome", `"reaped_snapshot"`}, {"Cost", "0"}, {"CostKnown", "true"}, {"SnapshotSeq", "0"}}
	dispSettledBase := jsonObj{{"Status", `"settled"`}, {"Outcome", `"reaped_snapshot"`}, {"Cost", "31"}, {"CostKnown", "true"}, {"SnapshotSeq", "2"}, {"Snapshot", string(snap31.bytes())}}
	dispZeroBase := jsonObj{{"Status", `"settled"`}, {"Outcome", `"reaped_snapshot"`}, {"CostKnown", "true"}, {"SnapshotSeq", "0"}}

	// Raw accepted inputs: escaped surrogate pair, raw UTF-8 U+FFFD, escaped U+FFFD, explicit Cost 0 on disposition, omitted Cost with unknown cost on terminal.
	wantEmoji := TerminalAnswer{Status: Won, Kind: record.Reap, Charge: 31, SnapshotSeq: int64Ptr(2), Snapshot: &record.ReapSnapshot{Counts: cSample, Endpoint: "\U0001f600", Charge: 31}}
	addRawTerm("terminal_endpoint_escaped_surrogate_pair",
		termWonBase.set("Snapshot", string(snap31.set("endpoint", `"\uD83D\uDE00"`).bytes())).bytes(),
		false, true, &wantEmoji, "Valid escaped UTF-16 surrogate pair decodes to U+1F600 over HTTP.")
	wantFFFD := TerminalAnswer{Status: Won, Kind: record.Reap, Charge: 31, SnapshotSeq: int64Ptr(2), Snapshot: &record.ReapSnapshot{Counts: cSample, Endpoint: "\uFFFD", Charge: 31}}
	addRawTerm("terminal_endpoint_raw_utf8_fffd",
		termWonBase.set("Snapshot", string(snap31.set("endpoint", "\"\xef\xbf\xbd\"").bytes())).bytes(),
		true, true, &wantFFFD, "Raw UTF-8 U+FFFD bytes are accepted.")
	addRawTerm("terminal_endpoint_escaped_fffd",
		termWonBase.set("Snapshot", string(snap31.set("endpoint", `"\uFFFD"`).bytes())).bytes(),
		false, true, &wantFFFD, "Escaped \\uFFFD is accepted.")
	wantDispZeroExplicit := DispositionAnswer{Status: Settled, Outcome: outcomeReapedSnapshot, Cost: 0, CostKnown: true, SnapshotSeq: int64Ptr(0)}
	addRawDisp("disposition_settled_zero_reap_explicit_cost_zero",
		dispZeroBase.set("Cost", "0").bytes(),
		false, true, &wantDispZeroExplicit, "Disposition zero reap with explicit Cost 0 is accepted.")
	wantTermUnknownOmitted := TerminalAnswer{Status: Settled, Outcome: outcomeReapedSnapshot, Cost: 0, CostKnown: false}
	addRawTerm("terminal_settled_undecided_unknown_cost_omitted",
		jsonObj{{"Status", `"settled"`}, {"Outcome", `"reaped_snapshot"`}, {"CostKnown", "false"}}.bytes(),
		false, true, &wantTermUnknownOmitted, "Settled reap with CostKnown false may omit Cost.")

	// Invalid Unicode endpoints and raw UTF-8 inside Snapshot.endpoint.
	for _, ep := range []struct {
		name     string
		raw      string
		forceHex bool
		reason   string
	}{
		{"lone_high_surrogate", `"a\uD800b"`, false, "Unpaired high surrogate in Snapshot.endpoint is rejected."},
		{"lone_low_surrogate", `"a\uDC00b"`, false, "Unpaired low surrogate in Snapshot.endpoint is rejected."},
		{"reversed_surrogate_pair", `"a\uDC00\uD800b"`, false, "Reversed surrogate pair in Snapshot.endpoint is rejected."},
		{"trailing_high_surrogate", `"a\uD800"`, false, "Trailing unpaired high surrogate in Snapshot.endpoint is rejected."},
		{"raw_invalid_utf8_ff", "\"a\xffb\"", true, "Raw 0xFF byte in Snapshot.endpoint is rejected."},
		{"raw_invalid_utf8_truncated", "\"a\xc3b\"", true, "Truncated UTF-8 sequence in Snapshot.endpoint is rejected."},
		{"raw_invalid_utf8_overlong", "\"a\xc0\xafb\"", true, "Overlong UTF-8 sequence in Snapshot.endpoint is rejected."},
		{"empty", `""`, false, "Empty Snapshot.endpoint is rejected."},
		{"blank_spaces", `"   "`, false, "Whitespace-only Snapshot.endpoint is rejected."},
		{"blank_u2028", `"\u2028"`, false, "Single U+2028 Snapshot.endpoint is rejected."},
		{"blank_u2029", `"\u2029"`, false, "Single U+2029 Snapshot.endpoint is rejected."},
		{"leading_space", `" ep"`, false, "Leading ASCII space in Snapshot.endpoint is rejected."},
		{"trailing_space", `"ep "`, false, "Trailing ASCII space in Snapshot.endpoint is rejected."},
		{"leading_u2028", `"\u2028ep"`, false, "Leading U+2028 in Snapshot.endpoint is rejected."},
		{"trailing_u2028", `"ep\u2028"`, false, "Trailing U+2028 in Snapshot.endpoint is rejected."},
		{"leading_u2029", `"\u2029ep"`, false, "Leading U+2029 in Snapshot.endpoint is rejected."},
		{"trailing_u2029", `"ep\u2029"`, false, "Trailing U+2029 in Snapshot.endpoint is rejected."},
		{"129_ascii", `"` + strings.Repeat("a", 129) + `"`, false, "129-rune ASCII Snapshot.endpoint exceeds maximum length 128."},
		{"129_non_bmp", `"` + strings.Repeat("\U0001f600", 129) + `"`, false, "129-rune non-BMP Snapshot.endpoint exceeds maximum length 128."},
	} {
		raw := termWonBase.set("Snapshot", string(snap31.set("endpoint", ep.raw).bytes())).bytes()
		addRawTerm("terminal_reject_endpoint_"+ep.name, raw, ep.forceHex, false, nil, ep.reason)
	}

	// Non-canonical and out-of-range numeric tokens.
	badNums := []struct {
		name string
		tok  string
	}{
		{"neg_zero", "-0"},
		{"neg_one", "-1"},
		{"float_zero", "0.0"},
		{"float_neg_zero", "-0.0"},
		{"float_one", "1.0"},
		{"exponent", "1e2"},
		{"leading_zero", "01"},
		{"leading_plus", "+1"},
		{"null", "null"},
		{"bool_true", "true"},
		{"string_zero", `"0"`},
		{"nan", "NaN"},
		{"infinity", "Infinity"},
		{"overflow_max_int64", "9223372036854775808"},
	}
	for _, bn := range badNums {
		addRawTerm("terminal_reject_seq_"+bn.name, termSettledBase.del("Snapshot").set("SnapshotSeq", bn.tok).bytes(), false, false, nil, "Non-canonical or out-of-range SnapshotSeq token "+bn.tok+".")
		addRawTerm("terminal_reject_charge_"+bn.name, termWonBase.del("Snapshot").set("Charge", bn.tok).bytes(), false, false, nil, "Non-canonical or out-of-range Charge token "+bn.tok+".")
		addRawTerm("terminal_reject_cost_"+bn.name, termSettledBase.del("Snapshot").set("Cost", bn.tok).bytes(), false, false, nil, "Non-canonical or out-of-range Cost token "+bn.tok+".")
		addRawTerm("terminal_reject_snapshot_charge_"+bn.name, termWonBase.set("Snapshot", string(snap31.set("charge", bn.tok).bytes())).bytes(), false, false, nil, "Non-canonical or out-of-range Snapshot.charge token "+bn.tok+".")
		addRawTerm("terminal_reject_count_"+bn.name, termWonBase.set("Snapshot", string(snap31.set("counts", string(sampleCountsObj().set("input_tokens", bn.tok).bytes())).bytes())).bytes(), false, false, nil, "Non-canonical or out-of-range Snapshot.counts token "+bn.tok+".")
		addRawDisp("disposition_reject_seq_"+bn.name, dispSettledBase.del("Snapshot").set("SnapshotSeq", bn.tok).bytes(), false, false, nil, "Non-canonical or out-of-range SnapshotSeq token "+bn.tok+".")
		addRawDisp("disposition_reject_cost_"+bn.name, dispSettledBase.del("Snapshot").set("Cost", bn.tok).bytes(), false, false, nil, "Non-canonical or out-of-range Cost token "+bn.tok+".")
	}

	// Answer-key casing, Unicode-folded / non-ASCII keys, duplicates and null fields.
	addRawTerm("terminal_reject_key_cost_long_s_escaped", termSettledBase.rename("Cost", `Co\u017ft`).bytes(), false, false, nil, "Unicode-folded / non-ASCII key Co\\u017ft is rejected.")
	addRawTerm("terminal_reject_key_cost_long_s_raw", termSettledBase.rename("Cost", "Co\u017ft").bytes(), true, false, nil, "Raw UTF-8 Unicode-folded / non-ASCII key Co\\u017ft is rejected.")
	addRawTerm("terminal_reject_key_seq_long_s_escaped", termSettledBase.rename("SnapshotSeq", `\u017fnapshotSeq`).bytes(), false, false, nil, "Unicode-folded / non-ASCII key \\u017fnapshotSeq is rejected.")
	addRawTerm("terminal_reject_key_seq_long_s_raw", termSettledBase.rename("SnapshotSeq", "\u017fnapshotSeq").bytes(), true, false, nil, "Raw UTF-8 Unicode-folded / non-ASCII key \\u017fnapshotSeq is rejected.")
	addRawTerm("terminal_reject_key_kind_kelvin_escaped", termWonBase.rename("Kind", `\u212aind`).bytes(), false, false, nil, "Unicode-folded / non-ASCII key \\u212aind is rejected.")
	addRawTerm("terminal_reject_key_kind_kelvin_raw", termWonBase.rename("Kind", "\u212aind").bytes(), true, false, nil, "Raw UTF-8 Unicode-folded / non-ASCII key \\u212aind is rejected.")
	addRawTerm("terminal_reject_key_costknown_kelvin_escaped", termSettledBase.rename("CostKnown", `Cost\u212anown`).bytes(), false, false, nil, "Unicode-folded / non-ASCII key Cost\\u212anown is rejected.")
	addRawTerm("terminal_reject_key_costknown_kelvin_raw", termSettledBase.rename("CostKnown", "Cost\u212anown").bytes(), true, false, nil, "Raw UTF-8 Unicode-folded / non-ASCII key Cost\\u212anown is rejected.")
	addRawTerm("terminal_reject_key_unknown_non_ascii", termSettledBase.add("\u00e9xtra", "1").bytes(), false, false, nil, "Unknown non-ASCII key is rejected by both Go and Python.")
	addRawTerm("terminal_reject_key_ascii_wrong_case_cost", termSettledBase.rename("Cost", "cost").bytes(), false, false, nil, "ASCII wrong-case known key cost is rejected.")
	addRawTerm("terminal_reject_key_ascii_wrong_case_status", termSettledBase.rename("Status", "status").bytes(), false, false, nil, "ASCII wrong-case known key status is rejected.")
	addRawTerm("terminal_reject_key_duplicate_exact", termSettledBase.add("Cost", "31").bytes(), false, false, nil, "Duplicate exact key is rejected.")
	addRawTerm("terminal_reject_key_duplicate_escaped", termSettledBase.add(`\u0043ost`, "31").bytes(), false, false, nil, "Escaped duplicate key is rejected.")
	for _, k := range []string{"Status", "Kind", "Outcome", "CostKnown", "Snapshot"} {
		addRawTerm("terminal_reject_null_"+strings.ToLower(k), termSettledBase.set(k, "null").bytes(), false, false, nil, "JSON null on "+k+" is rejected.")
	}

	addRawDisp("disposition_reject_key_cost_long_s_escaped", dispSettledBase.rename("Cost", `Co\u017ft`).bytes(), false, false, nil, "Unicode-folded / non-ASCII key Co\\u017ft is rejected.")
	addRawDisp("disposition_reject_key_cost_long_s_raw", dispSettledBase.rename("Cost", "Co\u017ft").bytes(), true, false, nil, "Raw UTF-8 Unicode-folded / non-ASCII key Co\\u017ft is rejected.")
	addRawDisp("disposition_reject_key_seq_long_s_escaped", dispSettledBase.rename("SnapshotSeq", `\u017fnapshotSeq`).bytes(), false, false, nil, "Unicode-folded / non-ASCII key \\u017fnapshotSeq is rejected.")
	addRawDisp("disposition_reject_key_seq_long_s_raw", dispSettledBase.rename("SnapshotSeq", "\u017fnapshotSeq").bytes(), true, false, nil, "Raw UTF-8 Unicode-folded / non-ASCII key \\u017fnapshotSeq is rejected.")
	addRawDisp("disposition_reject_key_costknown_kelvin_escaped", dispSettledBase.rename("CostKnown", `Cost\u212anown`).bytes(), false, false, nil, "Unicode-folded / non-ASCII key Cost\\u212anown is rejected.")
	addRawDisp("disposition_reject_key_costknown_kelvin_raw", dispSettledBase.rename("CostKnown", "Cost\u212anown").bytes(), true, false, nil, "Raw UTF-8 Unicode-folded / non-ASCII key Cost\\u212anown is rejected.")
	addRawDisp("disposition_reject_key_ascii_wrong_case", dispSettledBase.rename("Outcome", "outcome").bytes(), false, false, nil, "ASCII wrong-case known key outcome is rejected.")
	addRawDisp("disposition_reject_key_duplicate_exact", dispSettledBase.add("Cost", "31").bytes(), false, false, nil, "Duplicate exact key is rejected.")
	addRawDisp("disposition_reject_zero_reap_kind_pascal", dispZeroBase.add("Kind", `"reap"`).bytes(), false, false, nil, "Terminal-only Kind is rejected on a zero-reap disposition.")
	addRawDisp("disposition_reject_zero_reap_kind_lower", dispZeroBase.add("kind", `"reap"`).bytes(), false, false, nil, "Terminal-only lowercase kind is rejected on a zero-reap disposition.")
	addRawDisp("disposition_reject_zero_reap_charge_pascal", dispZeroBase.add("Charge", "0").bytes(), false, false, nil, "Terminal-only Charge is rejected on a zero-reap disposition.")
	addRawDisp("disposition_reject_zero_reap_charge_lower", dispZeroBase.add("charge", "0").bytes(), false, false, nil, "Terminal-only lowercase charge is rejected on a zero-reap disposition.")
	for _, k := range []string{"Status", "Outcome", "CostKnown", "Snapshot"} {
		addRawDisp("disposition_reject_null_"+strings.ToLower(k), dispSettledBase.set(k, "null").bytes(), false, false, nil, "JSON null on "+k+" is rejected.")
	}

	// Presence and context rejections.
	addRawTerm("terminal_reject_missing_status", termSettledBase.del("Status").bytes(), false, false, nil, "Missing Status is rejected.")
	addRawTerm("terminal_reject_empty_status", jsonObj{{"Status", `""`}}.bytes(), false, false, nil, "Empty Status is rejected.")
	addRawTerm("terminal_reject_won_reap_missing_charge_legacy", termWonBase.del("Snapshot").del("SnapshotSeq").del("Charge").bytes(), false, false, nil, "Legacy won reap missing Charge is rejected.")
	addRawTerm("terminal_reject_won_settle_missing_charge", []byte(`{"Status":"won","Kind":"settle","Outcome":"","Cost":306,"CostKnown":false}`), false, false, nil, "Won settle missing Charge is rejected.")
	addRawTerm("terminal_reject_settled_settle_missing_cost", []byte(`{"Status":"settled","Kind":"","Charge":306,"Outcome":"settled","CostKnown":true}`), false, false, nil, "Settled settle with a known cost missing Cost is rejected.")
	addRawTerm("terminal_reject_won_reap_missing_charge_snapshot", termWonBase.del("Charge").bytes(), false, false, nil, "Won snapshot reap missing Charge is rejected.")
	addRawTerm("terminal_reject_settled_reap_missing_cost_zero_reap", termZeroBase.del("Cost").bytes(), false, false, nil, "TerminalAnswer zero reap with CostKnown true missing Cost is rejected.")
	addRawTerm("terminal_reject_settled_reap_missing_cost_legacy", termSettledBase.del("Snapshot").del("SnapshotSeq").del("Cost").bytes(), false, false, nil, "Legacy TerminalAnswer settled reap with CostKnown true missing Cost is rejected.")
	addRawTerm("terminal_reject_won_reap_seq_zero", termWonBase.del("Snapshot").set("SnapshotSeq", "0").bytes(), false, false, nil, "Won reap with SnapshotSeq 0 is rejected.")
	addRawTerm("terminal_reject_snapshot_without_seq", termWonBase.del("SnapshotSeq").bytes(), false, false, nil, "Snapshot without SnapshotSeq is rejected.")
	addRawTerm("terminal_reject_zero_reap_with_snapshot", termZeroBase.add("Snapshot", string(snap0.bytes())).bytes(), false, false, nil, "SnapshotSeq 0 with Snapshot is rejected.")
	addRawTerm("terminal_reject_zero_reap_cost_unknown", termZeroBase.set("CostKnown", "false").bytes(), false, false, nil, "SnapshotSeq 0 with CostKnown false is rejected.")
	addRawTerm("terminal_reject_zero_reap_nonzero_cost", termZeroBase.set("Cost", "1").bytes(), false, false, nil, "SnapshotSeq 0 with nonzero Cost is rejected.")
	addRawTerm("terminal_reject_snapshot_cost_unknown", termSettledBase.set("CostKnown", "false").set("Cost", "0").set("Snapshot", string(snap0.bytes())).bytes(), false, false, nil, "Snapshot with CostKnown false is rejected.")
	addRawTerm("terminal_reject_unknown_cost_nonzero", termSettledBase.del("Snapshot").del("SnapshotSeq").set("CostKnown", "false").bytes(), false, false, nil, "Settled reap with CostKnown false and nonzero Cost is rejected.")
	addRawTerm("terminal_reject_won_charge_mismatch", termWonBase.set("Charge", "30").bytes(), false, false, nil, "Won reap Snapshot.charge mismatch is rejected.")
	addRawTerm("terminal_reject_settled_cost_mismatch", termSettledBase.set("Cost", "30").bytes(), false, false, nil, "Settled reap Snapshot.charge mismatch is rejected.")
	addRawTerm("terminal_reject_contradictory_won_outcome_reaped", jsonObj{{"Status", `"won"`}, {"Outcome", `"reaped_snapshot"`}}.bytes(), false, false, nil, "Won status with reaped_snapshot outcome is rejected.")
	addRawTerm("terminal_reject_contradictory_settled_kind_reap", jsonObj{{"Status", `"settled"`}, {"Kind", `"reap"`}, {"Charge", "0"}}.bytes(), false, false, nil, "Settled status with reap kind is rejected.")
	addRawTerm("terminal_reject_contradictory_settled_zero_kind", termZeroBase.set("Kind", `"settle"`).bytes(), false, false, nil, "Settled zero reap carrying Kind is rejected.")
	addRawTerm("terminal_reject_contradictory_settled_zero_charge", termZeroBase.set("Charge", "50").bytes(), false, false, nil, "Settled zero reap carrying nonzero Charge is rejected.")
	addRawTerm("terminal_reject_contradictory_won_reap_outcome", termWonBase.set("Outcome", `"settled"`).bytes(), false, false, nil, "Won reap carrying nonempty Outcome is rejected.")
	addRawTerm("terminal_reject_contradictory_won_reap_cost_known", termWonBase.set("CostKnown", "true").bytes(), false, false, nil, "Won reap carrying CostKnown true is rejected.")
	addRawTerm("terminal_reject_contradictory_won_reap_cost", termWonBase.set("Cost", "1").bytes(), false, false, nil, "Won reap carrying nonzero Cost is rejected.")
	addRawTerm("terminal_reject_non_reap_with_seq", jsonObj{{"Status", `"won"`}, {"Kind", `"settle"`}, {"Charge", "55"}, {"SnapshotSeq", "1"}}.bytes(), false, false, nil, "Non-reap TerminalAnswer carrying SnapshotSeq is rejected.")
	addRawTerm("terminal_reject_snapshot_extra_key", termWonBase.set("Snapshot", string(snap31.add("extra", "1").bytes())).bytes(), false, false, nil, "Extra key inside Snapshot object is rejected.")
	addRawTerm("terminal_reject_snapshot_missing_key", termWonBase.set("Snapshot", string(snap31.del("charge").bytes())).bytes(), false, false, nil, "Missing key inside Snapshot object is rejected.")
	addRawTerm("terminal_reject_counts_missing_key", termWonBase.set("Snapshot", string(snap31.set("counts", string(sampleCountsObj().del("reasoning_tokens").bytes())).bytes())).bytes(), false, false, nil, "Missing key inside Snapshot.counts is rejected.")
	addRawTerm("terminal_reject_counts_extra_key", termWonBase.set("Snapshot", string(snap31.set("counts", string(sampleCountsObj().add("extra", "0").bytes())).bytes())).bytes(), false, false, nil, "Extra key inside Snapshot.counts is rejected.")

	addRawDisp("disposition_reject_missing_status", dispSettledBase.del("Status").bytes(), false, false, nil, "Missing Status is rejected.")
	addRawDisp("disposition_reject_status_won", jsonObj{{"Status", `"won"`}}.bytes(), false, false, nil, "DispositionAnswer rejects status won.")
	addRawDisp("disposition_reject_pending_with_outcome", jsonObj{{"Status", `"pending"`}, {"Outcome", `"pending"`}}.bytes(), false, false, nil, "Non-settled disposition carrying Outcome is rejected.")
	addRawDisp("disposition_reject_pending_with_cost_known", jsonObj{{"Status", `"pending"`}, {"CostKnown", "true"}}.bytes(), false, false, nil, "Non-settled disposition carrying CostKnown is rejected.")
	addRawDisp("disposition_reject_pending_with_nonzero_cost", jsonObj{{"Status", `"pending"`}, {"Cost", "1"}}.bytes(), false, false, nil, "Non-settled disposition carrying nonzero Cost is rejected.")
	addRawDisp("disposition_reject_pending_with_seq", jsonObj{{"Status", `"pending"`}, {"SnapshotSeq", "1"}}.bytes(), false, false, nil, "Non-settled disposition carrying SnapshotSeq is rejected.")
	addRawDisp("disposition_reject_non_reap_with_seq", jsonObj{{"Status", `"settled"`}, {"Outcome", `"settled"`}, {"SnapshotSeq", "1"}}.bytes(), false, false, nil, "Non-reap settled disposition carrying SnapshotSeq is rejected.")
	addRawDisp("disposition_reject_snapshot_without_seq", dispSettledBase.del("SnapshotSeq").bytes(), false, false, nil, "Snapshot without SnapshotSeq is rejected.")
	addRawDisp("disposition_reject_zero_reap_with_snapshot", dispZeroBase.add("Snapshot", string(snap0.bytes())).bytes(), false, false, nil, "SnapshotSeq 0 with Snapshot is rejected.")
	addRawDisp("disposition_reject_zero_reap_cost_unknown", dispZeroBase.set("CostKnown", "false").bytes(), false, false, nil, "SnapshotSeq 0 with CostKnown false is rejected.")
	addRawDisp("disposition_reject_zero_reap_nonzero_cost", dispZeroBase.set("Cost", "1").bytes(), false, false, nil, "SnapshotSeq 0 with nonzero Cost is rejected.")
	addRawDisp("disposition_reject_cost_mismatch", dispSettledBase.set("Cost", "30").bytes(), false, false, nil, "Disposition Snapshot.charge mismatch is rejected.")
	addRawDisp("disposition_reject_omitted_cost_nonzero_snapshot", dispSettledBase.del("Cost").bytes(), false, false, nil, "Disposition omitting Cost defaults to 0 and rejects nonzero Snapshot.charge.")
	addRawDisp("disposition_reject_unknown_cost_nonzero", dispSettledBase.del("Snapshot").del("SnapshotSeq").set("CostKnown", "false").bytes(), false, false, nil, "Disposition settled reap with CostKnown false and nonzero Cost is rejected.")

	// Encoding rejections for both public answer types.
	cases = append(cases, buildEncodingRejectCases("terminal", "TerminalAnswer", termZeroBase.bytes())...)
	cases = append(cases, buildEncodingRejectCases("disposition", "DispositionAnswer", dispZeroBase.bytes())...)

	return answerVectorFile{
		Version:     1,
		Generator:   "go test ./internal/frontdoor -run TestTheSharedAnswerVectors -update",
		Description: "Shared public answer vectors for TerminalAnswer and DispositionAnswer covering cases where Go and Python agree. Non-UTF-8, BOM, UTF-16 and UTF-32 payloads (and exact-byte UTF-8 probes) are encoded in raw_hex; all other payloads are UTF-8 strings in wire.",
		Cases:       cases,
	}
}

// TestTheSharedAnswerVectors: the public answers that the gateway's Python reads
// the same way. The fixture is what the cases here make, and this package
// reads each of them as it says.
func TestTheSharedAnswerVectors(t *testing.T) {
	path := filepath.Join("..", "..", "testdata", "heartbeat_fields_answers_v1.json")
	doc := buildPublicAnswerVectors()
	made := renderVectorFile(doc)
	if *updateAnswerVectors {
		if err := os.WriteFile(path, made, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	if onDisk, err := os.ReadFile(path); err != nil || !bytes.Equal(onDisk, made) {
		t.Fatalf("%s is stale (%v); run this test with -update", path, err)
	}
	seen := map[string]bool{}
	for _, tc := range doc.Cases {
		if seen[tc.Name] {
			t.Fatalf("two cases named %s", tc.Name)
		}
		seen[tc.Name] = true
		raw := []byte{}
		if tc.Wire != nil {
			raw = []byte(*tc.Wire)
		} else if b, err := hex.DecodeString(*tc.RawHex); err == nil {
			raw = b
		}
		var got json.RawMessage
		var err error
		if tc.Type == "TerminalAnswer" {
			var a TerminalAnswer
			if err = readOne(bytes.NewReader(raw), &a); err == nil {
				got, err = termExpect(a), a.Validate()
			}
		} else {
			var a DispositionAnswer
			if err = readOne(bytes.NewReader(raw), &a); err == nil {
				got, err = dispExpect(a), a.Validate()
			}
		}
		if (err == nil) != tc.Accept || tc.Accept && !bytes.Equal(got, tc.Expected) {
			t.Errorf("%s: read as %s, %v; want accepted %t as %s", tc.Name, got, err, tc.Accept, tc.Expected)
		}
	}
}
