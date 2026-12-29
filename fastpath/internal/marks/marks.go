// Package marks says which authorizations are marked at admission: those whose
// settles' records are the auditor's to write, in place of Python's, and those
// whose stream heartbeats also live in the lease
// (docs/design/fast-admission-terminals.md, sections 4.1 and 5.2). The edge
// and Python's own lease admission mark by one rule
// (src/trusted_router/services/fastpath_shares.py), and
// fastpath/testdata/settle_marks_v1.json and
// fastpath/testdata/heartbeat_marks_v1.json hold the two to it.
package marks

import (
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"strconv"
	"strings"
)

// Settles is the value of a row's lease_mark whose settle's records the
// auditor writes. The value names every mark that a row has.
const Settles = "settle"

// SettlesAndHeartbeats is the value of a row's lease_mark whose settle's
// records the auditor writes and whose stream heartbeats live in the lease
// (section 5.2, step 12).
const SettlesAndHeartbeats = "settle,hb"

// HasSettles reports whether mark carries the settle mark: either Settles
// alone or SettlesAndHeartbeats.
func HasSettles(mark string) bool { return mark == Settles || mark == SettlesAndHeartbeats }

// HasHeartbeats reports whether mark carries the second mark saying a stream's
// heartbeats live in the lease.
func HasHeartbeats(mark string) bool { return mark == SettlesAndHeartbeats }

// StepSettles is the number of the step that marks settles (section 8).
const StepSettles = 8

// StepAnswers is the number of the step where the edge answers settles (section 8).
const StepAnswers = 11

// StepHeartbeats is the number of the step that adds the second mark for
// heartbeats (section 8).
const StepHeartbeats = 12

// StepHeartbeatAnswers is the number of the step where the edge answers
// heartbeats (section 8).
const StepHeartbeatAnswers = 14

// StepMessages is the number of the step that freezes and marks leased
// /v1/messages requests (docs/design/fast-admission-messages.md, section 4).
const StepMessages = 15

// StepNotStreaming is the number of the step that freezes and marks leased
// requests that do not stream (docs/design/fast-admission-not-streaming.md,
// section 4).
const StepNotStreaming = 17

// Share is which of a hundred equal shares an id falls in at a step, from 0 to
// 99. Each step has shares of its own, so that a step leaves as it was a
// hundredth of what it would change, and not the hundredth that an earlier
// step left (section 8.1, "The hundredth").
func Share(id string, step int) int {
	sum := sha256.Sum256([]byte(strconv.Itoa(step) + ":" + id))
	return int(binary.BigEndian.Uint64(sum[:8]) % 100)
}

// AdmissionSize is the length of an Admission.
const AdmissionSize = 2 * sha256.Size

// Admission is a digest of what a stored authorization was admitted with that
// nothing on its row can show to be wrong: its own id, its reservation's, the
// reservation's idempotency scope and fingerprint, and the estimate. The lease's
// owner seals it in the envelope, and a marked row's settle is held to it before
// the lease is asked (section 4.2). Python's is fastpath_marks.admission.
func Admission(authorizationID, reservationID, scope, fingerprint string, estimate int64) string {
	sum := sha256.Sum256([]byte(strings.Join(
		[]string{authorizationID, reservationID, scope, fingerprint, strconv.FormatInt(estimate, 10)}, "\n")))
	return hex.EncodeToString(sum[:])
}

// HeldBack is whether an authorization is one of the hundredth that a step
// leaves as it was. The id is the row's own, not the lease's.
func HeldBack(authorizationID string, step int) bool { return Share(authorizationID, step) == 0 }
