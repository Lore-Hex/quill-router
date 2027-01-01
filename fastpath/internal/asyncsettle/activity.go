package asyncsettle

import (
	"bytes"
	"encoding/json"
	"math"
	"regexp"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"
)

// Activity is what a settle says of its request beside what it used
// (docs/design/async-settle-activity.md). It prices nothing. The rules are
// services/settle_activity.py's, and what is not taken here goes to the router,
// which takes it or refuses it.
type Activity struct {
	App, FinishReason                              string
	ElapsedMS                                      int64
	FirstTokenMS                                   *int64
	User, SessionID, HTTPReferer, GatewayRequestID *string
	AppCategories                                  []string
	// Client holds the client's own members by their names: a string, an int64
	// or a bool each.
	Client map[string]any
}

const (
	syntheticApp     = "TrustedRouter Synthetic"
	mostMilliseconds = 86_400_000 // MOST_MILLISECONDS
	mostClientMS     = 3_600_000
)

var (
	// refererForm is narrower than the router's rule, which reads an address as
	// Python's urllib does: what it leaves out goes there.
	refererForm      = regexp.MustCompile(`^https?://[A-Za-z0-9][A-Za-z0-9.-]*(?::([1-9][0-9]{0,4}))?(?:[/?#][!-~]*)?$`)
	finishReasonForm = regexp.MustCompile(`^[!-~]{1,64}$`)
	categoryForm     = regexp.MustCompile(`^[a-z0-9]+(?:-[a-z0-9]+)*$`)
	requestIDForm    = regexp.MustCompile(`^rlog_[0-9a-f]{32}$`)
	wholeNumber      = regexp.MustCompile(`^(?:0|[1-9][0-9]{0,17})$`)
	sdkVersionForm   = regexp.MustCompile(`^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}([-+][0-9A-Za-z.]{0,20})?$`)
	runtimeForm      = regexp.MustCompile(`^[a-z]{1,10}/[0-9A-Za-z.+-]{1,24}$`)
)

// clientWords are the members of a client that hold one word of a list
// (client_context.py).
var clientWords = map[string][]string{
	"source": {"tr", "stainless", "none"},
	"sdk": {
		"tr-py", "tr-js", "tr-go", "tr-rust", "tr-java", "tr-swift",
		"openai-python", "openai-js", "openai-go", "openai-java", "openai-other",
		"anthropic-python", "anthropic-js", "anthropic-go", "anthropic-java", "anthropic-other", "other",
	},
	"lang":         {"python", "js", "go", "rust", "java", "swift", "kotlin", "ruby", "csharp", "php", "dart", "other"},
	"os":           {"linux", "macos", "windows", "ios", "android", "freebsd", "other"},
	"arch":         {"x64", "x32", "arm", "arm64", "wasm", "other"},
	"prev_outcome": {"none", "http_error", "transport_error", "timeout", "stream_broken"},
	"prev_error_class": {
		"none", "dns", "tls", "connect_refused", "connect_timeout", "connect_error", "read_timeout", "write_timeout",
		"pool_timeout", "protocol_error", "reset", "io_error", "proxy_error", "stream_stalled", "unknown",
	},
	"prev_host": {"none", "apex", "ally", "uptime", "us_central1", "us_east4", "us_west1", "europe_west4", "control", "custom"},
}

// clientNumbers are those that hold a whole number, with its least and its most.
var clientNumbers = map[string][2]int64{
	"v": {1, 1}, "timeout_ms": {1, mostClientMS}, "attempt": {0, 99},
	"prev_elapsed_ms": {0, mostClientMS}, "since_first_ms": {0, mostClientMS},
}

