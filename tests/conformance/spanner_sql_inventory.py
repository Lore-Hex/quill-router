"""Fail-closed source inventory and typed, executable GoogleSQL acceptance cases.

The checked-in manifest registers each SQL expression and its enclosing function.
Line numbers are diagnostic only. Dynamic bindings are explicit test scenarios;
SQL is evaluated from the current adapter, never a frozen copy of production SQL.
"""
from __future__ import annotations

import ast
import hashlib
import importlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src/trusted_router"
MANIFEST = Path(__file__).with_name("spanner_sql_manifest.json")
# Uppercase clause pairs anywhere in a string, including comments/prefixes.
SQL_START = re.compile(
    r"\b(?:SELECT\b[\s\S]*?\bFROM|INSERT\b[\s\S]*?\bINTO|"
    r"UPDATE\b[\s\S]*?\bSET|DELETE\s+FROM)\b|^\s*SELECT\s"
)
# Reviewed dialect exclusions: each of these files is a PostgreSQL adapter. Every
# statement in it is PostgreSQL, not GoogleSQL, it is exercised by its own tests
# against PostgreSQL, and it holds no Spanner call: assert_exclusions_reviewed
# checks that last part, so a Spanner statement cannot hide in an excluded file.
EXCLUSIONS = {
    "storage_postgres.py": "PostgreSQL dialect adapter",
    "token_auction/book.py": "PostgreSQL dialect adapter: the exchange database's order book",
    "token_auction/fence.py": (
        "PostgreSQL dialect adapter: the exchange database's restore fence"
    ),
    "token_auction/gateway_desk.py": (
        "PostgreSQL dialect adapter: the gateway desk's statements in the exchange database"
    ),
    "token_auction/overload.py": (
        "PostgreSQL dialect adapter: the pause rule's tables in the exchange database"
    ),
    "token_auction/usage.py": (
        "PostgreSQL dialect adapter: a settlement's token split in the exchange database"
    ),
    "token_auction/views.py": "PostgreSQL dialect adapter: read views over the exchange database",
    "token_auction/portal_views.py": "PostgreSQL dialect adapter: the provider portal's read views over the exchange database",
}
# The Spanner SDK calls that send SQL or DML and whose scopes the manifest tracks.
SPANNER_DISPATCH_METHODS = frozenset(
    {"execute_sql", "execute_update", "execute_partitioned_dml", "batch_update", "execute_batch_dml"}
)
# Every Spanner SDK call that carries SQL or DML, the partitioned and streaming
# query forms included. An excluded file may make none of them. A test compares
# this set with the methods of the installed SDK that take SQL.
SPANNER_SQL_METHODS = SPANNER_DISPATCH_METHODS | frozenset(
    {
        "execute_streaming_sql",
        "generate_query_batches",
        "partition_query",
        "process_query_batch",
        "run_partitioned_query",
    }
)


def source_paths(src: Path):
    return (path for path in sorted(src.rglob("*.py"))
            if path.relative_to(src).as_posix() not in EXCLUSIONS)


def constant_text(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(constant_text(part) for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return constant_text(node.left) + constant_text(node.right)
    return ""



def fingerprint(node: ast.AST) -> str:
    """Stable across Python 3.11–3.14's optional AST fields/dump defaults."""
    def normalize(value: Any) -> Any:
        if isinstance(value, ast.AST):
            return {
                "node": type(value).__name__,
                "fields": {name: normalize(field) for name, field in ast.iter_fields(value)
                           if field is not None and field != []},
            }
        if isinstance(value, list):
            return [normalize(item) for item in value]
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        return repr(value)  # bytes/Ellipsis constants in enclosing Python code

    encoded = json.dumps(normalize(node), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass
class SourceSQL:
    key: str
    module: str
    expression: ast.expr
    scope: ast.AST
    tree: ast.Module
    line: int

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.scope)


def discover(src: Path = SRC) -> dict[str, SourceSQL]:
    found = {}
    for path in source_paths(src):
        tree = ast.parse(path.read_text())
        module = ".".join(path.relative_to(src).with_suffix("").parts)
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        candidates: dict[int, ast.expr] = {}
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp)):
                continue
            if isinstance(parents.get(node), (ast.JoinedStr, ast.BinOp, ast.Expr)):
                continue
            if not SQL_START.search(constant_text(node)):
                continue
            candidates[node.lineno] = node
        counters: dict[str, int] = {}
        for line, node in sorted(candidates.items()):
            scope = node
            while scope in parents and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope = parents[scope]
            if isinstance(scope, ast.Module):
                scope = parents[node]  # constant assignment, not the whole module
            name = getattr(scope, "name", "constants")
            counters[name] = counters.get(name, 0) + 1
            key = f"{module}:{name}:{counters[name]}"
            found[key] = SourceSQL(key, module, node, scope, tree, line)
    assert found, "no native GoogleSQL expressions discovered"
    return found


def builders(src: Path = SRC) -> dict[str, str]:
    result = {}
    for path in source_paths(src):
        tree = ast.parse(path.read_text())
        module = ".".join(path.relative_to(src).with_suffix("").parts)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and (node.name.endswith(("_statement", "_statements", "_sql"))):
                result[f"{module}:{node.name}"] = fingerprint(node)
    return result


def sql_sinks(src: Path = SRC) -> dict[str, str]:
    """Track dispatch scopes too: new indirect SQL/batch calls cannot hide behind names."""
    result = {}
    methods = SPANNER_DISPATCH_METHODS
    for path in source_paths(src):
        tree = ast.parse(path.read_text())
        module = ".".join(path.relative_to(src).with_suffix("").parts)
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name not in methods:
                continue
            ancestors, scope = [], None
            while node in parents:
                node = parents[node]
                if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                    ancestors.append(node.name)
                    if scope is None:
                        scope = node
            key = module + ":" + ".".join(reversed(ancestors))
            result[key] = fingerprint(scope or tree)
    return result


