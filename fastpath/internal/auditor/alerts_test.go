package auditor

import (
	"maps"
	"testing"
)

// TestEveryAlertHasAKindOfItsOwn: the alert messages and their kinds are
// these, stated here apart from the map, so a message or a label changed
// unseen fails; a message that is none of them is of kind "other", so an
// alert policy on a kind matches that alert alone.
func TestEveryAlertHasAKindOfItsOwn(t *testing.T) {
	want := map[string]string{
		"a record the auditor cannot read":                                                   "unreadable_record",
		"a record the auditor cannot apply":                                                  "unappliable_record",
		"a record of a lease the store does not have":                                        "record_of_no_lease",
		"a record of a lease of another region":                                              "record_of_other_region",
		"a gap in the lease's records stopped it":                                            "gap",
		"an audit fault: the owner's checkpoint disagrees with its records":                  "audit_fault",
		"a charge past the lease's allocation":                                               "fault_usage",
		"a record topic message of no kind the stager knows":                                 "unknown_record_kind",
		"a full record of no lease's authorization":                                          "full_record_of_no_authorization",
		"a full record of a lease the store does not have":                                   "full_record_of_no_lease",
		"a winner whose pending work cannot be read":                                         "unreadable_pending_work",
		"a winner whose boot binding no record states":                                       "no_boot_binding",
		"a lease still draining past its holds' longest life and the grace":                  "drain_overdue",
		"a pack's pending work not done in time":                                             "pending_work_overdue",
		"a closed lease kept from retiring by an open authorization row":                     "retire_overdue",
		"a lease's commit exceeds the safe transaction byte or mutation budget":              "commit_too_large",
		"an auditor commit used more mutations than estimated":                               "commit_mutation_underestimate",
		"a lease was quarantined after a request-local commit failure or oversized winner":   "lease_quarantined",
		"auditor commits failed repeatedly without a request-local cause":                    "commit_failures_repeated",
		"a settle's full record differs from or is missing against its rows":                 "record_compare_diff",
		"a settle's full record was ready past two minutes after terminal time":              "record_compare_late",
		"a won settle was quarantined: the auditor did not write its rows, or not its usage": "settle_quarantined",
	}
	if len(want) != 22 {
		t.Fatalf("expected 22 alert kinds, got %d", len(want))
	}
	if got := AlertKinds(); !maps.Equal(got, want) {
		t.Fatalf("the kinds are %v, want %v", got, want)
	}
	for message, kind := range map[string]string{AlertUnreadableRecord: "unreadable_record",
		AlertUnappliableRecord: "unappliable_record", AlertNoSuchLease: "record_of_no_lease", AlertGap: "gap",
		AlertOtherRegion: "record_of_other_region",
		AlertAuditFault:  "audit_fault", AlertFaultUsage: "fault_usage", AlertUnknownRecordKind: "unknown_record_kind",
		AlertNoLeaseAuth: "full_record_of_no_authorization", AlertFullRecordNoLease: "full_record_of_no_lease",
		AlertUnreadableWork: "unreadable_pending_work", AlertNoBootBinding: "no_boot_binding",
		AlertDrainOverdue: "drain_overdue", AlertPendingWorkOverdue: "pending_work_overdue",
		AlertRetireOverdue: "retire_overdue", AlertCommitTooLarge: "commit_too_large",
		AlertCommitMutationUnderestimate: "commit_mutation_underestimate", AlertLeaseQuarantined: "lease_quarantined",
		AlertCommitFailuresRepeated: "commit_failures_repeated",
		AlertRecordCompareDiff:      "record_compare_diff", AlertRecordCompareLate: "record_compare_late",
		AlertSettleQuarantined: "settle_quarantined"} {
		if AlertKind(message) != kind || want[message] != kind {
			t.Errorf("%q: AlertKind says %q, want %q", message, AlertKind(message), kind)
		}
	}
	if got := AlertKind("something else"); got != "other" {
		t.Fatalf("a message of no kind: %q", got)
	}
	kinds := AlertKinds()
	kinds["x"] = "y"
	if AlertKind("x") != "other" {
		t.Fatal("AlertKinds hands out the map itself")
	}
	if SustainedCommitFailurePeriods != 3 {
		t.Fatalf("SustainedCommitFailurePeriods = %d, want 3", SustainedCommitFailurePeriods)
	}
}
