"""Tests for scripts/fastpath/settle_winners.py."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from scripts.fastpath import settle_winners

_UNSET = object()
DAY_START = "2026-12-23T00:00:00Z"
DAY_END = "2026-12-24T00:00:00Z"
DEFAULT_THROUGH = "2026-12-24T00:15:00Z"


def _ts_ns(raw: str) -> int:
    ns = settle_winners.parse_ts_ns(raw)
    assert ns is not None, raw
    return ns


def _eval_spanner_sql(
    sql: str,
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    now: str = "2026-12-24T01:00:00Z",
    max_response_bytes: int = 10 * 1024 * 1024,
) -> dict[str, Any]:
    """Evaluate an allowed SELECT over fake Spanner tables, enforcing the real
    WHERE columns, index hints, batch limits, and response ceiling, and omitting
    trailing NULLs as gcloud does."""

    def split_top(text: str, sep: str) -> list[str]:
        parts: list[str] = []
        depth = 0
        in_str = False
        start = 0
        i = 0
        n = len(text)
        sep_len = len(sep)
        while i < n:
            ch = text[i]
            if in_str:
                if ch == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    in_str = False
                i += 1
                continue
            if ch == "'":
                in_str = True
                i += 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif depth == 0 and text[i : i + sep_len].upper() == sep.upper():
                if sep.isalpha():
                    before_ok = i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")
                    after_ok = i + sep_len == n or not (
                        text[i + sep_len].isalnum() or text[i + sep_len] == "_"
                    )
                    if not (before_ok and after_ok):
                        i += 1
                        continue
                parts.append(text[start:i].strip())
                i += sep_len
                start = i
                continue
            i += 1
        parts.append(text[start:].strip())
        return parts

    def find_top_kw(text: str, kw: str, *, last: bool = False) -> int:
        depth = 0
        in_str = False
        i = 0
        n = len(text)
        klen = len(kw)
        found = -1
        while i < n:
            ch = text[i]
            if in_str:
                if ch == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    in_str = False
                i += 1
                continue
            if ch == "'":
                in_str = True
                i += 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif depth == 0 and text[i : i + klen].upper() == kw.upper():
                before_ok = i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")
                after_ok = i + klen == n or not (text[i + klen].isalnum() or text[i + klen] == "_")
                if before_ok and after_ok:
                    found = i
                    if not last:
                        return found
            i += 1
        return found

    def find_top_cmp(text: str) -> tuple[int, str] | None:
        depth = 0
        in_str = False
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if in_str:
                if ch == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    in_str = False
                i += 1
                continue
            if ch == "'":
                in_str = True
                i += 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif depth == 0:
                two = text[i : i + 2]
                if two in ("!=", ">=", "<="):
                    return i, two
                if ch in ("=", ">", "<"):
                    return i, ch
            i += 1
        return None

    def matching_paren(text: str, open_idx: int) -> int:
        depth = 0
        in_str = False
        i = open_idx
        n = len(text)
        while i < n:
            ch = text[i]
            if in_str:
                if ch == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    in_str = False
                i += 1
                continue
            if ch == "'":
                in_str = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return i
            i += 1
        raise AssertionError(f"unmatched paren in SQL: {text}")

    def strip_parens(expr: str) -> str:
        s = expr.strip()
        while s.startswith("(") and matching_paren(s, 0) == len(s) - 1:
            s = s[1:-1].strip()
        return s

    def sql_and(a: Any, b: Any) -> Any:
        if a is False or b is False:
            return False
        if a is None or b is None:
            return None
        return bool(a) and bool(b)

    def sql_or(a: Any, b: Any) -> Any:
        if a is True or b is True:
            return True
        if a is None or b is None:
            return None
        return bool(a) or bool(b)

    def compare_vals(left: Any, right: Any, op: str) -> Any:
        if left is None or right is None:
            return None
        if isinstance(left, tuple) and len(left) == 2 and left[0] == "_ts":
            left_v: Any = left[1]
            right_v: Any = right[1] if isinstance(right, tuple) and right[0] == "_ts" else _ts_ns(str(right))
        elif isinstance(right, tuple) and len(right) == 2 and right[0] == "_ts":
            left_v = _ts_ns(str(left))
            right_v = right[1]
        else:
            left_v, right_v = left, right
        if op == "!=":
            return left_v != right_v
        if op == ">=":
            return left_v >= right_v
        if op == "<=":
            return left_v <= right_v
        if op == ">":
            return left_v > right_v
        if op == "<":
            return left_v < right_v
        return left_v == right_v

    def compile_expr(expr: str) -> Callable[[Mapping[str, Any]], Any]:
        s = strip_parens(expr)
        or_parts = split_top(s, "OR")
        if len(or_parts) > 1:
            sub_fns = [compile_expr(part) for part in or_parts]

            def _eval_or(row: Mapping[str, Any]) -> Any:
                acc: Any = False
                for fn in sub_fns:
                    acc = sql_or(acc, fn(row))
                    if acc is True:
                        return True
                return acc

            return _eval_or
        and_parts = split_top(s, "AND")
        if len(and_parts) > 1:
            sub_fns = [compile_expr(part) for part in and_parts]

            def _eval_and(row: Mapping[str, Any]) -> Any:
                acc: Any = True
                for fn in sub_fns:
                    acc = sql_and(acc, fn(row))
                    if acc is False:
                        return False
                return acc

            return _eval_and
        is_idx = find_top_kw(s, "IS", last=True)
        if is_idx != -1:
            tail = " ".join(s[is_idx:].upper().split())
            inner_fn = compile_expr(s[:is_idx])
            if tail == "IS NULL":
                return lambda row: inner_fn(row) is None
            if tail == "IS NOT NULL":
                return lambda row: inner_fn(row) is not None
        in_idx = find_top_kw(s, "IN")
        if in_idx != -1:
            lhs_fn = compile_expr(s[:in_idx])
            rhs = s[in_idx + 2 :].strip()
            assert rhs.startswith("(") and matching_paren(rhs, 0) == len(rhs) - 1, s
            item_fns = [compile_expr(part) for part in split_top(rhs[1:-1], ",")]
            # Precompute constant set when items do not depend on row columns.
            try:
                const_items: frozenset[Any] | None = frozenset(fn({}) for fn in item_fns)
            except KeyError:
                const_items = None

            def _eval_in(row: Mapping[str, Any]) -> Any:
                lhs = lhs_fn(row)
                if lhs is None:
                    return None
                if const_items is not None:
                    return lhs in const_items
                return lhs in [fn(row) for fn in item_fns]

            return _eval_in
        cmp_found = find_top_cmp(s)
        if cmp_found is not None:
            idx, op = cmp_found
            left_fn = compile_expr(s[:idx])
            right_fn = compile_expr(s[idx + len(op) :])
            return lambda row: compare_vals(left_fn(row), right_fn(row), op)
        ts_match = re.fullmatch(r"TIMESTAMP\s+'([^']+)'", s, flags=re.I)
        if ts_match:
            ts_val = ("_ts", _ts_ns(ts_match.group(1)))
            return lambda _row: ts_val
        upper = s.upper()
        if upper == "NULL":
            return lambda _row: None
        if upper == "TRUE":
            return lambda _row: True
        if upper == "FALSE":
            return lambda _row: False
        if re.fullmatch(r"-?[0-9]+", s):
            int_val = int(s)
            return lambda _row: int_val
        if len(s) >= 3 and s[:2] == "b'" and s[-1] == "'":
            bytes_val = s[2:-1].encode()
            assert not set(s[2:-1]) & {"'", "\\"}, s
            return lambda _row: bytes_val
        if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
            str_val = s[1:-1].replace("''", "'")
            return lambda _row: str_val
        fn_match = re.match(r"^([A-Za-z_][A-Za-z0-9_.]*)\s*\(", s)
        if fn_match and matching_paren(s, fn_match.end() - 1) == len(s) - 1:
            fname = fn_match.group(1).upper()
            inner = s[fn_match.end() : -1].strip()
            if fname == "CURRENT_TIMESTAMP":
                assert inner == "", s
                return lambda _row: now
            if fname == "SAFE_CAST":
                as_idx = find_top_kw(inner, "AS", last=True)
                assert as_idx != -1, s
                target_type = inner[as_idx + 2 :].strip().upper()
                assert target_type == "INT64", s
                arg_fn = compile_expr(inner[:as_idx])

                def _eval_safe_cast(row: Mapping[str, Any]) -> Any:
                    val = arg_fn(row)
                    if isinstance(val, str) and re.fullmatch(r"-?(?:0|[1-9][0-9]*)", val):
                        num = int(val)
                        return num if -(1 << 63) <= num < (1 << 63) else None
                    return None

                return _eval_safe_cast
            arg_fns = [compile_expr(arg) for arg in split_top(inner, ",")]
            if fname == "BYTE_LENGTH":
                assert len(arg_fns) == 1, s

                def _eval_byte_len(row: Mapping[str, Any]) -> Any:
                    val = arg_fns[0](row)
                    if val is None:
                        return None
                    if isinstance(val, bytes):
                        return len(val)
                    if isinstance(val, str):
                        return len(val.encode("utf-8"))
                    raise AssertionError(
                        f"BYTE_LENGTH expects BYTES or STRING, got {type(val).__name__}"
                    )

                return _eval_byte_len
            if fname == "IF":
                assert len(arg_fns) == 3, s
                return lambda row: arg_fns[1](row) if arg_fns[0](row) is True else arg_fns[2](row)
            if fname == "COALESCE":

                def _eval_coalesce(row: Mapping[str, Any]) -> Any:
                    for fn in arg_fns:
                        val = fn(row)
                        if val is not None:
                            return val
                    return None

                return _eval_coalesce
            if fname == "SAFE_CONVERT_BYTES_TO_STRING":
                assert len(arg_fns) == 1, s

                def _eval_b2s(row: Mapping[str, Any]) -> Any:
                    val = arg_fns[0](row)
                    if val is None:
                        return None
                    assert isinstance(val, bytes), f"expected BYTES column for {s}, got {type(val).__name__}"
                    return val.decode("utf-8", errors="replace")

                return _eval_b2s
            if fname == "SAFE.PARSE_JSON":
                assert len(arg_fns) == 1, s

                def _eval_parse_json(row: Mapping[str, Any]) -> Any:
                    val = arg_fns[0](row)
                    if val is None:
                        return None
                    assert isinstance(val, str), f"expected STRING for SAFE.PARSE_JSON, got {type(val).__name__}"
                    try:
                        return ("_json", json.loads(val))
                    except ValueError:
                        return None

                return _eval_parse_json
            if fname == "JSON_VALUE":
                assert len(arg_fns) == 2, s

                def _eval_json_value(row: Mapping[str, Any]) -> Any:
                    src = arg_fns[0](row)
                    path = arg_fns[1](row)
                    if src is None or path is None:
                        return None
                    assert isinstance(path, str) and path.startswith("$."), path
                    key = path[2:]
                    if isinstance(src, tuple) and len(src) == 2 and src[0] == "_json":
                        doc = src[1]
                    else:
                        assert isinstance(src, str), f"expected STRING/JSON for JSON_VALUE, got {type(src).__name__}"
                        try:
                            doc = json.loads(src)
                        except ValueError:
                            return None
                    if not isinstance(doc, dict) or key not in doc:
                        return None
                    val = doc[key]
                    if val is None or isinstance(val, (dict, list)):
                        return None
                    if isinstance(val, bool):
                        return "true" if val else "false"
                    return str(val)

                return _eval_json_value
            if fname == "JSON_QUERY":
                assert len(arg_fns) == 2, s

                def _eval_json_query(row: Mapping[str, Any]) -> Any:
                    src = arg_fns[0](row)
                    path = arg_fns[1](row)
                    if src is None or path is None:
                        return None
                    assert isinstance(path, str) and path.startswith("$."), path
                    key = path[2:]
                    if isinstance(src, tuple) and len(src) == 2 and src[0] == "_json":
                        doc = src[1]
                        if not isinstance(doc, dict) or key not in doc:
                            return None
                        return ("_json", doc[key])
                    assert isinstance(src, str), f"expected STRING/JSON for JSON_QUERY, got {type(src).__name__}"
                    try:
                        doc = json.loads(src)
                    except ValueError:
                        return None
                    if not isinstance(doc, dict) or key not in doc:
                        return None
                    return json.dumps(doc[key], separators=(",", ":"))

                return _eval_json_query
            if fname == "JSON_TYPE":
                assert len(arg_fns) == 1, s

                def _eval_json_type(row: Mapping[str, Any]) -> Any:
                    val = arg_fns[0](row)
                    if val is None:
                        return None
                    assert isinstance(val, tuple) and len(val) == 2 and val[0] == "_json", val
                    inner_v = val[1]
                    if inner_v is None:
                        return "null"
                    if isinstance(inner_v, bool):
                        return "boolean"
                    if isinstance(inner_v, (int, float)):
                        return "number"
                    if isinstance(inner_v, str):
                        return "string"
                    if isinstance(inner_v, list):
                        return "array"
                    if isinstance(inner_v, dict):
                        return "object"
                    raise AssertionError(f"unexpected JSON value: {inner_v!r}")

                return _eval_json_type
            if fname == "JSON_REMOVE":
                assert len(arg_fns) >= 2, s

                def _eval_json_remove(row: Mapping[str, Any]) -> Any:
                    val = arg_fns[0](row)
                    if val is None:
                        return None
                    assert isinstance(val, tuple) and len(val) == 2 and val[0] == "_json", val
                    if not isinstance(val[1], dict):
                        return val
                    copied = dict(val[1])
                    for path_fn in arg_fns[1:]:
                        p = path_fn(row)
                        assert isinstance(p, str) and p.startswith("$."), p
                        copied.pop(p[2:], None)
                    return ("_json", copied)

                return _eval_json_remove
            if fname == "TO_JSON_STRING":
                assert len(arg_fns) == 1, s

                def _eval_to_json_string(row: Mapping[str, Any]) -> Any:
                    val = arg_fns[0](row)
                    if val is None:
                        return None
                    assert isinstance(val, tuple) and len(val) == 2 and val[0] == "_json", val
                    return json.dumps(val[1], separators=(",", ":"), sort_keys=True)

                return _eval_to_json_string
            raise AssertionError(f"unsupported SQL function {fname} in {s}")
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", s):
            col_name = s

            def _eval_col(row: Mapping[str, Any]) -> Any:
                if col_name not in row:
                    raise KeyError(f"column {col_name!r} not available in row {sorted(row)}")
                return row[col_name]

            return _eval_col
        raise AssertionError(f"unsupported SQL expression: {s}")

    def parse_clauses(clause: str) -> tuple[str | None, list[str], int | None]:
        rest = clause.strip()
        where_expr: str | None = None
        order_cols: list[str] = []
        limit_val: int | None = None

        lim_idx = find_top_kw(rest, "LIMIT", last=True)
        if lim_idx != -1:
            lim_str = rest[lim_idx + 5 :].strip()
            assert re.fullmatch(r"[1-9][0-9]*", lim_str), f"bad LIMIT: {clause}"
            limit_val = int(lim_str)
            rest = rest[:lim_idx].strip()

        ord_idx = find_top_kw(rest, "ORDER", last=True)
        if ord_idx != -1:
            after_ord = rest[ord_idx + 5 :].strip()
            assert after_ord[:2].upper() == "BY", f"bad ORDER BY: {clause}"
            order_cols = [c.strip() for c in split_top(after_ord[2:].strip(), ",")]
            assert all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", c) for c in order_cols), order_cols
            rest = rest[:ord_idx].strip()

        if rest:
            assert rest[:5].upper() == "WHERE", f"unexpected clause: {clause}"
            where_expr = rest[5:].strip()
            assert where_expr, f"empty WHERE: {clause}"
        return where_expr, order_cols, limit_val

    def assert_pack_pk_where(where_expr: str) -> None:
        # Spanner refuses a statement of more than 1000 functions.
        assert len(re.findall(r"=|\bAND\b|\bOR\b", where_expr)) <= 1000, "too many functions"
        disjuncts = split_top(where_expr, "OR")
        assert 1 <= len(disjuncts) <= 500, f"unexpected PK disjunct count: {len(disjuncts)}"
        for disj in disjuncts:
            inner = strip_parens(disj)
            conjs = split_top(inner, "AND")
            assert len(conjs) == 3, f"pack PK disjunct must have 3 columns: {disj}"
            seen_cols: set[str] = set()
            for conj in conjs:
                found = find_top_cmp(conj)
                assert found is not None and found[1] == "=", f"expected = in PK predicate: {conj}"
                col = conj[: found[0]].strip()
                seen_cols.add(col)
            assert seen_cols == {"workspace_id", "lease_id", "commit_version"}, (
                f"pack PK predicate must match full primary key, got {seen_cols}"
            )

    def assert_single_in_pk(where_expr: str, *, require_kind_generation: bool) -> None:
        parts = split_top(strip_parens(where_expr), "AND")
        in_cols: list[str] = []
        has_kind = False
        for part in parts:
            p = strip_parens(part)
            in_idx = find_top_kw(p, "IN")
            if in_idx != -1:
                col = p[:in_idx].strip()
                rhs = p[in_idx + 2 :].strip()
                assert rhs.startswith("(") and matching_paren(rhs, 0) == len(rhs) - 1, p
                items = split_top(rhs[1:-1], ",")
                assert 1 <= len(items) <= 500, f"IN batch size {len(items)} out of bounds"
                in_cols.append(col)
            else:
                found = find_top_cmp(p)
                assert found is not None and found[1] == "=", f"unexpected WHERE term: {p}"
                lhs = p[: found[0]].strip()
                rhs = p[found[0] + 1 :].strip()
                assert lhs == "kind" and rhs == "'generation'", f"unexpected WHERE term: {p}"
                has_kind = True
        assert in_cols == ["authorization_id"], (
            f"expected primary-key predicate on authorization_id, got {in_cols!r} in {where_expr!r}"
        )
        if require_kind_generation:
            assert has_kind and len(parts) == 2, f"tr_lease_record requires kind = 'generation': {where_expr}"
        else:
            assert not has_kind and len(parts) == 1, f"unexpected tr_gateway_authorization WHERE: {where_expr}"

    def parse_projections(select_part: str) -> list[tuple[str, str]]:
        projections: list[tuple[str, str]] = []
        for item in split_top(select_part, ","):
            as_idx = find_top_kw(item, "AS", last=True)
            if as_idx != -1:
                expr_text = item[:as_idx].strip()
                alias = item[as_idx + 2 :].strip()
            else:
                expr_text = item.strip()
                alias = expr_text
            assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", alias), f"bad column alias: {alias!r}"
            projections.append((expr_text, alias))
        return projections

    def sort_key(row: Mapping[str, Any], order_cols: Sequence[str]) -> tuple[Any, ...]:
        key: list[Any] = []
        for col in order_cols:
            val = row[col]
            if col == "work_done_at":
                key.append(_ts_ns(str(val)) if val is not None else -1)
            elif col == "commit_version":
                key.append(int(val))
            else:
                key.append("" if val is None else str(val))
        return tuple(key)

    def run_select(query: str, *, is_subquery: bool = False) -> tuple[list[str], list[dict[str, Any]]]:
        q = query.strip()
        assert q[:6].upper() == "SELECT", q
        from_idx = find_top_kw(q, "FROM")
        if from_idx == -1:
            assert not is_subquery and q == "SELECT CURRENT_TIMESTAMP() AS now", (
                f"unexpected query without FROM: {q}"
            )
            return ["now"], [{"now": now}]
        select_part = q[6:from_idx].strip()
        after_from = q[from_idx + 4 :].strip()
        projections = parse_projections(select_part)
        col_names = [alias for _, alias in projections]

        if after_from.startswith("("):
            close_idx = matching_paren(after_from, 0)
            tail = after_from[close_idx + 1 :].strip()
            assert re.fullmatch(r"AS\s+[A-Za-z_][A-Za-z0-9_]*", tail, flags=re.I), f"bad subquery tail: {tail}"
            _, source_rows = run_select(after_from[1:close_idx], is_subquery=True)
            # Outer query over tr_lease_record must never leak raw body or body_s.
            assert "body" not in col_names and "body_s" not in col_names, col_names
        else:
            t_match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)(?:@\{([^}]+)\})?", after_from)
            assert t_match is not None, after_from
            table_name = t_match.group(1)
            index_hint = t_match.group(2)
            assert table_name in tables, f"unknown table {table_name}"
            clause = after_from[t_match.end() :].strip()
            where_expr, order_cols, limit_val = parse_clauses(clause)
            rows = list(tables[table_name])

            if table_name == "tr_lease_winners":
                if index_hint is not None:
                    assert index_hint == "FORCE_INDEX=tr_lease_winners_by_work", (
                        f"unexpected index hint: {index_hint}"
                    )
                    assert where_expr is not None, "index query on tr_lease_winners requires WHERE"
                    assert limit_val is not None, "index query on tr_lease_winners requires LIMIT"
                    # Index queries must never fetch raw pack bytes.
                    for expr_text, alias in projections:
                        assert "SAFE_CONVERT_BYTES_TO_STRING" not in expr_text.upper(), query
                        assert expr_text.strip() != "pack" and alias != "pack", query
                    if order_cols == ["workspace_id", "lease_id", "commit_version"]:
                        assert where_expr.startswith("work_done_at IS NULL"), where_expr
                        assert limit_val <= 500, limit_val
                    elif order_cols == ["work_done_at", "workspace_id", "lease_id", "commit_version"]:
                        assert re.match(
                            r"^work_done_at >= TIMESTAMP '[^']+' AND work_done_at <= TIMESTAMP '[^']+'",
                            where_expr,
                        ), where_expr
                        assert limit_val <= 1000, limit_val
                    else:
                        raise AssertionError(f"unexpected ORDER BY for tr_lease_winners index: {order_cols}")
                else:
                    assert where_expr is not None, "unindexed tr_lease_winners query requires PK WHERE"
                    assert not order_cols and limit_val is None, clause
                    assert_pack_pk_where(where_expr)
            elif table_name == "tr_lease_quarantine":
                assert index_hint is None and where_expr is None, clause
                assert order_cols == ["authorization_id"] and limit_val is not None and limit_val <= 100, clause
            elif table_name == "tr_lease_record":
                assert is_subquery, "tr_lease_record must be read through its projection subquery"
                assert index_hint is None and not order_cols and limit_val is None, clause
                assert where_expr is not None
                assert_single_in_pk(where_expr, require_kind_generation=True)
            elif table_name == "tr_gateway_authorization":
                assert index_hint is None and not order_cols and limit_val is None, clause
                assert where_expr is not None
                assert_single_in_pk(where_expr, require_kind_generation=False)
                for expr_text, alias in projections:
                    assert expr_text.strip() != "payload" and alias != "payload", query
            else:
                raise AssertionError(f"unexpected table: {table_name}")

            if where_expr is not None:
                where_fn = compile_expr(where_expr)
                rows = [r for r in rows if where_fn(r) is True]
            if order_cols:
                rows.sort(key=lambda r: sort_key(r, order_cols))
            if limit_val is not None:
                rows = rows[:limit_val]
            source_rows = [dict(r) for r in rows]

        compiled_projs = [(alias, compile_expr(expr_text)) for expr_text, alias in projections]
        out_rows = [
            {alias: fn(row) for alias, fn in compiled_projs}
            for row in source_rows
        ]
        return col_names, out_rows

    def to_gcloud(val: Any) -> Any:
        if val is None or isinstance(val, bool):
            return val
        if isinstance(val, int):
            return str(val)
        if isinstance(val, bytes):
            return base64.b64encode(val).decode("ascii")
        if isinstance(val, tuple) and len(val) == 2 and val[0] == "_json":
            return json.dumps(val[1], separators=(",", ":"))
        return val

    def without_nulls_at_the_end(values: list[Any]) -> list[Any]:
        # Real gcloud omits trailing NULL values from each returned row.
        while values and values[-1] is None:
            values.pop()
        return values

    cols, evaluated = run_select(sql)
    result = {
        "metadata": {"rowType": {"fields": [{"name": name} for name in cols]}},
        "rows": [without_nulls_at_the_end([to_gcloud(row[name]) for name in cols]) for row in evaluated],
    }
    encoded_size = len(json.dumps(result).encode("utf-8"))
    assert encoded_size <= max_response_bytes, (
        f"gcloud execute-sql answer is {encoded_size} bytes, exceeding {max_response_bytes}"
    )
    return result


def _install_fake_gcloud(
    monkeypatch: pytest.MonkeyPatch,
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    now: str = "2026-12-24T01:00:00Z",
    on_sql: Callable[[str], None] | None = None,
    sql_transform: Callable[[str], str] | None = None,
    fail_on_call: int | None = None,
    max_response_bytes: int = 10 * 1024 * 1024,
) -> tuple[list[str], list[dict[str, Any]]]:
    sqls: list[str] = []
    responses: list[dict[str, Any]] = []
    expected_prefix = [
        "gcloud",
        "spanner",
        "databases",
        "execute-sql",
        "trusted-router",
        "--instance=trusted-router-nam6",
        "--project=quill-cloud-proxy",
        "--priority=low",
        "--timeout=15s",
        "--format=json",
    ]

    def fake_run(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert list(cmd[:-1]) == expected_prefix, cmd
        assert cmd[-1].startswith("--sql="), cmd
        assert kwargs.get("check") is True
        assert kwargs.get("capture_output") is True
        assert kwargs.get("text") is True
        sql = cmd[-1].split("=", 1)[1]
        if sql_transform is not None:
            sql = sql_transform(sql)
        sqls.append(sql)
        if fail_on_call is not None and len(sqls) == fail_on_call:
            raise subprocess.CalledProcessError(1, list(cmd), output="{}", stderr="boom")
        payload = _eval_spanner_sql(sql, tables, now=now, max_response_bytes=max_response_bytes)
        responses.append(payload)
        if on_sql is not None:
            on_sql(sql)
        return subprocess.CompletedProcess(list(cmd), 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(settle_winners.subprocess, "run", fake_run)
    return sqls, responses


def _reconcile_settle_fixture(
    ws: str,
    lease: str,
    lease_aid: str,
    row_aid: str | None = None,
    *,
    origin: str = "async_v1",
    acked: str = "2026-12-23T01:00:00Z",
    mark: str | None = "settle",
    payload_mark: Any = _UNSET,
    settled: bool = True,
    finalization_outcome: str | None = "settled",
    settle_origins: Any = _UNSET,
    charge: int = 100,
    short: bool = False,
    load: bool = False,
    record_body_override: bytes | None = None,
    record_ws: str | None = None,
    record_lease: str | None = None,
    record_outcome: str = "settled",
    row_ws: str | None = None,
    row_lease: str | None = None,
    pad_bytes: int = 0,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """Build one pack winner and raw table rows for tr_lease_record and
    tr_gateway_authorization where owner and gateway ids differ."""
    if record_body_override is not None:
        raw_body = record_body_override
    elif load:
        raw_body = json.dumps(
            {
                "boot": base64.b64encode(b"boot-1").decode("ascii"),
                "charge": charge,
                "request": f"req-{lease_aid}",
            },
            separators=(",", ":"),
        ).encode("utf-8")
    elif short:
        assert row_aid is not None
        raw_body = json.dumps(
            {
                "boot": base64.b64encode(b"boot-1").decode("ascii"),
                "kind": "settle",
                "authorization_id": row_aid,
                "workspace_id": ws,
                "generation_id": "gen-short",
                "model": "openai/gpt-4o-mini",
                "charge": charge,
                "estimate": charge + 10,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    else:
        body_obj: dict[str, Any] = {
            "v": 1,
            "boot": base64.b64encode(b"boot-1").decode("ascii"),
            "kind": "settle",
            "authorization_id": row_aid,
            "workspace_id": ws,
            "charge": charge,
            "estimate": charge + 10,
        }
        if pad_bytes > 0:
            body_obj["pad"] = "x" * pad_bytes
        raw_body = json.dumps(body_obj, separators=(",", ":")).encode("utf-8")

    digest_bytes = hashlib.sha256(raw_body).digest()
    digest_b64 = base64.b64encode(digest_bytes).decode("ascii")
    work: dict[str, Any] = {
        "v": 1,
        "est": charge + 10,
        "digest": digest_b64,
        "acked": acked,
    }
    if origin:
        work["origin"] = origin
    winner: dict[str, Any] = {
        "a": lease_aid,
        "kind": "settle",
        "charge": charge,
        "work": work,
    }
    record_row: dict[str, Any] = {
        "authorization_id": lease_aid,
        "kind": "generation",
        "workspace_id": ws if record_ws is None else record_ws,
        "lease_id": lease if record_lease is None else record_lease,
        "outcome": record_outcome,
        "cost": charge,
        "winner_digest": digest_bytes,
        "body": raw_body,
    }
    if load or row_aid is None:
        return winner, record_row, None

    eff_payload_mark = mark if payload_mark is _UNSET else payload_mark
    payload_obj: dict[str, Any] = {
        "id": row_aid,
        "workspace_id": ws if row_ws is None else row_ws,
    }
    if payload_mark is not _UNSET or eff_payload_mark is not None:
        payload_obj["lease_mark"] = eff_payload_mark
    eff_origins = (
        ([origin] if mark == "settle" and origin else None)
        if settle_origins is _UNSET
        else settle_origins
    )
    auth_row: dict[str, Any] = {
        "authorization_id": row_aid,
        "workspace_id": ws if row_ws is None else row_ws,
        "lease_id": lease if row_lease is None else row_lease,
        "lease_mark": mark,
        "settled": settled,
        "finalization_outcome": finalization_outcome,
        "settle_origins": eff_origins,
        "payload": json.dumps(payload_obj, separators=(",", ":")),
    }
    return winner, record_row, auth_row


def _pack_row(
    ws: str,
    lease: str,
    ver: int,
    done_at: str | None,
    winners: Sequence[Mapping[str, Any]],
    *,
    raw_pack: bytes | None = None,
) -> dict[str, Any]:
    pack_bytes = (
        raw_pack
        if raw_pack is not None
        else json.dumps({"v": 1, "winners": list(winners)}, separators=(",", ":")).encode("utf-8")
    )
    return {
        "workspace_id": ws,
        "lease_id": lease,
        "commit_version": ver,
        "work_done_at": done_at,
        "pack": pack_bytes,
    }


def _write_reconcile_files(
    work_dir: Path,
    *,
    apart_ids: Sequence[str] = (),
    wires: Mapping[str, int] | Sequence[Mapping[str, int]] | None = None,
    start: str = DAY_START,
    end: str = DAY_END,
    comparison_overrides: Mapping[str, Any] | None = None,
) -> tuple[Path, Path, Path]:
    sorted_apart = sorted(apart_ids)
    apart_content = "".join(f"{aid}\n" for aid in sorted_apart)
    apart_sha256 = hashlib.sha256(apart_content.encode("utf-8")).hexdigest()
    comp_obj: dict[str, Any] = {
        "of": "settle",
        "start": start,
        "end": end,
        "whole": True,
        "counts": True,
        "faults": 0,
        "wrong": {},
        "apart": len(sorted_apart),
        "apart_sha256": apart_sha256,
    }
    if comparison_overrides:
        comp_obj.update(comparison_overrides)

    work_dir.mkdir(parents=True, exist_ok=True)
    comp_path = work_dir / "settle_comparison.json"
    apart_path = work_dir / "apart.txt"
    wires_path = work_dir / "edge_wires.log"
    comp_path.write_text(json.dumps(comp_obj, indent=2), encoding="utf-8")
    apart_path.write_text(apart_content, encoding="utf-8")
    if wires is None:
        wire_lines = ['fastpath edge settles: arrived=1000 answered=0 wires={"async_v1":1000,"older":1000,"sync":1000} ends={} reasons={}\n']
    elif isinstance(wires, Mapping):
        wire_lines = [
            f"fastpath edge settles: arrived={sum(wires.values())} answered=0 "
            f"wires={json.dumps(dict(wires), separators=(',', ':'))} ends={{}} reasons={{}}\n"
        ]
    else:
        wire_lines = [
            f"fastpath edge settles: arrived={sum(w.values())} answered=0 "
            f"wires={json.dumps(dict(w), separators=(',', ':'))} ends={{}} reasons={{}}\n"
            for w in wires
        ]
    wires_path.write_text("".join(wire_lines), encoding="utf-8")
    return comp_path, apart_path, wires_path


def _run_reconcile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    packs: Sequence[Mapping[str, Any]],
    records: Sequence[Mapping[str, Any]],
    auths: Sequence[Mapping[str, Any]],
    apart_ids: Sequence[str] = (),
    wires: Mapping[str, int] | Sequence[Mapping[str, int]] | None = None,
    start: str = DAY_START,
    end: str = DAY_END,
    through: str = DEFAULT_THROUGH,
    edge_answers: bool = False,
    comparison_overrides: Mapping[str, Any] | None = None,
    sql_transform: Callable[[str], str] | None = None,
    on_sql: Callable[[str], None] | None = None,
    fail_on_call: int | None = None,
) -> tuple[int, dict[str, Any] | None, str, list[str], list[dict[str, Any]]]:
    work_dir = tmp_path / "run"
    comp_path, apart_path, wires_path = _write_reconcile_files(
        work_dir,
        apart_ids=apart_ids,
        wires=wires,
        start=start,
        end=end,
        comparison_overrides=comparison_overrides,
    )
    tables = {
        "tr_lease_winners": list(packs),
        "tr_lease_record": list(records),
        "tr_gateway_authorization": list(auths),
        "tr_lease_quarantine": [],
    }
    sqls, responses = _install_fake_gcloud(
        monkeypatch,
        tables,
        sql_transform=sql_transform,
        on_sql=on_sql,
        fail_on_call=fail_on_call,
    )
    argv = [
        "reconcile",
        "--start",
        start,
        "--end",
        end,
        "--through",
        through,
        "--comparison",
        str(comp_path),
        "--apart",
        str(apart_path),
        "--wires",
        str(wires_path),
    ]
    if edge_answers:
        argv.append("--edge-answers")
    code = settle_winners.main(argv)
    captured = capsys.readouterr()
    out = json.loads(captured.out) if captured.out.strip() else None
    return code, out, captured.err, sqls, responses


def test_fake_gcloud_enforces_query_shape_predicate_index_priority_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gcloud stand-in omits trailing NULLs and refuses queries with wrong
    WHERE columns, missing index hints, raw pack reads on index pages, or wrong
    priority and timeout flags."""
    w1, r1, a1 = _reconcile_settle_fixture("ws-1", "lease-a", "la-1", "row-1")
    assert a1 is not None
    tables = {
        "tr_lease_winners": [
            _pack_row("ws-1", "lease-a", 1, "2026-12-23T01:00:00Z", [w1]),
            _pack_row("ws-1", "lease-a", 2, None, []),
        ],
        "tr_lease_record": [r1],
        "tr_gateway_authorization": [a1],
        "tr_lease_quarantine": [],
    }

    # Trailing NULLs are omitted just as real gcloud does.
    pending_pk = _eval_spanner_sql(
        "SELECT workspace_id, lease_id, commit_version, work_done_at "
        "FROM tr_lease_winners "
        "WHERE (workspace_id = 'ws-1' AND lease_id = 'lease-a' AND commit_version = 2)",
        tables,
    )
    assert pending_pk["rows"] == [["ws-1", "lease-a", "2"]]

    # Wrong WHERE column on tr_lease_record or tr_gateway_authorization is refused.
    with pytest.raises(AssertionError, match="authorization_id"):
        _eval_spanner_sql(
            "SELECT authorization_id FROM ("
            "SELECT authorization_id FROM tr_lease_record "
            "WHERE lease_id IN ('lease-a') AND kind = 'generation'"
            ") AS r",
            tables,
        )
    with pytest.raises(AssertionError, match="kind = 'generation'"):
        _eval_spanner_sql(
            "SELECT authorization_id FROM ("
            "SELECT authorization_id FROM tr_lease_record "
            "WHERE authorization_id IN ('la-1')"
            ") AS r",
            tables,
        )
    with pytest.raises(AssertionError, match="authorization_id"):
        _eval_spanner_sql(
            "SELECT authorization_id FROM tr_gateway_authorization WHERE lease_id IN ('lease-a')",
            tables,
        )

    # Missing index hint on tr_lease_winners range or IS NULL query is refused.
    with pytest.raises(AssertionError):
        _eval_spanner_sql(
            "SELECT workspace_id, lease_id, commit_version FROM tr_lease_winners "
            "WHERE work_done_at IS NULL ORDER BY workspace_id, lease_id, commit_version LIMIT 500",
            tables,
        )
    # Fetching pack bytes on the index page is refused.
    with pytest.raises(AssertionError):
        _eval_spanner_sql(
            "SELECT workspace_id, lease_id, commit_version, work_done_at, "
            "SAFE_CONVERT_BYTES_TO_STRING(pack) AS pack_json "
            "FROM tr_lease_winners@{FORCE_INDEX=tr_lease_winners_by_work} "
            "WHERE work_done_at >= TIMESTAMP '2026-12-22T23:58:00Z' "
            "AND work_done_at <= TIMESTAMP '2026-12-24T00:15:00Z' "
            "ORDER BY work_done_at, workspace_id, lease_id, commit_version LIMIT 200",
            tables,
        )

    # Wrong priority or timeout flag is refused by the subprocess stand-in.
    _install_fake_gcloud(monkeypatch, tables)
    for bad_flag in ("--priority=high", "--timeout=30s"):
        bad_cmd = [
            "gcloud",
            "spanner",
            "databases",
            "execute-sql",
            "trusted-router",
            "--instance=trusted-router-nam6",
            "--project=quill-cloud-proxy",
            "--priority=low",
            "--timeout=15s",
            "--format=json",
            "--sql=SELECT CURRENT_TIMESTAMP() AS now",
        ]
        if bad_flag.startswith("--priority"):
            bad_cmd[7] = bad_flag
        else:
            bad_cmd[8] = bad_flag
        with pytest.raises(AssertionError):
            settle_winners.subprocess.run(bad_cmd, check=True, capture_output=True, text=True)


