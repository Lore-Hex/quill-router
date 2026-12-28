package schema

import (
	"bytes"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"
)

// migration is production's migration of the service's tables
// (docs/design/fast-admission-production-rollout.md, W4).
var migration = filepath.Join("..", "..", "scripts", "deploy", "migrate_fastpath.sh")

// created names what a statement creates: a table, an index, a column a table
// gains after it was first applied, a default set on that column, or the
// table's row deletion policy.
var created = regexp.MustCompile(`^CREATE (TABLE|(?:UNIQUE )?(?:NULL_FILTERED )?INDEX) (\w+)|^ALTER TABLE (\w+) ADD COLUMN (\w+)|^ALTER TABLE (\w+) ALTER COLUMN (\w+) SET DEFAULT |(?i)^ALTER TABLE (\w+) ADD ROW DELETION POLICY ?\((.+)\)$`)

// object is what a statement creates, and its kind: "table", "index", "column"
// (table.column), "default" (table.column.default), or "policy"
// (table.policy).
func object(s string) (kind, name string, ok bool) {
	m := created.FindStringSubmatch(words(s))
	switch {
	case m == nil:
		return "", "", false
	case m[7] != "":
		return "policy", m[7] + ".policy", true
	case m[5] != "":
		return "default", m[5] + "." + m[6] + ".default", true
	case m[3] != "":
		return "column", m[3] + "." + m[4], true
	case m[1] == "TABLE":
		return "table", m[2], true
	}
	return "index", m[2], true
}

// tight is a mark with the spaces beside it, which SQL does not read.
var tight = regexp.MustCompile(` ?([(),]) ?`)

// words is a statement with its whitespace made single spaces. A row deletion
// policy, which holds no text of its own, is also in small letters and without
// spaces beside its marks, so that it is the same however it is written.
func words(s string) string {
	s = strings.Join(strings.Fields(s), " ")
	if m := created.FindStringSubmatch(s); m != nil && m[7] != "" {
		return strings.ToLower(tight.ReplaceAllString(s, "$1"))
	}
	return s
}

// production names fastpath.sql's copies of production's own tables and
// index, which the migration leaves alone.
var production = map[string]bool{"tr_credit_balance": true, "tr_key_limit": true, "tr_reservation": true,
	"tr_reservation_by_expiry": true, "tr_reservation_by_idemp": true, "tr_reservation_by_authorization": true,
	"tr_reservation_open_by_expiry": true,
	"tr_entities":                   true, "tr_gateway_authorization": true, "tr_gateway_authorization_by_lease": true,
	"tr_gateway_authorization_by_zero_reap": true, "tr_gateway_authorization_by_mark": true,
	"tr_generation": true, "tr_generation_by_end": true, "tr_settle_outbox": true,
	"tr_operational_analytics_outbox": true, "tr_analytics_outbox": true}

// ownStatements are fastpath.sql's statements but production's, and what
// each creates, and its kind.
func ownStatements(t *testing.T) (statements, names, kinds []string) {
	t.Helper()
	all, err := Statements()
	if err != nil {
		t.Fatal(err)
	}
	for _, s := range all {
		kind, name, ok := object(s)
		if !ok {
			t.Fatalf("a statement that creates nothing: %q", s)
		}
		if !production[name] {
			statements, names, kinds = append(statements, words(s)), append(names, name), append(kinds, kind)
		}
	}
	return statements, names, kinds
}

// database is the stand-in database testdata/gcloud answers from.
type database struct{ dir string }

