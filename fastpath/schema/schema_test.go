package schema

import (
	"bytes"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

func TestSplitKeepsQuotesAndDropsComments(t *testing.T) {
	got, err := Split("-- a comment; not a statement\nCREATE TABLE a (s STRING(8) DEFAULT ('x;y--z'));\n" +
		"/* a block; comment */ CREATE INDEX b ON a (s); # another\n\"q;\" ;;\n")
	if err != nil {
		t.Fatal(err)
	}
	want := []string{"CREATE TABLE a (s STRING(8) DEFAULT ('x;y--z'))", "CREATE INDEX b ON a (s)", `"q;"`}
	if len(got) != len(want) {
		t.Fatalf("got %q", got)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Errorf("statement %d: got %q, want %q", i, got[i], want[i])
		}
	}
}

// TestSplitEndsALineCommentAtACarriageReturn: a statement after a comment
// that a carriage return ends is kept, as GoogleSQL's lexer keeps it.
func TestSplitEndsALineCommentAtACarriageReturn(t *testing.T) {
	got, err := Split("CREATE TABLE a (x INT64) PRIMARY KEY (x);-- one\rCREATE TABLE b (x INT64) PRIMARY KEY (x);# two\rSELECT 1")
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != 3 || got[1] != "CREATE TABLE b (x INT64) PRIMARY KEY (x)" || got[2] != "SELECT 1" {
		t.Fatalf("got %q", got)
	}
}

func TestSplitRefusesWhatItCannotClose(t *testing.T) {
	for _, sql := range []string{"SELECT 'a", "SELECT \"a\\\"", "SELECT '''a''", "SELECT 1 /* a", "SELECT `a"} {
		if _, err := Split(sql); err == nil {
			t.Errorf("%q is split", sql)
		}
	}
}

func TestStatementsAreTheFastPathsTablesAndIndexes(t *testing.T) {
	statements, err := Statements()
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for _, s := range statements {
		_, name, ok := object(s)
		if !ok {
			t.Fatalf("a statement that creates nothing: %q", s)
		}
		names = append(names, name)
	}
	want := "tr_credit_balance tr_key_limit tr_reservation tr_reservation_by_expiry tr_reservation_by_idemp " +
		"tr_reservation_by_authorization tr_gateway_authorization tr_gateway_authorization_by_lease " +
		"tr_gateway_authorization_by_zero_reap tr_gateway_authorization_by_mark tr_generation " +
		"tr_generation_by_end tr_settle_outbox tr_operational_analytics_outbox tr_analytics_outbox " +
		"tr_entities tr_lease tr_lease_by_state tr_lease_by_owner tr_lease_by_id tr_lease_by_retirement " +
		"tr_lease.admit_floor tr_lease.granted_at tr_lease.granted_at.default " +
		"tr_lease_donor tr_lease_hold " +
		"tr_lease_hold.ceiling tr_lease_handoff tr_lease_winners " +
		"tr_lease_winners_by_work tr_lease_drain tr_lease_drain.origin tr_lease_drain.publish_began " +
		"tr_lease_drain.publish_acked tr_lease_drain_by_commit tr_lease_record tr_lease_staged " +
		"tr_lease_staged.origins tr_lease_staged_by_lease tr_lease_quarantine " +
		"tr_settle_followup tr_settle_followup_by_due tr_fastpath_workspace tr_fastpath_member tr_fastpath_edge_decide " +
		"tr_fastpath_workspace_hold tr_fastpath_kill"
	if got := strings.Join(names, " "); got != want {
		t.Fatalf("fastpath.sql creates %s", got)
	}
}

