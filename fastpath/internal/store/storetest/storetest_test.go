package storetest

import (
	"context"
	"strings"
	"testing"

	"cloud.google.com/go/spanner"
	instance "cloud.google.com/go/spanner/admin/instance/apiv1"
	"cloud.google.com/go/spanner/admin/instance/apiv1/instancepb"
)

func TestStartSkipsUnlessOptedIn(t *testing.T) {
	t.Setenv("FASTPATH_SPANNER_EMULATOR", "")
	e, reason, err := Start(context.Background())
	if e != nil || err != nil || !strings.Contains(reason, "FASTPATH_SPANNER_EMULATOR=1") {
		t.Fatalf("not opted in: emulator %v, reason %q, error %v", e, reason, err)
	}
}

// TestStartRefusesWhatIsNotAnEmulatorHere: opted in, the tests fail rather
// than skip or reach anything but an emulator on this machine without
// credentials.
func TestStartRefusesWhatIsNotAnEmulatorHere(t *testing.T) {
	t.Setenv("FASTPATH_SPANNER_EMULATOR", "1")
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", "")
	t.Setenv("GCP_SERVICE_ACCOUNT_KEY_JSON", "")
	refused := func(want string) {
		t.Helper()
		e, _, err := Start(context.Background())
		if e != nil || err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("want a refusal saying %q, got emulator %v, error %v", want, e, err)
		}
	}
	for host, want := range map[string]string{
		"":                           "is not host:port",
		"spanner.googleapis.com:443": "must be on this machine",
		"10.1.2.3:9010":              "must be on this machine",
		"127.0.0.1:1":                "cannot be reached",
	} {
		t.Setenv("SPANNER_EMULATOR_HOST", host)
		refused(want)
	}
	t.Setenv("SPANNER_EMULATOR_HOST", "127.0.0.1:1")
	for _, name := range []string{"GOOGLE_APPLICATION_CREDENTIALS", "GCP_SERVICE_ACCOUNT_KEY_JSON"} {
		t.Setenv(name, "set")
		refused(name + " is set")
		t.Setenv(name, "")
	}
}

// TestDatabaseStartsANewInstanceWhenFull: past databasesPerInstance, Database
// creates in a new instance, each database's Path still names its own
// instance, a reused name is refused, and Close deletes every instance.
func TestDatabaseStartsANewInstanceWhenFull(t *testing.T) {
	ctx := context.Background()
	e, reason, err := Start(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if e == nil {
		t.Skip(reason)
	}
	defer func(n int) { databasesPerInstance = n }(databasesPerInstance)
	databasesPerInstance = 2
	names := []string{UniqueID("roll")[:13], UniqueID("roll")[:13], UniqueID("roll")[:13]}
	instances := map[string]bool{}
	readThroughPath := func(name string) {
		t.Helper()
		other, err := spanner.NewClientWithConfig(ctx, e.Path(name), spanner.ClientConfig{DisableNativeMetrics: true}, e.options()...)
		if err != nil {
			t.Fatal(err)
		}
		defer other.Close()
		row, err := other.Single().ReadRow(ctx, "t", spanner.Key{"x"}, []string{"k"})
		if err != nil || row == nil {
			t.Fatalf("%s: reading through Path: %v", name, err)
		}
	}
	for _, name := range names {
		db, err := e.Database(ctx, name, []string{"CREATE TABLE t (k STRING(10)) PRIMARY KEY (k)"})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := db.Apply(ctx, []*spanner.Mutation{spanner.Insert("t", []string{"k"}, []any{"x"})}); err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		db.Close()
		path := e.Path(name)
		instances[strings.Split(path, "/")[3]] = true
		readThroughPath(name)
	}
	if len(instances) != 2 || len(e.all) != 2 {
		t.Fatalf("three databases at two per instance: instances %v, all %v", instances, e.all)
	}
	// After the rollover, the databases made before it still read through
	// Path, from the instance that holds them.
	for _, name := range names {
		readThroughPath(name)
	}
	if first, last := strings.Split(e.Path(names[0]), "/")[3], strings.Split(e.Path(names[2]), "/")[3]; first == last {
		t.Fatalf("the first and third databases share instance %s", first)
	}
	if _, err := e.Database(ctx, names[0], []string{"CREATE TABLE t (k STRING(10)) PRIMARY KEY (k)"}); err == nil ||
		!strings.Contains(err.Error(), "already created") {
		t.Fatalf("a reused name: %v", err)
	}
	all := append([]string(nil), e.all...)
	if err := e.Close(ctx); err != nil {
		t.Fatal(err)
	}
	check, err := instance.NewInstanceAdminClient(ctx, e.options()...)
	if err != nil {
		t.Fatal(err)
	}
	defer check.Close()
	for _, inst := range all {
		if _, err := check.GetInstance(ctx, &instancepb.GetInstanceRequest{Name: "projects/" + project + "/instances/" + inst}); err == nil {
			t.Errorf("instance %s left after Close", inst)
		}
	}
}
