package billingv1

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"strings"
	"sync"
	"testing"
)

func fixtureNamed(t *testing.T, name string) fixtureCase {
	t.Helper()
	for _, c := range loadFixture(t).Cases {
		if c.Name == name {
			return c
		}
	}
	t.Fatal("missing fixture", name)
	return fixtureCase{}
}
func TestSnapshotImmutability(t *testing.T) {
	c := fixtureNamed(t, "tier_last_fallback")
	source := append([]byte{}, c.Snapshot...)
	s, err := ParseSnapshot(source)
	if err != nil {
		t.Fatal(err)
	}
	before, err := CanonicalBytes(s)
	if err != nil {
		t.Fatal(err)
	}
	for i := range source {
		source[i] = 'x'
	}
	copyOfSnapshot := s
	candidates := copyOfSnapshot.Candidates()
	candidates[0].EndpointID = "changed"
	candidates[0].Rates.InputMicroPerMillion = 999
	candidates[0].Tiers[0].Rates.InputMicroPerMillion = 999
	*candidates[0].Tiers[0].MaxPromptTokens = 999
	candidates = append(candidates, Candidate{})
	candidates[0].Tiers = append(candidates[0].Tiers, Tier{})
	before[0] = 'x'
	after, err := CanonicalBytes(s)
	if err != nil {
		t.Fatal(err)
	}
	parsedAgain, err := ParseSnapshot(c.Snapshot)
	if err != nil {
		t.Fatal(err)
	}
	original, err := CanonicalBytes(parsedAgain)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(after, original) {
		t.Fatal("caller mutated frozen snapshot")
	}
	raw, err := ParseRawUsage(c.RawUsage)
	if err != nil {
		t.Fatal(err)
	}
	result, err := Evaluate(s, c.SelectedEndpoint, raw, DefaultEligibility())
	if err != nil || result.ChargeMicro != *c.ExpectedChargeMicro {
		t.Fatalf("changed charge: %+v %v", result, err)
	}
}
func TestConcurrentEvaluation(t *testing.T) {
	c := fixtureNamed(t, "fallback_winner")
	s, err := ParseSnapshot(c.Snapshot)
	if err != nil {
		t.Fatal(err)
	}
	raw, err := ParseRawUsage(c.RawUsage)
	if err != nil {
		t.Fatal(err)
	}
	expectedHash, err := CanonicalHash(s)
	if err != nil {
		t.Fatal(err)
	}
	var group sync.WaitGroup
	for i := 0; i < 32; i++ {
		group.Add(1)
		go func() {
			defer group.Done()
			for j := 0; j < 50; j++ {
				result, err := Evaluate(s, c.SelectedEndpoint, raw, DefaultEligibility())
				if err != nil || result.ChargeMicro != *c.ExpectedChargeMicro || result.Usage != *c.ExpectedNormalizedUsage {
					t.Errorf("evaluation changed: %+v %v", result, err)
					return
				}
				hash, err := CanonicalHash(s)
				if err != nil || hash != expectedHash {
					t.Errorf("hash changed: %s %v", hash, err)
					return
				}
				detached := s.Candidates()
				detached[0].Rates.InputMicroPerMillion = int64(j)
			}
		}()
	}
	group.Wait()
}
func TestCheckedArithmetic(t *testing.T) {
	for _, pair := range [][2]int64{{math.MaxInt64, 1}, {-1, 0}, {0, -1}} {
		if _, err := checkedAdd(pair[0], pair[1]); err == nil {
			t.Fatalf("accepted add %v", pair)
		}
	}
	for _, pair := range [][2]int64{{math.MaxInt64, 2}, {-1, 0}, {0, -1}} {
		if _, err := checkedMultiply(pair[0], pair[1]); err == nil {
			t.Fatalf("accepted multiply %v", pair)
		}
	}
	if got, err := checkedAdd(math.MaxInt64-1, 1); err != nil || got != math.MaxInt64 {
		t.Fatal(got, err)
	}
	if got, err := checkedMultiply(math.MaxInt64, 0); err != nil || got != 0 {
		t.Fatal(got, err)
	}
}
func TestMalformedJSONAndZeroSnapshot(t *testing.T) {
	for _, raw := range [][]byte{[]byte(`{}`), []byte(`[]`), []byte(`null`), {0xff}, []byte(`{} {}`), []byte(`{"v":`)} {
		if _, err := ParseSnapshot(raw); err == nil {
			t.Fatalf("accepted %q", raw)
		}
	}
	if _, err := CanonicalBytes(Snapshot{}); err == nil {
		t.Fatal("canonical zero snapshot")
	}
	if _, err := Evaluate(Snapshot{}, "x", RawUsage{}, DefaultEligibility()); err == nil {
		t.Fatal("evaluated zero snapshot")
	}
	if (Snapshot{}).Candidates() != nil {
		t.Fatal("zero snapshot candidates")
	}
}
func TestCanonicalASCIIAndValidation(t *testing.T) {
	c := DefaultEligibility()
	c.UsageType = "é😀<&>\n"
	raw, err := CanonicalBytes(c)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Contains(raw, []byte(`"usage_type":"\u00e9\ud83d\ude00<&>\n"`)) {
		t.Fatalf("wrong ASCII escaping: %s", raw)
	}
	for _, b := range raw {
		if b > 127 {
			t.Fatal("non-ASCII canonical bytes")
		}
	}
	e := AcceptanceOutcome{Status: "accepted"}
	if _, err = CanonicalHash(e); err == nil {
		t.Fatal("hashed invalid acceptance")
	}
	e.Status = "conflict"
	hash, err := CanonicalHash(e)
	if err != nil || len(hash) != 64 {
		t.Fatal(hash, err)
	}
}
func TestDirectGoValuesValidated(t *testing.T) {
	c := fixtureNamed(t, "openai_cache")
	s, err := ParseSnapshot(c.Snapshot)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = Evaluate(s, c.SelectedEndpoint, RawUsage{InputTokens: -1}, DefaultEligibility()); err == nil {
		t.Fatal("negative Go usage")
	}
	observed := DefaultEligibility()
	observed.AppMarkup = -1
	if err = RequireEligible(observed); err == nil {
		t.Fatal("negative Go facts")
	}
	var envelope TerminalEnvelope
	valid := fixtureNamed(t, "envelope_settle")
	if err = json.Unmarshal(valid.Input, &envelope); err != nil {
		t.Fatal(err)
	}
	envelope.SnapshotVersion = 2
	if err = ValidateEnvelope(s, envelope); err == nil {
		t.Fatal("invalid Go envelope")
	}
}

