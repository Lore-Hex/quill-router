package routingsnapshot

import (
	"testing"
	"time"
)

func TestSponsoredStreamStageD(t *testing.T) {
	const id = "stealth/eliza-quark@stealth/prepaid"
	stream, route := true, "chat.completions"
	req := Request{Model: "stealth/eliza-quark", Stream: &stream, RouteType: &route, At: time.Unix(10, 0)}
	in := StageDInputs{EligibilityEnabled: true, Pilot: true, HeartbeatEnabled: true,
		BootAccepted: true, HeartbeatDeclared: true, StandardEndpointPricing: true, SettlementBackend: true}
	price := Price{EndpointID: id, Tiers: []Tier{{}}}
	s := Snapshot{endpointIndex: map[string]int{id: 0}, Endpoints: []Endpoint{{
		ID: id, ModelID: "stealth/eliza-quark", Provider: "stealth", UsageType: usageCredits,
		Epochs: []Epoch{{Price: price}},
	}}}
	r := Result{Outcome: Answered, Candidates: []string{id}}
	check := func(want string) {
		t.Helper()
		if got, ok := s.StageDReason(in, req, r); !ok || got != want {
			t.Fatalf("got %q, ok=%v; want %q", got, ok, want)
		}
	}
	check("pricing_kind")
	price.Tiers[0].Rates.CachedInputMicroPerMillion = 1
	check("ok")
	price.Tiers[0].Rates = Rates{}
	s.Endpoints[0].Epochs = append(s.Endpoints[0].Epochs, Epoch{StartsAt: 11, Price: Price{
		EndpointID: id, RequestFeeMicro: 1, Tiers: []Tier{{}},
	}})
	check("pricing_kind")
	req.At = time.Unix(11, 0)
	check("ok")
}
