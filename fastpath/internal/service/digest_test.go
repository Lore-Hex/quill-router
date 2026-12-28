package service

import "testing"

// TestARecordsDigestAndOriginAreOnByDefault: docs/runbooks/fastpath-deploy.md,
// "A record field the auditors must read first", says what must run first, and
// the way back.
func TestARecordsDigestAndOriginAreOnByDefault(t *testing.T) {
	if d := Defaults(); !d.FrontDoor.AnswerDigest || !d.FrontDoor.SendOrigin || !d.Owner.RecordOrigin {
		t.Fatalf("the defaults answer with a digest, %v, send an origin, %v, and record it, %v",
			d.FrontDoor.AnswerDigest, d.FrontDoor.SendOrigin, d.Owner.RecordOrigin)
	}
}
