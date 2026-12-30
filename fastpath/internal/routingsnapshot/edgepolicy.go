package routingsnapshot

import (
	"bytes"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"regexp"
	"slices"

	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
)

// The edge policy's literals (src/trusted_router/edge_policy.py and
// routing_snapshot_signing.py, EDGE_POLICY_TYP; docs/design/
// fast-admission-e2-decide.md section 4). The routing snapshot's key signs it
// under its own typ, so each verifier refuses the other's manifest.
const (
	PolicyTyp             = "tr-edge-policy-v1"
	PolicyKind            = "tr-edge-policy"
	PolicyRefreshSeconds  = 15
	PolicyLifetimeSeconds = 60
	policyVersion         = 1
	maxPolicyJSONDepth    = 8
)

var (
	imageDigest = regexp.MustCompile(`^sha256:[0-9a-f]{64}$`)
	workspaceID = regexp.MustCompile(`^[A-Za-z0-9_./:@+\-]{1,64}$`)
	regionID    = regexp.MustCompile(`^[a-z0-9\-]{1,32}$`)
	policyName  = regexp.MustCompile(`^[A-Za-z0-9_.:\-]{0,64}$`)
)

// EdgePolicy is a parsed v1 edge policy body: the live control-plane facts
// the edge gates on before it would answer an authorize itself. Every
// exported field is a wire field; ParseEdgePolicy refuses any other field, a
// missing one (async_settle, its admission_workspaces and
// admission_excluded_workspaces, edge_tickets, edge_ticket_workspaces,
// edge_leased, overlap_workspaces, decide_route, image_input,
// fastpath_pilot_key_windows, fastpath_pilot_strict_keys, fastpath_pilot_soft_caps,
// fastpath_edge_streams, fastpath_pilot_all, fastpath_pilot_exclude,
// fastpath_stream_ceiling, fastpath_strict_streams,
// fastpath_settle_mark_workspaces,
// fastpath_settle_mark_percent, fastpath_heartbeat_mark_workspaces,
// fastpath_heartbeat_mark_percent, fastpath_not_streaming_percent,
// fastpath_edge_settles, fastpath_edge_settle_not_streaming,
// fastpath_edge_heartbeats and fastpath_edge_hosted_decide alone may be
// absent), a float, a duplicate key,
// null anywhere but monitor_lookup_hash, and a body that is not its own
// canonical encoding.
type EdgePolicy struct {
	V                                 int64         `json:"v"`
	Kind                              string        `json:"kind"`
	Plane                             Plane         `json:"plane"`
	IssuedAt                          int64         `json:"issued_at"`
	RefreshAt                         int64         `json:"refresh_at"`
	NotAfter                          int64         `json:"not_after"`
	AcceptedImageDigests              []string      `json:"accepted_image_digests"`
	StageD                            StageDSetting `json:"stage_d"`
	RecordsDurable                    bool          `json:"records_durable"`
	FastpathPilotEnabled              bool          `json:"fastpath_pilot_enabled"`
	FastpathPilotWorkspaces           []string      `json:"fastpath_pilot_workspaces"`
	FastpathPilotRegions              []string      `json:"fastpath_pilot_regions"`
	GatewayAuthorizeMaxInFlightPerKey int64         `json:"gateway_authorize_max_in_flight_per_key"`
	MonitorLookupHash                 *string       `json:"monitor_lookup_hash"`
	AsyncSettleShadowPolicy           string        `json:"async_settle_shadow_policy"`
	AsyncSettleShadowWorkspaces       []string      `json:"async_settle_shadow_workspaces"`
	ConfiguredRegions                 []string      `json:"configured_regions"`
	PrimaryRegion                     string        `json:"primary_region"`
	MultiRegionEnabled                bool          `json:"multi_region_enabled"`
	InternalModels                    []string      `json:"internal_models"`
	// AsyncSettle is optional: nil when the publisher does not carry it
	// (unknown, docs/design/fast-admission-e2-g15-async.md section 6.1).
	AsyncSettle *AsyncSettle `json:"async_settle,omitempty"`
	// FastpathPilotKeyWindows is optional: settings.fastpath_pilot_key_windows,
	// which keys with spend windows the cohort covers (KeyWindowsMode;
	// docs/design/fast-admission-e2-key-windows.md section 5): "alert" or
	// "enforce". Absent is off, the only form of it: the publisher leaves the
	// member out rather than write "off", and parse_edge_policy refuses "off"
	// as this does.
	FastpathPilotKeyWindows *string `json:"fastpath_pilot_key_windows,omitempty"`
	// FastpathPilotStrictKeys is optional: settings.fastpath_pilot_strict_keys,
	// whether the edge decides a budget_strict key with no lifetime limit
	// and no spend window (StrictKeysMode;
	// docs/design/fast-admission-e2-strict-keys.md section 5): "shadow"
	// (composed and compared, never answered) or "enforce". Absent is off,
	// the only form of it: the publisher leaves the member out rather than
	// write "off", and parse_edge_policy refuses "off" as this does.
	FastpathPilotStrictKeys *string `json:"fastpath_pilot_strict_keys,omitempty"`
	// FastpathPilotSoftCaps is optional: settings.fastpath_pilot_soft_caps,
	// whether the edge decides a key with a lifetime cap that is not
	// budget_strict while it is far from the cap (SoftCapsMode;
	// docs/design/fast-admission-e2-soft-caps.md section 5): "shadow"
	// (composed, checked and compared, never answered) or "enforce". Absent
	// is off, the only form of it: the publisher leaves the member out rather
	// than write "off", and parse_edge_policy refuses "off" as this does. Go
	// ships first: the setting that publishes it moves only once every node
	// reads it, as a node from before refuses the whole policy.
	FastpathPilotSoftCaps *string `json:"fastpath_pilot_soft_caps,omitempty"`
	// FastpathEdgeStreams is optional: true when the control plane's
	// fastpath_edge_streams, fastpath_pilot_streams and
	// reap_snapshot_booking_enabled are all on, the edge's own switch for
	// streams (docs/design/fast-admission-streams.md section 5.4). Absent is
	// off, the only form of off: the publisher leaves the member out rather
	// than write false, and false is refused. Go ships first; the edge reads
	// it (EdgeStreams) and still passes every stream until the increment
	// that decides them.
	FastpathEdgeStreams *bool `json:"fastpath_edge_streams,omitempty"`
	// Hosted decide is optional and true only; absent keeps answering off.
	FastpathEdgeHostedDecide *bool `json:"fastpath_edge_hosted_decide,omitempty"`
	// FastpathPilotAll is optional: true when the control plane's pilot
	// covers every workspace but FastpathPilotExclude, in place of the
	// explicit FastpathPilotWorkspaces, which is then empty
	// (docs/design/fast-admission-widening.md sections 1 and 6.3). Absent
	// is the explicit list, the only form of it: the publisher leaves the
	// member out rather than write false, and false is refused. Go ships
	// first (PilotAll, Covers); Python publishes it only once every node
	// reads it.
	FastpathPilotAll *bool `json:"fastpath_pilot_all,omitempty"`
	// FastpathPilotExclude is optional: the workspaces all mode leaves out,
	// sorted and unique, 0 to maxPilotExclude of them, present exactly
	// when FastpathPilotAll is.
	FastpathPilotExclude *[]string `json:"fastpath_pilot_exclude,omitempty"`
	// FastpathStreamCeiling is optional: true when the control plane's
	// fastpath_stream_ceiling is on (docs/design/fast-admission-streams.md
	// section 12.4, PR 4). With it the edge admits a stream whose hold is
	// below its estimate, sending the estimate as the admission's Ceiling,
	// where without it the stream passes as stream.hold. Absent is off, the
	// only form of off: the publisher leaves the member out rather than
	// write false, and false is refused. Go ships first (StreamCeiling):
	// the setting that publishes it moves only once every node reads it, as
	// a node from before refuses the whole policy.
	FastpathStreamCeiling *bool `json:"fastpath_stream_ceiling,omitempty"`
	// FastpathStrictStreams is optional: true when the control plane's
	// fastpath_strict_streams is on (docs/design/
	// fast-admission-e2-strict-keys.md section 10). With it a budget_strict
	// key with no limit at all joins Stage D's cohort as an uncapped key
	// does, where without it such a key's stream passes as
	// stream.stage_d:stage_d_disabled. Absent is off, the only form of off:
	// the publisher leaves the member out rather than write false, and false
	// is refused. Go ships first (StrictStreams): the setting that publishes
	// it moves only once every node reads it, as a node from before refuses
	// the whole policy.
	FastpathStrictStreams *bool `json:"fastpath_strict_streams,omitempty"`
	// FastpathSettleMarkWorkspaces and FastpathSettleMarkPercent are optional,
	// each for itself: whose leased authorizations the edge marks at admission,
	// so that the auditor writes their settles' records
	// (docs/design/fast-admission-terminals.md, section 4.1): the workspaces
	// named, 1 to maxSettleMarks of them, sorted and unique, and 1 to 100
	// percent of all workspaces, by marks.Share. Absent is none, the only form
	// of none: an empty list and 0 are refused. Go ships first (MarksSettles):
	// the settings that publish them move only once every node reads them, as a
	// node from before refuses the whole policy.
	FastpathSettleMarkWorkspaces *[]string `json:"fastpath_settle_mark_workspaces,omitempty"`
	FastpathSettleMarkPercent    *int64    `json:"fastpath_settle_mark_percent,omitempty"`
	// FastpathHeartbeatMarkWorkspaces and FastpathHeartbeatMarkPercent are
	// optional, each for itself: whose leased stream authorizations also carry
	// the second mark at admission, so that their heartbeats live in the lease
	// (docs/design/fast-admission-terminals.md, section 5.2 and section 8,
	// step 12): the workspaces named, 1 to maxHeartbeatMarks of them, sorted
	// and unique, and 1 to 100 percent of all workspaces, by marks.Share at
	// step 12. Absent is none, the only form of none: an empty list and 0 are
	// refused. Go ships first (MarksHeartbeats): the settings that publish
	// them move only once every node reads them, as a node from before refuses
	// the whole policy.
	FastpathHeartbeatMarkWorkspaces *[]string `json:"fastpath_heartbeat_mark_workspaces,omitempty"`
	FastpathHeartbeatMarkPercent    *int64    `json:"fastpath_heartbeat_mark_percent,omitempty"`
	// FastpathNotStreamingPercent is optional: 1 to 100 percent of workspaces
	// whose leased chat and responses requests that do not stream freeze their
	// prices at admission and have their settles marked at step 17
	// (docs/design/fast-admission-not-streaming.md, section 4). Absent is 0
	// (none); requires fastpath_settle_mark_percent of 100.
	FastpathNotStreamingPercent *int64 `json:"fastpath_not_streaming_percent,omitempty"`
	// FastpathMessagesPercent is optional: 1 to 100 percent of workspaces
	// whose leased /v1/messages requests freeze their prices at admission and
	// have their settles marked at step 15
	// (docs/design/fast-admission-messages.md, section 4). Absent is 0 (none);
	// requires fastpath_settle_mark_percent of 100.
	FastpathMessagesPercent *int64 `json:"fastpath_messages_percent,omitempty"`
	// FastpathEdgeSettles is optional: present while the edge works marked
	// async-v1 settles out beside Python (docs/design/
	// fast-admission-terminals.md, section 5.1), carrying the ticket-verifying
	// keys and authority facts, and optional answer controls naming whose
	// settles the edge also answers. Absent is off, the only form of off.
	FastpathEdgeSettles *EdgeSettles `json:"fastpath_edge_settles,omitempty"`
	// FastpathEdgeSettleNotStreaming is optional: true when the edge also
	// answers marked settles that did not stream beside streams (docs/design/
	// fast-admission-not-streaming.md, section 4). Absent is off, the only form
	// of off; requires fastpath_edge_settles with answer_percent of 100.
	FastpathEdgeSettleNotStreaming *bool `json:"fastpath_edge_settle_not_streaming,omitempty"`
	// FastpathEdgeSettleMessages is optional: true when the edge also answers
	// marked /v1/messages settles (docs/design/fast-admission-messages.md,
	// section 4). Absent is off, the only form of off; requires
	// fastpath_edge_settles with answer_percent of 100.
	FastpathEdgeSettleMessages *bool `json:"fastpath_edge_settle_messages,omitempty"`
	// FastpathEdgeHeartbeats is optional: present while the edge checks and
	// prices heartbeats beside Python (docs/design/
	// fast-admission-terminals.md, section 5.2, steps 13 and 14), carrying
	// optional answer controls naming whose second-marked heartbeats the edge
	// would answer. Absent is off, the only form of off.
	FastpathEdgeHeartbeats *EdgeHeartbeats `json:"fastpath_edge_heartbeats,omitempty"`
}

