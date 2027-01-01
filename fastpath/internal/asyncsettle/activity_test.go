package asyncsettle

import (
	"maps"
	"slices"
	"strings"
	"testing"
)

// activityOf is a vector's activity, whose members say what each is of its own
// accord, as Read gives it.
func activityOf(said map[string]any) *Activity {
	if said == nil {
		return nil
	}
	text := func(name string) *string {
		if value, there := said[name]; there {
			word := value.(string)
			return &word
		}
		return nil
	}
	out := &Activity{
		App: said["app"].(string), FinishReason: said["finish_reason"].(string), ElapsedMS: int64(said["elapsed_ms"].(float64)),
		User: text("user"), SessionID: text("session_id"), HTTPReferer: text("http_referer"),
		GatewayRequestID: text("gateway_request_id"),
	}
	if first, there := said["first_token_ms"]; there {
		ms := int64(first.(float64))
		out.FirstTokenMS = &ms
	}
	if categories, there := said["app_categories"]; there {
		for _, category := range categories.([]any) {
			out.AppCategories = append(out.AppCategories, category.(string))
		}
	}
	if client, there := said["client"]; there {
		out.Client = map[string]any{}
		for name, value := range client.(map[string]any) {
			if number, is := value.(float64); is {
				value = int64(number)
			}
			out.Client[name] = value
		}
	}
	return out
}

// The vectors that are taken hold every word that the router's schema lists.
func TestActivityClientHasTheRoutersWordsAlone(t *testing.T) {
	theirs := map[string]map[string]bool{}
	for _, tc := range loadVectors(t) {
		if tc.Refused != "" || tc.Settle == nil {
			continue
		}
		client, _ := tc.Settle.Activity["client"].(map[string]any)
		for name, value := range client {
			if _, ours := clientWords[name]; !ours {
				continue
			}
			if theirs[name] == nil {
				theirs[name] = map[string]bool{}
			}
			theirs[name][value.(string)] = true
		}
	}
	for name, words := range clientWords {
		if got, want := slices.Sorted(slices.Values(words)), slices.Sorted(maps.Keys(theirs[name])); !slices.Equal(got, want) {
			t.Errorf("%s: %q, and the router's are %q", name, got, want)
		}
	}
}

// What the router takes and the edge does not: it goes to the router, so that
// no row is made here of what the two could read in two ways.
func TestActivityThatGoesToTheRouter(t *testing.T) {
	const least = `{"v":1,"app":"Example App","finish_reason":"stop","elapsed_ms":1234`
	if _, ok := readActivity([]byte(least + `}`)); !ok {
		t.Fatal("the least activity is not taken")
	}
	for name, more := range map[string]string{
		"our own monitor's":           `,"synthetic":true`,
		"a user that is null":         `,"user":null`,
		"a client that is null":       `,"client":null`,
		"a client's word is null":     `,"client":{"sdk":null}`,
		"a client's number is -0":     `,"client":{"attempt":-0}`,
		"a client's v is 1.0":         `,"client":{"v":1.0}`,
		"space around a client's own": `,"client":{"runtime":" node/20 "}`,
		"a line behind a category":    `,"app_categories":["chat\n"]`,
		"a line behind a request id":  `,"gateway_request_id":"rlog_00000000000000000000000000000000\n"`,
		"an address with a name":      `,"http_referer":"https://user:word@app.example/"`,
		"an address in capitals":      `,"http_referer":"HTTPS://app.example/"`,
		"an address in numbers":       `,"http_referer":"https://[2001:db8::1]/"`,
		"a host with a wide letter":   `,"http_referer":"https://b\u00fccher.example/"`,
		"a page with a wide letter":   `,"http_referer":"https://app.example/\u00e9"`,
		"a page with a space":         `,"http_referer":"https://app.example/a line"`,
		"a line behind an address":    `,"http_referer":"https://app.example/\n"`,
		"a host that begins wrong":    `,"http_referer":"https://.app.example/"`,
		"no number of a port":         `,"http_referer":"https://app.example:/"`,
		"a port that begins with 0":   `,"http_referer":"https://app.example:080/"`,
	} {
		if _, ok := readActivity([]byte(least + more + `}`)); ok {
			t.Errorf("%s: taken", name)
		}
	}
	for name, app := range map[string]string{
		"the monitor's": syntheticApp, "space before": ` App`, "space behind": `App\u00a0`, "a line behind": `App\n`,
		"a wide space": `App\u2028`, "a control character": `\u001fApp`,
	} {
		if _, ok := readActivity([]byte(strings.Replace(least, "Example App", app, 1) + `}`)); ok {
			t.Errorf("an app, %s: taken", name)
		}
	}
	for _, reason := range []string{`stop\n`, ` stop`} {
		if _, ok := readActivity([]byte(strings.Replace(least, `"stop"`, `"`+reason+`"`, 1) + `}`)); ok {
			t.Errorf("an end of %q: taken", reason)
		}
	}
	for _, port := range []string{"1", "9999", "10000", "65535"} {
		if _, ok := readActivity([]byte(least + `,"http_referer":"https://app.example:` + port + `/"}`)); !ok {
			t.Errorf("port %s: not taken", port)
		}
	}
	for _, port := range []string{"0", "65536", "99999", "100000"} {
		if _, ok := readActivity([]byte(least + `,"http_referer":"https://app.example:` + port + `/"}`)); ok {
			t.Errorf("port %s: taken", port)
		}
	}
	if _, ok := readActivity([]byte(strings.Replace(least, "Example App", `A\u2028 \n\u001fp`, 1) + `}`)); !ok {
		t.Error("an app with space inside: not taken")
	}
}