def test_pending_and_wait_paginate_accept_edge_policy_ws_pad_nulls_and_check_quarantine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """pending and wait paginate past 1,000 rows, accept edge-policy workspace
    ids such as org:ws/1, pad rows whose trailing NULL work_done_at gcloud
    omits, check tr_lease_quarantine, and compute wait_ended_at."""
    # 1,050 pending packs across 3 pages of 500, including org:ws/1 and another
    # edge-policy workspace id, plus a done pack that pending must skip.
    winner_rows: list[dict[str, Any]] = []
    for idx in range(1050):
        if idx == 0:
            ws = "org:ws/1"
        elif idx == 499:
            ws = "a.b+c@d:e/f_g-h"
        else:
            ws = f"ws-{idx:07d}"
        winner_rows.append(_pack_row(ws, "lease-made-up", idx + 1, None, []))
    winner_rows.append(_pack_row("ws-already-done", "lease-made-up", 9999, "2026-12-23T12:00:00Z", []))

    tables: dict[str, list[dict[str, Any]]] = {
        "tr_lease_winners": winner_rows,
        "tr_lease_quarantine": [],
        "tr_lease_record": [],
        "tr_gateway_authorization": [],
    }
    sqls, _ = _install_fake_gcloud(monkeypatch, tables, now="2026-12-24T01:00:00Z")

    pending_file = tmp_path / "pending_packs.json"
    assert settle_winners.main(["pending", str(pending_file)]) == 0
    snap_out = json.loads(capsys.readouterr().out)
    assert snap_out == {"pending_snapshot": 1050}
    assert len(sqls) == 3
    saved_keys = json.loads(pending_file.read_text(encoding="utf-8"))
    assert len(saved_keys) == 1050
    assert ["org:ws/1", "lease-made-up", 1] in saved_keys
    assert ["a.b+c@d:e/f_g-h", "lease-made-up", 500] in saved_keys
    assert all(k[0] != "ws-already-done" for k in saved_keys)

    # Mark 1,049 packs done and leave the last one pending (work_done_at=None,
    # omitted by gcloud at the end of its row). wait must not raise ValueError.
    for row in winner_rows[:1049]:
        row["work_done_at"] = "2026-12-24T00:00:05Z"
    assert settle_winners.main(["wait", str(pending_file)]) == 1
    wait_out = json.loads(capsys.readouterr().out)
    assert wait_out["checked"] == 1050
    assert wait_out["still_pending"] == 1
    assert wait_out["pending_sample"] == [["ws-0001049", "lease-made-up", 1050]]
    assert wait_out["wait_ended_at"] is None

    # Mark the 1,050th pack done: wait exits 0 and prints wait_ended_at.
    winner_rows[1049]["work_done_at"] = "2026-12-24T00:00:05Z"
    assert settle_winners.main(["wait", str(pending_file)]) == 0
    done_out = json.loads(capsys.readouterr().out)
    assert done_out["still_pending"] == 0
    assert done_out["wait_ended_at"] == "2026-12-24T01:02:00Z"

    # wait_ended_at is two minutes after max(now, max_done_at), rounded up.
    for now_val, want in (
        ("2026-12-23T23:00:00Z", "2026-12-24T00:02:05Z"),
        ("2026-12-24T00:00:05.000000001Z", "2026-12-24T00:02:06Z"),
    ):
        _install_fake_gcloud(monkeypatch, tables, now=now_val)
        assert settle_winners.main(["wait", str(pending_file)]) == 0
        assert json.loads(capsys.readouterr().out)["wait_ended_at"] == want

    # Unreadable database time refuses the read (exit 2, nothing on stdout).
    _install_fake_gcloud(monkeypatch, tables, now="not-a-time")
    assert settle_winners.main(["wait", str(pending_file)]) == 2
    cap = capsys.readouterr()
    assert cap.out == "" and "unreadable database time" in cap.err

    # Any quarantined settle holds step 11 (exit 1, wait_ended_at is None).
    tables["tr_lease_quarantine"] = [
        {"authorization_id": "gwa-q-1", "reason": "row_missing", "quarantined_at": "2026-12-23T12:00:00Z"}
    ]
    _install_fake_gcloud(monkeypatch, tables, now="2026-12-24T01:00:00Z")
    assert settle_winners.main(["wait", str(pending_file)]) == 1
    q_out = json.loads(capsys.readouterr().out)
    assert q_out["quarantined"] == 1 and q_out["wait_ended_at"] is None
    tables["tr_lease_quarantine"] = []

    # Invalid workspace or lease ids in pending result or input file are refused.
    for bad_ws, bad_lease in (("org'bad", "lease-a"), ("org:ws/1", "org:ws/1")):
        bad_tables = {
            **tables,
            "tr_lease_winners": [_pack_row(bad_ws, bad_lease, 1, None, [])],
        }
        _install_fake_gcloud(monkeypatch, bad_tables)
        bad_out_file = tmp_path / "should_not_exist.json"
        assert settle_winners.main(["pending", str(bad_out_file)]) == 2
        assert capsys.readouterr().out == "" and not bad_out_file.exists()

        bad_in = tmp_path / "bad_pending.json"
        bad_in.write_text(json.dumps([[bad_ws, bad_lease, 1]]), encoding="utf-8")
        assert settle_winners.main(["wait", str(bad_in)]) == 2
        assert capsys.readouterr().out == ""

    # Failed gcloud call on pending or wait exits 2 with nothing on stdout and
    # leaves no output file behind.
    _install_fake_gcloud(monkeypatch, tables, fail_on_call=1)
    fail_out = tmp_path / "fail_pending.json"
    assert settle_winners.main(["pending", str(fail_out)]) == 2
    assert capsys.readouterr().out == "" and not fail_out.exists()
    _install_fake_gcloud(monkeypatch, tables, fail_on_call=1)
    assert settle_winners.main(["wait", str(pending_file)]) == 2
    assert capsys.readouterr().out == ""