// readActivity takes the member apart. Its text is of a body that parseOuter
// took: UTF-8, and no half of a surrogate pair.
func readActivity(raw []byte) (*Activity, bool) {
	members, ok := objectMembers(raw)
	if !ok {
		return nil, false
	}
	var out Activity
	need := 4 // v, app, finish_reason, elapsed_ms
	for name, value := range members {
		switch name {
		case "v":
			_, ok = numberOf(value, 1, 1)
			need--
		case "app":
			// Our own monitor's traffic makes no benchmark row, and is Python's.
			out.App, ok = textOf(value, 120)
			ok = ok && out.App != "" && out.App != syntheticApp
			need--
		case "finish_reason":
			out.FinishReason, ok = textOf(value, 64)
			ok = ok && finishReasonForm.MatchString(out.FinishReason)
			need--
		case "elapsed_ms":
			out.ElapsedMS, ok = numberOf(value, 1, mostMilliseconds)
			need--
		case "first_token_ms":
			var first int64
			first, ok = numberOf(value, 1, mostMilliseconds)
			out.FirstTokenMS = &first
		case "synthetic":
			ok = string(value) == "false"
		case "user":
			out.User, ok = optionalText(value, 256)
		case "session_id":
			out.SessionID, ok = optionalText(value, 256)
		case "http_referer":
			out.HTTPReferer, ok = optionalText(value, 2048)
			ok = ok && isAddress(*out.HTTPReferer)
		case "gateway_request_id":
			out.GatewayRequestID, ok = optionalText(value, 37)
			ok = ok && requestIDForm.MatchString(*out.GatewayRequestID)
		case "app_categories":
			out.AppCategories, ok = categoriesOf(value)
		case "client":
			out.Client, ok = clientOf(value)
		default:
			ok = false
		}
		if !ok {
			return nil, false
		}
	}
	return &out, need == 0
}

// objectMembers splits an object, which may name no member twice. raw is one
// value: what decoded the body cut it out.
func objectMembers(raw []byte) (map[string]json.RawMessage, bool) {
	d := json.NewDecoder(bytes.NewReader(raw))
	if open, err := d.Token(); err != nil || open != json.Delim('{') {
		return nil, false
	}
	out := map[string]json.RawMessage{}
	for d.More() {
		name, err := d.Token()
		if err != nil {
			return nil, false
		}
		var value json.RawMessage
		if d.Decode(&value) != nil {
			return nil, false
		}
		if _, twice := out[name.(string)]; twice {
			return nil, false
		}
		out[name.(string)] = value
	}
	return out, true
}

func textOf(raw json.RawMessage, most int) (string, bool) {
	var text string
	if len(raw) == 0 || raw[0] != '"' || json.Unmarshal(raw, &text) != nil {
		return "", false
	}
	// The router takes space off a text's ends; one that has any goes there.
	return text, utf8.RuneCountInString(text) <= most && text == strings.TrimFunc(text, isEdge)
}

func isEdge(r rune) bool { return r <= ' ' || unicode.IsSpace(r) }

func optionalText(raw json.RawMessage, most int) (*string, bool) {
	text, ok := textOf(raw, most)
	return &text, ok
}

func numberOf(raw json.RawMessage, least, most int64) (int64, bool) {
	if !wholeNumber.Match(raw) {
		return 0, false
	}
	n, err := strconv.ParseInt(string(raw), 10, 64)
	return n, err == nil && n >= least && n <= most
}

func categoriesOf(raw json.RawMessage) ([]string, bool) {
	var items []json.RawMessage
	if len(raw) == 0 || raw[0] != '[' || json.Unmarshal(raw, &items) != nil || len(items) > 2 {
		return nil, false
	}
	var out []string
	for _, item := range items {
		category, ok := textOf(item, 30)
		if !ok || !categoryForm.MatchString(category) {
			return nil, false
		}
		out = append(out, category)
	}
	return out, true
}

func clientOf(raw json.RawMessage) (map[string]any, bool) {
	members, ok := objectMembers(raw)
	if !ok {
		return nil, false
	}
	out := make(map[string]any, len(members))
	for name, value := range members {
		if limits, number := clientNumbers[name]; number {
			n, ok := numberOf(value, limits[0], limits[1])
			if !ok {
				return nil, false
			}
			out[name] = n
			continue
		}
		switch name {
		case "stream", "failover_used":
			if string(value) != "true" && string(value) != "false" {
				return nil, false
			}
			out[name] = string(value) == "true"
			continue
		}
		text, ok := textOf(value, 40)
		if !ok {
			return nil, false
		}
		switch name {
		case "sdk_version":
			ok = len(text) <= 32 && sdkVersionForm.MatchString(text)
		case "runtime":
			ok = runtimeForm.MatchString(text)
		default:
			ok = isOneOf(text, clientWords[name])
		}
		if !ok {
			return nil, false
		}
		out[name] = text
	}
	return out, true
}

func isOneOf(word string, words []string) bool {
	for _, known := range words {
		if word == known {
			return true
		}
	}
	return false
}

// isAddress: text is a web address in refererForm, of a port that there is.
func isAddress(text string) bool {
	parts := refererForm.FindStringSubmatch(text)
	if parts == nil {
		return false
	}
	port, _ := strconv.Atoi("0" + parts[1]) // five digits at most
	return port <= math.MaxUint16
}
