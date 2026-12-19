package service

import "testing"

func TestOriginSwitchesDefaultOff(t *testing.T) {
	d := Defaults()
	if d.FrontDoor.SendOrigin {
		t.Fatal("Defaults().FrontDoor.SendOrigin is true, want false")
	}
	if d.Owner.RecordOrigin {
		t.Fatal("Defaults().Owner.RecordOrigin is true, want false")
	}
}