def test_reconcile_clean_day_distinct_ids_all_winner_kinds_and_batches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A clean day carrying every kind of winner passes: each marked origin,
    unmarked settled and open, short record, load generator records, org:ws/1,
    a refund, late band, out-of-day winners, apart rows (including '-'), and
    multi-batch large record bodies."""
    w_async, r_async, a_async = _reconcile_settle_fixture(
        "org:ws/1", "lease-a", "la-async-1", "row-async-1",
        origin="async_v1", acked="2026-12-23T01:00:00Z", mark="settle",
    )
    w_older, r_older, a_older = _reconcile_settle_fixture(
        "org:ws/1", "lease-a", "la-older-1", "row-older-1",
        origin="older", acked="2026-12-23T02:00:00Z", mark="settle",
    )
    w_sync, r_sync, a_sync = _reconcile_settle_fixture(
        "ws-1", "lease-b", "la-sync-1", "row-sync-1",
        origin="sync", acked="2026-12-23T03:00:00Z", mark="settle",
    )
    w_drain, r_drain, a_drain = _reconcile_settle_fixture(
        "ws-1", "lease-b", "la-drain-1", "row-drain-1",
        origin="drain", acked="2026-12-23T23:59:30Z", mark="settle",
    )
    w_unm_settled, r_unm_settled, a_unm_settled = _reconcile_settle_fixture(
        "ws-1", "lease-b", "la-unm-settled", "row-unm-settled",
        origin="async_v1", acked="2026-12-23T04:00:00Z", mark=None,
        settled=True, finalization_outcome="settled",
    )
    w_unm_open, r_unm_open, a_unm_open = _reconcile_settle_fixture(
        "ws-1", "lease-b", "la-unm-open", "row-unm-open",
        origin="older", acked="2026-12-23T05:00:00Z", mark=None,
        settled=False, finalization_outcome=None,
    )
    w_short, r_short, a_short = _reconcile_settle_fixture(
        "ws-1", "lease-b", "la-short-1", "row-short-1",
        origin="", acked="2026-12-23T06:00:00Z", mark=None, short=True,
        settled=True, finalization_outcome="settled",
    )
    w_load_sync, r_load_sync, _ = _reconcile_settle_fixture(
        "ws-load", "lease-load", "la-load-sync",
        origin="sync", acked="2026-12-23T07:00:00Z", load=True,
    )
    w_load_empty, r_load_empty, _ = _reconcile_settle_fixture(
        "ws-load", "lease-load", "la-load-empty",
        origin="", acked="2026-12-23T08:00:00Z", load=True,
    )
    w_early, r_early, a_early = _reconcile_settle_fixture(
        "ws-1", "lease-b", "la-early-1", "row-early-1",
        origin="async_v1", acked="2026-12-22T23:59:30Z", mark="settle",
    )
    w_late, r_late, a_late = _reconcile_settle_fixture(
        "ws-1", "lease-b", "la-late-1", "row-late-1",
        origin="async_v1", acked="2026-12-23T23:59:59Z", mark="settle",
    )
    next_fixtures = [
        _reconcile_settle_fixture(
            "ws-1", "lease-b", f"la-next-{n}", f"row-next-{n}",
            origin="async_v1", acked="2026-12-24T00:01:00Z",
        )
        for n in range(1, 11)
    ]
    apart_marked: dict[str, Any] = {
        "authorization_id": "row-apart-marked",
        "workspace_id": "ws-1",
        "lease_id": "lease-b",
        "lease_mark": "settle",
        "settled": True,
        "finalization_outcome": "settled",
        "settle_origins": ["sync"],
        "payload": json.dumps({"id": "row-apart-marked", "lease_mark": "settle"}),
    }
    apart_unmarked: dict[str, Any] = {
        "authorization_id": "row-apart-unmarked",
        "workspace_id": "ws-1",
        "lease_id": "lease-b",
        "lease_mark": None,
        "settled": False,
        "finalization_outcome": None,
        "settle_origins": None,
        "payload": json.dumps({"id": "row-apart-unmarked"}),
    }
    packs = [
        _pack_row("org:ws/1", "lease-a", 1, "2026-12-23T02:01:00Z", [w_async, w_older]),
        _pack_row(
            "ws-1", "lease-b", 1, "2026-12-23T23:59:40Z",
            [
                w_early, w_sync, w_drain, w_unm_settled, w_unm_open, w_short,
                {"a": "la-refund-1", "kind": "refund", "charge": 0, "work": {}},
            ],
        ),
        _pack_row("ws-load", "lease-load", 1, "2026-12-23T08:01:00Z", [w_load_sync, w_load_empty]),
        _pack_row("ws-1", "lease-b", 2, "2026-12-24T00:00:01Z", [w_late]),
        _pack_row("ws-1", "lease-b", 3, "2026-12-24T00:02:00Z", [w for w, _, _ in next_fixtures]),
    ]
    records = [
        r_async, r_older, r_sync, r_drain, r_unm_settled, r_unm_open,
        r_short, r_load_sync, r_load_empty, r_early, r_late,
        *(r for _, r, _ in next_fixtures),
    ]
    auths = [
        a
        for a in (
            a_async, a_older, a_sync, a_drain, a_unm_settled, a_unm_open,
            a_short, a_early, a_late, apart_marked, apart_unmarked,
            *(a for _, _, a in next_fixtures),
        )
        if a is not None
    ]
    # Exact minimum wire counts: 1 async_v1 + 1 older + 1 sync + 3 unmarked = 6.
    code, out, err, sqls, responses = _run_reconcile(
        tmp_path,
        monkeypatch,
        capsys,
        packs=packs,
        records=records,
        auths=auths,
        apart_ids=("-", "row-apart-marked", "row-apart-unmarked"),
        wires=[{"async_v1": 2, "older": 1}, {"async_v1": 2, "sync": 1}],
    )
    assert code == 0 and err == "", (code, out, err)
    assert out is not None
    assert out["problem_count"] == 0
    assert out["marked_winners_by_origin"] == {"async_v1": 2, "drain": 1, "older": 1, "sync": 1}
    assert out["late_band"] == {"async_v1": 1, "drain": 1}
    assert out["unmarked_winners"] == 3
    assert out["unmarked_late_band"] == 0
    assert out["load"] == 2
    assert out["out_of_day_winners"] == 11
    assert out["apart_rows"] == {"settle:settled:sync": 1, "unmarked:open:-": 1}
    assert out["wires"] == {"async_v1": 4, "older": 1, "sync": 1}

    index_sqls = [s for s in sqls if "FORCE_INDEX=tr_lease_winners_by_work" in s]
    pack_pk_sqls = [s for s in sqls if "FROM tr_lease_winners WHERE" in s]
    record_sqls = [s for s in sqls if "tr_lease_record" in s]
    auth_sqls = [s for s in sqls if "tr_gateway_authorization" in s]
    assert len(index_sqls) == 1 and "BYTE_LENGTH(pack)" in index_sqls[0]
    assert "work_done_at >= TIMESTAMP '2026-12-22T23:58:00Z'" in index_sqls[0]
    assert "work_done_at <= TIMESTAMP '2026-12-24T00:15:00Z'" in index_sqls[0]
    assert len(pack_pk_sqls) == 1
    assert len(record_sqls) == 1 and len(auth_sqls) == 1
    assert "la-async-1" in record_sqls[0]
    assert "la-refund-1" not in record_sqls[0]
    assert "row-apart-marked" not in record_sqls[0]
    assert "row-async-1" in auth_sqls[0]
    assert "row-apart-marked" in auth_sqls[0]
    assert "'-'" not in auth_sqls[0]
    assert "la-async-1" not in auth_sqls[0]
    assert "la-load-sync" not in auth_sqls[0]
    assert "JSON_QUERY(payload, '$.lease_mark')" in auth_sqls[0]
    record_idx = sqls.index(record_sqls[0])
    record_field_names = [f["name"] for f in responses[record_idx]["metadata"]["rowType"]["fields"]]
    assert "body" not in record_field_names and "body_s" not in record_field_names

    # Over 500 settle winners with 24 KiB record bodies batch at 500 with compact responses.
    many_winners: list[dict[str, Any]] = []
    many_records: list[dict[str, Any]] = []
    many_auths: list[dict[str, Any]] = []
    for idx in range(501):
        w_i, r_i, a_i = _reconcile_settle_fixture(
            "ws-batch", "lease-batch", f"la-b-{idx:04d}", f"row-b-{idx:04d}",
            origin="async_v1", acked="2026-12-23T04:00:00Z", pad_bytes=24_000,
        )
        assert a_i is not None
        many_winners.append(w_i)
        many_records.append(r_i)
        many_auths.append(a_i)
    b_code, b_out, _, b_sqls, b_resps = _run_reconcile(
        tmp_path / "batch",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-batch", "lease-batch", 1, "2026-12-23T04:01:00Z", many_winners)],
        records=many_records,
        auths=many_auths,
        wires={"async_v1": 501},
    )
    assert b_code == 0 and b_out is not None
    assert b_out["marked_winners_by_origin"] == {"async_v1": 501}
    assert sum("tr_lease_record" in s for s in b_sqls) == 2
    assert sum("tr_gateway_authorization" in s for s in b_sqls) == 2
    for sql_i, resp_i in zip(b_sqls, b_resps, strict=True):
        if "tr_lease_record" in sql_i:
            assert len(json.dumps(resp_i).encode("utf-8")) < 200_000


def test_reconcile_pack_size_grouping_and_8_mib_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Packs totaling over 10 MiB are grouped by BYTE_LENGTH(pack) at most 4 MiB
    per primary-key read, a single pack in (4 MiB, 8 MiB] is read alone, and a
    pack over 8 MiB ends the read with a plain message before fetching packs."""
    mib = 1024 * 1024

    def padded_pack(
        ws: str,
        lease: str,
        ver: int,
        done_at: str,
        winner: Mapping[str, Any],
        target_bytes: int,
    ) -> dict[str, Any]:
        base_obj: dict[str, Any] = {"v": 1, "winners": [winner], "pad": ""}
        base_len = len(json.dumps(base_obj, separators=(",", ":")).encode("utf-8"))
        assert target_bytes >= base_len
        base_obj["pad"] = "a" * (target_bytes - base_len)
        raw = json.dumps(base_obj, separators=(",", ":")).encode("utf-8")
        assert len(raw) == target_bytes
        return _pack_row(ws, lease, ver, done_at, [winner], raw_pack=raw)

    # 1. Six packs totaling > 12 MiB:
    #    p1 (2 MiB) + p2 (2 MiB) = 4 MiB (one group),
    #    p3 (1 MiB) (one group before oversized-group p4),
    #    p4 (5 MiB, in (4 MiB, 8 MiB]) alone,
    #    p5 (1 MiB) + p6 (1 MiB) = 2 MiB (one group).
    sizes = [2 * mib, 2 * mib, 1 * mib, 5 * mib, 1 * mib, 1 * mib]
    packs: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    auths: list[dict[str, Any]] = []
    for idx, sz in enumerate(sizes):
        w_i, r_i, a_i = _reconcile_settle_fixture(
            "ws-sz", "lease-sz", f"la-sz-{idx}", f"row-sz-{idx}",
            origin="async_v1", acked=f"2026-12-23T01:0{idx}:00Z",
        )
        assert a_i is not None
        packs.append(padded_pack("ws-sz", "lease-sz", idx + 1, f"2026-12-23T01:0{idx}:10Z", w_i, sz))
        records.append(r_i)
        auths.append(a_i)

    code, out, err, sqls, _ = _run_reconcile(
        tmp_path / "groups",
        monkeypatch,
        capsys,
        packs=packs,
        records=records,
        auths=auths,
        wires={"async_v1": len(sizes)},
    )
    assert code == 0 and err == "", (code, out, err)
    assert out is not None and out["marked_winners_by_origin"] == {"async_v1": 6}
    pack_pk_sqls = [s for s in sqls if "FROM tr_lease_winners WHERE" in s]
    assert len(pack_pk_sqls) == 4
    group_versions = [
        [int(m.group(1)) for m in re.finditer(r"commit_version = (\d+)", s)]
        for s in pack_pk_sqls
    ]
    assert group_versions == [[1, 2], [3], [4], [5, 6]]

    # 2. Exact 8 MiB single pack is read alone and succeeds.
    w_8m, r_8m, a_8m = _reconcile_settle_fixture(
        "ws-8m", "lease-8m", "la-8m", "row-8m",
        origin="async_v1", acked="2026-12-23T02:00:00Z",
    )
    assert a_8m is not None
    code_8m, out_8m, err_8m, sqls_8m, _ = _run_reconcile(
        tmp_path / "exact_8m",
        monkeypatch,
        capsys,
        packs=[padded_pack("ws-8m", "lease-8m", 1, "2026-12-23T02:00:10Z", w_8m, 8 * mib)],
        records=[r_8m],
        auths=[a_8m],
        wires={"async_v1": 1},
    )
    assert code_8m == 0 and err_8m == "" and out_8m is not None
    assert out_8m["marked_winners_by_origin"] == {"async_v1": 1}
    assert sum("FROM tr_lease_winners WHERE" in s for s in sqls_8m) == 1

    # 3. Single pack over 8 MiB (8 MiB + 1 byte) fails with a plain message
    #    before issuing any pack body primary-key query.
    w_big, r_big, a_big = _reconcile_settle_fixture(
        "ws-big", "lease-big", "la-big", "row-big",
        origin="async_v1", acked="2026-12-23T03:00:00Z",
    )
    assert a_big is not None
    code_big, out_big, err_big, sqls_big, _ = _run_reconcile(
        tmp_path / "over_8m",
        monkeypatch,
        capsys,
        packs=[padded_pack("ws-big", "lease-big", 1, "2026-12-23T03:00:10Z", w_big, 8 * mib + 1)],
        records=[r_big],
        auths=[a_big],
        wires={"async_v1": 1},
    )
    assert code_big == 2 and out_big is None
    assert "8 MiB" in err_big and "ws-big" in err_big
    assert not any("FROM tr_lease_winners WHERE" in s for s in sqls_big)