// TestCreditBalanceIsProductions holds fastpath.sql's tr_credit_balance to the
// table production creates (scripts/deploy/migrate_typed_counters.sh), up to
// whitespace, and to every column the script adds to it since.
func TestCreditBalanceIsProductions(t *testing.T) {
	script, err := os.ReadFile(filepath.Join("..", "..", "scripts", "deploy", "migrate_typed_counters.sh"))
	if err != nil {
		t.Fatal(err)
	}
	created := regexp.MustCompile(`(?s)apply_ddl "(CREATE TABLE tr_credit_balance \(.*?\) PRIMARY KEY \(workspace_id, shard\))"`).
		FindAllSubmatch(script, -1)
	if len(created) != 1 {
		t.Fatalf("the script creates tr_credit_balance %d times", len(created))
	}
	statements, err := Statements()
	if err != nil {
		t.Fatal(err)
	}
	var ours string
	for _, s := range statements {
		if strings.HasPrefix(s, "CREATE TABLE tr_credit_balance ") {
			ours = s
		}
	}
	spaces := regexp.MustCompile(`\s+`)
	theirs := spaces.ReplaceAllString(string(created[0][1]), " ")
	if got := spaces.ReplaceAllString(ours, " "); got != theirs {
		t.Fatalf("fastpath.sql's tr_credit_balance:\n%s\nproduction's:\n%s", got, theirs)
	}
	added := regexp.MustCompile(`(?m)^ensure_column tr_credit_balance (\w+) `).FindAllSubmatch(script, -1)
	if len(added) == 0 {
		t.Fatal("the script adds no column to tr_credit_balance: the pattern no longer matches it")
	}
	for _, m := range added {
		if !regexp.MustCompile(`\b` + string(m[1]) + ` `).MatchString(ours) {
			t.Errorf("production adds %s to tr_credit_balance, and fastpath.sql lacks it", m[1])
		}
	}
}

// TestReservationIsProductions holds fastpath.sql's tr_reservation and its
// index by expiry to production's (scripts/deploy/migrate_typed_counters.sh),
// up to whitespace, and to every column the script adds to the table since.
func TestReservationIsProductions(t *testing.T) {
	const table, index, applied = "CREATE TABLE tr_reservation ", "CREATE INDEX tr_reservation_by_expiry ", `apply_ddl "`
	script, err := os.ReadFile(filepath.Join("..", "..", "scripts", "deploy", "migrate_typed_counters.sh"))
	if err != nil {
		t.Fatal(err)
	}
	theirs := map[string][][]byte{
		table: regexp.MustCompile(`(?s)` + applied + `(` + regexp.QuoteMeta(table) + `\(.*?\) PRIMARY KEY \(reservation_id\))"`).
			FindSubmatch(script),
		index: regexp.MustCompile(applied + `(` + regexp.QuoteMeta(index) + `ON tr_reservation \(settled, expires_at\))"`).
			FindSubmatch(script),
	}
	statements, err := Statements()
	if err != nil {
		t.Fatal(err)
	}
	ours := map[string]string{}
	for _, s := range statements {
		for name := range theirs {
			if strings.HasPrefix(s, name) {
				ours[name] = s
			}
		}
	}
	spaces := regexp.MustCompile(`\s+`)
	for name, m := range theirs {
		if m == nil {
			t.Fatalf("the script no longer matches %q", name)
		}
		if got, want := spaces.ReplaceAllString(ours[name], " "), spaces.ReplaceAllString(string(m[1]), " "); got != want {
			t.Fatalf("fastpath.sql's %s:\n%s\nproduction's:\n%s", name, got, want)
		}
	}
	added := regexp.MustCompile(`(?m)^ensure_column tr_reservation (\w+) `).FindAllSubmatch(script, -1)
	if len(added) == 0 {
		t.Fatal("the script adds no column to tr_reservation: the pattern no longer matches it")
	}
	for _, m := range added {
		if !regexp.MustCompile(`\b` + string(m[1]) + ` `).MatchString(ours[table]) {
			t.Errorf("production adds %s to tr_reservation, and fastpath.sql lacks it", m[1])
		}
	}
}