// maxSettleMarks bounds fastpath_settle_mark_workspaces as Settings does.
const maxSettleMarks = 32

// maxHeartbeatMarks bounds fastpath_heartbeat_mark_workspaces as Settings does.
const maxHeartbeatMarks = 32

// maxEdgeSettleWorkspaces bounds fastpath_edge_settles.answer_workspaces as
// Settings does.
const maxEdgeSettleWorkspaces = 32

// maxEdgeSettleKeys bounds fastpath_edge_settles.keys.
const maxEdgeSettleKeys = 4

// maxEdgeHeartbeatWorkspaces bounds
// fastpath_edge_heartbeats.answer_workspaces as Settings does.
const maxEdgeHeartbeatWorkspaces = 32

// maxPilotExclude bounds fastpath_pilot_exclude as Settings bounds
// fastpath_pilot_exclude (docs/design/fast-admission-widening.md section
// 11, PR 5).
const maxPilotExclude = 64

// PilotAll is the policy's fastpath_pilot_all, false when the publisher
// does not carry it.
func (p *EdgePolicy) PilotAll() bool {
	return p.FastpathPilotAll != nil && *p.FastpathPilotAll
}

// Covers is whether the pilot covers the workspace, Python's
// fastpath_covers: in all mode, any workspace fastpath_pilot_exclude does
// not name; otherwise one fastpath_pilot_workspaces names (empty is
// nobody, unlike stage_d's set).
func (p *EdgePolicy) Covers(workspace string) bool {
	if p.PilotAll() {
		return !slices.Contains(*p.FastpathPilotExclude, workspace)
	}
	return slices.Contains(p.FastpathPilotWorkspaces, workspace)
}

