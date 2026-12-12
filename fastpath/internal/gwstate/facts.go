// Package gwstate holds what the edge knows of an API key and its workspace
// when it decides an authorize itself (E2, docs/design/fast-admission-e2-*):
// facts read from production's stored JSON, and whether they keep the key in
// the cohort Go may answer for.
//
// The facts mirror what Python's authorize reads from the same bodies
// (storage_models.ApiKey and Workspace, decoded by decode_auth_record), and
// their verdicts are held to Python's own predicates by
// fastpath/testdata/gateway_key_vectors_v1.json
// (scripts/fastpath/gateway_key_vectors.py). Where Python's reading turns on
// a body Go does not read the way Python does (a field of another JSON type
// than production writes, a timestamp in an ISO form production never
// writes, a tag outside ASCII), the facts say so and are not eligible: the
// edge passes the request to Python, which decides. They never admit a key
// Python would not.
//
// Nothing imports the package yet: it is dark until the edge's decide path.
package gwstate

import (
	"bytes"
	"encoding/json"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// The reasons a key is not in the cohort, in the order the facts check them.
// The order is Python's authorize order where Python refuses (401 disabled or
// expired, 403 scope, 400 tags) and the pilot's for the rest.
const (
	// ReasonKeyShape prefixes a body Go does not read the way Python does:
	// "key_shape:<field>".
	ReasonKeyShape    = "key_shape"
	ReasonKeyDisabled = "key_disabled"
	// ReasonKeyExpiresAt is an expires_at Go does not parse (Python may
	// read it as a time, or count it expired).
	ReasonKeyExpiresAt = "key_expires_at"
	ReasonKeyExpired   = "key_expired"
	ReasonKeyScope     = "key_scope"
	ReasonKeyFederated = "key_federated"
	ReasonKeyTags      = "key_tags"
	// ReasonKeyTagsNonASCII is a tag outside ASCII, whose validity turns
	// on Unicode categories Go does not reproduce.
	ReasonKeyTagsNonASCII = "key_tags_non_ascii"
	ReasonKeyApp          = "key_app"
	ReasonKeyLimit        = "key_limit"
	// ReasonKeyWindowLimit and ReasonKeyWindowAlert are a windowed key's
	// reasons under the pilot's rule (KeyWindows.Reason, PilotAt): windows
	// Python's authorize enforces, or alert-only ones it never checks.
	// ParseKey keeps such a key eligible, with Windows.
	ReasonKeyWindowLimit   = "key_window_limit"
	ReasonKeyWindowAlert   = "key_window_alert"
	ReasonKeyBudgetStrict  = "key_budget_strict"
	ReasonWorkspaceShape   = "workspace_shape"
	ReasonWorkspaceGone    = "workspace_unavailable"
	ReasonWorkspacePaused  = "workspace_paused"
	ReasonWorkspaceFederal = "workspace_federated"
	ReasonWorkspaceOrigin  = "workspace_origin"
)

// Pair is one of a key's default tags.
type Pair struct{ Key, Value string }

// KeyFacts is an API key as the edge's cohort gate reads it.
type KeyFacts struct {
	// Eligible is whether every fact but expiry keeps the key in the
	// cohort; Reason is the first that does not ("" when Eligible). At
	// adds expiry, which depends on the time. It is necessary, not
	// sufficient: what turns on the request or the edge policy rather than
	// the key's body is gated where those are known (G10): the monitor key
	// (the policy's monitor_lookup_hash), a request that names its key by
	// api_key_hash, _require_monitor_model_key, and the boot binding of
	// LookupHash.
	Eligible bool
	Reason   string
	// Hash is the key's hash (the authorization's key_hash), LookupHash the
	// lookup hash its body records (what a boot signature binds), and
	// WorkspaceID the workspace the key spends from.
	Hash, LookupHash, WorkspaceID string
	CreatorUserID                 string
	// ExpiresAt is when the key stops working, zero for never.
	ExpiresAt time.Time
	// Tags are the key's default tags in the order its body lists them, as
	// Python's merge keeps them (a repeated key keeps its first place and
	// its last value).
	Tags []Pair
	// Windows are the key's spend windows, nil for a key with none
	// configured (docs/design/fast-admission-e2-key-windows.md section
	// 4.7). They do not keep a key out of the cohort: the edge policy's
	// fastpath_pilot_key_windows does, as a decision gate (edge/decide.go).
	Windows *KeyWindows
	// StrictLimitless is a budget_strict key with no lifetime limit and no
	// spend window (docs/design/fast-admission-e2-strict-keys.md section
	// 4.1). Python's strict reserve never refuses such a key for its budget,
	// and its limits can never go from none to some
	// (storage_key_patch.StrictKeyFirstLimit), so it is Eligible: the edge
	// policy's fastpath_pilot_strict_keys keeps it out, at the key's place
	// in the fact order (edge/decide.go), and so does a counter row Python
	// would not find or would find limited (Facts.StrictRow). A strict key
	// with any limit stays out here, key_limit or key_budget_strict.
	StrictLimitless bool
	// Shards is the key's usage_shard_count (1 to 64), kept for an eligible
	// key: Python's authorize refuses a strict key whose count is not 1
	// (storage_gcp_counters.key_usage_shard_count raises, a 500), so a
	// limitless strict key with another count passes (edge/decide.go).
	Shards int
	// Cap is the key's lifetime cap, nil for a key with none, and for one
	// with a cap that stays out of the cohort as key_limit: a budget_strict
	// key, a limit Go does not read exactly, or windows Go does not read
	// exactly (docs/design/fast-admission-e2-soft-caps.md section 4.2). A
	// key with a Cap is Eligible: the edge policy's fastpath_pilot_soft_caps
	// keeps it out, at key_limit's place in the fact order
	// (edge/decide.go), and under enforce the room its tr_key_limit rows
	// leave decides each request (keycap.Check). It may carry Windows
	// too, which gate it as they gate any key.
	Cap *KeyCap
}

// KeyCap is a key's lifetime cap as its stored body carries it: Limit is
// limit_microdollars, a JSON integer from 0 to int64's largest, and Shards
// the usage_shard_count, the tr_key_limit rows the cap is partitioned over
// (docs/design/key-usage-row-sharding.md). The edge compares Limit with what
// the rows add up to, so a cap changed since the body was read passes
// (key_cap.config_drift); the room is the rows' alone.
type KeyCap struct {
	Limit  int64
	Shards int
}

// KeyWindows are a key's configured spend windows as Python's authorize
// reads them: spend_windows.key_window_limits (Limits), budget_alert_only
// (AlertOnly: enforced_window_limits is {}, so the authorize never checks
// them) and storage_gcp_counters.key_usage_shard_count (Shards, the
// tr_key_limit rows the window check sums).
type KeyWindows struct {
	Limits    keywindow.Limits
	AlertOnly bool
	Shards    int
}

// Enforced are the limits Python's authorize checks: none for an
// alert-only key.
func (w KeyWindows) Enforced() keywindow.Limits { return keywindow.Enforced(w.Limits, w.AlertOnly) }

// Reason is the windows' reason under the pilot's rule while no mode of
// fastpath_pilot_key_windows covers them (the vectors' key_window_limit or
// key_window_alert).
func (w KeyWindows) Reason() string {
	if w.AlertOnly {
		return ReasonKeyWindowAlert
	}
	return ReasonKeyWindowLimit
}

// At is whether the key is in the cohort at now, and the first reason it is
// not. An expired key is refused before any reason but a body Go cannot
// read, and being disabled, as Python checks them together first.
func (k KeyFacts) At(now time.Time) (bool, string) {
	if !k.Eligible && (strings.HasPrefix(k.Reason, ReasonKeyShape) || k.Reason == ReasonKeyDisabled ||
		k.Reason == ReasonKeyExpiresAt) {
		return false, k.Reason
	}
	// auth.is_api_key_expired: expired once the instant is not after now.
	if !k.ExpiresAt.IsZero() && !k.ExpiresAt.After(now) {
		return false, ReasonKeyExpired
	}
	return k.Eligible, k.Reason
}

// PilotAt is At with the key's windows an exclusion at their place in the
// fact order (after key_limit, before key_budget_strict), as Python's pilot
// reads them while no mode of fastpath_pilot_key_windows covers them, and a
// limitless strict key an exclusion at key_budget_strict's, as Python's
// pilot keeps every strict key out, and a key with a lifetime cap an
// exclusion at key_limit's, before its windows, as Python's pilot keeps
// every capped key out (pilot_key_capped): the reason
// gateway_key_vectors_v1.json gives, and the edge's under every mode off.
func (k KeyFacts) PilotAt(now time.Time) (bool, string) {
	ok, reason := k.At(now)
	if ok && k.Cap != nil {
		return false, ReasonKeyLimit
	}
	if k.Windows != nil && (ok || reason == ReasonKeyBudgetStrict) {
		return false, k.Windows.Reason()
	}
	if ok && k.StrictLimitless {
		return false, ReasonKeyBudgetStrict
	}
	return ok, reason
}

// apiKeyRequired are the fields ApiKey has no default for: a body without
// one is a TypeError in Python, not a key.
var apiKeyRequired = []string{"hash", "salt", "secret_hash", "lookup_hash", "name", "label", "workspace_id",
	"creator_user_id"}

// ParseKey reads a stored api_key body.
func ParseKey(body string) KeyFacts {
	f, ok := fieldsOf(body)
	if !ok {
		return keyShape("body")
	}
	for _, name := range apiKeyRequired {
		if _, present := f[name]; !present {
			return keyShape(name)
		}
	}
	var k KeyFacts
	if !isNull(f["creator_user_id"]) {
		if k.CreatorUserID, ok = f.str("creator_user_id"); !ok {
			return keyShape("creator_user_id")
		}
	}
	for _, id := range []struct {
		name string
		into *string
	}{{"hash", &k.Hash}, {"lookup_hash", &k.LookupHash}, {"workspace_id", &k.WorkspaceID}} {
		value, ok := f.str(id.name)
		if !ok || !printableASCII(value) {
			return keyShape(id.name)
		}
		*id.into = value
	}
	disabled, ok := f.boolean("disabled")
	if !ok {
		return keyShape("disabled")
	}
	scopes, ok := f.strings("scopes")
	if !ok {
		return keyShape("scopes")
	}
	federated, ok := f.str("federated_home")
	if !ok {
		return keyShape("federated_home")
	}
	app, ok := f.str("app_id")
	if !ok {
		return keyShape("app_id")
	}
	strict, ok := f.boolean("budget_strict")
	if !ok {
		return keyShape("budget_strict")
	}
	// ApiKey.python_admission_only: Python admits every request on the key
	// itself, holding each estimate in the key's rows, so the edge answers
	// none of them, whatever else the key carries. Absent is false (a key
	// stored before the field); anything but a JSON bool is key_shape, so a
	// value Go cannot read keeps the key out too.
	pythonOnly, ok := f.boolean("python_admission_only")
	if !ok {
		return keyShape("python_admission_only")
	}
	// storage_gcp_counters.key_usage_shard_count, which the route calls on
	// every authorize: absent is 1, and what it cannot read as 1 to 64 is a
	// raise (500). Go reads a JSON integer 1 to 64 and passes the rest.
	shards := int64(1)
	if _, present := f["usage_shard_count"]; present {
		n, ok := f.integer("usage_shard_count")
		if !ok || n < 1 || n > maxKeyUsageShards {
			return keyShape("usage_shard_count")
		}
		shards = n
	}
	expires, readable := "", true
	if raw, present := f["expires_at"]; present && !isNull(raw) {
		if err := json.Unmarshal(raw, &expires); err != nil {
			return keyShape("expires_at")
		}
		if expires != "" {
			k.ExpiresAt, readable = parseISO(expires)
		}
	}
	tags, tagReason := keyTags(f["tags"])
	switch {
	case disabled:
		k.Reason = ReasonKeyDisabled
	case !readable:
		k.Reason = ReasonKeyExpiresAt
	case f.set("batch_restriction") || slices.Contains(scopes, "batch:run") ||
		(len(scopes) > 0 && !slices.Contains(scopes, "inference")):
		k.Reason = ReasonKeyScope
	case federated != "":
		k.Reason = ReasonKeyFederated
	case tagReason != "":
		k.Reason = tagReason
	case app != "":
		k.Reason = ReasonKeyApp
	case pythonOnly:
		// At the cap's place in the fact order, as Python's pilot keeps the
		// key out as key_cap (pilot_key_capped), and with no Cap, so no
		// fastpath_pilot_soft_caps mode reads or answers it: a key carrying
		// the field is key_limit with a cap or without one.
		k.Reason = ReasonKeyLimit
	case f.set("limit_microdollars"):
		// A lifetime cap keeps the key out, as it always has, unless every
		// part of it is one the soft-cap rule reads exactly: the limit a
		// JSON integer from 0 to int64's largest (Python reserves against
		// the row's mirror of whatever the body holds), the key not strict
		// (a strict key's reserve also counts its windows, in its own
		// transaction), and its windows, if any, ones keyWindows reads. Then
		// it is in the cohort with its Cap, which the edge policy's
		// fastpath_pilot_soft_caps gates (edge/decide.go). Anything else is
		// key_limit, whatever else is wrong with it, as before.
		k.Reason = ReasonKeyLimit
		limit, ok := f.integer("limit_microdollars")
		if !ok || limit < 0 || strict {
			break
		}
		windows, field := keyWindows(f, int(shards))
		if field != "" {
			break
		}
		k.Reason, k.Eligible, k.Tags, k.Shards = "", true, tags, int(shards)
		k.Cap, k.Windows = &KeyCap{Limit: limit, Shards: int(shards)}, windows
	default:
		// spend_windows.key_window_limits: the configured windows, alert-only
		// or not, read at their place in the fact order. They keep the key
		// in the cohort (Windows): the edge policy's mode gates them at the
		// end of Decide. A strict key with windows stays out; one with no
		// limit at all (the lifetime limit is key_limit, above) is in the
		// cohort as StrictLimitless, which the policy's
		// fastpath_pilot_strict_keys gates (edge/decide.go).
		windows, field := keyWindows(f, int(shards))
		if field != "" {
			return keyShape(field)
		}
		k.Windows = windows
		if strict && windows != nil {
			k.Reason = ReasonKeyBudgetStrict
			break
		}
		k.Eligible, k.Tags, k.StrictLimitless, k.Shards = true, tags, strict, int(shards)
	}
	return k
}

// windowFields are spend_windows.LIMIT_FIELDS, in Python's window order.
var windowFields = [3]struct {
	window keywindow.Window
	field  string
}{
	{keywindow.Daily, "limit_daily_microdollars"},
	{keywindow.Weekly, "limit_weekly_microdollars"},
	{keywindow.Monthly, "limit_monthly_microdollars"},
}

// keyWindows reads a key's windows: nil when none is set (absent or null),
// else each set limit as a JSON integer in int64 and budget_alert_only as a
// JSON bool (absent is false, ApiKey's default), with the key's shard count.
// Anything else is the field's name (key_shape:<field>): Python's int() and
// truthiness read a float, a string or a bool their own way, so Go passes
// rather than guess. budget_alert_only decides nothing for a key without
// windows, and is not read there.
func keyWindows(f fields, shards int) (*KeyWindows, string) {
	var w KeyWindows
	for _, wf := range windowFields {
		if !f.set(wf.field) {
			continue
		}
		n, ok := f.integer(wf.field)
		if !ok {
			return nil, wf.field
		}
		switch wf.window {
		case keywindow.Daily:
			w.Limits.Daily = &n
		case keywindow.Weekly:
			w.Limits.Weekly = &n
		default:
			w.Limits.Monthly = &n
		}
	}
	if w.Limits.Empty() {
		return nil, ""
	}
	alertOnly, ok := f.boolean("budget_alert_only")
	if !ok {
		return nil, "budget_alert_only"
	}
	w.AlertOnly, w.Shards = alertOnly, shards
	return &w, ""
}

func keyShape(field string) KeyFacts {
	return KeyFacts{Reason: ReasonKeyShape + ":" + field}
}

// maxKeyUsageShards is storage_gcp_counters.MAX_KEY_USAGE_SHARDS.
const maxKeyUsageShards = 64

// consultedKeyFields and consultedWorkspaceFields are every ApiKey and
// Workspace field the authorize route's checks consult on the leased path
// (the vector file's consulted_fields, which the generator records while it
// runs them): each is read here, or needs no reading, as each says. A field
// the route starts to consult fails the vector test until it is listed.
var consultedKeyFields = map[string]string{
	"batch_restriction":          "key_scope",
	"creator_user_id":            "CreatorUserID, used to derive the direct OpenAI pseudonym",
	"app_id":                     "key_app",
	"budget_alert_only":          "Windows.AlertOnly when a window is set (key_shape:budget_alert_only unless a JSON bool); not read otherwise",
	"budget_strict":              "key_budget_strict with a window; StrictLimitless with no limit at all",
	"disabled":                   "key_disabled",
	"expires_at":                 "ExpiresAt, key_expired",
	"federated_home":             "key_federated",
	"hash":                       "Hash",
	"include_byok_in_limit":      "not read: truthiness never raises, and only a BYOK request, never Go's, uses it; the cap check reads the row's include_byok, as Python's reserve does",
	"limit_daily_microdollars":   "Windows.Limits (key_shape:<field> unless a JSON integer in int64)",
	"limit_microdollars":         "key_limit; Cap.Limit when a JSON integer from 0 on a key that is not strict",
	"limit_monthly_microdollars": "Windows.Limits (key_shape:<field> unless a JSON integer in int64)",
	"limit_weekly_microdollars":  "Windows.Limits (key_shape:<field> unless a JSON integer in int64)",
	"lookup_hash":                "LookupHash",
	"python_admission_only":      "key_limit when true, with a cap or without (key_shape:python_admission_only unless a JSON bool)",
	"scopes":                     "key_scope",
	"tags":                       "Tags, key_tags",
	"usage_shard_count":          "Windows.Shards (key_shape:usage_shard_count unless an integer 1 to 64)",
	"workspace_id":               "WorkspaceID",
}

var consultedWorkspaceFields = map[string]string{
	"batch_restriction":    "workspace_unavailable",
	"origin_policy":        "non-default or malformed: hand off to Python for candidate filtering",
	"owner_user_id":        "OwnerUserID, the fallback when the key has no creator",
	"billing_pause_causes": "PauseCauses, workspace_paused",
	"billing_paused":       "PauseCauses (the legacy flag)",
	"deleted":              "Deleted, workspace_unavailable",
	"federated_home":       "Federated, workspace_federated",
	"id":                   "must be the key's workspace_id (workspace_shape:id_mismatch)",
}

// Tag rules, request_tags.py's.
const (
	maxTags          = 50
	maxTagKeyChars   = 128
	maxTagValueChars = 256
	maxTagsBytes     = 4096
)

// keyTags reads a key's default tags as merge_tags(api_key.tags, None)
// does: anything but an object is no tags (a stored non-object can only be
// corruption, and Python treats it as absent), and an object is validated.
func keyTags(raw json.RawMessage) ([]Pair, string) {
	raw = bytes.TrimSpace(raw)
	if len(raw) == 0 || raw[0] != '{' {
		return nil, ""
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	if _, err := dec.Token(); err != nil {
		return nil, ReasonKeyTags
	}
	var pairs []Pair
	at := map[string]int{}
	invalid := false
	for dec.More() {
		token, err := dec.Token()
		if err != nil {
			return nil, ReasonKeyTags
		}
		key, _ := token.(string)
		var value json.RawMessage
		if err := dec.Decode(&value); err != nil {
			return nil, ReasonKeyTags
		}
		var text string
		if err := json.Unmarshal(value, &text); err != nil || isNull(value) {
			// A value that is not a string is invalid; keep reading, so a
			// tag outside ASCII elsewhere is still seen.
			invalid = true
			continue
		}
		if i, seen := at[key]; seen {
			pairs[i].Value = text
			continue
		}
		at[key] = len(pairs)
		pairs = append(pairs, Pair{key, text})
	}
	for _, p := range pairs {
		if !ascii(p.Key) || !ascii(p.Value) {
			return nil, ReasonKeyTagsNonASCII
		}
	}
	if invalid || len(pairs) > maxTags {
		return nil, ReasonKeyTags
	}
	size := 2 + max(len(pairs)-1, 0)
	for _, p := range pairs {
		lower := strings.ToLower(p.Key)
		if len(p.Key) < 1 || len(p.Key) > maxTagKeyChars || strings.HasPrefix(lower, "aws:") ||
			strings.HasPrefix(lower, "trustedrouter:") || !portable(p.Key) ||
			len(p.Value) > maxTagValueChars || !portable(p.Value) {
			return nil, ReasonKeyTags
		}
		// json.dumps(ensure_ascii=False, separators=(",", ":")) of portable
		// ASCII escapes nothing: "key":"value".
		size += len(p.Key) + len(p.Value) + 5
	}
	if size > maxTagsBytes {
		return nil, ReasonKeyTags
	}
	return pairs, ""
}

// portable is request_tags._portable_tag_text over ASCII: letters, digits,
// the space (category Zs) and +-=._:/@.
func portable(s string) bool {
	for i := 0; i < len(s); i++ {
		c := s[i]
		switch {
		case 'a' <= c && c <= 'z', 'A' <= c && c <= 'Z', '0' <= c && c <= '9', c == ' ':
		case strings.IndexByte("+-=._:/@", c) >= 0:
		default:
			return false
		}
	}
	return true
}

// WorkspaceFacts is a key's workspace as the edge's cohort gate reads it.
type WorkspaceFacts struct {
	OwnerUserID string
	Eligible    bool
	Reason      string
	// Deleted is a workspace row marked deleted (Python reads it as none).
	Deleted bool
	// PauseCauses are the document's causes as Workspace.__post_init__
	// leaves them: the legacy billing_paused flag with no causes is
	// "migration"; sorted, without repeats.
	PauseCauses []string
	// Federated is a shadow of a workspace on its home plane.
	Federated bool
}

var workspaceRequired = []string{"id", "name", "owner_user_id"}

// ParseWorkspace reads a stored workspace body for a key whose workspace_id
// is keyWorkspace; found false is no row. Python bills the body's id and Go
// the key's workspace_id, so a body whose id is not the key's (a repeated
// "id" counts as Python reads it, the last) is not Go's to answer.
func ParseWorkspace(body string, found bool, keyWorkspace string) WorkspaceFacts {
	if !found {
		return WorkspaceFacts{Reason: ReasonWorkspaceGone}
	}
	f, ok := fieldsOf(body)
	if !ok {
		return workspaceShape("body")
	}
	for _, name := range workspaceRequired {
		if _, present := f[name]; !present {
			return workspaceShape(name)
		}
	}
	if id, ok := f.str("id"); !ok || id == "" || id != keyWorkspace {
		return workspaceShape("id_mismatch")
	}
	var w WorkspaceFacts
	if w.OwnerUserID, ok = f.str("owner_user_id"); !ok {
		return workspaceShape("owner_user_id")
	}
	if w.Deleted, ok = f.boolean("deleted"); !ok {
		return workspaceShape("deleted")
	}
	paused, ok := f.boolean("billing_paused")
	if !ok {
		return workspaceShape("billing_paused")
	}
	causes, ok := f.strings("billing_pause_causes")
	if !ok {
		return workspaceShape("billing_pause_causes")
	}
	federated, ok := f.str("federated_home")
	if !ok {
		return workspaceShape("federated_home")
	}
	if paused && len(causes) == 0 {
		causes = []string{"migration"}
	}
	slices.Sort(causes)
	w.PauseCauses = slices.Compact(causes)
	w.Federated = federated != ""
	_, originSet := f["origin_policy"]
	origin, validOrigin := f.str("origin_policy")
	switch {
	case w.Deleted || f.set("batch_restriction"):
		w.Reason = ReasonWorkspaceGone
	case len(w.PauseCauses) > 0:
		w.Reason = ReasonWorkspacePaused
	case w.Federated:
		w.Reason = ReasonWorkspaceFederal
	case originSet && (!validOrigin || origin != "unrestricted"):
		w.Reason = ReasonWorkspaceOrigin
	default:
		w.Eligible = true
	}
	return w
}

func workspaceShape(field string) WorkspaceFacts {
	return WorkspaceFacts{Reason: ReasonWorkspaceShape + ":" + field}
}

// Facts are what one key-context read tells the edge: the key, its
// workspace, the providers the workspace holds BYOK credentials for, and
// whether it has a broadcast destination.
type Facts struct {
	Key       KeyFacts
	Workspace WorkspaceFacts
	// BYOKProviders are the slugs of the workspace's BYOK entities, matched
	// on the complete id "workspace#slug" as Python matches them: an
	// imported workspace "ws#x" shares ws's id range, and its entities are
	// not ws's.
	BYOKProviders        []string
	BroadcastDestination bool
	// StrictRow is a strict key's tr_key_limit shard 0 as Python's strict
	// reserve reads it (store.StrictKeyLimit), read with the key and cached
	// with it; its Read is false for a key whose body does not say
	// budget_strict.
	StrictRow store.StrictKeyLimit
}

// StrictRowReason is why a limitless strict key's counter row keeps it out
// of the cohort, "" when Python's strict reserve would match the row: the
// row was not read (StrictRowUnread), is missing (StrictRowMissing:
// Python's KEY_MISSING, a 402), or mirrors a limit the cached body does not
// carry (StrictRowLimited: Python reads the mirror, never the body).
func (f Facts) StrictRowReason() string {
	switch r := f.StrictRow; {
	case !r.Read:
		return StrictRowUnread
	case !r.Row:
		return StrictRowMissing
	case !r.Limitless:
		return StrictRowLimited
	}
	return ""
}

// The StrictRowReason values.
const (
	StrictRowUnread  = "unread"
	StrictRowMissing = "missing"
	StrictRowLimited = "limited"
)

// FromContext reads the facts of a key context.
func FromContext(c store.KeyContext) Facts {
	key := ParseKey(c.KeyBody)
	out := Facts{Key: key, Workspace: ParseWorkspace(c.WorkspaceBody, c.WorkspaceFound, key.WorkspaceID),
		BroadcastDestination: c.BroadcastDestination, StrictRow: c.StrictLimit}
	// The query joined the workspace and took the BYOK and broadcast ranges
	// by Spanner's JSON_VALUE of the key's workspace_id; Go's reading of the
	// body must be the same id (a repeated field could be read otherwise),
	// or none of them is the key's workspace.
	if c.RangeWorkspaceID != key.WorkspaceID {
		out.Workspace = workspaceShape("id_mismatch")
		return out
	}
	if ws := out.Key.WorkspaceID; ws != "" {
		for _, id := range c.BYOKIDs {
			slug, ok := strings.CutPrefix(id, ws+"#")
			if ok && slug != "" && !strings.Contains(slug, "#") {
				out.BYOKProviders = append(out.BYOKProviders, slug)
			}
		}
	}
	return out
}

// fields are a body's top-level fields, undecoded; a repeated field keeps
// its last value, as Python's json.loads does.
type fields map[string]json.RawMessage

func fieldsOf(body string) (fields, bool) {
	var f fields
	if err := json.Unmarshal([]byte(body), &f); err != nil || f == nil {
		return nil, false
	}
	return f, true
}

func isNull(raw json.RawMessage) bool {
	return string(bytes.TrimSpace(raw)) == "null"
}

// set is a field present and not null.
func (f fields) set(name string) bool {
	raw, present := f[name]
	return present && !isNull(raw)
}

// str is a string field, "" when absent; ok is false for another type.
func (f fields) str(name string) (string, bool) {
	raw, present := f[name]
	if !present {
		return "", true
	}
	var s string
	if err := json.Unmarshal(raw, &s); err != nil || isNull(raw) {
		return "", false
	}
	return s, true
}

// integer is a JSON integer field in int64; ok is false when absent, for
// another type (a float, an exponent, a string, a bool, null) or past int64.
func (f fields) integer(name string) (int64, bool) {
	raw, present := f[name]
	if !present {
		return 0, false
	}
	// The body decoded as JSON, so the text is a valid JSON value: ParseInt
	// accepts exactly its integers (no "+", no leading zeros reach here).
	n, err := strconv.ParseInt(string(bytes.TrimSpace(raw)), 10, 64)
	return n, err == nil
}

// boolean is a bool field, false when absent; ok is false for another type.
func (f fields) boolean(name string) (bool, bool) {
	raw, present := f[name]
	if !present {
		return false, true
	}
	var b bool
	if err := json.Unmarshal(raw, &b); err != nil || isNull(raw) {
		return false, false
	}
	return b, true
}

// strings is a list of strings, empty when absent; ok is false for another
// type, null among them.
func (f fields) strings(name string) ([]string, bool) {
	raw, present := f[name]
	if !present {
		return nil, true
	}
	var items []json.RawMessage
	if err := json.Unmarshal(raw, &items); err != nil || isNull(raw) {
		return nil, false
	}
	out := make([]string, 0, len(items))
	for _, item := range items {
		var s string
		if err := json.Unmarshal(item, &s); err != nil || isNull(item) {
			return nil, false
		}
		out = append(out, s)
	}
	return out, true
}

func ascii(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] >= 0x80 {
			return false
		}
	}
	return true
}