// TestKeyLimitIsProductions holds fastpath.sql's tr_key_limit to the table
// production creates (scripts/deploy/migrate_typed_counters.sh), up to
// whitespace, and to every column the script adds to it since (docs/design/
// fast-admission-e2-key-windows.md section 4.3).
func TestKeyLimitIsProductions(t *testing.T) {
	script := deployScript(t, "migrate_typed_counters.sh")
	made := regexp.MustCompile(`(?s)"(CREATE TABLE tr_key_limit \(.*?\) PRIMARY KEY \(key_hash, shard\))"`).
		FindAllSubmatch(script, -1)
	if len(made) != 1 {
		t.Fatalf("the script makes tr_key_limit %d times", len(made))
	}
	ours := ourStatement(t, "CREATE TABLE tr_key_limit ")
	if want := words(string(made[0][1])); ours != want {
		t.Fatalf("fastpath.sql's tr_key_limit:\n%s\nproduction's:\n%s", ours, want)
	}
	added := regexp.MustCompile(`(?m)^ensure_column tr_key_limit (\w+) `).FindAllSubmatch(script, -1)
	if len(added) < 9 {
		t.Fatalf("the script adds %d columns to tr_key_limit: the pattern no longer matches them", len(added))
	}
	for _, m := range added {
		if !regexp.MustCompile(`\b` + string(m[1]) + ` `).MatchString(ours) {
			t.Errorf("production adds %s to tr_key_limit, and fastpath.sql lacks it", m[1])
		}
	}
}

// deployScript is a script of scripts/deploy, production's migrations.
func deployScript(t *testing.T, name string) []byte {
	t.Helper()
	b, err := os.ReadFile(filepath.Join("..", "..", "scripts", "deploy", name))
	if err != nil {
		t.Fatal(err)
	}
	return b
}

// ourStatement is fastpath.sql's statement that begins with prefix, its
// whitespace made single spaces.
func ourStatement(t *testing.T, prefix string) string {
	t.Helper()
	statements, err := Statements()
	if err != nil {
		t.Fatal(err)
	}
	var found []string
	for _, s := range statements {
		if w := words(s); strings.HasPrefix(w, prefix) {
			found = append(found, w)
		}
	}
	if len(found) != 1 {
		t.Fatalf("fastpath.sql has %d statements beginning %q", len(found), prefix)
	}
	return found[0]
}

// TestReservationIndexesAreProductions holds fastpath.sql's
// tr_reservation_by_idemp, the unique index that arbitrates a retried
// authorization, and tr_reservation_by_authorization, by which an
// authorization's reservation is read back, to the indexes production makes
// (scripts/deploy/migrate_typed_counters.sh), up to whitespace.
func TestReservationIndexesAreProductions(t *testing.T) {
	script := deployScript(t, "migrate_typed_counters.sh")
	for index, ours := range map[string]string{
		"tr_reservation_by_idemp":         "CREATE UNIQUE NULL_FILTERED INDEX tr_reservation_by_idemp ",
		"tr_reservation_by_authorization": "CREATE NULL_FILTERED INDEX tr_reservation_by_authorization ",
	} {
		made := regexp.MustCompile(`(?s)"(CREATE [A-Z_ ]*INDEX `+index+`\s.*?)"`).FindAllSubmatch(script, -1)
		if len(made) != 1 {
			t.Fatalf("the script makes %s %d times", index, len(made))
		}
		want := words(string(made[0][1]))
		if got := ourStatement(t, ours); got != want {
			t.Errorf("fastpath.sql's %s:\n%s\nproduction's:\n%s", index, got, want)
		}
	}
}

// TestGatewayAuthorizationIndexesAreProductions holds fastpath.sql's index of
// the leased rows by lease and settled, its index of the zero reaps and its
// index of the marked rows to the indexes production makes
// (scripts/deploy/migrate_spend_lease.sh), up to whitespace: the auditor's
// retirement check seeks the first, and a seek of an index the emulator has
// and production lacks would pass every test. The script waits until each
// can be read, made in this run or an earlier one.
func TestGatewayAuthorizationIndexesAreProductions(t *testing.T) {
	script := deployScript(t, "migrate_spend_lease.sh")
	for _, index := range []string{"tr_gateway_authorization_by_lease", "tr_gateway_authorization_by_zero_reap",
		"tr_gateway_authorization_by_mark"} {
		made := regexp.MustCompile(`(?s)"(CREATE [A-Z_ ]*INDEX `+index+`\s.*?)"`).FindAllSubmatch(script, -1)
		if len(made) != 1 {
			t.Fatalf("the script makes %s %d times", index, len(made))
		}
		want := words(string(made[0][1]))
		if got := ourStatement(t, "CREATE NULL_FILTERED INDEX "+index+" "); got != want {
			t.Errorf("fastpath.sql's %s:\n%s\nproduction's:\n%s", index, got, want)
		}
		if wait := []byte("\nfi\nwait_index_read_write " + index + "\n"); bytes.Count(script, wait) != 1 {
			t.Errorf("the script does not wait once for %s, after making it or finding it", index)
		}
	}
}

