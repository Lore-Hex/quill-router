// Package heartbeatend has the words that the edge counts the ends of
// heartbeats by. An End is made nowhere else, so the edge can count none that
// this list does not have. Each is read by scripts/fastpath/comparison_day.py,
// which knows the words of fastpath/testdata/edge_heartbeat_words_v1.json: the
// edge's own test (TestEdgeHeartbeatVocabularyAndHeldBack) holds the list to
// that file.
package heartbeatend

import (
	"slices"

	"github.com/Lore-Hex/quill-router/fastpath/internal/edgeheartbeat"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
)

// End is how a heartbeat ended. The zero End is none of the list's: the readers
// of the counts refuse it.
type End struct{ word string }

// String is the word that the end is counted by.
func (e End) String() string {
	if e.word == "" {
		return "unlisted"
	}
	return e.word
}

var (
	all      []End
	heldBack []End
)

// made is an end that no heartbeat comes to that the edge would have answered
// but for its id (step 14's hundredth), and madeHeldBack one that such a one can
// come to too.
func made(word string) End {
	all = append(all, End{word})
	return End{word}
}

func madeHeldBack(word string) End {
	heldBack = append(heldBack, End{word})
	return made(word)
}

// The ends that are said by their names.
var (
	AnsweredAccepted = made("answered.accepted")
	AnsweredReplay   = made("answered.replay")
	Unwritten        = made("unwritten")

	Same          = madeHeldBack("same")
	SameWouldPass = madeHeldBack("same.would_pass")
	Differs       = madeHeldBack("differs")
	RowChanged    = madeHeldBack("row_changed")
	OwnerRefused  = madeHeldBack("owner_refused")
	OwnerRetry    = madeHeldBack("owner_retry")
	Retry         = madeHeldBack("retry")
	Unanswered    = madeHeldBack("unanswered")
	GapBody       = made("gap.body")

	FailedBody  = made("failed.body")
	FailedBusy  = made("failed.busy")
	FailedPanic = madeHeldBack("failed.panic")

	PassedBody          = made("passed.body")
	PassedBootMissing   = made("passed.boot_missing")
	PassedCachedRefusal = made("passed.cached_refusal")
	PassedContentType   = made("passed.content_type")
	PassedNoRules       = madeHeldBack("passed.no_rules")
	PassedNoSnapshot    = madeHeldBack("passed.no_snapshot")
	PassedNotMarked     = made("passed.not_marked")
	PassedRowCanceled   = made("passed.row_canceled")
	PassedRowUnread     = made("passed.row_unread")
	PassedRowUnreadable = made("passed.row_unreadable")
)

// The ends that go on with a word of another package. One that is not here is
// the zero End.
var (
	passed = map[edgeheartbeat.PassCause]End{
		edgeheartbeat.PassBootUnread:    madeHeldBack("passed.boot_unread"),
		edgeheartbeat.PassBootUnchecked: madeHeldBack("passed.boot_unchecked"),
		edgeheartbeat.PassUsageOverflow: madeHeldBack("passed.usage_overflow"),
	}
	refused = map[string]End{
		edgeheartbeat.ReasonAlreadyTerminal:      made("answered.already_terminal"),
		edgeheartbeat.ReasonBadStartedAt:         made("answered.bad_started_at"),
		edgeheartbeat.ReasonBadUsage:             made("answered.bad_usage"),
		edgeheartbeat.ReasonBootNotAccepted:      made("answered.boot_not_accepted"),
		edgeheartbeat.ReasonEndpointMismatch:     made("answered.endpoint_mismatch"),
		edgeheartbeat.ReasonHeartbeatsDisabled:   made("answered.heartbeats_disabled"),
		edgeheartbeat.ReasonOutOfCohort:          made("answered.out_of_cohort"),
		edgeheartbeat.ReasonUnknownAuthorization: made("answered.unknown_authorization"),
		edgeheartbeat.ReasonUsageExceedsCap:      made("answered.usage_exceeds_cap"),
	}
	refusedByOwner = map[string]End{
		"endpoint_mismatch": made("answered.owner_endpoint_mismatch"),
		"stale_seq":         made("answered.owner_stale_seq"),
		"usage_regression":  made("answered.owner_usage_regression"),
	}
	asked = map[frontdoor.Status]End{
		frontdoor.Accepted:       made("asked.accepted"),
		frontdoor.DeadlinePassed: made("asked.deadline_passed"),
		frontdoor.Decided:        made("asked.decided"),
		frontdoor.Invalid:        made("asked.invalid"),
		frontdoor.Rejected:       made("asked.rejected"),
		frontdoor.Retry:          made("asked.retry"),
		frontdoor.Stale:          made("asked.stale"),
	}
	askedUnknown = made("asked.unknown")
)

// Passed is a heartbeat passed to Python because the edge could not judge it.
func Passed(cause edgeheartbeat.PassCause) End { return passed[cause] }

// Refused is one that the edge refused by Python's rules, for the reason.
func Refused(reason string) End { return refused[reason] }

// RefusedByOwner is one that the edge refused by the rule of its lease's owner.
func RefusedByOwner(rule string) End { return refusedByOwner[rule] }

// Asked is one passed to Python after its lease's owner was asked and said so.
// A status that is none of a heartbeat's is counted as unknown.
func Asked(status frontdoor.Status) End {
	if end, ok := asked[status]; ok {
		return end
	}
	return askedUnknown
}

// All gives every end there is, and HeldBack those that a held-back heartbeat
// can come to.
func All() []End      { return slices.Clone(all) }
func HeldBack() []End { return slices.Clone(heldBack) }
