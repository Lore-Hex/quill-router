package main

import (
	"encoding/json"
	"os"
	"testing"

	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
)

// TestARefillReadsItsRegionsArchive: the names that infra/ gives a region's
// archive, and how those of its files begin, are of the cases that Python's
// tests of infra/ read too (tests/test_fastpath_second_region.py).
func TestARefillReadsItsRegionsArchive(t *testing.T) {
	raw, err := os.ReadFile("../../testdata/region_names_v1.json")
	if err != nil {
		t.Fatal(err)
	}
	var shared struct {
		ArchivePrefix string `json:"archive_prefix"`
		Regions       []struct {
			Region, Archive string
			ArchiveBucket   string `json:"archive_bucket"`
		}
	}
	if err := json.Unmarshal(raw, &shared); err != nil || len(shared.Regions) < 2 {
		t.Fatalf("%d regions: %v", len(shared.Regions), err)
	}
	if archivePrefix != shared.ArchivePrefix {
		t.Errorf("a refill reads %q, want %q", archivePrefix, shared.ArchivePrefix)
	}
	for _, want := range shared.Regions {
		if subscription, bucket := settlelog.Archive(want.Region, "p"); subscription != want.Archive || bucket != want.ArchiveBucket {
			t.Errorf("%s: %q and %q, want %q and %q", want.Region, subscription, bucket, want.Archive, want.ArchiveBucket)
		}
	}
}