// TestGatewayAuthorizationIsProductions holds fastpath.sql's
// tr_gateway_authorization to the table production has: the table
// scripts/deploy/migrate_request_retention.sh makes, up to whitespace, with
// each column scripts/deploy/migrate_spend_lease.sh has added to it since
// appended, in that script's order and with its type; and no other script
// of scripts/deploy adds a column to it.
func TestGatewayAuthorizationIsProductions(t *testing.T) {
	const adder = "migrate_spend_lease.sh"
	made := regexp.MustCompile(`(?s)"(CREATE TABLE tr_gateway_authorization \(.*?)\s*(\) PRIMARY KEY \(authorization_id\))"`).
		FindAllSubmatch(deployScript(t, "migrate_request_retention.sh"), -1)
	if len(made) != 1 {
		t.Fatalf("the script makes tr_gateway_authorization %d times", len(made))
	}
	added := regexp.MustCompile(`(?m)^ensure_column tr_gateway_authorization (\w+) \\\n\s*"([^"\n]+)"$`).
		FindAllSubmatch(deployScript(t, adder), -1)
	if len(added) == 0 {
		t.Fatal("the script adds no column to tr_gateway_authorization: the pattern no longer matches it")
	}
	want := words(string(made[0][1]))
	for _, m := range added {
		want += ", " + string(m[1]) + " " + words(string(m[2]))
	}
	want += " " + words(string(made[0][2]))
	if got := ourStatement(t, "CREATE TABLE tr_gateway_authorization "); got != want {
		t.Fatalf("fastpath.sql's tr_gateway_authorization:\n%s\nproduction's:\n%s", got, want)
	}
	// Every line of any script that adds a column to the table is one of
	// those read above, so a column added another way, or by another
	// script, is not missed.
	scripts, err := filepath.Glob(filepath.Join("..", "..", "scripts", "deploy", "*.sh"))
	if err != nil || len(scripts) == 0 {
		t.Fatalf("the scripts: %v %v", scripts, err)
	}
	adds := regexp.MustCompile(`(?im)^.*(ensure_column|add\s+column).*\btr_gateway_authorization\b.*$|` +
		`^.*\btr_gateway_authorization\b.*(ensure_column|add\s+column).*$`)
	for _, path := range scripts {
		found := adds.FindAll(deployScript(t, filepath.Base(path)), -1)
		if filepath.Base(path) == adder && len(found) == len(added) {
			continue
		}
		if len(found) > 0 {
			t.Errorf("%s adds a column to tr_gateway_authorization the test does not read: %q", path, found)
		}
	}
}