func printableASCII(s string) bool {
	if s == "" {
		return false
	}
	for i := 0; i < len(s); i++ {
		if s[i] < 0x21 || s[i] > 0x7e {
			return false
		}
	}
	return true
}

// parseISO reads the ISO 8601 forms production writes, as Python's
// datetime.fromisoformat reads them after auth.is_api_key_expired turns "Z"
// into "+00:00": YYYY-MM-DD, optionally followed by "T" or " ", HH:MM,
// optionally :SS and a fraction of 1 to 9 digits (truncated to the
// microsecond), then optionally "Z" or ±HH:MM; no offset is UTC. Any other
// text is not read (false), whether Python reads it or counts it expired.
func parseISO(s string) (time.Time, bool) {
	num := func(t string) (int, bool) {
		for i := 0; i < len(t); i++ {
			if t[i] < '0' || t[i] > '9' {
				return 0, false
			}
		}
		n, err := strconv.Atoi(t)
		return n, err == nil && t != ""
	}
	if len(s) < 10 || s[4] != '-' || s[7] != '-' {
		return time.Time{}, false
	}
	year, ok1 := num(s[0:4])
	month, ok2 := num(s[5:7])
	day, ok3 := num(s[8:10])
	if !ok1 || !ok2 || !ok3 || year < 1 || month < 1 || month > 12 || day < 1 ||
		day > daysIn(year, time.Month(month)) {
		return time.Time{}, false
	}
	rest := s[10:]
	var hour, minute, second, micro int
	offset := 0
	if rest != "" {
		if rest[0] != 'T' && rest[0] != ' ' {
			return time.Time{}, false
		}
		rest = rest[1:]
		if len(rest) < 5 || rest[2] != ':' {
			return time.Time{}, false
		}
		var okH, okM bool
		hour, okH = num(rest[0:2])
		minute, okM = num(rest[3:5])
		if !okH || !okM || hour > 23 || minute > 59 {
			return time.Time{}, false
		}
		rest = rest[5:]
		if strings.HasPrefix(rest, ":") {
			if len(rest) < 3 {
				return time.Time{}, false
			}
			var okS bool
			if second, okS = num(rest[1:3]); !okS || second > 59 {
				return time.Time{}, false
			}
			rest = rest[3:]
			if strings.HasPrefix(rest, ".") {
				end := 1
				for end < len(rest) && rest[end] >= '0' && rest[end] <= '9' {
					end++
				}
				digits := rest[1:end]
				if len(digits) < 1 || len(digits) > 9 {
					return time.Time{}, false
				}
				digits = (digits + "000000")[:6]
				micro, _ = num(digits)
				rest = rest[end:]
			}
		}
		switch {
		case rest == "":
		case rest == "Z":
		case len(rest) == 6 && (rest[0] == '+' || rest[0] == '-') && rest[3] == ':':
			oh, okH := num(rest[1:3])
			om, okM := num(rest[4:6])
			if !okH || !okM || oh > 23 || om > 59 {
				return time.Time{}, false
			}
			offset = oh*3600 + om*60
			if rest[0] == '-' {
				offset = -offset
			}
		default:
			return time.Time{}, false
		}
	}
	zone := time.UTC
	if offset != 0 {
		zone = time.FixedZone(fmt.Sprintf("%+d", offset), offset)
	}
	return time.Date(year, time.Month(month), day, hour, minute, second, micro*1000, zone).UTC(), true
}

func daysIn(year int, month time.Month) int {
	return time.Date(year, month+1, 0, 0, 0, 0, 0, time.UTC).Day()
}