def evaluate(source: SourceSQL, bindings: dict[str, Any]) -> str:
    module = importlib.import_module("trusted_router." + source.module)
    namespace = dict(vars(module))
    # Bindings use Python expressions only for module-owned column/SQL constants.
    for key, value in bindings.items():
        namespace[key] = eval(value[1:], namespace) if isinstance(value, str) and value.startswith("=") else value  # noqa: S307 - checked-in test scenarios
    sql = eval(compile(ast.Expression(source.expression), f"<spanner-sql-inventory:{source.module}>", "eval"), namespace)  # noqa: S307 - repository source
    assert isinstance(sql, str) and SQL_START.search(sql), source.key
    return sql


def load_manifest() -> dict[str, Any]:
    return json.loads(MANIFEST.read_text())


def assert_exclusions_reviewed(src: Path = SRC) -> None:
    """An excluded file exists, has a stated reason, and cannot reach Spanner.

    A file is left out of the inventory because all of its SQL is another
    dialect. That holds only while the file makes no Spanner call and does not
    import the Spanner SDK, so both are refused here.
    """
    for relative, reason in EXCLUSIONS.items():
        assert reason, f"Unreviewed dialect exclusion: {relative}"
        path = src / relative
        assert path.is_file(), f"stale dialect exclusion: {relative} does not exist"
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            # Any mention counts, not only a direct call: `run = handle.execute_sql`
            # followed by `run(...)`, a bare name, or the method's name as a
            # string handed to getattr would all reach Spanner unseen.
            name = ""
            if isinstance(node, ast.Attribute):
                name = node.attr
            elif isinstance(node, ast.Name):
                name = node.id
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                name = node.value
            assert name not in SPANNER_SQL_METHODS, (
                f"dialect exclusion broken: {relative} names {name} at line {node.lineno}; "
                "a file with a Spanner call must be inventoried"
            )
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                # `from google import cloud` names the package in the alias.
                modules = [base, *(f"{base}.{alias.name}" for alias in node.names if base)]
            for module in modules:
                assert module != "google.cloud" and not module.startswith("google.cloud."), (
                    f"dialect exclusion broken: {relative} imports {module} at line {node.lineno}; "
                    "a file that can reach Spanner must be inventoried"
                )


def assert_complete(src: Path = SRC) -> None:
    assert_exclusions_reviewed(src)
    actual = discover(src)
    manifest = load_manifest()
    expected = {**manifest["expressions"], **manifest["non_google_sql"]}
    assert actual.keys() == expected.keys(), (
        f"Unregistered SQL: {sorted(actual.keys() - expected.keys())}; "
        f"stale SQL registrations: {sorted(expected.keys() - actual.keys())}"
    )
    for key, source in actual.items():
        assert source.fingerprint == expected[key]["fingerprint"], f"SQL scope changed: {key}; review acceptance cases and register it"
        if key in manifest["expressions"]:
            assert expected[key]["scenarios"], f"No executable scenarios for {key}"
        else:
            assert expected[key]["reason"], f"Unreviewed dialect classification: {key}"
    assert sql_sinks(src) == manifest["sinks"], "SQL dispatch inventory changed; review indirect SQL and batch shapes"
    assert builders(src) == manifest["builders"], "SQL builder inventory changed; register and exercise its output"


def parameter_types(source: SourceSQL) -> dict[str, str]:
    """Read literal SDK type dictionaries in the closest scope first.

    The always-on binding guard compares the reviewed manifest with these maps.
    Unknown parameters require explicit review instead of silently becoming STRING.
    """
    result = {}
    for scope in (source.tree, source.scope):
        for node in ast.walk(scope):
            pairs = []
            if isinstance(node, ast.Dict):
                pairs = list(zip(node.keys, node.values, strict=True))
            elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Subscript):
                pairs = [(node.targets[0].slice, node.value)]
            for key, value in pairs:
                if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                    continue
                if isinstance(value, ast.Attribute) and value.attr in {"STRING", "INT64", "BOOL", "TIMESTAMP", "FLOAT64", "BYTES", "JSON"}:
                    result[key.value] = value.attr
                elif isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and value.func.attr == "Array":
                    result[key.value] = f"ARRAY<{value.args[0].attr}>"
    return result


def typed_parameters(types: dict[str, str]) -> tuple[dict[str, Any], dict[str, Any]]:
    from google.cloud.spanner_v1 import param_types

    values = {"STRING": "test", "INT64": 1, "BOOL": False,
              "TIMESTAMP": "2026-01-01T00:00:00Z", "FLOAT64": 1.0, "BYTES": b"acceptance"}
    overrides = {"payload": "{}", "body": "{}", "data": "{}", "body_json": "{}", "causes_json": "[]",
                 "kind": "payment", "provider": "stripe", "lifecycle_status": "pending",
                 "debit_status": "debited", "status": "done", "sut": "credits",
                 "phase": "open", "registration_kind": "BOUND", "provisional_id": None}
    params, sdk_types = {}, {}
    for name, kind in types.items():
        if kind.startswith("ARRAY<"):
            element = kind[6:-1]
            params[name] = [values[element]]
            sdk_types[name] = param_types.Array(getattr(param_types, element))
        else:
            params[name] = overrides.get(name, values[kind]) if kind == "STRING" else values[kind]
            sdk_types[name] = getattr(param_types, kind)
    return params, sdk_types