// TestGenerationIsProductions holds fastpath.sql's tr_generation and its index
// by end to what scripts/deploy/migrate_generation_records.sh makes (without
// the row deletion policy), up to whitespace, checks that every column the
// script adds to tr_generation is in fastpath.sql's table, checks no other
// deploy script adds a column to it, and checks the script waits until the
// index is read-write.
func TestGenerationIsProductions(t *testing.T) {
	const scriptName = "migrate_generation_records.sh"
	script := deployScript(t, scriptName)
	made := regexp.MustCompile(`(?s)"(CREATE TABLE tr_generation \(.*?\) PRIMARY KEY \(generation_id\)),\s*ROW DELETION POLICY`).
		FindAllSubmatch(script, -1)
	if len(made) != 1 {
		t.Fatalf("the script makes tr_generation %d times", len(made))
	}
	want := words(string(made[0][1]))
	ours := ourStatement(t, "CREATE TABLE tr_generation ")
	if ours != want {
		t.Fatalf("fastpath.sql's tr_generation:\n%s\nproduction's:\n%s", ours, want)
	}
	added := regexp.MustCompile(`(?m)"ALTER TABLE tr_generation ADD COLUMN (\w+) ([^"\n]+)"`).
		FindAllSubmatch(script, -1)
	if len(added) == 0 {
		t.Fatal("the script adds no column to tr_generation: the pattern no longer matches it")
	}
	for _, m := range added {
		col := string(m[1]) + " " + words(string(m[2]))
		if !strings.Contains(ours, col) {
			t.Errorf("production adds %q to tr_generation, and fastpath.sql lacks it", col)
		}
	}
	scripts, err := filepath.Glob(filepath.Join("..", "..", "scripts", "deploy", "*.sh"))
	if err != nil || len(scripts) == 0 {
		t.Fatalf("the scripts: %v %v", scripts, err)
	}
	adds := regexp.MustCompile(`(?im)^.*(ensure_column|add\s+column).*\btr_generation\b.*$|` +
		`^.*\btr_generation\b.*(ensure_column|add\s+column).*$`)
	for _, path := range scripts {
		found := adds.FindAll(deployScript(t, filepath.Base(path)), -1)
		if filepath.Base(path) == scriptName && len(found) == len(added) {
			continue
		}
		if len(found) > 0 {
			t.Errorf("%s adds a column to tr_generation the test does not read: %q", path, found)
		}
	}
	madeIndex := regexp.MustCompile(`(?s)"(CREATE INDEX tr_generation_by_end\s.*?)"`).
		FindAllSubmatch(script, -1)
	if len(madeIndex) != 1 {
		t.Fatalf("the script makes tr_generation_by_end %d times", len(madeIndex))
	}
	wantIndex := words(string(madeIndex[0][1]))
	if got := ourStatement(t, "CREATE INDEX tr_generation_by_end "); got != wantIndex {
		t.Errorf("fastpath.sql's tr_generation_by_end:\n%s\nproduction's:\n%s", got, wantIndex)
	}
	if wait := []byte("\n  wait_index_read_write tr_generation_by_end\n"); bytes.Count(script, wait) != 1 {
		t.Errorf("the script does not wait once for tr_generation_by_end, after making it or finding it")
	}
}

// TestOutboxesAreProductions holds fastpath.sql's three outboxes to the tables
// their scripts make (without the two analytics ones' row deletion policies),
// up to whitespace, and checks that no deploy script adds a column to the
// analytics ones, which the settle writer inserts into.
func TestOutboxesAreProductions(t *testing.T) {
	scripts, err := filepath.Glob(filepath.Join("..", "..", "scripts", "deploy", "*.sh"))
	if err != nil || len(scripts) == 0 {
		t.Fatalf("the scripts: %v %v", scripts, err)
	}
	for table, script := range map[string]string{
		"tr_settle_outbox":                "migrate_typed_counters.sh",
		"tr_operational_analytics_outbox": "migrate_operational_analytics_outbox.sh",
		"tr_analytics_outbox":             "migrate_analytics_outbox.sh",
	} {
		made := regexp.MustCompile(`(?s)"(CREATE TABLE `+table+` \(.*?\) PRIMARY KEY \([^)]*\))("|,\s*ROW DELETION POLICY)`).
			FindAllSubmatch(deployScript(t, script), -1)
		if len(made) != 1 {
			t.Fatalf("%s makes %s %d times", script, table, len(made))
		}
		if got, want := ourStatement(t, "CREATE TABLE "+table+" "), words(string(made[0][1])); got != want {
			t.Errorf("fastpath.sql's %s:\n%s\nproduction's:\n%s", table, got, want)
		}
		if table == "tr_settle_outbox" {
			continue
		}
		adds := regexp.MustCompile(`(?im)^.*(ensure_column|add\s+column).*\b` + table + `\b.*$|` +
			`^.*\b` + table + `\b.*(ensure_column|add\s+column).*$`)
		for _, path := range scripts {
			if found := adds.FindAll(deployScript(t, filepath.Base(path)), -1); len(found) > 0 {
				t.Errorf("%s adds a column to %s the test does not read: %q", path, table, found)
			}
		}
	}
}
