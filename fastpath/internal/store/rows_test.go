package store

import (
	"context"
	"fmt"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
)

// everyRow is every row a write to the lease could touch, as text: each row,
// every column of it, of every table with a workspace_id column, that is the
// lease's workspace's and, where the table has a lease_id column, the
// lease's. The tables are read from the schema, so one added later is read
// too, and a column no reader of the store returns is compared all the same.
func everyRow(ref LeaseRef) (string, error) { return rowsOf(ref, false) }

func rowsOf(ref LeaseRef, leaseOnly bool) (string, error) {
	ctx := context.Background()
	tables, err := schemaTables(ctx)
	if err != nil {
		return "", err
	}
	var b strings.Builder
	for _, t := range tables {
		if !slices.Contains(t.columns, "workspace_id") || (leaseOnly && !slices.Contains(t.columns, "lease_id")) {
			continue
		}
		stmt := spanner.Statement{SQL: "SELECT * FROM " + t.name + " WHERE workspace_id = @w",
			Params: map[string]any{"w": ref.Workspace}}
		// A ref with no lease reads the whole workspace's rows.
		if ref.LeaseID != "" && slices.Contains(t.columns, "lease_id") {
			stmt.SQL += " AND lease_id = @l"
			stmt.Params["l"] = ref.LeaseID
		}
		var rows []string
		err := single().Query(ctx, stmt).Do(func(r *spanner.Row) error {
			fields := make([]string, r.Size())
			for i, name := range r.ColumnNames() {
				var v spanner.GenericColumnValue
				if err := r.Column(i, &v); err != nil {
					return err
				}
				fields[i] = fmt.Sprintf("%s=%v", name, v.Value.AsInterface())
			}
			rows = append(rows, strings.Join(fields, " "))
			return nil
		})
		if err != nil {
			return "", fmt.Errorf("reading %s: %w", t.name, err)
		}
		slices.Sort(rows)
		fmt.Fprintf(&b, "%s %q; ", t.name, rows)
	}
	return b.String(), nil
}

// spannerNow is Spanner's time, as a strong read's timestamp.
func spannerNow(t testing.TB) time.Time {
	t.Helper()
	ts, err := spannerTime(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	return ts
}

func spannerTime(ctx context.Context) (time.Time, error) {
	ro := shared.Single() // strong: Spanner's clock, not a bound
	defer ro.Close()
	if err := ro.Query(ctx, spanner.Statement{SQL: "SELECT 1"}).Do(func(*spanner.Row) error {
		return nil
	}); err != nil {
		return time.Time{}, err
	}
	return ro.Timestamp()
}

type schemaTable struct {
	name    string
	columns []string
}

var (
	schemaOnce    sync.Once
	schemaTabs    []schemaTable
	schemaReadErr error
)

// schemaTables is the database's tables, each with its columns, read once.
func schemaTables(ctx context.Context) ([]schemaTable, error) {
	schemaOnce.Do(func() {
		schemaReadErr = single().Query(ctx, spanner.Statement{
			SQL: `SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = ''
			       ORDER BY table_name, ordinal_position`,
		}).Do(func(r *spanner.Row) error {
			var table, column string
			if err := r.Columns(&table, &column); err != nil {
				return err
			}
			if n := len(schemaTabs); n == 0 || schemaTabs[n-1].name != table {
				schemaTabs = append(schemaTabs, schemaTable{name: table})
			}
			schemaTabs[len(schemaTabs)-1].columns = append(schemaTabs[len(schemaTabs)-1].columns, column)
			return nil
		})
	})
	return schemaTabs, schemaReadErr
}