def test_reconcile_leaves_out_only_the_packs_that_are_exactly_the_auditors_empty_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Most of a day's packs hold no winner. fastpath/internal/store/commit_test.go
    holds the bytes that the auditor writes for one."""
    winner, record, auth = _reconcile_settle_fixture("ws-1", "lease-a", "la-1", "row-1", origin="async_v1")
    assert auth is not None

    def packs(*odd: bytes) -> list[dict[str, Any]]:
        empty = [
            _pack_row("ws-1", "lease-a", ver, "2026-12-23T01:00:00Z", [], raw_pack=b'{"v":1,"winners":[]}')
            for ver in range(2, 1200)
        ]
        return [
            _pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [winner]), *empty,
            *(_pack_row("ws-1", "lease-a", 2000 + n, "2026-12-23T01:02:00Z", [], raw_pack=raw)
              for n, raw in enumerate(odd)),
        ]

    def reconcile(name: str, *odd: bytes) -> tuple[int, dict[str, Any] | None, str, list[str], Any]:
        return _run_reconcile(
            tmp_path / name, monkeypatch, capsys,
            packs=packs(*odd), records=[record], auths=[auth], wires={"async_v1": 1},
        )

    code, out, _, sqls, _ = reconcile("day")
    assert code == 0 and out is not None and out["marked_winners_by_origin"] == {"async_v1": 1}
    assert len([sql for sql in sqls if "FROM tr_lease_winners" in sql]) == 2
    # Another spelling of an empty pack is read, and one that is no pack is refused.
    code, out, _, sqls, _ = reconcile("spelled", b'{"winners":[],"v":1}')
    assert code == 0 and out is not None and any("commit_version = 2000" in sql or ", 2000)" in sql for sql in sqls)
    code, out, err, _, _ = reconcile("no_pack", b'{"v":1}')
    assert code == 2 and out is None and "malformed pack object" in err


def test_reconcile_apart_rows_origin_and_missing_row_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Apart rows obey the same mark and origin rules as winner rows, and an
    apart row missing from tr_gateway_authorization is a problem."""
    # 1. Marked apart-only row carrying forbidden edge origin fails in step 10,
    #    and passes with --edge-answers.
    apart_edge: dict[str, Any] = {
        "authorization_id": "row-apart-edge",
        "workspace_id": "ws-1",
        "lease_id": "lease-a",
        "lease_mark": "settle",
        "settled": True,
        "finalization_outcome": "settled",
        "settle_origins": ["sync", "edge"],
        "payload": json.dumps({"id": "row-apart-edge", "lease_mark": "settle"}),
    }
    code, out, _, sqls, _ = _run_reconcile(
        tmp_path / "apart_edge_off",
        monkeypatch,
        capsys,
        packs=[],
        records=[],
        auths=[apart_edge],
        apart_ids=("row-apart-edge",),
        wires={},
        edge_answers=False,
    )
    assert code == 1 and out is not None and out["problem_count"] == 1
    assert any("apart row-apart-edge" in p and "disallowed settle_origins" in p for p in out["problems"])
    assert not any("tr_lease_record" in s for s in sqls)

    code_on, out_on, _, _, _ = _run_reconcile(
        tmp_path / "apart_edge_on",
        monkeypatch,
        capsys,
        packs=[],
        records=[],
        auths=[apart_edge],
        apart_ids=("row-apart-edge",),
        wires={},
        edge_answers=True,
    )
    assert code_on == 0 and out_on is not None and out_on["problem_count"] == 0

    # 2. Marked apart-only row with an unknown origin fails even with --edge-answers.
    apart_unknown = {**apart_edge, "settle_origins": ["sync", "bogus"]}
    code_unk, out_unk, _, _, _ = _run_reconcile(
        tmp_path / "apart_unknown",
        monkeypatch,
        capsys,
        packs=[],
        records=[],
        auths=[apart_unknown],
        apart_ids=("row-apart-edge",),
        wires={},
        edge_answers=True,
    )
    assert code_unk == 1 and out_unk is not None and out_unk["problem_count"] == 1

    # 3. Unmarked apart-only row carrying settle_origins fails in both modes.
    for edge_flag in (False, True):
        apart_unm_orig: dict[str, Any] = {
            "authorization_id": "row-apart-unm-orig",
            "workspace_id": "ws-1",
            "lease_id": "lease-a",
            "lease_mark": None,
            "settled": True,
            "finalization_outcome": "settled",
            "settle_origins": ["sync"],
            "payload": json.dumps({"id": "row-apart-unm-orig"}),
        }
        c_u, o_u, _, _, _ = _run_reconcile(
            tmp_path / f"apart_unm_{edge_flag}",
            monkeypatch,
            capsys,
            packs=[],
            records=[],
            auths=[apart_unm_orig],
            apart_ids=("row-apart-unm-orig",),
            wires={},
            edge_answers=edge_flag,
        )
        assert c_u == 1 and o_u is not None and o_u["problem_count"] == 1
        assert any("unmarked row carries settle_origins" in p for p in o_u["problems"])

    # 4. Marked apart-only row with no settle_origins (e.g. open or refunded) passes.
    apart_open_marked: dict[str, Any] = {
        "authorization_id": "row-apart-open-marked",
        "workspace_id": "ws-1",
        "lease_id": "lease-a",
        "lease_mark": "settle",
        "settled": False,
        "finalization_outcome": None,
        "settle_origins": None,
        "payload": json.dumps({"id": "row-apart-open-marked", "lease_mark": "settle"}),
    }
    c_om, o_om, _, _, _ = _run_reconcile(
        tmp_path / "apart_open_marked",
        monkeypatch,
        capsys,
        packs=[],
        records=[],
        auths=[apart_open_marked],
        apart_ids=("row-apart-open-marked",),
        wires={},
    )
    assert c_om == 0 and o_om is not None and o_om["problem_count"] == 0

    # 5. Missing apart row is a problem (not merely summarized).
    c_miss, o_miss, _, _, _ = _run_reconcile(
        tmp_path / "apart_missing",
        monkeypatch,
        capsys,
        packs=[],
        records=[],
        auths=[],
        apart_ids=("row-apart-missing",),
        wires={},
    )
    assert c_miss == 1 and o_miss is not None and o_miss["problem_count"] == 1
    assert any("apart row-apart-missing: missing authorization row" in p for p in o_miss["problems"])
    assert o_miss["apart_rows"] == {"missing:-:-": 1}


