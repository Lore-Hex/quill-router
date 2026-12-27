package frontdoor

import (
	"go/ast"
	"go/parser"
	"go/token"
	"maps"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
)

// TestHeartbeatStatusesMatchesReturnedLiterals verifies that HeartbeatStatuses
// names every Status returned in a HeartbeatAnswer anywhere in package
// frontdoor, and no others. Using go/ast makes the check independent of line
// wrapping and formatting.
func TestHeartbeatStatusesMatchesReturnedLiterals(t *testing.T) {
	fset := token.NewFileSet()
	entries, err := os.ReadDir(".")
	if err != nil {
		t.Fatal(err)
	}
	statusValues := map[string]Status{}
	returned := map[Status]bool{}

	var files []*ast.File
	for _, entry := range entries {
		name := entry.Name()
		if entry.IsDir() || !strings.HasSuffix(name, ".go") || strings.HasSuffix(name, "_test.go") {
			continue
		}
		file, err := parser.ParseFile(fset, filepath.Clean(name), nil, 0)
		if err != nil {
			t.Fatalf("parse %s: %v", name, err)
		}
		files = append(files, file)
		for _, decl := range file.Decls {
			gd, ok := decl.(*ast.GenDecl)
			if !ok || gd.Tok != token.CONST {
				continue
			}
			for _, spec := range gd.Specs {
				vs, ok := spec.(*ast.ValueSpec)
				if !ok {
					continue
				}
				id, ok := vs.Type.(*ast.Ident)
				if !ok || id.Name != "Status" {
					continue
				}
				for i, ident := range vs.Names {
					lit, ok := vs.Values[i].(*ast.BasicLit)
					if !ok || lit.Kind != token.STRING {
						t.Fatalf("unexpected Status constant %s value %T", ident.Name, vs.Values[i])
					}
					val, err := strconv.Unquote(lit.Value)
					if err != nil {
						t.Fatal(err)
					}
					statusValues[ident.Name] = Status(val)
				}
			}
		}
	}

	for _, file := range files {
		ast.Inspect(file, func(n ast.Node) bool {
			cl, ok := n.(*ast.CompositeLit)
			if !ok {
				return true
			}
			id, ok := cl.Type.(*ast.Ident)
			if !ok || id.Name != "HeartbeatAnswer" {
				return true
			}
			for _, elt := range cl.Elts {
				kv, ok := elt.(*ast.KeyValueExpr)
				if !ok {
					continue
				}
				key, ok := kv.Key.(*ast.Ident)
				if !ok || key.Name != "Status" {
					continue
				}
				valIdent, ok := kv.Value.(*ast.Ident)
				if !ok {
					t.Errorf("non-identifier HeartbeatAnswer.Status at %s", fset.Position(kv.Pos()))
					continue
				}
				st, ok := statusValues[valIdent.Name]
				if !ok {
					t.Errorf("unknown Status constant %q at %s", valIdent.Name, fset.Position(kv.Pos()))
					continue
				}
				returned[st] = true
			}
			return true
		})
	}

	listed := map[Status]bool{}
	for _, st := range HeartbeatStatuses {
		if listed[st] {
			t.Fatalf("duplicate status %q in HeartbeatStatuses", st)
		}
		listed[st] = true
	}
	if !maps.Equal(listed, returned) {
		t.Fatalf("HeartbeatStatuses = %v, returned in frontdoor = %v", listed, returned)
	}
}