// CoversAny is whether the pilot covers any workspace at all: all mode, or
// an explicit list that names one. The edge reads it before any key.
func (p *EdgePolicy) CoversAny() bool {
	return p.PilotAll() || len(p.FastpathPilotWorkspaces) > 0
}

// EdgeStreams is the policy's fastpath_edge_streams, false when the
// publisher does not carry it.
func (p *EdgePolicy) EdgeStreams() bool {
	return p.FastpathEdgeStreams != nil && *p.FastpathEdgeStreams
}

// HostedDecide is the explicit permission to answer hosted decision models.
func (p *EdgePolicy) HostedDecide() bool {
	return p.FastpathEdgeHostedDecide != nil && *p.FastpathEdgeHostedDecide
}

// StreamCeiling is the policy's fastpath_stream_ceiling, false when the
// publisher does not carry it.
func (p *EdgePolicy) StreamCeiling() bool {
	return p.FastpathStreamCeiling != nil && *p.FastpathStreamCeiling
}

// StrictStreams is the policy's fastpath_strict_streams, false when the
// publisher does not carry it.
func (p *EdgePolicy) StrictStreams() bool {
	return p.FastpathStrictStreams != nil && *p.FastpathStrictStreams
}

// MarksSettles is whether the workspace's leased authorizations are to be
// marked, Python's marks_settles_of (src/trusted_router/services/fastpath_shares.py).
// False when the publisher carries neither member.
func (p *EdgePolicy) MarksSettles(workspace string) bool {
	if named := p.FastpathSettleMarkWorkspaces; named != nil && slices.Contains(*named, workspace) {
		return true
	}
	percent := p.FastpathSettleMarkPercent
	return percent != nil && int64(marks.Share(workspace, marks.StepSettles)) < *percent
}

// MarksHeartbeats is whether the workspace's leased stream authorizations are
// also to carry the second mark, Python's marks_heartbeats_of
// (src/trusted_router/services/fastpath_shares.py). False when the publisher
// carries neither member.
func (p *EdgePolicy) MarksHeartbeats(workspace string) bool {
	if named := p.FastpathHeartbeatMarkWorkspaces; named != nil && slices.Contains(*named, workspace) {
		return true
	}
	percent := p.FastpathHeartbeatMarkPercent
	return percent != nil && int64(marks.Share(workspace, marks.StepHeartbeats)) < *percent
}

// FreezesNotStreaming is whether the workspace's leased requests that do not
// stream freeze their prices and have their settles marked, Python's
// freezes_not_streaming_of (src/trusted_router/services/fastpath_shares.py).
// False when the publisher does not carry the member.
func (p *EdgePolicy) FreezesNotStreaming(workspace string) bool {
	if p == nil || p.FastpathNotStreamingPercent == nil {
		return false
	}
	return int64(marks.Share(workspace, marks.StepNotStreaming)) < *p.FastpathNotStreamingPercent
}

// AnswersNotStreamingSettles is whether the edge also answers marked settles
// that did not stream (docs/design/fast-admission-not-streaming.md, section 4).
// False when the publisher does not carry the member.
func (p *EdgePolicy) AnswersNotStreamingSettles() bool {
	return p != nil && p.FastpathEdgeSettleNotStreaming != nil && *p.FastpathEdgeSettleNotStreaming
}

// FreezesMessages is whether the workspace's leased /v1/messages requests
// freeze their prices and have their settles marked, Python's
// freezes_messages_of (src/trusted_router/services/fastpath_shares.py).
// False when the publisher does not carry the member.
func (p *EdgePolicy) FreezesMessages(workspace string) bool {
	if p == nil || p.FastpathMessagesPercent == nil {
		return false
	}
	return int64(marks.Share(workspace, marks.StepMessages)) < *p.FastpathMessagesPercent
}

// AnswersMessagesSettles is whether the edge also answers marked /v1/messages
// settles (docs/design/fast-admission-messages.md, section 4).
// False when the publisher does not carry the member.
func (p *EdgePolicy) AnswersMessagesSettles() bool {
	return p != nil && p.FastpathEdgeSettleMessages != nil && *p.FastpathEdgeSettleMessages
}

// SettleRules is what the edge reads an async-v1 settle by, and false when the policy has none.
func (p *EdgePolicy) SettleRules() (*EdgeSettles, bool) {
	if p == nil || p.FastpathEdgeSettles == nil {
		return nil, false
	}
	return p.FastpathEdgeSettles, true
}

// AnswersSettles is whether the edge answers the settles of a workspace itself.
func (p *EdgePolicy) AnswersSettles(workspace string) bool {
	rules, ok := p.SettleRules()
	if !ok {
		return false
	}
	if named := rules.AnswerWorkspaces; named != nil && slices.Contains(*named, workspace) {
		return true
	}
	percent := rules.AnswerPercent
	return percent != nil && int64(marks.Share(workspace, marks.StepAnswers)) < *percent
}

// HeartbeatRules is what the edge checks heartbeats by, and false when the
// policy has none.
func (p *EdgePolicy) HeartbeatRules() (*EdgeHeartbeats, bool) {
	if p == nil || p.FastpathEdgeHeartbeats == nil {
		return nil, false
	}
	return p.FastpathEdgeHeartbeats, true
}

// AnswersHeartbeats is whether the policy names the workspace for edge
// heartbeat answers (step 14).
func (p *EdgePolicy) AnswersHeartbeats(workspace string) bool {
	rules, ok := p.HeartbeatRules()
	if !ok {
		return false
	}
	if named := rules.AnswerWorkspaces; named != nil && slices.Contains(*named, workspace) {
		return true
	}
	percent := rules.AnswerPercent
	return percent != nil && int64(marks.Share(workspace, marks.StepHeartbeatAnswers)) < *percent
}

// EdgeSettles is the policy's fastpath_edge_settles object (docs/design/
// fast-admission-terminals.md, section 5.1): present while the edge works
// async-v1 settles out beside Python, and only with async_settle.admission_enabled.
// AnswerPercent and AnswerWorkspaces are each optional and name whose settles
// the edge also answers; both absent means none. DecideRoute is optional and
// true only: Python's async_settle_decide_route alone.
type EdgeSettles struct {
	AnswerPercent    *int64          `json:"answer_percent,omitempty"`
	AnswerWorkspaces *[]string       `json:"answer_workspaces,omitempty"`
	DecideRoute      *bool           `json:"decide_route,omitempty"`
	Epoch            int64           `json:"epoch"`
	JournalRegion    string          `json:"journal_region"`
	Keys             []EdgeSettleKey `json:"keys"`
}