def test_reconcile_comparison_and_apart_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--comparison and --apart are required and checked for day match, passing
    comparison state, count, sortedness, and SHA-256 before any SQL runs."""
    # Missing required CLI flags fail at argparse.
    with pytest.raises(SystemExit) as exc_no_apart:
        settle_winners.main([
            "reconcile", "--start", DAY_START, "--end", DAY_END, "--through", DEFAULT_THROUGH,
            "--comparison", str(tmp_path / "c.json"), "--wires", str(tmp_path / "w.log"),
        ])
    assert exc_no_apart.value.code == 2
    with pytest.raises(SystemExit) as exc_no_comp:
        settle_winners.main([
            "reconcile", "--start", DAY_START, "--end", DAY_END, "--through", DEFAULT_THROUGH,
            "--apart", str(tmp_path / "a.txt"), "--wires", str(tmp_path / "w.log"),
        ])
    assert exc_no_comp.value.code == 2
    capsys.readouterr()

    # Missing apart.txt or comparison.json refuses before SQL.
    comp_path, apart_path, wires_path = _write_reconcile_files(tmp_path / "missing_files")
    tables: dict[str, list[dict[str, Any]]] = {
        "tr_lease_winners": [],
        "tr_lease_record": [],
        "tr_gateway_authorization": [],
        "tr_lease_quarantine": [],
    }
    sqls, _ = _install_fake_gcloud(monkeypatch, tables)
    apart_path.unlink()
    assert settle_winners.main([
        "reconcile", "--start", DAY_START, "--end", DAY_END, "--through", DEFAULT_THROUGH,
        "--comparison", str(comp_path), "--apart", str(apart_path), "--wires", str(wires_path),
    ]) == 2
    assert capsys.readouterr().out == "" and sqls == []

    # Invalid comparison JSON cases all refuse before SQL.
    bad_comp_cases: list[tuple[str, dict[str, Any]]] = [
        ("wrong of", {"of": "heartbeat"}),
        ("not whole", {"whole": False}),
        ("not counts", {"counts": False}),
        ("nonzero faults", {"faults": 1}),
        ("nonempty wrong", {"wrong": {"differs": 1}}),
        ("wrong start", {"start": "2026-12-22T00:00:00Z"}),
        ("wrong end", {"end": "2026-12-25T00:00:00Z"}),
        ("apart count mismatch", {"apart": 1}),
        ("apart sha256 mismatch", {"apart_sha256": "0" * 64}),
    ]
    for label, overrides in bad_comp_cases:
        code, out, err, q_sqls, _ = _run_reconcile(
            tmp_path / f"comp_{label.replace(' ', '_')}",
            monkeypatch,
            capsys,
            packs=[],
            records=[],
            auths=[],
            wires={},
            comparison_overrides=overrides,
        )
        assert code == 2 and out is None and q_sqls == [], (label, code, out, err)

    # Same count, wrong apart content (SHA-256 mismatch), unsorted, duplicate, or blank line.
    for label, bad_apart_text in (
        ("wrong content", "row-other\n"),
        ("unsorted", "row-b\nrow-a\n"),
        ("duplicate", "row-a\nrow-a\n"),
        ("blank line", "row-a\n\n"),
    ):
        d = tmp_path / f"apart_bad_{label.replace(' ', '_')}"
        apart_for_comp = ("row-a", "row-b") if label != "wrong content" else ("row-a",)
        c_p, a_p, w_p = _write_reconcile_files(d, apart_ids=apart_for_comp, wires={})
        a_p.write_text(bad_apart_text, encoding="utf-8")
        sqls_bad, _ = _install_fake_gcloud(monkeypatch, tables)
        res = settle_winners.main([
            "reconcile", "--start", DAY_START, "--end", DAY_END, "--through", DEFAULT_THROUGH,
            "--comparison", str(c_p), "--apart", str(a_p), "--wires", str(w_p),
        ])
        assert res == 2 and capsys.readouterr().out == "" and sqls_bad == [], label


def test_reconcile_wire_counts_and_edge_answers_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Wire counts enforce per-wire bounds for older, sync, and async_v1,
    reserve marked winners before unmarked winners, ignore drain winners,
    exclude no_rules from the total sum, count other once, and handle
    --edge-answers for step 11."""
    # 1. Review's exact scenario: 1 marked older + 1 unmarked, 0 late, wires.older=1
    #    must fail because one request cannot explain two winners.
    w_old, r_old, a_old = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-old-1", "row-old-1",
        origin="older", acked="2026-12-23T01:00:00Z", mark="settle",
    )
    w_unm, r_unm, a_unm = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-unm-1", "row-unm-1",
        origin="older", acked="2026-12-23T01:05:00Z", mark=None,
    )
    assert a_old and a_unm
    packs_2 = [_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:10:00Z", [w_old, w_unm])]
    c_fail, o_fail, _, _, _ = _run_reconcile(
        tmp_path / "two_for_one",
        monkeypatch,
        capsys,
        packs=packs_2,
        records=[r_old, r_unm],
        auths=[a_old, a_unm],
        wires={"older": 1},
    )
    assert c_fail == 1 and o_fail is not None and o_fail["problem_count"] == 1
    assert any("wire total" in p for p in o_fail["problems"])

    # Two requests (older=2 or older=1 + sync=1 or older=1 + other=1) pass.
    for good_wires in ({"older": 2}, {"older": 1, "sync": 1}, {"older": 1, "other": 1}, {"older": 5}):
        c_ok, o_ok, _, _, _ = _run_reconcile(
            tmp_path / f"ok_{'_'.join(sorted(good_wires))}",
            monkeypatch,
            capsys,
            packs=packs_2,
            records=[r_old, r_unm],
            auths=[a_old, a_unm],
            wires=good_wires,
        )
        assert c_ok == 0 and o_ok is not None and o_ok["problem_count"] == 0, good_wires

    # Per-wire deficit fails even when total wires are sufficient.
    c_pw, o_pw, _, _, _ = _run_reconcile(
        tmp_path / "per_wire_older",
        monkeypatch,
        capsys,
        packs=packs_2,
        records=[r_old, r_unm],
        auths=[a_old, a_unm],
        wires={"sync": 2},
    )
    assert c_pw == 1 and o_pw is not None
    assert any("wire older" in p for p in o_pw["problems"])

    # Other wire alone cannot cover a marked older winner.
    c_oth, o_oth, _, _, _ = _run_reconcile(
        tmp_path / "other_vs_older",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:10:00Z", [w_old])],
        records=[r_old],
        auths=[a_old],
        wires={"other": 1},
    )
    assert c_oth == 1 and o_oth is not None and any("wire older" in p for p in o_oth["problems"])

    # Other wire does cover an unmarked winner in the total sum.
    c_oth_u, o_oth_u, _, _, _ = _run_reconcile(
        tmp_path / "other_unmarked",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:10:00Z", [w_unm])],
        records=[r_unm],
        auths=[a_unm],
        wires={"other": 1},
    )
    assert c_oth_u == 0 and o_oth_u is not None and o_oth_u["problem_count"] == 0

    # 2. no_rules must NOT be added to total_wires (it double-counts async_v1).
    w_av1, r_av1, a_av1 = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-av1-1", "row-av1-1",
        origin="async_v1", acked="2026-12-23T01:00:00Z", mark="settle",
    )
    assert a_av1
    c_nr, o_nr, _, _, _ = _run_reconcile(
        tmp_path / "no_rules_double_count",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:10:00Z", [w_av1, w_unm])],
        records=[r_av1, r_unm],
        auths=[a_av1, a_unm],
        wires={"async_v1": 1, "no_rules": 1},
    )
    assert c_nr == 1 and o_nr is not None and o_nr["problem_count"] == 1
    assert any("wire total" in p for p in o_nr["problems"])
    assert o_nr["wires"] == {"async_v1": 1, "no_rules": 1}

    # 3. Drain winners (both marked and unmarked) did not come by the edge.
    w_md, r_md, a_md = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-md", "row-md",
        origin="drain", acked="2026-12-23T02:00:00Z", mark="settle",
    )
    w_ud, r_ud, a_ud = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-ud", "row-ud",
        origin="drain", acked="2026-12-23T02:05:00Z", mark=None,
    )
    assert a_md and a_ud
    c_dr, o_dr, _, _, _ = _run_reconcile(
        tmp_path / "drain_only",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T02:10:00Z", [w_md, w_ud])],
        records=[r_md, r_ud],
        auths=[a_md, a_ud],
        wires={},
    )
    assert c_dr == 0 and o_dr is not None
    assert o_dr["marked_winners_by_origin"] == {"drain": 1}
    assert o_dr["unmarked_winners"] == 1 and o_dr["unmarked_drain_winners"] == 1

    # 4. Per-wire deficit for sync and async_v1.
    w_sy, r_sy, a_sy = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-sy", "row-sy",
        origin="sync", acked="2026-12-23T02:00:00Z", mark="settle",
    )
    assert a_sy
    c_sy, o_sy, _, _, _ = _run_reconcile(
        tmp_path / "sync_short",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T02:10:00Z", [w_sy])],
        records=[r_sy],
        auths=[a_sy],
        wires={"older": 2},
    )
    assert c_sy == 1 and o_sy is not None and any("wire sync" in p for p in o_sy["problems"])

    # 5. --edge-answers (step 11): edge is allowed on marked rows only, and
    #    async_v1 must cover async_v1 + edge together (less their late bands).
    w_edge1, r_edge1, a_edge1 = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-edge-1", "row-edge-1",
        origin="edge", acked="2026-12-23T03:00:00Z", mark="settle",
        settle_origins=["edge", "async_v1"],
    )
    w_edge_late, r_edge_late, a_edge_late = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-edge-late", "row-edge-late",
        origin="edge", acked="2026-12-23T23:59:30Z", mark="settle",
        settle_origins=["edge"],
    )
    assert a_edge1 and a_edge_late
    step11_packs = [
        _pack_row("ws-1", "lease-a", 1, "2026-12-23T03:05:00Z", [w_av1, w_edge1, w_unm]),
        _pack_row("ws-1", "lease-a", 2, "2026-12-23T23:59:40Z", [w_edge_late]),
    ]
    step11_recs = [r_av1, r_edge1, r_unm, r_edge_late]
    step11_auths = [a_av1, a_edge1, a_unm, a_edge_late]

    # Without --edge-answers, edge origin fails.
    c_s10, o_s10, _, _, _ = _run_reconcile(
        tmp_path / "edge_off",
        monkeypatch,
        capsys,
        packs=step11_packs,
        records=step11_recs,
        auths=step11_auths,
        wires={"async_v1": 3},
        edge_answers=False,
    )
    assert c_s10 == 1 and o_s10 is not None
    assert any("unexpected edge origin" in p for p in o_s10["problems"])

    # With --edge-answers: need async_v1 >= 1 (async_v1) + 1 (non-late edge) = 2,
    # and total >= 3 (1 async_v1 + 1 non-late edge + 1 unmarked).
    c_s11_low_av1, o_s11_low_av1, _, _, _ = _run_reconcile(
        tmp_path / "edge_on_low_av1",
        monkeypatch,
        capsys,
        packs=step11_packs,
        records=step11_recs,
        auths=step11_auths,
        wires={"async_v1": 1, "older": 3},
        edge_answers=True,
    )
    assert c_s11_low_av1 == 1 and o_s11_low_av1 is not None
    assert any("wire async_v1" in p for p in o_s11_low_av1["problems"])

    c_s11_low_tot, o_s11_low_tot, _, _, _ = _run_reconcile(
        tmp_path / "edge_on_low_tot",
        monkeypatch,
        capsys,
        packs=step11_packs,
        records=step11_recs,
        auths=step11_auths,
        wires={"async_v1": 2},
        edge_answers=True,
    )
    assert c_s11_low_tot == 1 and o_s11_low_tot is not None
    assert any("wire total" in p for p in o_s11_low_tot["problems"])

    c_s11_ok, o_s11_ok, _, _, _ = _run_reconcile(
        tmp_path / "edge_on_ok",
        monkeypatch,
        capsys,
        packs=step11_packs,
        records=step11_recs,
        auths=step11_auths,
        wires={"async_v1": 2, "older": 1},
        edge_answers=True,
    )
    assert c_s11_ok == 0 and o_s11_ok is not None
    assert o_s11_ok["marked_winners_by_origin"] == {"async_v1": 1, "edge": 2}
    assert o_s11_ok["late_band"] == {"edge": 1}

    # Even with --edge-answers, edge is forbidden on unmarked winners, refunds,
    # load records, and short records.
    w_edge_unm, r_edge_unm, a_edge_unm = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-edge-unm", "row-edge-unm",
        origin="edge", acked="2026-12-23T04:00:00Z", mark=None,
    )
    assert a_edge_unm
    c_eu, o_eu, _, _, _ = _run_reconcile(
        tmp_path / "edge_unmarked",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T04:01:00Z", [w_edge_unm])],
        records=[r_edge_unm],
        auths=[a_edge_unm],
        wires={"async_v1": 1},
        edge_answers=True,
    )
    assert c_eu == 1 and o_eu is not None and o_eu["unmarked_winners"] == 0
    assert any("unmarked winner has edge origin" in p for p in o_eu["problems"])

    c_er, o_er, _, _, _ = _run_reconcile(
        tmp_path / "edge_refund",
        monkeypatch,
        capsys,
        packs=[
            _pack_row(
                "ws-1", "lease-a", 1, "2026-12-23T04:01:00Z",
                [{"a": "la-ref-edge", "kind": "refund", "charge": 0, "work": {"origin": "edge"}}],
            )
        ],
        records=[],
        auths=[],
        wires={},
        edge_answers=True,
    )
    assert c_er == 1 and o_er is not None
    assert any("la-ref-edge" in p and "edge" in p for p in o_er["problems"])

    w_edge_load, r_edge_load, _ = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-edge-load", origin="edge", load=True,
    )
    c_el, o_el, _, _, _ = _run_reconcile(
        tmp_path / "edge_load",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T04:01:00Z", [w_edge_load])],
        records=[r_edge_load],
        auths=[],
        wires={},
        edge_answers=True,
    )
    assert c_el == 1 and o_el is not None and o_el["load"] == 0

    # Malformed edge_wires.log lines are refused before SQL.
    for label, bad_wire_line in (
        ("missing prefix", 'wires={"async_v1":1}\n'),
        ("unknown wire", 'fastpath edge settles: arrived=1 wires={"bogus":1}\n'),
        ("negative count", 'fastpath edge settles: arrived=1 wires={"async_v1":-1}\n'),
        ("bool count", 'fastpath edge settles: arrived=1 wires={"async_v1":true}\n'),
        ("duplicate key", 'fastpath edge settles: arrived=1 wires={"async_v1":1,"async_v1":2}\n'),
    ):
        d = tmp_path / f"bad_wire_{label.replace(' ', '_')}"
        c_p, a_p, w_p = _write_reconcile_files(d)
        w_p.write_text(bad_wire_line, encoding="utf-8")
        sqls_w, _ = _install_fake_gcloud(monkeypatch, {
            "tr_lease_winners": [],
            "tr_lease_record": [],
            "tr_gateway_authorization": [],
            "tr_lease_quarantine": [],
        })
        res = settle_winners.main([
            "reconcile", "--start", DAY_START, "--end", DAY_END, "--through", DEFAULT_THROUGH,
            "--comparison", str(c_p), "--apart", str(a_p), "--wires", str(w_p),
        ])
        assert res == 2 and capsys.readouterr().out == "" and sqls_w == [], label