func TestDecodeCollectionBoundsStopEarly(t *testing.T) {
	const wide = 500

	t.Run("wide_empty_candidates", func(t *testing.T) {
		elems := make([]string, wide)
		for i := range elems {
			elems[i] = "{}"
		}
		raw := snapshotText(elems...)
		var data snapshotData
		var counts decodeCounts
		err := parseModelCounted(raw, &data, "invalid_snapshot", &counts)
		var typed *Error
		if !errors.As(err, &typed) || typed.Code != "invalid_snapshot" {
			t.Fatalf("want invalid_snapshot, got %v", err)
		}
		if counts.sliceElements > maxCollectionLen {
			t.Fatalf("decoded %d candidate elements, want at most %d", counts.sliceElements, maxCollectionLen)
		}
	})

	t.Run("wide_valid_candidates", func(t *testing.T) {
		elems := make([]string, wide)
		for i := range elems {
			model := fmt.Sprintf("openai/m-%04d", i)
			ep := model + "@openai/prepaid"
			elems[i] = candidateText(ep, `"openai"`, model, "includes_cache")
		}
		raw := snapshotText(elems...)
		var data snapshotData
		var counts decodeCounts
		err := parseModelCounted(raw, &data, "invalid_snapshot", &counts)
		var typed *Error
		if !errors.As(err, &typed) || typed.Code != "invalid_snapshot" {
			t.Fatalf("want invalid_snapshot, got %v", err)
		}
		if counts.sliceElements != maxCollectionLen {
			t.Fatalf("decoded %d candidate elements, want exactly %d", counts.sliceElements, maxCollectionLen)
		}
	})

	t.Run("wide_valid_tiers", func(t *testing.T) {
		tiers := make([]string, wide)
		for i := range tiers {
			tiers[i] = fmt.Sprintf(
				`{"max_prompt_tokens":%d,"rates":{"input_micro_per_million":1000,"cached_input_micro_per_million":500,"cache_creation_micro_per_million":1250,"output_micro_per_million":2000}}`,
				i+1,
			)
		}
		cand := strings.Replace(
			candidateText("openai/m@openai/prepaid", `"openai"`, "openai/m", "includes_cache"),
			`"tiers":[]`,
			`"tiers":[`+strings.Join(tiers, ",")+`]`,
			1,
		)
		raw := snapshotText(cand)
		var data snapshotData
		var counts decodeCounts
		err := parseModelCounted(raw, &data, "invalid_snapshot", &counts)
		var typed *Error
		if !errors.As(err, &typed) || typed.Code != "invalid_snapshot" {
			t.Fatalf("want invalid_snapshot, got %v", err)
		}
		// 1 candidate element plus at most 64 tier elements.
		if counts.sliceElements != 1+maxCollectionLen {
			t.Fatalf("decoded %d slice elements, want %d", counts.sliceElements, 1+maxCollectionLen)
		}
	})

	t.Run("wide_unknown_object_fields", func(t *testing.T) {
		members := make([]string, wide)
		for i := range members {
			members[i] = fmt.Sprintf(`"u%d":1`, i)
		}
		raw := []byte("{" + strings.Join(members, ",") + "}")
		var data snapshotData
		var counts decodeCounts
		err := parseModelCounted(raw, &data, "invalid_snapshot", &counts)
		var typed *Error
		if !errors.As(err, &typed) || typed.Code != "invalid_snapshot" {
			t.Fatalf("want invalid_snapshot, got %v", err)
		}
		if counts.objectFields > maxCollectionLen {
			t.Fatalf("decoded %d object fields, want at most %d", counts.objectFields, maxCollectionLen)
		}
	})

	t.Run("generic_decodeJSON_bounds", func(t *testing.T) {
		elems := make([]string, wide)
		for i := range elems {
			elems[i] = "{}"
		}
		var arrCounts decodeCounts
		if _, err := decodeJSONCounted([]byte("["+strings.Join(elems, ",")+"]"), &arrCounts); err == nil {
			t.Fatal("expected error for wide array")
		}
		if arrCounts.sliceElements != maxCollectionLen {
			t.Fatalf("decodeJSON decoded %d array elements, want %d", arrCounts.sliceElements, maxCollectionLen)
		}

		members := make([]string, wide)
		for i := range members {
			members[i] = fmt.Sprintf(`"k%d":1`, i)
		}
		var objCounts decodeCounts
		if _, err := decodeJSONCounted([]byte("{"+strings.Join(members, ",")+"}"), &objCounts); err == nil {
			t.Fatal("expected error for wide object")
		}
		if objCounts.objectFields != maxCollectionLen {
			t.Fatalf("decodeJSON decoded %d object fields, want %d", objCounts.objectFields, maxCollectionLen)
		}
	})

	t.Run("exact_limit_64_candidates_and_64_tiers_accepted", func(t *testing.T) {
		tiers := make([]string, maxCollectionLen)
		for i := range tiers {
			tiers[i] = fmt.Sprintf(
				`{"max_prompt_tokens":%d,"rates":{"input_micro_per_million":1000,"cached_input_micro_per_million":500,"cache_creation_micro_per_million":1250,"output_micro_per_million":2000}}`,
				i+1,
			)
		}
		tierJSON := `"tiers":[` + strings.Join(tiers, ",") + `]`
		cands := make([]string, maxCollectionLen)
		for i := range cands {
			model := fmt.Sprintf("openai/m-%04d", i)
			ep := model + "@openai/prepaid"
			cands[i] = strings.Replace(
				candidateText(ep, `"openai"`, model, "includes_cache"),
				`"tiers":[]`,
				tierJSON,
				1,
			)
		}
		raw := snapshotText(cands...)
		s, err := ParseSnapshot(raw)
		if err != nil {
			t.Fatalf("64 candidates with 64 tiers failed: %v", err)
		}
		if len(s.Candidates()) != maxCollectionLen || len(s.Candidates()[0].Tiers) != maxCollectionLen {
			t.Fatalf("unexpected lengths: %d candidates, %d tiers", len(s.Candidates()), len(s.Candidates()[0].Tiers))
		}
		if _, err := CanonicalBytes(s); err != nil {
			t.Fatalf("CanonicalBytes on 64x64 snapshot failed: %v", err)
		}
	})
}