// EdgeSettleKey is one Ed25519 ticket-verifying key in
// fastpath_edge_settles.keys.
type EdgeSettleKey struct {
	Aud       string `json:"aud"`
	Iss       string `json:"iss"`
	Kid       string `json:"kid"`
	PublicKey string `json:"public_key"`
}

func (s *EdgeSettles) validate() error {
	if s.AnswerPercent != nil && (*s.AnswerPercent < 1 || *s.AnswerPercent > 100) {
		return errors.New("fastpath_edge_settles.answer_percent is 1 to 100, and absent for none")
	}
	if named := s.AnswerWorkspaces; named != nil {
		if len(*named) < 1 || len(*named) > maxEdgeSettleWorkspaces {
			return fmt.Errorf("fastpath_edge_settles.answer_workspaces names 1 to %d workspaces, and is absent for none", maxEdgeSettleWorkspaces)
		}
		if !sortedUnique(*named) {
			return errors.New("fastpath_edge_settles.answer_workspaces must be sorted and unique")
		}
		for _, value := range *named {
			if !workspaceID.MatchString(value) {
				return fmt.Errorf("fastpath_edge_settles.answer_workspaces: %q", value)
			}
		}
	}
	if s.DecideRoute != nil && !*s.DecideRoute {
		return errors.New("fastpath_edge_settles.decide_route is absent when off, never false")
	}
	if s.Epoch < 1 {
		return errors.New("fastpath_edge_settles.epoch must be at least 1")
	}
	if !identity.MatchString(s.JournalRegion) {
		return fmt.Errorf("fastpath_edge_settles.journal_region: %q", s.JournalRegion)
	}
	if len(s.Keys) < 1 || len(s.Keys) > maxEdgeSettleKeys {
		return fmt.Errorf("fastpath_edge_settles.keys must hold 1 to %d keys", maxEdgeSettleKeys)
	}
	for i, key := range s.Keys {
		if i > 0 && s.Keys[i-1].Kid >= key.Kid {
			return errors.New("fastpath_edge_settles.keys must be sorted and unique by kid")
		}
		if !identity.MatchString(key.Kid) || !identity.MatchString(key.Iss) || !identity.MatchString(key.Aud) {
			return fmt.Errorf("fastpath_edge_settles.keys[%d]: invalid kid, iss or aud", i)
		}
		raw, err := b64decode(key.PublicKey)
		if err != nil || len(raw) != ed25519.PublicKeySize {
			return fmt.Errorf("fastpath_edge_settles.keys[%d]: public_key must be 32 bytes in canonical base64url", i)
		}
	}
	return nil
}

// EdgeHeartbeats is the policy's fastpath_edge_heartbeats object (docs/design/
// fast-admission-terminals.md, section 5.2, steps 13 and 14): present while
// the edge checks and prices heartbeats beside Python. AnswerPercent and
// AnswerWorkspaces are each optional and name whose second-marked heartbeats
// the edge would answer; both absent means none.
type EdgeHeartbeats struct {
	AnswerPercent    *int64    `json:"answer_percent,omitempty"`
	AnswerWorkspaces *[]string `json:"answer_workspaces,omitempty"`
}

func (h *EdgeHeartbeats) validate() error {
	if h.AnswerPercent != nil && (*h.AnswerPercent < 1 || *h.AnswerPercent > 100) {
		return errors.New("fastpath_edge_heartbeats.answer_percent is 1 to 100, and absent for none")
	}
	if named := h.AnswerWorkspaces; named != nil {
		if len(*named) < 1 || len(*named) > maxEdgeHeartbeatWorkspaces {
			return fmt.Errorf(
				"fastpath_edge_heartbeats.answer_workspaces names 1 to %d workspaces, and is absent for none",
				maxEdgeHeartbeatWorkspaces,
			)
		}
		if !sortedUnique(*named) {
			return errors.New("fastpath_edge_heartbeats.answer_workspaces must be sorted and unique")
		}
		for _, value := range *named {
			if !workspaceID.MatchString(value) {
				return fmt.Errorf("fastpath_edge_heartbeats.answer_workspaces: %q", value)
			}
		}
	}
	return nil
}

// The modes of fastpath_pilot_key_windows (KeyWindowsMode): off, the member
// absent, covers no windowed key; alert the alert-only ones (whose windows
// Python's authorize never checks); enforce every one. Only alert and
// enforce are written.
const (
	KeyWindowsOff     = "off"
	KeyWindowsAlert   = "alert"
	KeyWindowsEnforce = "enforce"
)

// KeyWindowsMode is the policy's fastpath_pilot_key_windows, KeyWindowsOff
// when the publisher does not carry it.
func (p *EdgePolicy) KeyWindowsMode() string {
	if p.FastpathPilotKeyWindows == nil {
		return KeyWindowsOff
	}
	return *p.FastpathPilotKeyWindows
}

// The modes of fastpath_pilot_strict_keys (StrictKeysMode): off, the member
// absent, decides no budget_strict key; shadow composes a limitless strict
// key's answer for the shadow to compare and passes it; enforce decides it
// as an uncapped key. A strict key with any limit is never decided. Only
// shadow and enforce are written.
const (
	StrictKeysOff     = "off"
	StrictKeysShadow  = "shadow"
	StrictKeysEnforce = "enforce"
)

// StrictKeysMode is the policy's fastpath_pilot_strict_keys, StrictKeysOff
// when the publisher does not carry it.
func (p *EdgePolicy) StrictKeysMode() string {
	if p.FastpathPilotStrictKeys == nil {
		return StrictKeysOff
	}
	return *p.FastpathPilotStrictKeys
}

// The modes of fastpath_pilot_soft_caps (SoftCapsMode): off, the member
// absent, passes every key with a lifetime cap as before; shadow composes
// and checks such a key's request for the shadow to compare and passes it;
// enforce answers it when the room under the cap is at least ten of its
// holds (keycap.Factor), with what the answering node answered on the key
// lately on top, and passes it otherwise. A budget_strict key with a cap is
// never decided. Only shadow and enforce are written.
const (
	SoftCapsOff     = "off"
	SoftCapsShadow  = "shadow"
	SoftCapsEnforce = "enforce"
)

// SoftCapsMode is the policy's fastpath_pilot_soft_caps, SoftCapsOff when
// the publisher does not carry it.
func (p *EdgePolicy) SoftCapsMode() string {
	if p.FastpathPilotSoftCaps == nil {
		return SoftCapsOff
	}
	return *p.FastpathPilotSoftCaps
}