def test_reconcile_day_bounds_work_done_at_unmarked_late_band_and_moving_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A winner counts in the day only when both acked and work_done_at are at
    or after DAY_START; unmarked late-band boundaries work; whole-second day
    boundaries are enforced; and bounded index paging stops at T."""
    # 1. Clock-skewed pre-midnight work_done_at with post-midnight acked:
    #    checked for marks/origins, counted as out_of_day_winners, not in day.
    w_skew_m, r_skew_m, a_skew_m = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-skew-m", "row-skew-m",
        origin="async_v1", acked="2026-12-23T00:00:01Z", mark="settle",
    )
    w_skew_u, r_skew_u, a_skew_u = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-skew-u", "row-skew-u",
        origin="async_v1", acked="2026-12-23T00:00:02Z", mark=None,
    )
    w_exact, r_exact, a_exact = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-exact", "row-exact",
        origin="async_v1", acked="2026-12-23T00:00:00Z", mark="settle",
    )
    assert a_skew_m and a_skew_u and a_exact
    c_sk, o_sk, _, _, _ = _run_reconcile(
        tmp_path / "skew_clean",
        monkeypatch,
        capsys,
        packs=[
            _pack_row("ws-1", "lease-a", 1, "2026-12-22T23:59:59.999999999Z", [w_skew_m, w_skew_u]),
            _pack_row("ws-1", "lease-a", 2, "2026-12-23T00:00:00Z", [w_exact]),
        ],
        records=[r_skew_m, r_skew_u, r_exact],
        auths=[a_skew_m, a_skew_u, a_exact],
        wires={"async_v1": 1},
    )
    assert c_sk == 0 and o_sk is not None
    assert o_sk["marked_winners_by_origin"] == {"async_v1": 1}
    assert o_sk["unmarked_winners"] == 0
    assert o_sk["out_of_day_winners"] == 2

    # A fault on a pre-midnight work_done_at winner is still caught.
    bad_skew_auth = {**a_skew_m, "settle_origins": ["edge"]}
    c_skb, o_skb, _, _, _ = _run_reconcile(
        tmp_path / "skew_bad",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-22T23:59:59Z", [w_skew_m])],
        records=[r_skew_m],
        auths=[bad_skew_auth],
        wires={},
    )
    assert c_skb == 1 and o_skb is not None and o_skb["problem_count"] >= 1

    # 2. Unmarked late-band boundaries (Finding B.8).
    w_u_in, r_u_in, a_u_in = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-u-late-in", "row-u-late-in",
        origin="async_v1", acked="2026-12-23T23:59:00Z", mark=None,
    )
    w_u_after, r_u_after, a_u_after = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-u-late-after", "row-u-late-after",
        origin="older", acked="2026-12-23T23:59:59Z", mark=None,
    )
    w_u_before, r_u_before, a_u_before = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-u-late-before", "row-u-late-before",
        origin="async_v1", acked="2026-12-23T23:58:59.999999999Z", mark=None,
    )
    assert a_u_in and a_u_after and a_u_before
    # Both in-band unmarked winners pass with 0 wires.
    c_ul, o_ul, _, _, _ = _run_reconcile(
        tmp_path / "unm_late_in",
        monkeypatch,
        capsys,
        packs=[
            _pack_row("ws-1", "lease-a", 1, "2026-12-23T23:59:01Z", [w_u_in]),
            _pack_row("ws-1", "lease-a", 2, "2026-12-24T00:00:01Z", [w_u_after]),
        ],
        records=[r_u_in, r_u_after],
        auths=[a_u_in, a_u_after],
        wires={},
    )
    assert c_ul == 0 and o_ul is not None
    assert o_ul["unmarked_winners"] == 2 and o_ul["unmarked_late_band"] == 2

    # 1 ns before the late band does NOT enter unmarked_late_band and needs 1 wire.
    c_ub0, o_ub0, _, _, _ = _run_reconcile(
        tmp_path / "unm_late_before_0",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T23:59:01Z", [w_u_before])],
        records=[r_u_before],
        auths=[a_u_before],
        wires={},
    )
    assert c_ub0 == 1 and o_ub0 is not None
    assert o_ub0["unmarked_winners"] == 1 and o_ub0["unmarked_late_band"] == 0

    c_ub1, o_ub1, _, _, _ = _run_reconcile(
        tmp_path / "unm_late_before_1",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T23:59:01Z", [w_u_before])],
        records=[r_u_before],
        auths=[a_u_before],
        wires={"async_v1": 1},
    )
    assert c_ub1 == 0 and o_ub1 is not None and o_ub1["unmarked_late_band"] == 0

    # 3. Time argument validation: --start and --end must be whole-second UTC
    #    24 hours apart, and --through at or after --end.
    for label, s_arg, e_arg, t_arg, err_needle in (
        ("fractional start", "2026-12-23T00:00:00.000Z", DAY_END, DEFAULT_THROUGH, "invalid --start"),
        ("fractional start half", "2026-12-23T00:00:00.5Z", "2026-12-24T00:00:00.5Z", DEFAULT_THROUGH, "invalid --start"),
        ("fractional end", DAY_START, "2026-12-24T00:00:00.000Z", DEFAULT_THROUGH, "invalid --end"),
        ("not 24h", DAY_START, "2026-12-24T01:00:00Z", "2026-12-24T02:00:00Z", "invalid --end"),
        ("through before end", DAY_START, DAY_END, "2026-12-23T23:59:59Z", "invalid --through"),
    ):
        c_t, o_t, err_t, q_t, _ = _run_reconcile(
            tmp_path / f"time_{label.replace(' ', '_')}",
            monkeypatch,
            capsys,
            packs=[],
            records=[],
            auths=[],
            wires={},
            start=s_arg,
            end=e_arg,
            through=t_arg,
        )
        assert c_t == 2 and o_t is None and err_needle in err_t and q_t == [], (label, c_t, err_t)

    # 4. Moving-database bounded index paging: 450 rows in [DAY_START, T] plus
    #    boundary rows around read_start and T, with 200 new rows after T added
    #    after each index page; terminates in 3 index pages of 200.
    monkeypatch.setattr(settle_winners, "PACK_INDEX_PAGE", 200)
    base_ts = dt.datetime(2026, 12, 23, 1, 0, 0, tzinfo=dt.UTC)
    t_str = DEFAULT_THROUGH
    mov_packs: list[dict[str, Any]] = []
    mov_records: list[dict[str, Any]] = []
    mov_auths: list[dict[str, Any]] = []
    for idx in range(440):
        ts = (base_ts + dt.timedelta(seconds=idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        w_i, r_i, a_i = _reconcile_settle_fixture(
            f"ws-{idx:04d}", "lease-k4", f"la-k4-d-{idx:04d}", f"row-k4-d-{idx:04d}",
            origin="async_v1", acked=ts,
        )
        assert a_i is not None
        mov_packs.append(_pack_row(f"ws-{idx:04d}", "lease-k4", idx + 1, ts, [w_i]))
        mov_records.append(r_i)
        mov_auths.append(a_i)
    for idx in range(10):
        done_ts = t_str if idx == 9 else f"2026-12-24T00:14:{idx:02d}Z"
        w_i, r_i, a_i = _reconcile_settle_fixture(
            f"ws-t-{idx:04d}", "lease-k4", f"la-k4-t-{idx:04d}", f"row-k4-t-{idx:04d}",
            origin="async_v1", acked="2026-12-24T00:05:00Z",
        )
        assert a_i is not None
        mov_packs.append(_pack_row(f"ws-t-{idx:04d}", "lease-k4", idx + 1, done_ts, [w_i]))
        mov_records.append(r_i)
        mov_auths.append(a_i)
    for suffix, done_ts, acked_ts in (
        ("pre-day", "2026-12-22T23:59:31Z", "2026-12-22T23:59:30Z"),
        ("before-read", "2026-12-22T23:57:59Z", "2026-12-22T23:57:58Z"),
        ("just-after-t", "2026-12-24T00:15:00.000000001Z", "2026-12-24T00:10:00Z"),
    ):
        w_i, r_i, a_i = _reconcile_settle_fixture(
            "ws-k4-edge", "lease-k4", f"la-k4-{suffix}", f"row-k4-{suffix}",
            origin="async_v1", acked=acked_ts,
        )
        assert a_i is not None
        mov_packs.append(_pack_row("ws-k4-edge", "lease-k4", len(mov_packs) + 1, done_ts, [w_i]))
        mov_records.append(r_i)
        mov_auths.append(a_i)

    mov_tables = {
        "tr_lease_winners": mov_packs,
        "tr_lease_record": mov_records,
        "tr_gateway_authorization": mov_auths,
        "tr_lease_quarantine": [],
    }
    added_after_t = 0
    index_calls = 0

    def grow_after_t(sql: str) -> None:
        nonlocal added_after_t, index_calls
        if "FORCE_INDEX=tr_lease_winners_by_work" not in sql:
            return
        index_calls += 1
        assert index_calls <= 10, "unbounded pagination did not terminate"
        base_after = dt.datetime(2026, 12, 24, 0, 15, 1, tzinfo=dt.UTC) + dt.timedelta(seconds=added_after_t)
        for j in range(200):
            n = added_after_t + j
            ts_s = (base_after + dt.timedelta(seconds=j)).strftime("%Y-%m-%dT%H:%M:%SZ")
            w_p, r_p, a_p = _reconcile_settle_fixture(
                f"ws-post-{n:05d}", "lease-post", f"la-after-t-{n:05d}", f"row-after-t-{n:05d}",
                origin="async_v1", acked=ts_s,
            )
            assert a_p is not None
            mov_tables["tr_lease_winners"].append(_pack_row(f"ws-post-{n:05d}", "lease-post", n + 1, ts_s, [w_p]))
            mov_tables["tr_lease_record"].append(r_p)
            mov_tables["tr_gateway_authorization"].append(a_p)
        added_after_t += 200

    c_p, a_p, w_p = _write_reconcile_files(tmp_path / "moving_db", wires={"async_v1": 440})
    mov_sqls, _ = _install_fake_gcloud(monkeypatch, mov_tables, on_sql=grow_after_t)
    res_m = settle_winners.main([
        "reconcile", "--start", DAY_START, "--end", DAY_END, "--through", t_str,
        "--comparison", str(c_p), "--apart", str(a_p), "--wires", str(w_p),
    ])
    assert res_m == 0
    m_out = json.loads(capsys.readouterr().out)
    assert index_calls == 3
    assert m_out["marked_winners_by_origin"] == {"async_v1": 440}
    assert m_out["out_of_day_winners"] == 11
    assert m_out["problem_count"] == 0
    auth_sql_text = " ".join(s for s in mov_sqls if "tr_gateway_authorization" in s)
    assert "row-k4-pre-day" in auth_sql_text
    assert "row-k4-t-0009" in auth_sql_text
    assert "row-k4-before-read" not in auth_sql_text
    assert "row-k4-just-after-t" not in auth_sql_text
    assert "row-after-t-" not in auth_sql_text


def test_reconcile_payload_mark_preserves_json_type(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """JSON_QUERY(payload, '$.lease_mark') keeps the JSON type so non-string
    members (array, object, number, boolean) fail on both winner and apart rows,
    while JSON null matches an unmarked column."""
    bad_json_values: list[tuple[str, Any]] = [
        ("array", ["settle,hb"]),
        ("object", {"mark": "settle"}),
        ("number", 123),
        ("bool_true", True),
        ("bool_false", False),
    ]
    for label, bad_val in bad_json_values:
        # Unmarked winner row with non-string payload lease_mark must fail.
        w_u, r_u, a_u = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-jtype-u", "row-jtype-u",
            origin="async_v1", mark=None, payload_mark=bad_val,
        )
        assert a_u is not None
        code, out, _, _, _ = _run_reconcile(
            tmp_path / f"win_unm_{label}",
            monkeypatch,
            capsys,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_u])],
            records=[r_u],
            auths=[a_u],
            wires={"async_v1": 1},
        )
        assert code == 1 and out is not None and out["unmarked_winners"] == 0, (label, out)
        assert any("payload lease_mark is not a string" in p for p in out["problems"]), (label, out)

        # Marked winner row with non-string payload lease_mark must fail.
        w_m, r_m, a_m = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-jtype-m", "row-jtype-m",
            origin="async_v1", mark="settle", payload_mark=bad_val, settle_origins=["async_v1"],
        )
        assert a_m is not None
        code_m, out_m, _, _, _ = _run_reconcile(
            tmp_path / f"win_m_{label}",
            monkeypatch,
            capsys,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_m])],
            records=[r_m],
            auths=[a_m],
            wires={"async_v1": 1},
        )
        assert code_m == 1 and out_m is not None and out_m["marked_winners_by_origin"] == {}, (label, out_m)
        assert any("payload lease_mark is not a string" in p for p in out_m["problems"]), (label, out_m)

        # Apart-only row with NULL column and non-string payload lease_mark must fail.
        apart_bad: dict[str, Any] = {
            "authorization_id": "row-apart-jtype",
            "workspace_id": "ws-1",
            "lease_id": "lease-a",
            "lease_mark": None,
            "settled": False,
            "finalization_outcome": None,
            "settle_origins": None,
            "payload": json.dumps({"id": "row-apart-jtype", "lease_mark": bad_val}),
        }
        code_a, out_a, _, _, _ = _run_reconcile(
            tmp_path / f"apart_{label}",
            monkeypatch,
            capsys,
            packs=[],
            records=[],
            auths=[apart_bad],
            apart_ids=("row-apart-jtype",),
            wires={},
        )
        assert code_a == 1 and out_a is not None and out_a["problem_count"] == 1, (label, out_a)
        assert any("payload lease_mark is not a string" in p for p in out_a["problems"]), (label, out_a)

    # Explicit JSON null matches unmarked column, and disagrees with marked column.
    w_null, r_null, a_null = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-null", "row-null",
        origin="async_v1", mark=None, payload_mark=None,
    )
    assert a_null is not None
    c_null, o_null, _, _, _ = _run_reconcile(
        tmp_path / "json_null_ok",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_null])],
        records=[r_null],
        auths=[a_null],
        wires={"async_v1": 1},
    )
    assert c_null == 0 and o_null is not None and o_null["unmarked_winners"] == 1

    # Empty string payload lease_mark disagrees with NULL column.
    w_emp, r_emp, a_emp = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-emp", "row-emp",
        origin="async_v1", mark=None, payload_mark="",
    )
    assert a_emp is not None
    c_emp, o_emp, _, _, _ = _run_reconcile(
        tmp_path / "empty_str_mark",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_emp])],
        records=[r_emp],
        auths=[a_emp],
        wires={"async_v1": 1},
    )
    assert c_emp == 1 and o_emp is not None and any("!= payload lease_mark" in p for p in o_emp["problems"])


def test_reconcile_marked_and_unmarked_finalization_marks_origins_duplicates_and_acked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Checks marked-row finalization (Finding B.8), unmarked finalization,
    mark disagreements, non-settle marks, duplicate winners, unreadable acked,
    next-day faults, and the 20-problem cap."""
    # 1. Marked row NOT finalized as settled fails and is never counted (Finding B.8).
    for settled_val, outcome_val in (
        (False, None),
        (True, "refunded"),
        (True, "reaped_snapshot"),
        (True, "released"),
        (True, None),
        (False, "settled"),
    ):
        w_m, r_m, a_m = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-m-badfin", "row-m-badfin",
            origin="async_v1", mark="settle",
            settled=settled_val, finalization_outcome=outcome_val,
        )
        assert a_m is not None
        c_mf, o_mf, _, _, _ = _run_reconcile(
            tmp_path / f"marked_fin_{settled_val}_{outcome_val}",
            monkeypatch,
            capsys,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_m])],
            records=[r_m],
            auths=[a_m],
            wires={"async_v1": 1},
        )
        assert c_mf == 1 and o_mf is not None and o_mf["marked_winners_by_origin"] == {}
        assert any("marked winner not settled" in p for p in o_mf["problems"]), (settled_val, outcome_val, o_mf)

    # 2. Marked winner missing settle_origins or with mismatched origin fails.
    for bad_origins, needle in (
        (None, "marked winner missing settle_origins"),
        ([], "marked winner missing settle_origins"),
        (["older"], "!= pack origin"),
        (["edge"], "disallowed settle_origins"),
    ):
        w_o, r_o, a_o = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-m-orig", "row-m-orig",
            origin="async_v1", mark="settle", settle_origins=bad_origins,
        )
        assert a_o is not None
        c_o, o_o, _, _, _ = _run_reconcile(
            tmp_path / f"marked_orig_{needle[:8]}",
            monkeypatch,
            capsys,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_o])],
            records=[r_o],
            auths=[a_o],
            wires={"async_v1": 1},
        )
        assert c_o == 1 and o_o is not None and o_o["marked_winners_by_origin"] == {}
        assert any(needle in p for p in o_o["problems"]), (bad_origins, o_o)

    # 3. Winner and apart mark disagreements and non-settle marks fail.
    for col_mark, pay_mark, needle in (
        ("settle,hb", "settle,hb", "unexpected lease_mark"),
        ("settle", "settle,hb", "!= payload lease_mark"),
        ("settle", None, "!= payload lease_mark"),
        (None, "settle", "!= payload lease_mark"),
        (None, "settle,hb", "!= payload lease_mark"),
    ):
        w_mk, r_mk, a_mk = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-mk", "row-mk",
            origin="async_v1", mark=col_mark, payload_mark=pay_mark,
            settle_origins=["async_v1"] if col_mark == "settle" else None,
        )
        assert a_mk is not None
        c_mk, o_mk, _, _, _ = _run_reconcile(
            tmp_path / f"win_mk_{col_mark}_{pay_mark}",
            monkeypatch,
            capsys,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_mk])],
            records=[r_mk],
            auths=[a_mk],
            wires={"async_v1": 1},
        )
        assert c_mk == 1 and o_mk is not None
        assert o_mk["marked_winners_by_origin"] == {} and o_mk["unmarked_winners"] == 0
        assert any(needle in p and "row-mk" in p for p in o_mk["problems"])

        apart_payload: dict[str, Any] = {"id": "row-apart-mk"}
        if pay_mark is not None:
            apart_payload["lease_mark"] = pay_mark
        apart_row: dict[str, Any] = {
            "authorization_id": "row-apart-mk",
            "workspace_id": "ws-1",
            "lease_id": "lease-a",
            "lease_mark": col_mark,
            "settled": True,
            "finalization_outcome": "settled",
            "settle_origins": ["sync"] if col_mark is not None else None,
            "payload": json.dumps(apart_payload),
        }
        c_am, o_am, _, _, _ = _run_reconcile(
            tmp_path / f"apart_mk_{col_mark}_{pay_mark}",
            monkeypatch,
            capsys,
            packs=[],
            records=[],
            auths=[apart_row],
            apart_ids=("row-apart-mk",),
            wires={},
        )
        assert c_am == 1 and o_am is not None and o_am["problem_count"] == 1
        assert any("apart row-apart-mk" in p and needle in p for p in o_am["problems"])

    # 4. Unmarked winner valid and invalid finalizations.
    for settled_val, outcome_val, expect_ok in (
        (False, None, True),
        (True, "settled", True),
        (True, "refunded", False),
        (True, "reaped_snapshot", False),
        (True, "released", False),
        (True, None, False),
        (False, "refunded", False),
        (False, "settled", False),
    ):
        w_u, r_u, a_u = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-unm-fin", "row-unm-fin",
            origin="async_v1", mark=None, settled=settled_val, finalization_outcome=outcome_val,
        )
        assert a_u is not None
        c_uf, o_uf, _, _, _ = _run_reconcile(
            tmp_path / f"unm_fin_{settled_val}_{outcome_val}",
            monkeypatch,
            capsys,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_u])],
            records=[r_u],
            auths=[a_u],
            wires={"async_v1": 1},
        )
        if expect_ok:
            assert c_uf == 0 and o_uf is not None and o_uf["unmarked_winners"] == 1
        else:
            assert c_uf == 1 and o_uf is not None and o_uf["unmarked_winners"] == 0
            assert any("unmarked winner has unexpected finalization" in p for p in o_uf["problems"])

    # 5. Duplicate winners (conflicting origins and identical origins) fail
    #    without overwriting the first winner.
    w_d1, r_d1, a_d1 = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-dup", "row-dup", origin="async_v1",
    )
    assert a_d1 is not None
    w_d1_older = json.loads(json.dumps(w_d1))
    w_d1_older["work"]["origin"] = "older"
    c_dc, o_dc, _, _, _ = _run_reconcile(
        tmp_path / "dup_conflict",
        monkeypatch,
        capsys,
        packs=[
            _pack_row("ws-1", "lease-a", 1, "2026-12-23T01:00:00Z", [w_d1_older]),
            _pack_row("ws-1", "lease-a", 2, "2026-12-23T01:05:00Z", [w_d1]),
        ],
        records=[r_d1],
        auths=[a_d1],
        wires={"async_v1": 1},
    )
    assert c_dc == 1 and o_dc is not None and o_dc["problem_count"] == 2
    assert any("duplicate winner" in p for p in o_dc["problems"])
    assert any("row origin 'async_v1' != pack origin 'older'" in p for p in o_dc["problems"])

    c_ds, o_ds, _, _, _ = _run_reconcile(
        tmp_path / "dup_same",
        monkeypatch,
        capsys,
        packs=[
            _pack_row("ws-1", "lease-a", 1, "2026-12-23T01:00:00Z", [w_d1]),
            _pack_row("ws-1", "lease-a", 2, "2026-12-23T01:05:00Z", [w_d1]),
        ],
        records=[r_d1],
        auths=[a_d1],
        wires={"async_v1": 1},
    )
    assert c_ds == 1 and o_ds is not None and o_ds["problem_count"] == 1
    assert any("duplicate winner" in p for p in o_ds["problems"])

    # 6. Missing or unreadable work.acked fails.
    for bad_acked in ("MISSING", None, "not-a-timestamp", "0001-01-01T00:00:00Z"):
        w_ak, r_ak, a_ak = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-bad-ack", "row-bad-ack", origin="async_v1",
        )
        assert a_ak is not None
        if bad_acked == "MISSING":
            del w_ak["work"]["acked"]
        else:
            w_ak["work"]["acked"] = bad_acked
        c_ak, o_ak, _, _, _ = _run_reconcile(
            tmp_path / f"bad_acked_{bad_acked}",
            monkeypatch,
            capsys,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_ak])],
            records=[r_ak],
            auths=[a_ak],
            wires={"async_v1": 1},
        )
        assert c_ak == 1 and o_ak is not None and o_ak["problem_count"] == 1
        assert any("acked" in p for p in o_ak["problems"])

    # 7. Next-day winner read before T with a fault still fails.
    w_nd, r_nd, a_nd = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-nd", "row-nd",
        origin="async_v1", acked="2026-12-24T00:01:00Z", settle_origins=["edge"],
    )
    assert a_nd is not None
    c_nd, o_nd, _, _, _ = _run_reconcile(
        tmp_path / "next_day_fault",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-24T00:02:00Z", [w_nd])],
        records=[r_nd],
        auths=[a_nd],
        wires={},
    )
    assert c_nd == 1 and o_nd is not None and o_nd["problem_count"] == 2

    # 8. Problems output caps at 20 while problem_count reports the full count.
    many_missing = [
        _reconcile_settle_fixture("ws-1", "lease-a", f"la-m-{i:02d}", f"row-m-{i:02d}")[0]
        for i in range(25)
    ]
    c_25, o_25, _, _, _ = _run_reconcile(
        tmp_path / "cap_20",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", many_missing)],
        records=[],
        auths=[],
        wires={},
    )
    assert c_25 == 1 and o_25 is not None
    assert o_25["problem_count"] == 25 and len(o_25["problems"]) == 20