// newDatabase is a stand-in database holding the service's objects named,
// tables and indexes as fastpath.sql makes them.
func newDatabase(t *testing.T, existing ...string) database {
	t.Helper()
	d := database{t.TempDir()}
	for _, sub := range []string{"table", "index", "column", "default", "policy", "waits"} {
		if err := os.Mkdir(filepath.Join(d.dir, sub), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	statements, names, kinds := ownStatements(t)
	for _, name := range existing {
		i := slices.Index(names, name)
		if i < 0 {
			t.Fatalf("%s is none of the service's objects", name)
		}
		file, content := strings.TrimSuffix(name, "."+kinds[i]), ""
		if kinds[i] == "policy" {
			content = created.FindStringSubmatch(statements[i])[8]
		}
		d.set(t, filepath.Join(kinds[i], file), content)
	}
	return d
}

func (d database) set(t *testing.T, name, content string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(d.dir, name), []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

func (d database) remove(t *testing.T, names ...string) {
	t.Helper()
	for _, name := range names {
		if err := os.Remove(filepath.Join(d.dir, name)); err != nil && !os.IsNotExist(err) {
			t.Fatal(err)
		}
	}
}

func (d database) read(t *testing.T, name string) string {
	t.Helper()
	b, err := os.ReadFile(filepath.Join(d.dir, name))
	if os.IsNotExist(err) {
		return ""
	}
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

// events are the queries, "Q ...", and statements, "S ...", the stand-in
// was sent, in order.
func (d database) events(t *testing.T) []string {
	t.Helper()
	var out []string
	for _, e := range strings.Split(d.read(t, "events"), "\n") {
		if e != "" {
			out = append(out, e)
		}
	}
	return out
}

// applied is every statement the migration applied, in order, a failed one
// too.
func (d database) applied(t *testing.T) []string {
	t.Helper()
	var out []string
	for _, e := range d.events(t) {
		if s, ok := strings.CutPrefix(e, "S "); ok {
			out = append(out, words(s))
		}
	}
	return out
}

// readinessChecked are the indexes whose state the migration read.
func (d database) readinessChecked(t *testing.T) map[string]int {
	t.Helper()
	out := map[string]int{}
	state := regexp.MustCompile(`^Q SELECT INDEX_STATE .* index_name='(\w+)'$`)
	for _, e := range d.events(t) {
		if m := state.FindStringSubmatch(e); m != nil {
			out[m[1]]++
		}
	}
	return out
}

// migrate runs the migration against d, with testdata's gcloud and sleep
// first on the path, and reports whether it succeeded.
func migrate(t *testing.T, d database) (bool, string) {
	t.Helper()
	return migrateWithEnv(t, d)
}

func migrateWithEnv(t *testing.T, d database, extraEnv ...string) (bool, string) {
	t.Helper()
	testdata, err := filepath.Abs("testdata")
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command("bash", migration)
	cmd.Env = append([]string{"PATH=" + testdata + string(os.PathListSeparator) + os.Getenv("PATH"),
		"GCP_PROJECT_ID=project", "SPANNER_INSTANCE_ID=instance", "SPANNER_DATABASE_ID=database",
		"FAKE_SPANNER=" + d.dir}, extraEnv...)
	var out bytes.Buffer
	cmd.Stdout, cmd.Stderr = &out, &out
	err = cmd.Run()
	if err != nil && cmd.ProcessState == nil {
		t.Fatal(err)
	}
	return err == nil, out.String()
}

// TestTheMigrationAppliesTheSchema: on a database with none of the
// service's tables, the migration applies fastpath.sql's statements but
// tr_credit_balance's, each once and in its order, nothing else, and finds
// each index read-write; run again, it applies nothing and checks each index
// again.
func TestTheMigrationAppliesTheSchema(t *testing.T) {
	want, names, kinds := ownStatements(t)
	d := newDatabase(t)
	if ok, out := migrate(t, d); !ok {
		t.Fatalf("the first run failed:\n%s", out)
	}
	if got := d.applied(t); strings.Join(got, "\n") != strings.Join(want, "\n") {
		t.Fatalf("the first run applied\n%s\nand fastpath.sql has\n%s", strings.Join(got, "\n"), strings.Join(want, "\n"))
	}
	for run := 1; run <= 2; run++ {
		checked := d.readinessChecked(t)
		for i, name := range names {
			if (kinds[i] == "index") != (checked[name] == run) {
				t.Errorf("run %d: %s's state read %d times", run, name, checked[name])
			}
		}
		if run == 2 {
			break
		}
		if ok, out := migrate(t, d); !ok {
			t.Fatalf("the second run failed:\n%s", out)
		}
		if got := d.applied(t); len(got) != len(want) {
			t.Fatalf("the second run applied %d statements more", len(got)-len(want))
		}
	}
}

// TestARunStoppedPartwayIsFinished: a database with the first k of the
// service's objects, as a run stopped after k statements leaves it, gets
// exactly the rest, for every k: so each statement is behind a check of
// the very object it creates.
func TestARunStoppedPartwayIsFinished(t *testing.T) {
	want, names, _ := ownStatements(t)
	for k := range want {
		d := newDatabase(t, names[:k]...)
		if ok, out := migrate(t, d); !ok {
			t.Fatalf("with %d objects present the run failed:\n%s", k, out)
		}
		if got := d.applied(t); strings.Join(got, "\n") != strings.Join(want[k:], "\n") {
			t.Errorf("with the first %d objects present, the run applied %d statements: %q", k, len(got), got)
		}
	}
}

// TestAMigrationThatCannotReadOrWriteFails: whichever query or statement of
// a first run fails, the run stops there, sending nothing after it, rather
// than reading a failed query as an object absent or going on past a failed
// statement, and exits non-zero, so the deploy stops; run again, it applies
// the rest, each statement once in all.
func TestAMigrationThatCannotReadOrWriteFails(t *testing.T) {
	want, _, _ := ownStatements(t)
	full := newDatabase(t)
	if ok, out := migrate(t, full); !ok {
		t.Fatalf("a first run failed:\n%s", out)
	}
	counts := map[string]int{}
	for _, e := range full.events(t) {
		counts[e[:1]]++
	}
	for kind, mark := range map[string]string{"query": "Q", "statement": "S"} {
		for n := 1; n <= counts[mark]; n++ {
			d := newDatabase(t)
			d.set(t, "fail-"+kind+"-at", fmt.Sprint(n))
			if ok, out := migrate(t, d); ok {
				t.Fatalf("a run whose %s %d failed succeeded:\n%s", kind, n, out)
			}
			events := d.events(t)
			seen := 0
			for i, e := range events {
				if strings.HasPrefix(e, mark+" ") {
					seen++
				}
				if seen == n && i != len(events)-1 {
					t.Fatalf("the run went on after its failed %s %d: %q", kind, n, events[i+1:])
				}
			}
			first := d.applied(t)
			d.remove(t, "fail-"+kind+"-at", "count-query", "count-statement", "events")
			if ok, out := migrate(t, d); !ok {
				t.Fatalf("a rerun after the failed %s %d failed:\n%s", kind, n, out)
			}
			// The failed statement, if one failed, is applied again; every
			// other once.
			all := append(first, d.applied(t)...)
			if kind == "statement" {
				all = slices.Delete(all, n-1, n)
			}
			if strings.Join(all, "\n") != strings.Join(want, "\n") {
				t.Fatalf("after the failed %s %d and a rerun, the statements applied: %q", kind, n, all)
			}
		}
	}
}

// TestTheMigrationWaitsForEachIndex: each index, on a first run and on a
// rerun over every object, reported not yet read-write is read again until
// it is, and the run passes; one that never is fails the run, and nothing
// is sent after its last read.
func TestTheMigrationWaitsForEachIndex(t *testing.T) {
	_, names, kinds := ownStatements(t)
	for i, name := range names {
		if kinds[i] != "index" {
			continue
		}
		for _, existing := range [][]string{nil, names} {
			d := newDatabase(t, existing...)
			d.set(t, filepath.Join("waits", name), "3")
			if ok, out := migrate(t, d); !ok {
				t.Fatalf("%s late to read-write, with %d objects present: the run failed:\n%s", name, len(existing), out)
			}
			if got := d.readinessChecked(t)[name]; got != 4 {
				t.Fatalf("%s's state was read %d times, want 4", name, got)
			}
			d = newDatabase(t, existing...)
			d.set(t, filepath.Join("waits", name), "always")
			if ok, _ := migrate(t, d); ok {
				t.Fatalf("%s never read-write, with %d objects present: the run passed", name, len(existing))
			}
			events := d.events(t)
			if last := events[len(events)-1]; !strings.HasPrefix(last, "Q SELECT INDEX_STATE") ||
				!strings.Contains(last, "'"+name+"'") {
				t.Fatalf("%s never read-write: the run went on after it, to %q", name, last)
			}
		}
	}
}

// TestATableMadeBeforeItsColumnGainsIt: a database with every one of the
// service's objects but a column a table gained later, as production's is
// when the column is new, gets that column and nothing else; run again, it
// applies nothing.
func TestATableMadeBeforeItsColumnGainsIt(t *testing.T) {
	want, names, kinds := ownStatements(t)
	columns := 0
	for i, name := range names {
		if kinds[i] != "column" {
			continue
		}
		columns++
		missing := []int{i}
		if def := slices.Index(names, name+".default"); def >= 0 {
			missing = append(missing, def)
		}
		// A policy's column is there before it is.
		for j, s := range want {
			if table, column, _ := strings.Cut(name, "."); names[j] == table+".policy" && strings.Contains(s, "("+column+",") {
				missing = append(missing, j)
			}
		}
		var present []string
		for j, n := range names {
			if !slices.Contains(missing, j) {
				present = append(present, n)
			}
		}
		var wantApplied []string
		for _, j := range missing {
			wantApplied = append(wantApplied, want[j])
		}
		d := newDatabase(t, present...)
		if ok, out := migrate(t, d); !ok {
			t.Fatalf("with every object but %s the run failed:\n%s", name, out)
		}
		if got := d.applied(t); !slices.Equal(got, wantApplied) {
			t.Fatalf("with every object but %s the run applied %q, want %q", name, got, wantApplied)
		}
		if ok, out := migrate(t, d); !ok {
			t.Fatalf("the rerun failed:\n%s", out)
		}
		if got := d.applied(t); len(got) != len(wantApplied) {
			t.Fatalf("the rerun applied %q", got[len(wantApplied):])
		}
	}
	if columns != 8 {
		t.Fatalf("fastpath.sql gives its tables %d columns later, and the test expects tr_lease.admit_floor, "+
			"tr_lease.granted_at, tr_lease_hold.ceiling, tr_lease_drain's origin, publish_began and publish_acked, "+
			"tr_lease_staged.origins and tr_lease_record.written_at", columns)
	}
	defaults := 0
	for i, name := range names {
		if kinds[i] != "default" {
			continue
		}
		defaults++
		d := newDatabase(t, slices.Delete(slices.Clone(names), i, i+1)...)
		if ok, out := migrate(t, d); !ok {
			t.Fatalf("with every object but %s the run failed:\n%s", name, out)
		}
		if got := d.applied(t); len(got) != 1 || got[0] != want[i] {
			t.Fatalf("with every object but %s the run applied %q", name, got)
		}
		if ok, out := migrate(t, d); !ok {
			t.Fatalf("the rerun failed:\n%s", out)
		}
		if got := d.applied(t); len(got) != 1 {
			t.Fatalf("the rerun applied %q", got[1:])
		}
	}
	if defaults != 1 {
		t.Fatalf("fastpath.sql sets %d column defaults later, and the test expects tr_lease.granted_at.default", defaults)
	}
}

// TestAPolicyIsSetOnceAndNeverReplaced: a table without its row deletion policy
// is given it, one that has it is left alone however Spanner writes it, and one
// with another policy stops the run there, so that nobody finds out from the
// rows that are gone. So does a read that ends well and says nothing, which is
// not a table without one. The policy is read from the database also when the
// rest of the schema was read at once.
func TestAPolicyIsSetOnceAndNeverReplaced(t *testing.T) {
	want, names, kinds := ownStatements(t)
	at := slices.Index(kinds, "policy")
	if at < 0 || slices.Index(kinds[at+1:], "policy") >= 0 || names[at] != "tr_lease_record.policy" {
		t.Fatalf("fastpath.sql sets the policies of %v, and the test expects tr_lease_record's alone", names)
	}
	for _, env := range [][]string{nil, {"TR_BATCH_SCHEMA_CHECKS=true"}} {
		for policy, c := range map[string]struct {
			ok      bool
			applied []string
		}{
			"none": {true, want[at : at+1]},
			"":     {false, nil},
			"OLDER_THAN(written_at, INTERVAL 30 DAY)":       {true, nil},
			"older_than( written_at ,\n interval 30  day )": {true, nil},
			"OLDER_THAN(written_at, INTERVAL 3 DAY)":        {false, nil},
			"OLDER_THAN(written_at, INTERVAL 300 DAY)":      {false, nil},
			"OLDER_THAN(retire_at, INTERVAL 30 DAY)":        {false, nil},
		} {
			d := newDatabase(t, slices.Delete(slices.Clone(names), at, at+1)...)
			if policy != "none" {
				d.set(t, "policy/tr_lease_record", policy)
			}
			ok, out := migrateWithEnv(t, d, env...)
			if ok != c.ok || !slices.Equal(d.applied(t), c.applied) {
				t.Errorf("%v, the policy %q: ended well %v, applied %q, want %v and %q\n%s", env, policy, ok, d.applied(t), c.ok, c.applied, out)
			}
			events := d.events(t)
			if last := events[len(events)-1]; !c.ok && !strings.Contains(strings.ToUpper(last), "ROW_DELETION_POLICY_EXPRESSION") {
				t.Errorf("%v, the policy %q: the run went on to %q", env, policy, last)
			}
		}
	}
}

// TestBatchedSchemaChecksStillSetGrantedAtDefault: with
// TR_BATCH_SCHEMA_CHECKS=true, the batched presence snapshot answers
// column_exists for tr_lease.granted_at, while column_has_default still asks
// the database so a run stopped between ADD COLUMN granted_at and SET DEFAULT
// sets the default when started again.
func TestBatchedSchemaChecksStillSetGrantedAtDefault(t *testing.T) {
	want, names, _ := ownStatements(t)
	defIdx := slices.Index(names, "tr_lease.granted_at.default")
	if defIdx < 0 {
		t.Fatal("fastpath.sql does not set tr_lease.granted_at default")
	}

	const (
		colQuery = "Q SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE table_schema='' AND table_name='tr_lease' AND column_name='granted_at'"
		defQuery = "Q SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE table_schema='' AND table_name='tr_lease' AND column_name='granted_at' AND column_default IS NOT NULL"
	)
	checkBatchQueries := func(t *testing.T, events []string, out string) {
		t.Helper()
		if strings.Contains(out, "Schema snapshot unavailable") {
			t.Fatalf("batched schema snapshot fell back:\n%s", out)
		}
		var sawBatch, sawCol, sawDef bool
		for _, e := range events {
			if strings.HasPrefix(e, "Q SELECT c.table_name, c.column_name FROM INFORMATION_SCHEMA.COLUMNS AS c JOIN INFORMATION_SCHEMA.TABLES AS t") {
				sawBatch = true
			}
			if e == colQuery {
				sawCol = true
			}
			if e == defQuery {
				sawDef = true
			}
		}
		if !sawBatch {
			t.Fatalf("batched schema snapshot query did not run; events=%q", events)
		}
		if sawCol {
			t.Fatalf("column_exists queried tr_lease.granted_at instead of using batched snapshot")
		}
		if !sawDef {
			t.Fatalf("column_has_default did not query the database for tr_lease.granted_at default")
		}
	}

	t.Run("resumes after ADD COLUMN granted_at", func(t *testing.T) {
		d := newDatabase(t, names[:defIdx]...)
		ok, out := migrateWithEnv(t, d, "TR_BATCH_SCHEMA_CHECKS=true")
		if !ok {
			t.Fatalf("batched migration failed:\n%s", out)
		}
		checkBatchQueries(t, d.events(t), out)
		if got := d.applied(t); strings.Join(got, "\n") != strings.Join(want[defIdx:], "\n") {
			t.Fatalf("applied:\n%s\nwant:\n%s", strings.Join(got, "\n"), strings.Join(want[defIdx:], "\n"))
		}
	})

	t.Run("sets missing default on existing schema and skips on rerun", func(t *testing.T) {
		d := newDatabase(t, slices.Delete(slices.Clone(names), defIdx, defIdx+1)...)
		ok, out := migrateWithEnv(t, d, "TR_BATCH_SCHEMA_CHECKS=true")
		if !ok {
			t.Fatalf("batched migration failed:\n%s", out)
		}
		checkBatchQueries(t, d.events(t), out)
		if got := d.applied(t); len(got) != 1 || got[0] != want[defIdx] {
			t.Fatalf("applied %q, want [%q]", got, want[defIdx])
		}

		d.remove(t, "events")
		ok, out = migrateWithEnv(t, d, "TR_BATCH_SCHEMA_CHECKS=true")
		if !ok {
			t.Fatalf("batched rerun failed:\n%s", out)
		}
		checkBatchQueries(t, d.events(t), out)
		if got := d.applied(t); len(got) != 0 {
			t.Fatalf("rerun applied %q, want nothing", got)
		}
	})
}
