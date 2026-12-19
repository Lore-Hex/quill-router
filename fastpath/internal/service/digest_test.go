package service

import "testing"

func TestAnswerDigestDefaultsOff(t *testing.T) {
	if Defaults().FrontDoor.AnswerDigest {
		t.Fatal("Defaults().FrontDoor.AnswerDigest is true, want false")
	}
}