def test_reconcile_load_short_records_lease_binding_ws_validation_and_projections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Covers load generator records, short records, lease record and auth row
    binding, workspace/lease id validation across cursors, projection mutations,
    and failed gcloud calls."""
    # 1. Valid load records (sync and empty, charge 0 and 100) skip auth table.
    w_l1, r_l1, _ = _reconcile_settle_fixture("ws-1", "lease-a", "la-l1", origin="sync", charge=100, load=True)
    w_l2, r_l2, _ = _reconcile_settle_fixture("ws-1", "lease-a", "la-l2", origin="", charge=0, load=True)
    c_l, o_l, _, sqls_l, _ = _run_reconcile(
        tmp_path / "load_ok",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_l1, w_l2])],
        records=[r_l1, r_l2],
        auths=[],
        wires={},
    )
    assert c_l == 0 and o_l is not None and o_l["load"] == 2
    assert not any("tr_gateway_authorization" in s for s in sqls_l)

    for bad_origin in ("async_v1", "older", "drain"):
        w_lb, r_lb, _ = _reconcile_settle_fixture("ws-1", "lease-a", "la-lb", origin=bad_origin, load=True)
        c_lb, o_lb, _, _, _ = _run_reconcile(
            tmp_path / f"load_bad_{bad_origin}",
            monkeypatch,
            capsys,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_lb])],
            records=[r_lb],
            auths=[],
            wires={},
        )
        assert c_lb == 1 and o_lb is not None and o_lb["load"] == 0
        assert any("load generator record has unexpected origin" in p for p in o_lb["problems"])

    bad_load_bodies: list[tuple[str, dict[str, Any]]] = [
        ("extra_key", {"boot": "YQ==", "charge": 100, "request": "r1", "extra": 1}),
        ("null_v", {"boot": "YQ==", "charge": 100, "request": "r1", "v": None}),
        ("no_charge", {"boot": "YQ==", "request": "r1"}),
        ("no_boot", {"charge": 100, "request": "r1"}),
        ("empty_boot", {"boot": "", "charge": 100, "request": "r1"}),
        ("empty_request", {"boot": "YQ==", "charge": 100, "request": ""}),
        ("str_charge", {"boot": "YQ==", "charge": "100", "request": "r1"}),
        ("neg_charge", {"boot": "YQ==", "charge": -1, "request": "r1"}),
        ("float_charge", {"boot": "YQ==", "charge": 10.5, "request": "r1"}),
        ("int_boot", {"boot": 123, "charge": 100, "request": "r1"}),
        ("int_request", {"boot": "YQ==", "charge": 100, "request": 42}),
    ]
    for label, body_obj in bad_load_bodies:
        w_bl, r_bl, _ = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-bl", origin="sync",
            record_body_override=json.dumps(body_obj, separators=(",", ":")).encode("utf-8"),
        )
        c_bl, o_bl, _, _, _ = _run_reconcile(
            tmp_path / f"load_body_{label}",
            monkeypatch,
            capsys,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_bl])],
            records=[r_bl],
            auths=[],
            wires={},
        )
        assert c_bl == 1 and o_bl is not None and o_bl["load"] == 0
        assert any("names no valid row authorization" in p for p in o_bl["problems"]), (label, o_bl)

    # 2. Short records: clean (settled and open), bad pack origin, marked row,
    #    unmarked with settle_origins, and unsupported v=2.
    w_s1, r_s1, a_s1 = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-s1", "row-s1",
        origin="", mark=None, short=True, settled=True, finalization_outcome="settled",
    )
    w_s2, r_s2, a_s2 = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-s2", "row-s2",
        origin="", mark=None, short=True, settled=False, finalization_outcome=None,
    )
    assert a_s1 and a_s2
    c_sh, o_sh, _, _, _ = _run_reconcile(
        tmp_path / "short_ok",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_s1, w_s2])],
        records=[r_s1, r_s2],
        auths=[a_s1, a_s2],
        wires={"older": 2},
    )
    assert c_sh == 0 and o_sh is not None and o_sh["unmarked_winners"] == 2

    w_so, r_so, a_so = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-so", "row-so", origin="sync", mark=None, short=True,
    )
    assert a_so
    c_so, o_so, _, _, _ = _run_reconcile(
        tmp_path / "short_orig",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_so])],
        records=[r_so],
        auths=[a_so],
        wires={"sync": 1},
    )
    assert c_so == 1 and o_so is not None and o_so["unmarked_winners"] == 0
    assert any("short record has pack origin" in p for p in o_so["problems"])

    for pack_orig in ("", "async_v1"):
        w_sm, r_sm, a_sm = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-sm", "row-sm",
            origin=pack_orig, mark="settle", short=True, settle_origins=["async_v1"],
        )
        assert a_sm
        c_sm, o_sm, _, _, _ = _run_reconcile(
            tmp_path / f"short_mk_{pack_orig or 'empty'}",
            monkeypatch,
            capsys,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_sm])],
            records=[r_sm],
            auths=[a_sm],
            wires={"async_v1": 1},
        )
        assert c_sm == 1 and o_sm is not None and o_sm["marked_winners_by_origin"] == {}
        assert any("short record has marked row" in p for p in o_sm["problems"])

    w_su, r_su, a_su = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-su", "row-su",
        origin="", mark=None, short=True, settle_origins=["sync"],
    )
    assert a_su
    c_su, o_su, _, _, _ = _run_reconcile(
        tmp_path / "short_unm_orig",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_su])],
        records=[r_su],
        auths=[a_su],
        wires={"sync": 1},
    )
    assert c_su == 1 and o_su is not None and any("unmarked row carries settle_origins" in p for p in o_su["problems"])

    w_v2, r_v2, a_v2 = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-v2", "row-v2",
        record_body_override=json.dumps({"v": 2, "authorization_id": "row-v2"}).encode("utf-8"),
    )
    assert a_v2
    c_v2, o_v2, _, _, _ = _run_reconcile(
        tmp_path / "v2",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_v2])],
        records=[r_v2],
        auths=[a_v2],
        wires={"async_v1": 1},
    )
    assert c_v2 == 1 and o_v2 is not None and any("unsupported lease record version" in p for p in o_v2["problems"])

    # 3. Missing lease record (activity only), wrong workspace/lease/outcome,
    #    record naming no row, duplicate row claim, missing auth row, wrong auth lease.
    w_mr, r_mr, a_mr = _reconcile_settle_fixture("ws-1", "lease-a", "la-mr", "row-mr")
    assert a_mr
    c_mr, o_mr, _, _, _ = _run_reconcile(
        tmp_path / "missing_rec",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_mr])],
        records=[{**r_mr, "kind": "activity"}],
        auths=[a_mr],
        wires={},
    )
    assert c_mr == 1 and o_mr is not None and any("missing lease record" in p for p in o_mr["problems"])

    rec_cases: list[tuple[str, dict[str, Any], str]] = [
        ("other_ws", {"record_ws": "ws-other"}, "lease record belongs to"),
        ("other_lease", {"record_lease": "lease-other"}, "lease record belongs to"),
        ("refunded", {"record_outcome": "refunded"}, "lease record outcome"),
        ("reaped", {"record_outcome": "reaped_snapshot"}, "lease record outcome"),
        ("released", {"record_outcome": "released"}, "lease record outcome"),
    ]
    for label, overrides, needle in rec_cases:
        w_b, r_b, a_b = _reconcile_settle_fixture("ws-1", "lease-a", "la-b", "row-b", **overrides)
        assert a_b
        c_b, o_b, _, _, _ = _run_reconcile(
            tmp_path / f"rec_{label}",
            monkeypatch,
            capsys,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_b])],
            records=[r_b],
            auths=[a_b],
            wires={},
        )
        assert c_b == 1 and o_b is not None and o_b["problem_count"] == 1
        assert any(needle in p for p in o_b["problems"]), (label, o_b)

    for label, raw in (
        ("empty", b"{}"),
        ("missing_id", b'{"v":1,"kind":"settle"}'),
        ("bad_id", b'{"v":1,"authorization_id":"bad id!"}'),
        ("not_json", b"not-json"),
    ):
        w_n, r_n, _ = _reconcile_settle_fixture("ws-1", "lease-a", "la-no", "row-x", record_body_override=raw)
        c_n, o_n, _, _, _ = _run_reconcile(
            tmp_path / f"no_row_{label}",
            monkeypatch,
            capsys,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_n])],
            records=[r_n],
            auths=[],
            wires={},
        )
        assert c_n == 1 and o_n is not None
        assert any("lease record names no valid row authorization" in p for p in o_n["problems"])

    w_c1, r_c1, a_c1 = _reconcile_settle_fixture("ws-1", "lease-a", "la-c1", "row-shared")
    w_c2, r_c2, _ = _reconcile_settle_fixture("ws-1", "lease-a", "la-c2", "row-shared")
    assert a_c1
    c_cl, o_cl, _, _, _ = _run_reconcile(
        tmp_path / "dup_claim",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_c1, w_c2])],
        records=[r_c1, r_c2],
        auths=[a_c1],
        wires={"async_v1": 2},
    )
    assert c_cl == 1 and o_cl is not None and o_cl["marked_winners_by_origin"] == {}
    assert any("multiple settle winners name the same row" in p for p in o_cl["problems"])

    w_ma, r_ma, _ = _reconcile_settle_fixture("ws-1", "lease-a", "la-ma", "row-absent")
    c_ma, o_ma, _, _, _ = _run_reconcile(
        tmp_path / "miss_auth",
        monkeypatch,
        capsys,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_ma])],
        records=[r_ma],
        auths=[],
        wires={},
    )
    assert c_ma == 1 and o_ma is not None and any("missing authorization row" in p for p in o_ma["problems"])

    for row_ws, row_lease in (("ws-other", None), (None, "lease-other")):
        w_ra, r_ra, a_ra = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-ra", "row-ra", row_ws=row_ws, row_lease=row_lease,
        )
        assert a_ra
        c_ra, o_ra, _, _, _ = _run_reconcile(
            tmp_path / f"row_lease_{row_ws}_{row_lease}",
            monkeypatch,
            capsys,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_ra])],
            records=[r_ra],
            auths=[a_ra],
            wires={},
        )
        assert c_ra == 1 and o_ra is not None and any("authorization row belongs to" in p for p in o_ra["problems"])

    # 4. Edge-policy workspace ids across cursor pagination of 201 packs by 200, and
    #    invalid workspace or lease ids refused before follow-up SQL.
    monkeypatch.setattr(settle_winners, "PACK_INDEX_PAGE", 200)
    ws_ids = ["org:ws/1", "a.b+c@d:e/f_g-h"]
    ws_packs: list[dict[str, Any]] = []
    ws_recs: list[dict[str, Any]] = []
    ws_auths: list[dict[str, Any]] = []
    base = dt.datetime(2026, 12, 23, 1, 0, 0, tzinfo=dt.UTC)
    for idx in range(201):
        ws = ws_ids[0] if idx == 199 else ws_ids[idx % 2]
        done_ts = (base + dt.timedelta(seconds=idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        w_i, r_i, a_i = _reconcile_settle_fixture(
            ws, "lease-a", f"la-ws-{idx:04d}", f"row-ws-{idx:04d}",
            origin="async_v1", acked=done_ts,
        )
        assert a_i is not None
        ws_packs.append(_pack_row(ws, "lease-a", idx + 1, done_ts, [w_i]))
        ws_recs.append(r_i)
        ws_auths.append(a_i)
    c_ws, o_ws, _, ws_sqls, _ = _run_reconcile(
        tmp_path / "ws_201",
        monkeypatch,
        capsys,
        packs=ws_packs,
        records=ws_recs,
        auths=ws_auths,
        wires={"async_v1": 201},
    )
    assert c_ws == 0 and o_ws is not None and o_ws["marked_winners_by_origin"] == {"async_v1": 201}
    ws_index_sqls = [s for s in ws_sqls if "FORCE_INDEX=tr_lease_winners_by_work" in s]
    assert len(ws_index_sqls) == 2 and "workspace_id > 'org:ws/1'" in ws_index_sqls[1]

    for bad_ws, bad_lease in (
        ("org'bad", "lease-a"),
        ("ws with space", "lease-a"),
        ("", "lease-a"),
        ("w" * 65, "lease-a"),
        ("org:ws/1", "org:ws/1"),
        ("org:ws/1", "lease'bad"),
        ("org:ws/1", ""),
    ):
        c_bw, o_bw, err_bw, bw_sqls, _ = _run_reconcile(
            tmp_path / f"bad_ws_{len(bad_ws)}_{len(bad_lease)}",
            monkeypatch,
            capsys,
            packs=[*ws_packs[:199], _pack_row(bad_ws, bad_lease, 200, "2026-12-23T01:03:19Z", [{}]), ws_packs[200]],
            records=ws_recs,
            auths=ws_auths,
            wires={"async_v1": 201},
        )
        assert c_bw == 2 and o_bw is None and "invalid pack lease key" in err_bw
        assert not any("FROM tr_lease_winners WHERE" in s for s in bw_sqls)

    # 5. Projection enforcement: mutating any projected JSON column fails.
    w_p, r_p, a_p = _reconcile_settle_fixture("ws-1", "lease-a", "la-p1", "row-p1")
    w_pl, r_pl, _ = _reconcile_settle_fixture("ws-1", "lease-a", "la-pl", origin="sync", load=True)
    assert a_p is not None
    for old, new, label in (
        ("JSON_VALUE(body_s, '$.authorization_id') AS row_authorization_id", "NULL AS row_authorization_id", "row_aid"),
        ("JSON_VALUE(body_s, '$.v') AS body_v", "NULL AS body_v", "body_v"),
        ("FALSE), FALSE) AS is_load", "FALSE), FALSE) AND FALSE AS is_load", "is_load"),
        ("JSON_QUERY(payload, '$.lease_mark') AS payload_lease_mark", "NULL AS payload_lease_mark", "payload_mark"),
    ):
        def mutate_sql(s: str, o: str = old, n: str = new) -> str:
            return s.replace(o, n, 1)

        c_pm, o_pm, _, _, _ = _run_reconcile(
            tmp_path / f"proj_{label}",
            monkeypatch,
            capsys,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_p, w_pl])],
            records=[r_p, r_pl],
            auths=[a_p],
            wires={"async_v1": 1},
            sql_transform=mutate_sql,
        )
        assert c_pm == 1 and o_pm is not None and o_pm["problem_count"] >= 1, (label, o_pm)

    # 6. Failed gcloud call during reconcile exits 2 with nothing on stdout.
    c_gf, o_gf, err_gf, _, _ = _run_reconcile(
        tmp_path / "gcloud_fail",
        monkeypatch,
        capsys,
        packs=[],
        records=[],
        auths=[],
        wires={},
        fail_on_call=1,
    )
    assert c_gf == 2 and o_gf is None and "gcloud execute-sql exited 1" in err_gf