// AsyncSettle is the policy's async_settle object, four booleans the
// publishing Python process reads from its settings and its async-settle
// runtime when it signs (docs/design/fast-admission-e2-g15-async.md section
// 3.4). The four booleans are required. Only admission_workspaces,
// admission_excluded_workspaces, edge_tickets, edge_ticket_workspaces,
// edge_leased and overlap_workspaces may also appear, as optional members.
// The edge's decide pipeline reads them (edge/decide.go, G15c).
type AsyncSettle struct {
	// AdmissionEnabled is settings.async_settle_admission_enabled.
	AdmissionEnabled bool `json:"admission_enabled"`
	// AdmissionWorkspaces is optional: the workspaces Python's admission
	// covers, settings.async_settle_pilot_workspace_ids, sorted and unique,
	// 1 to maxAdmissionWorkspaces of them, present only with
	// AdmissionEnabled. Absent with admission on is every workspace (an
	// empty pilot set admits all, Settings.async_settle_pilot_allows); a
	// workspace it leaves out Python answers as with admission off (G15
	// section 4.1). Admits reads it.
	AdmissionWorkspaces *[]string `json:"admission_workspaces,omitempty"`
	// AdmissionExcludedWorkspaces is optional: the fast-path pilot
	// workspaces outside settings.async_settle_fastpath_overlap_workspaces
	// that AdmissionWorkspaces (or its absence, every workspace) would
	// otherwise cover, sorted and unique, 1 to maxAdmissionWorkspaces of
	// them, present only with AdmissionEnabled and, with AdmissionWorkspaces,
	// within it. Async settle takes no request the fast path takes
	// (docs/design/fast-admission-e2-g15-async.md section 4.5): Python
	// answers a workspace it names as with admission off, so the edge
	// composes that answer. Absent excludes none. Admits reads it.
	// With fastpath_pilot_all and no AdmissionWorkspaces it is Python's
	// reserved list (docs/design/fast-admission-widening.md section 9.1):
	// workspaces outside admission; edge tickets can cover the others.
	AdmissionExcludedWorkspaces *[]string `json:"admission_excluded_workspaces,omitempty"`
	// TicketAuthority is whether the publisher holds a ticket signer, an
	// authority epoch of at least 1 and a non-empty journal region.
	TicketAuthority bool `json:"ticket_authority"`
	// TypedRecords is whether the publisher writes typed records, the
	// expression gateway.py's async-v1 branch gates on.
	TypedRecords bool `json:"typed_records"`
	// EdgeDecide is fastpath_edge_decide_async: whether the edge may answer
	// an async-v1 authorize itself.
	EdgeDecide bool `json:"edge_decide"`
	// DecideRoute says Python supports non-streamed decide tickets.
	DecideRoute *bool `json:"decide_route,omitempty"`
	// ImageInput is optional, present only when true (absent when off, never
	// false): settings.async_settle_image_input, with which a chat, responses or
	// messages request that names nothing but text and images can get a ticket
	// (docs/design/fast-admission-not-streaming.md section 2). TakesImages
	// reads it.
	ImageInput *bool `json:"image_input,omitempty"`
	// EdgeTickets is optional, present only when true (absent when off,
	// never false): Python's sign-only route is up
	// (POST /internal/fastpath/async-ticket), so the edge answers an
	// async-v1 authorize of a workspace Python's admission covers itself
	// and asks Python for the signed settlement ticket while its own
	// commit is in flight (docs/design/fast-admission-e2-g15-async.md,
	// the edge tickets section). Present only with AdmissionEnabled.
	// Tickets reads it.
	EdgeTickets *bool `json:"edge_tickets,omitempty"`
	// EdgeTicketWorkspaces is optional: the workspaces EdgeTickets covers,
	// sorted and unique, 1 to maxAdmissionWorkspaces of them, present only
	// with EdgeTickets. Absent with EdgeTickets is every workspace Admits
	// covers. Tickets reads it.
	EdgeTicketWorkspaces *[]string `json:"edge_ticket_workspaces,omitempty"`
	// EdgeLeased is optional, present only when true (absent when off,
	// never false): settings.fastpath_edge_async_leased, the edge's switch
	// for answering an async-v1 authorize it leases itself in a workspace
	// Python's admission covers (docs/design/fast-admission-e2-g15-async.md,
	// the leased answers section). Python answers a leased authorization as
	// with admission off unless its workspace is on the overlap list
	// (Settings.async_settle_admits_request with leased=True), so the edge
	// composes that answer for such a request and answers it once its own
	// lease holds. Present only with AdmissionEnabled. AdmitsLeased reads it.
	EdgeLeased *bool `json:"edge_leased,omitempty"`
	// OverlapWorkspaces is optional: the workspaces on
	// settings.async_settle_fastpath_overlap_workspaces that Admits covers,
	// whose leased authorizations Python still tickets, sorted and unique, 1
	// to maxAdmissionWorkspaces of them, present only with EdgeLeased and
	// at least one, within AdmissionWorkspaces when that is present and
	// never in AdmissionExcludedWorkspaces, so each answer has one encoding.
	// AdmitsLeased reads it.
	OverlapWorkspaces *[]string `json:"overlap_workspaces,omitempty"`
}

// maxAdmissionWorkspaces bounds admission_workspaces as
// Settings.parse_pilot_workspaces bounds the pilot set it is.
const maxAdmissionWorkspaces = 32

// Admits is whether Python's async admission covers the workspace
// (Settings.async_settle_pilot_allows with admission on): admission on,
// admission_workspaces absent or naming it, and admission_excluded_workspaces
// not naming it. Python answers a request it does not cover exactly as with
// admission off (shape A or B, no ticket), which the edge composes; one it
// covers needs Python to sign its ticket, optionally through edge tickets.
func (a *AsyncSettle) Admits(workspace string) bool {
	if !a.AdmissionEnabled {
		return false
	}
	if a.AdmissionExcludedWorkspaces != nil && slices.Contains(*a.AdmissionExcludedWorkspaces, workspace) {
		return false
	}
	return a.AdmissionWorkspaces == nil || slices.Contains(*a.AdmissionWorkspaces, workspace)
}

// Tickets is whether the edge answers the workspace's async-v1 authorize
// itself and asks Python for the ticket: EdgeTickets on, the workspace one
// Python's admission covers (Admits), and EdgeTicketWorkspaces absent or
// naming it. A covered workspace it does not name stays Python's to answer.
func (a *AsyncSettle) Tickets(workspace string) bool {
	if a.EdgeTickets == nil || !*a.EdgeTickets || !a.Admits(workspace) {
		return false
	}
	return a.EdgeTicketWorkspaces == nil || slices.Contains(*a.EdgeTicketWorkspaces, workspace)
}

