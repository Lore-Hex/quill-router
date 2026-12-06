package edge

import (
	"encoding/json"
	"os"
	"reflect"
	"strings"
	"testing"
)

func TestProviderChoiceSharedContract(t *testing.T) {
	b, err := os.ReadFile("../../../tests/fixtures/provider_choice.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct{ Raw, Top, Expected json.RawMessage }
	if err := json.Unmarshal(b, &cases); err != nil {
		t.Fatal(err)
	}
	known := func(s string) bool { return s == "venice" || s == "chutes" || s == "google" || s == "vertex-ai" }
	for _, c := range cases {
		b, err := json.Marshal(providerChoice(c.Raw, c.Top, known))
		if err != nil {
			t.Fatal(err)
		}
		var got, want any
		if err := json.Unmarshal(b, &got); err != nil {
			t.Fatal(err)
		}
		if err := json.Unmarshal(c.Expected, &want); err != nil {
			t.Fatal(err)
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("got %s, want %s", b, c.Expected)
		}
	}
	if got := providerChoice(json.RawMessage(`{"only":"`+strings.Repeat("a", 8300)+`"}`), nil, known); got["projection_unavailable"] != true {
		t.Fatal("oversize projection indistinguishable from no pin")
	}
}
