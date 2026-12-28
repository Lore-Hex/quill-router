package decide

// Only these prepaid pairs use Tinfoil's attested Decisions protocol. They
// are not chat, auction or generic System One routes.
var tinfoilDecisions = map[string]string{
	"tinfoil/decision-small":  "decision-small",
	"tinfoil/decision-medium": "decision-medium",
	"tinfoil/decision-large":  "decision-large",
}

func TinfoilNative(model string) string { return tinfoilDecisions[model] }