// AdmitsLeased is whether Python's async admission covers an async-v1
// authorize of the workspace that the pilot leased, so that Python's answer
// to it carries a ticket (Settings.async_settle_admits_request with
// leased=True): Admits, and, with EdgeLeased on, OverlapWorkspaces naming
// the workspace. Without EdgeLeased the policy does not say, and
// AdmitsLeased is Admits: the edge treats every covered workspace's request
// as one Python tickets and passes it, as before the member. With it, a
// covered workspace off the overlap list is answered as with admission off
// once leased, which the edge composes for a request it leases itself.
func (a *AsyncSettle) AdmitsLeased(workspace string) bool {
	if !a.Admits(workspace) {
		return false
	}
	if a.EdgeLeased == nil || !*a.EdgeLeased {
		return true
	}
	return a.OverlapWorkspaces != nil && slices.Contains(*a.OverlapWorkspaces, workspace)
}

// SupportsDecide is Python's published permission for decide tickets.
func (a *AsyncSettle) SupportsDecide() bool {
	return a != nil && a.DecideRoute != nil && *a.DecideRoute
}

// TakesImages is whether a request with an image can get a ticket.
func (a *AsyncSettle) TakesImages() bool {
	return a != nil && a.ImageInput != nil && *a.ImageInput
}

// TakesSettles is whether Python's async-v1 settle handler accepts fresh
// settles of the workspace (async_settle_admission_enabled and
// Settings.async_settle_pilot_allows, checked in async_settle_handler.py). On
// a non-nil AsyncSettle it asks the same predicate as Admits (AdmissionEnabled
// on, AdmissionWorkspaces absent or naming workspace, and
// AdmissionExcludedWorkspaces not naming it). It differs from Admits by
// handling a nil receiver (returning false when the policy carries no
// async_settle) and by purpose: settle acceptance rather than authorize
// admission (unlike AdmitsLeased, it does not narrow by EdgeLeased or
// OverlapWorkspaces).
func (a *AsyncSettle) TakesSettles(workspace string) bool {
	return a != nil && a.Admits(workspace)
}

func (a *AsyncSettle) validate() error {
	if a.DecideRoute != nil && !*a.DecideRoute {
		return errors.New("async_settle.decide_route is absent when off, never false")
	}
	if a.ImageInput != nil && !*a.ImageInput {
		return errors.New("async_settle.image_input is absent when off, never false")
	}
	if a.EdgeTickets != nil {
		if !*a.EdgeTickets {
			return errors.New("async_settle.edge_tickets is absent when off, never false")
		}
		if !a.AdmissionEnabled {
			return errors.New("async_settle.edge_tickets requires admission_enabled")
		}
	}
	if a.EdgeTicketWorkspaces != nil && a.EdgeTickets == nil {
		return errors.New("async_settle.edge_ticket_workspaces requires edge_tickets")
	}
	if a.EdgeLeased != nil {
		if !*a.EdgeLeased {
			return errors.New("async_settle.edge_leased is absent when off, never false")
		}
		if !a.AdmissionEnabled {
			return errors.New("async_settle.edge_leased requires admission_enabled")
		}
	}
	if a.OverlapWorkspaces != nil && a.EdgeLeased == nil {
		return errors.New("async_settle.overlap_workspaces requires edge_leased")
	}
	for _, member := range []struct {
		name string
		set  *[]string
	}{
		{"admission_workspaces", a.AdmissionWorkspaces},
		{"admission_excluded_workspaces", a.AdmissionExcludedWorkspaces},
		{"edge_ticket_workspaces", a.EdgeTicketWorkspaces},
		{"overlap_workspaces", a.OverlapWorkspaces},
	} {
		w := member.set
		if w == nil {
			continue
		}
		switch {
		case !a.AdmissionEnabled:
			return fmt.Errorf("async_settle.%s without admission_enabled", member.name)
		case len(*w) == 0 || len(*w) > maxAdmissionWorkspaces:
			return fmt.Errorf("async_settle.%s must name 1 to %d workspaces", member.name, maxAdmissionWorkspaces)
		case !sortedUnique(*w):
			return fmt.Errorf("async_settle.%s must be sorted and unique", member.name)
		}
		for _, value := range *w {
			if !workspaceID.MatchString(value) {
				return fmt.Errorf("async_settle.%s: %q", member.name, value)
			}
		}
	}
	// One encoding per answer, as parse_edge_policy holds it: an excluded
	// workspace is one admission_workspaces would cover.
	if x, w := a.AdmissionExcludedWorkspaces, a.AdmissionWorkspaces; x != nil && w != nil {
		for _, value := range *x {
			if !slices.Contains(*w, value) {
				return errors.New("async_settle.admission_excluded_workspaces must be within admission_workspaces")
			}
		}
	}
	// And an overlap workspace is one Admits covers: within
	// admission_workspaces when that is present, and never excluded.
	if o := a.OverlapWorkspaces; o != nil {
		for _, value := range *o {
			if w := a.AdmissionWorkspaces; w != nil && !slices.Contains(*w, value) {
				return errors.New("async_settle.overlap_workspaces must be within admission_workspaces")
			}
			if x := a.AdmissionExcludedWorkspaces; x != nil && slices.Contains(*x, value) {
				return errors.New("async_settle.overlap_workspaces must be outside admission_excluded_workspaces")
			}
		}
	}
	return nil
}

// PolicyClaims are an edge-policy manifest's claims; the canonical encoding
// of this struct (its fields are in lexical order) is the signed payload.
type PolicyClaims struct {
	Aud      string `json:"aud"`
	Iss      string `json:"iss"`
	IssuedAt int64  `json:"issued_at"`
	NotAfter int64  `json:"not_after"`
	Plane    Plane  `json:"plane"`
	SHA256   string `json:"sha256"`
	Size     int64  `json:"size"`
	V        int64  `json:"v"`
}

// PolicyVerifyOptions are VerifyOptions and the clock skew the edge allows
// on issued_at: the publisher stamps its own clock, floored to whole
// seconds, and the two hosts' clocks differ by a little, so a body issued
// up to Skew seconds after Now is accepted. not_after is not stretched.
type PolicyVerifyOptions struct {
	VerifyOptions
	Skew int64
}

// ParseEdgePolicy decodes an edge policy v1 body strictly, as
// parse_edge_policy and the canonical check of edge_policy_manifest_claims
// do: printable ASCII with no escapes, integers only, no duplicate keys,
// exactly the v1 fields, every value in its pattern, sets sorted and unique,
// the window issued_at + 15 and + 60, and the bytes their own canonical
// encoding (sorted keys, compact).
func ParseEdgePolicy(raw []byte) (*EdgePolicy, error) {
	if err := wireCheck(raw, maxPolicyJSONDepth, false); err != nil {
		return nil, fmt.Errorf("edge policy body: %w", err)
	}
	var generic any
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	if err := decoder.Decode(&generic); err != nil {
		return nil, fmt.Errorf("edge policy body: %w", err)
	}
	if err := shape(generic, reflect.TypeFor[EdgePolicy](), "$"); err != nil {
		return nil, fmt.Errorf("edge policy body: %w", err)
	}
	// encoding/json writes a map's keys sorted and a json.Number as it
	// came, so this is the canonical encoding of what was received.
	if !bytes.Equal(raw, canonical(generic)) {
		return nil, errors.New("edge policy body: not its canonical encoding")
	}
	var p EdgePolicy
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, fmt.Errorf("edge policy body: %w", err)
	}
	if err := p.validate(); err != nil {
		return nil, fmt.Errorf("edge policy body: %w", err)
	}
	return &p, nil
}

