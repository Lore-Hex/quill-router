package billingv1

import (
	"encoding/json"
	"errors"
	"os"
	"testing"
)

func TestDecideEligibilityAndEnvelope(t *testing.T) {
	raw, err := os.ReadFile(fixtureDir + "decide_v1.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		AuthorizeResponse struct {
			Data struct {
				Snapshot json.RawMessage `json:"billing_snapshot"`
			} `json:"data"`
		} `json:"authorize_response"`
		Terminal TerminalEnvelope `json:"terminal"`
	}
	if json.Unmarshal(raw, &f) != nil {
		t.Fatal("fixture decode failed")
	}
	snapshot, err := ParseSnapshot(f.AuthorizeResponse.Data.Snapshot)
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		route              string
		streamed, eligible bool
	}{
		{"decide", false, true}, {"decide", true, false}, {"embeddings", false, false}, {"other", false, false}, {"chat.completions", true, true}, {"responses", true, true}, {"messages", false, true}, {"messages", true, true},
	} {
		t.Run(tc.route+map[bool]string{false: "/plain", true: "/streamed"}[tc.streamed], func(t *testing.T) {
			facts := DefaultEligibility()
			facts.RouteType = tc.route
			facts.Streamed = tc.streamed
			err := RequireEligible(facts)
			if (err == nil) != tc.eligible {
				t.Fatal("eligibility differs")
			}
			if !tc.eligible {
				var typed *Error
				if !errors.As(err, &typed) || typed.Code != "unsupported_route" {
					t.Error("wrong exclusion")
				}
			}
			terminal := f.Terminal
			terminal.RouteType = tc.route
			terminal.Streamed = tc.streamed
			if (ValidateEnvelope(snapshot, terminal) == nil) != tc.eligible {
				t.Error("envelope eligibility differs")
			}
			if tc.eligible {
				encoded, err := CanonicalBytes(terminal)
				if err != nil {
					t.Fatal(err)
				}
				if _, err = ParseEnvelope(encoded); err != nil {
					t.Fatal("eligible envelope cannot round trip")
				}
			}
		})
	}
}

func TestMessagesEvaluationBothCacheConventions(t *testing.T) {
	// Independent expected values for rates:
	//   input=1_000_000, cached_input=500_000, cache_creation=1_250_000, output=2_000_000
	//   per million tokens (half-up rounding):
	//
	// excludes_cache (Anthropic): raw input=120, cache_read=40, cache_creation=15, output=80
	//   uncached = 120, total_prompt = 120+40+15 = 175
	//   charge = 120*1 + 40*0.5 + 15*1.25 + 80*2 = 120 + 20 + 19 (18.75 -> 19) + 160 = 319
	//
	// includes_cache (fixture): raw input=150, cache_read=40, cache_creation=10, output=60
	//   uncached = 150-40-10 = 100, total_prompt = 150
	//   charge = 100*1 + 40*0.5 + 10*1.25 + 60*2 = 100 + 20 + 13 (12.5 -> 13) + 120 = 253
	for _, tc := range []struct {
		name         string
		provider     string
		model        string
		convention   string
		streamed     bool
		raw          RawUsage
		wantUncached int64
		wantTotal    int64
		wantCharge   int64
	}{
		{
			name:         "excludes_cache_stream",
			provider:     "anthropic",
			model:        "anthropic/claude-sonnet-4",
			convention:   "excludes_cache",
			streamed:     true,
			raw:          RawUsage{InputTokens: 120, OutputTokens: 80, CacheReadTokens: 40, CacheCreationTokens: 15, ReasoningTokens: 25},
			wantUncached: 120,
			wantTotal:    175,
			wantCharge:   319,
		},
		{
			name:         "excludes_cache_non_stream",
			provider:     "anthropic",
			model:        "anthropic/claude-sonnet-4",
			convention:   "excludes_cache",
			streamed:     false,
			raw:          RawUsage{InputTokens: 120, OutputTokens: 80, CacheReadTokens: 40, CacheCreationTokens: 15, ReasoningTokens: 25},
			wantUncached: 120,
			wantTotal:    175,
			wantCharge:   319,
		},
		{
			name:         "includes_cache_stream",
			provider:     "fixture-provider",
			model:        "fixture-lab/model-v1",
			convention:   "includes_cache",
			streamed:     true,
			raw:          RawUsage{InputTokens: 150, OutputTokens: 60, CacheReadTokens: 40, CacheCreationTokens: 10, ReasoningTokens: 25},
			wantUncached: 100,
			wantTotal:    150,
			wantCharge:   253,
		},
		{
			name:         "includes_cache_non_stream",
			provider:     "fixture-provider",
			model:        "fixture-lab/model-v1",
			convention:   "includes_cache",
			streamed:     false,
			raw:          RawUsage{InputTokens: 150, OutputTokens: 60, CacheReadTokens: 40, CacheCreationTokens: 10, ReasoningTokens: 25},
			wantUncached: 100,
			wantTotal:    150,
			wantCharge:   253,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			epID := tc.model + "@" + tc.provider + "/prepaid"
			rawSnap, err := json.Marshal(snapshotData{
				V:    1,
				Kind: "credits_endpoint",
				Candidates: []Candidate{{
					EndpointID:          epID,
					Provider:            tc.provider,
					ModelID:             tc.model,
					UsageType:           "Credits",
					PriceHistoryVersion: 1,
					Rates: Rates{
						InputMicroPerMillion:         1_000_000,
						CachedInputMicroPerMillion:   500_000,
						CacheCreationMicroPerMillion: 1_250_000,
						OutputMicroPerMillion:        2_000_000,
					},
					Tiers:            []Tier{},
					RequestFeeMicro:  0,
					Rounding:         "half_up_per_million",
					PromptConvention: tc.convention,
					OutputConvention: "includes_reasoning",
				}},
				MinimumCharge: "one_micro_if_positive",
				TierBasis:     "total_prompt",
				TierBoundary:  "inclusive",
				TierFallback:  "last_tier",
			})
			if err != nil {
				t.Fatalf("Marshal snapshot: %v", err)
			}
			snap, err := ParseSnapshot(rawSnap)
			if err != nil {
				t.Fatalf("ParseSnapshot: %v", err)
			}
			obs := DefaultEligibility()
			obs.RouteType = "messages"
			obs.Streamed = tc.streamed
			got, err := Evaluate(snap, epID, tc.raw, obs)
			if err != nil {
				t.Fatalf("Evaluate: %v", err)
			}
			if got.Usage.UncachedInputTokens != tc.wantUncached || got.Usage.TotalPromptTokens != tc.wantTotal || got.ChargeMicro != tc.wantCharge {
				t.Fatalf("got uncached=%d total=%d charge=%d, want %d %d %d",
					got.Usage.UncachedInputTokens, got.Usage.TotalPromptTokens, got.ChargeMicro,
					tc.wantUncached, tc.wantTotal, tc.wantCharge)
			}
		})
	}
}
