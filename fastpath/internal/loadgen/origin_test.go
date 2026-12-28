package loadgen

import (
	"context"
	"testing"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
)

func TestLoadgenSettlesStateSyncOrigin(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		gw := admitting(t)
		if _, err := Run(context.Background(), config(gw)); err != nil {
			t.Fatal(err)
		}
		if len(gw.settles) != 1 || gw.settles[0].Origin != "sync" {
			t.Fatalf("settles = %+v, want one with Origin \"sync\"", gw.settles)
		}
	})
}