func (p *EdgePolicy) validate() error {
	if p.V != policyVersion || p.Kind != PolicyKind {
		return errors.New("unsupported version or kind")
	}
	if !identity.MatchString(p.Plane.Cloud) || !identity.MatchString(p.Plane.Region) {
		return errors.New("plane")
	}
	if p.IssuedAt < 0 || p.RefreshAt != p.IssuedAt+PolicyRefreshSeconds || p.NotAfter != p.IssuedAt+PolicyLifetimeSeconds {
		return errors.New("window")
	}
	for _, set := range []struct {
		name    string
		values  []string
		pattern *regexp.Regexp
	}{
		{"accepted_image_digests", p.AcceptedImageDigests, imageDigest},
		{"stage_d.pilot_workspaces", p.StageD.PilotWorkspaces, workspaceID},
		{"fastpath_pilot_workspaces", p.FastpathPilotWorkspaces, workspaceID},
		{"fastpath_pilot_regions", p.FastpathPilotRegions, regionID},
		{"async_settle_shadow_workspaces", p.AsyncSettleShadowWorkspaces, workspaceID},
		{"internal_models", p.InternalModels, identity},
	} {
		if !sortedUnique(set.values) {
			return fmt.Errorf("%s must be sorted and unique", set.name)
		}
		for _, value := range set.values {
			if !set.pattern.MatchString(value) {
				return fmt.Errorf("%s: %q", set.name, value)
			}
		}
	}
	if p.GatewayAuthorizeMaxInFlightPerKey < 1 {
		return errors.New("gateway_authorize_max_in_flight_per_key must be positive")
	}
	if p.MonitorLookupHash != nil && !digest.MatchString(*p.MonitorLookupHash) {
		return errors.New("monitor_lookup_hash")
	}
	if !policyName.MatchString(p.AsyncSettleShadowPolicy) {
		return errors.New("async_settle_shadow_policy")
	}
	if m := p.FastpathPilotKeyWindows; m != nil && *m != KeyWindowsAlert && *m != KeyWindowsEnforce {
		return errors.New("fastpath_pilot_key_windows")
	}
	if m := p.FastpathPilotStrictKeys; m != nil && *m != StrictKeysShadow && *m != StrictKeysEnforce {
		return errors.New("fastpath_pilot_strict_keys")
	}
	if m := p.FastpathPilotSoftCaps; m != nil && *m != SoftCapsShadow && *m != SoftCapsEnforce {
		return errors.New("fastpath_pilot_soft_caps")
	}
	if s := p.FastpathEdgeHostedDecide; s != nil && !*s {
		return errors.New("fastpath_edge_hosted_decide is absent when off, never false")
	}
	if s := p.FastpathEdgeStreams; s != nil && !*s {
		return errors.New("fastpath_edge_streams is absent when off, never false")
	}
	if c := p.FastpathStreamCeiling; c != nil && !*c {
		return errors.New("fastpath_stream_ceiling is absent when off, never false")
	}
	if s := p.FastpathStrictStreams; s != nil && !*s {
		return errors.New("fastpath_strict_streams is absent when off, never false")
	}
	if err := p.validatePilotAll(); err != nil {
		return err
	}
	if err := p.validateSettleMarks(); err != nil {
		return err
	}
	if err := p.validateHeartbeatMarks(); err != nil {
		return err
	}
	if s := p.FastpathEdgeSettles; s != nil {
		if p.AsyncSettle == nil || !p.AsyncSettle.AdmissionEnabled {
			return errors.New("fastpath_edge_settles requires async_settle.admission_enabled")
		}
		if err := s.validate(); err != nil {
			return err
		}
	}
	if err := p.validateNotStreaming(); err != nil {
		return err
	}
	if err := p.validateMessages(); err != nil {
		return err
	}
	if h := p.FastpathEdgeHeartbeats; h != nil {
		if p.AsyncSettle == nil {
			return errors.New("fastpath_edge_heartbeats requires async_settle")
		}
		if err := h.validate(); err != nil {
			return err
		}
	}
	if a := p.AsyncSettle; a != nil {
		if err := a.validate(); err != nil {
			return err
		}
	}
	regions := p.ConfiguredRegions
	if len(regions) == 0 || len(regions) != len(slices.Compact(slices.Sorted(slices.Values(regions)))) ||
		!slices.Contains(regions, p.PrimaryRegion) {
		return errors.New("configured_regions must be unique and include primary_region")
	}
	for _, region := range regions {
		if !identity.MatchString(region) {
			return fmt.Errorf("configured_regions: %q", region)
		}
	}
	return nil
}

// validatePilotAll holds fastpath_pilot_all and fastpath_pilot_exclude to
// one encoding per answer, as parse_edge_policy does: all present only as
// true; the exclude list present exactly with it, sorted, unique, 0 to
// maxPilotExclude workspace ids; and the explicit list empty with it,
// since all mode reads none of it.
func (p *EdgePolicy) validatePilotAll() error {
	all, exclude := p.FastpathPilotAll, p.FastpathPilotExclude
	switch {
	case all != nil && !*all:
		return errors.New("fastpath_pilot_all is absent when off, never false")
	case all == nil && exclude != nil:
		return errors.New("fastpath_pilot_exclude without fastpath_pilot_all")
	case all == nil:
		return nil
	case exclude == nil:
		return errors.New("fastpath_pilot_all without fastpath_pilot_exclude")
	case len(p.FastpathPilotWorkspaces) != 0:
		return errors.New("fastpath_pilot_workspaces must be empty with fastpath_pilot_all")
	case len(*exclude) > maxPilotExclude:
		return fmt.Errorf("fastpath_pilot_exclude must name at most %d workspaces", maxPilotExclude)
	case !sortedUnique(*exclude):
		return errors.New("fastpath_pilot_exclude must be sorted and unique")
	}
	for _, value := range *exclude {
		if !workspaceID.MatchString(value) {
			return fmt.Errorf("fastpath_pilot_exclude: %q", value)
		}
	}
	return nil
}

// validateSettleMarks holds each of the two members to one encoding of what it
// says, as parse_edge_policy does. A workspace that is named can be one of the
// percent too.
func (p *EdgePolicy) validateSettleMarks() error {
	if percent := p.FastpathSettleMarkPercent; percent != nil && (*percent < 1 || *percent > 100) {
		return errors.New("fastpath_settle_mark_percent is 1 to 100, and absent for none")
	}
	named := p.FastpathSettleMarkWorkspaces
	if named == nil {
		return nil
	}
	if len(*named) < 1 || len(*named) > maxSettleMarks {
		return fmt.Errorf("fastpath_settle_mark_workspaces names 1 to %d workspaces, and is absent for none", maxSettleMarks)
	}
	if !sortedUnique(*named) {
		return errors.New("fastpath_settle_mark_workspaces must be sorted and unique")
	}
	for _, value := range *named {
		if !workspaceID.MatchString(value) {
			return fmt.Errorf("fastpath_settle_mark_workspaces: %q", value)
		}
	}
	return nil
}

// validateHeartbeatMarks holds each of the two members to one encoding of what
// it says, as parse_edge_policy does. A workspace that is named can be one of
// the percent too.
func (p *EdgePolicy) validateHeartbeatMarks() error {
	if percent := p.FastpathHeartbeatMarkPercent; percent != nil && (*percent < 1 || *percent > 100) {
		return errors.New("fastpath_heartbeat_mark_percent is 1 to 100, and absent for none")
	}
	named := p.FastpathHeartbeatMarkWorkspaces
	if named == nil {
		return nil
	}
	if len(*named) < 1 || len(*named) > maxHeartbeatMarks {
		return fmt.Errorf("fastpath_heartbeat_mark_workspaces names 1 to %d workspaces, and is absent for none", maxHeartbeatMarks)
	}
	if !sortedUnique(*named) {
		return errors.New("fastpath_heartbeat_mark_workspaces must be sorted and unique")
	}
	for _, value := range *named {
		if !workspaceID.MatchString(value) {
			return fmt.Errorf("fastpath_heartbeat_mark_workspaces: %q", value)
		}
	}
	return nil
}

// validateNotStreaming holds fastpath_not_streaming_percent and
// fastpath_edge_settle_not_streaming to one encoding and the settings' rules,
// as parse_edge_policy does.
func (p *EdgePolicy) validateNotStreaming() error {
	if percent := p.FastpathNotStreamingPercent; percent != nil {
		if *percent < 1 || *percent > 100 {
			return errors.New("fastpath_not_streaming_percent is 1 to 100, and absent for none")
		}
		if p.FastpathSettleMarkPercent == nil || *p.FastpathSettleMarkPercent != 100 {
			return errors.New("fastpath_not_streaming_percent requires fastpath_settle_mark_percent of 100")
		}
	}
	if flag := p.FastpathEdgeSettleNotStreaming; flag != nil {
		if !*flag {
			return errors.New("fastpath_edge_settle_not_streaming is absent when off, never false")
		}
		if p.FastpathEdgeSettles == nil || p.FastpathEdgeSettles.AnswerPercent == nil ||
			*p.FastpathEdgeSettles.AnswerPercent != 100 {
			return errors.New(
				"fastpath_edge_settle_not_streaming requires fastpath_edge_settles with answer_percent of 100",
			)
		}
	}
	return nil
}

// validateMessages holds fastpath_messages_percent and
// fastpath_edge_settle_messages to one encoding and the settings' rules, as
// parse_edge_policy does.
func (p *EdgePolicy) validateMessages() error {
	if percent := p.FastpathMessagesPercent; percent != nil {
		if *percent < 1 || *percent > 100 {
			return errors.New("fastpath_messages_percent is 1 to 100, and absent for none")
		}
		if p.FastpathSettleMarkPercent == nil || *p.FastpathSettleMarkPercent != 100 {
			return errors.New("fastpath_messages_percent requires fastpath_settle_mark_percent of 100")
		}
	}
	if flag := p.FastpathEdgeSettleMessages; flag != nil {
		if !*flag {
			return errors.New("fastpath_edge_settle_messages is absent when off, never false")
		}
		if p.FastpathEdgeSettles == nil || p.FastpathEdgeSettles.AnswerPercent == nil ||
			*p.FastpathEdgeSettles.AnswerPercent != 100 {
			return errors.New(
				"fastpath_edge_settle_messages requires fastpath_edge_settles with answer_percent of 100",
			)
		}
	}
	return nil
}

func validPolicyClaims(c PolicyClaims) bool {
	for _, value := range []string{c.Plane.Cloud, c.Plane.Region, c.Iss, c.Aud} {
		if !identity.MatchString(value) {
			return false
		}
	}
	return c.V == 1 && digest.MatchString(c.SHA256) && c.Size >= 0 && c.IssuedAt >= 0 && c.NotAfter >= 0
}

// VerifyEdgePolicy checks an edge-policy manifest against the body bytes
// received and returns the parsed policy, as verify_edge_policy_manifest
// does, in Verify's order:
//
//   - the compact JWS, its header typ tr-edge-policy-v1 (a routing snapshot
//     manifest is refused on "type", as Verify refuses this one), the one
//     key of that kid with the routing-snapshot purpose, its signature;
//   - the public test key refused unless AllowTestKey is set;
//   - the claims: exactly {aud, iss, issued_at, not_after, plane, sha256,
//     size, v}, strict integers, the signed payload their canonical
//     encoding, iss and aud the key's;
//   - aud and plane the verifier's own;
//   - the binding: sha256 and size of the bytes received (never
//     re-encoded), the body a strict v1 policy whose issued_at, not_after
//     and plane are the claims';
//   - freshness: issued_at <= now + Skew and now < not_after.
func VerifyEdgePolicy(token string, keys []TrustedKey, body []byte, opts PolicyVerifyOptions) (*EdgePolicy, PolicyClaims, error) {
	var claims PolicyClaims
	payload, key, err := verifyJWS(token, keys, PolicyTyp, opts.AllowTestKey)
	if err != nil {
		return nil, claims, err
	}
	if err := exact(payload, &claims); err != nil || !validPolicyClaims(claims) {
		return nil, claims, refuse("claims")
	}
	if !bytes.Equal(payload, canonical(claims)) || claims.Iss != key.Iss || claims.Aud != key.Aud {
		return nil, claims, refuse("manifest issuer or encoding")
	}
	if claims.Aud != opts.ExpectedAud {
		return nil, claims, refuse("manifest audience")
	}
	if claims.Plane != opts.ExpectedPlane {
		return nil, claims, refuse("manifest plane")
	}
	sum := sha256.Sum256(body)
	if claims.SHA256 != hex.EncodeToString(sum[:]) || claims.Size != int64(len(body)) {
		return nil, claims, refuse("manifest binding")
	}
	policy, err := ParseEdgePolicy(body)
	if err != nil {
		return nil, claims, refuse("manifest binding: " + err.Error())
	}
	if policy.IssuedAt != claims.IssuedAt || policy.NotAfter != claims.NotAfter || policy.Plane != claims.Plane {
		return nil, claims, refuse("manifest binding")
	}
	if opts.Skew < 0 || !(claims.IssuedAt <= opts.Now+opts.Skew && opts.Now < claims.NotAfter) {
		return nil, claims, refuse("edge policy freshness")
	}
	return policy, claims, nil
}
