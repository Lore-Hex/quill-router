"""Unit tests for trusted_router.sealed_start."""

from __future__ import annotations

import re
import unittest
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from typing import Any

from trusted_router import sealed_start

Hold = sealed_start.Hold
MAX_MICRO = sealed_start.MAX_MICRO
MIN_MICRO = sealed_start.MIN_MICRO
start_held = sealed_start.start_held


class _FakeParamTypes:
    STRING = "SPANNER_STRING"
    INT64 = "SPANNER_INT64"
    TIMESTAMP = "SPANNER_TIMESTAMP"


class _FakeTx:
    def __init__(self, result: Any = 1, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def execute_update(
        self,
        dml: str,
        *,
        params: dict[str, Any] | None = None,
        param_types: dict[str, Any] | None = None,
    ) -> Any:
        self.calls.append((dml, dict(params or {}), dict(param_types or {})))
        if self.error is not None:
            raise self.error
        return self.result


class _NanoDatetime(datetime):
    """Minimal datetime subclass resembling DatetimeWithNanoseconds."""

    nanosecond: int

    def __new__(cls, *args: Any, nanosecond: int = 0, **kwargs: Any) -> _NanoDatetime:
        obj = super().__new__(cls, *args, **kwargs)
        obj.nanosecond = nanosecond
        return obj


class _ZeroOffsetNonZeroDst(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta:
        return timedelta(0)

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=1)

    def tzname(self, dt: datetime | None) -> str:
        return "DST0"


class _NullOffsetTz(tzinfo):
    def utcoffset(self, dt: datetime | None) -> None:
        return None

    def dst(self, dt: datetime | None) -> None:
        return None

    def tzname(self, dt: datetime | None) -> str:
        return "NONE"


class _IntSubclass(int):
    pass


class _StrSubclass(str):
    pass


class _HoldSubclass(Hold):
    def valid(self) -> bool:
        return True


def _valid_hold(**overrides: Any) -> Hold:
    base = Hold(
        reservation="sbc-" + "0123456789abcdef" * 2,
        authorization="auth_01-abc.def:9",
        workspace="ws-01_prod.main",
        account="a" * 64,
        run_id="1" * 64,
        reference="2" * 64,
        fingerprint="3" * 64,
        commitment="4" * 64,
        model_id="vendor/model-2.5:preview",
        provider="provider-a_1",
        maximum=1_000_000,
    )
    return replace(base, **overrides) if overrides else base


class SealedStartTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pt = _FakeParamTypes()
        self.until = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)

    def test_single_statement_and_exact_param_bindings(self) -> None:
        tx = _FakeTx(result=1)
        hold = _valid_hold()

        result = start_held(tx, self.pt, hold=hold, until=self.until)

        self.assertIs(result, self.until)
        self.assertEqual(len(tx.calls), 1)
        sql, params, param_types = tx.calls[0]
        self.assertIs(sql, sealed_start._START_HELD_SQL)
        self.assertNotIn(";", sql)

        sql_params = set(re.findall(r"@([a-z_]+)", sql))
        expected_params = {
            "reservation": hold.reservation,
            "authorization": hold.authorization,
            "workspace": hold.workspace,
            "account": hold.account,
            "run_id": hold.run_id,
            "reference": hold.reference,
            "fingerprint": hold.fingerprint,
            "commitment": hold.commitment,
            "model_id": hold.model_id,
            "provider": hold.provider,
            "maximum": hold.maximum,
            "until": self.until,
        }
        expected_types = {
            "reservation": self.pt.STRING,
            "authorization": self.pt.STRING,
            "workspace": self.pt.STRING,
            "account": self.pt.STRING,
            "run_id": self.pt.STRING,
            "reference": self.pt.STRING,
            "fingerprint": self.pt.STRING,
            "commitment": self.pt.STRING,
            "model_id": self.pt.STRING,
            "provider": self.pt.STRING,
            "maximum": self.pt.INT64,
            "until": self.pt.TIMESTAMP,
        }
        self.assertEqual(params, expected_params)
        self.assertEqual(param_types, expected_types)
        self.assertEqual(sql_params, set(expected_params))

    def test_nano_datetime_subclass_preserved(self) -> None:
        tx = _FakeTx(result=1)
        until = _NanoDatetime(2026, 6, 1, 12, 0, 0, nanosecond=987654321, tzinfo=UTC)

        result = start_held(tx, self.pt, hold=_valid_hold(), until=until)

        self.assertIs(result, until)
        self.assertEqual(len(tx.calls), 1)
        self.assertIs(tx.calls[0][1]["until"], until)

    def test_boundary_values_accepted(self) -> None:
        for hold in (
            _valid_hold(
                authorization="a",
                workspace="w",
                account="k",
                model_id="m",
                provider="p",
                maximum=MIN_MICRO,
            ),
            _valid_hold(
                authorization="a" * 64,
                workspace="w" * 64,
                account="k" * 64,
                model_id="m" * 256,
                provider="p" * 64,
                maximum=MAX_MICRO,
            ),
        ):
            tx = _FakeTx(result=1)
            result = start_held(tx, self.pt, hold=hold, until=self.until)
            self.assertIs(result, self.until)
            self.assertEqual(len(tx.calls), 1)

    def test_count_bounds_require_exact_int_one(self) -> None:
        for bad_count in (0, 2, -1, 100, True, False, None, "1", 1.0, _IntSubclass(1)):
            with self.subTest(bad_count=bad_count):
                tx = _FakeTx(result=bad_count)
                result = start_held(tx, self.pt, hold=_valid_hold(), until=self.until)
                self.assertIsNone(result)
                self.assertEqual(len(tx.calls), 1)

    def test_malformed_hold_refused_before_statement(self) -> None:
        bad_holds: list[tuple[str, Any]] = [
            ("none", None),
            ("dict", {"reservation": "sbc-" + "0" * 32}),
            (
                "hold_subclass",
                _HoldSubclass(
                    reservation="bad",
                    authorization="a",
                    workspace="w",
                    account="k",
                    run_id="1" * 64,
                    reference="2" * 64,
                    fingerprint="3" * 64,
                    commitment="4" * 64,
                    model_id="m",
                    provider="p",
                    maximum=1,
                ),
            ),
            ("reservation_empty", _valid_hold(reservation="")),
            ("reservation_prefix", _valid_hold(reservation="SBC-" + "0" * 32)),
            ("reservation_upper", _valid_hold(reservation="sbc-" + "A" * 32)),
            ("reservation_short", _valid_hold(reservation="sbc-" + "0" * 31)),
            ("reservation_long", _valid_hold(reservation="sbc-" + "0" * 33)),
            ("reservation_newline", _valid_hold(reservation="sbc-" + "0" * 32 + "\n")),
            ("reservation_str_sub", _valid_hold(reservation=_StrSubclass("sbc-" + "0" * 32))),
            ("auth_empty", _valid_hold(authorization="")),
            ("auth_long", _valid_hold(authorization="a" * 65)),
            ("auth_space", _valid_hold(authorization="auth 1")),
            ("auth_slash", _valid_hold(authorization="auth/1")),
            ("auth_non_ascii", _valid_hold(authorization="auth-\u00e9")),
            ("workspace_empty", _valid_hold(workspace="")),
            ("workspace_long", _valid_hold(workspace="w" * 65)),
            ("workspace_space", _valid_hold(workspace="ws 1")),
            ("workspace_newline", _valid_hold(workspace="ws\n")),
            ("account_empty", _valid_hold(account="")),
            ("account_long", _valid_hold(account="k" * 65)),
            ("account_space", _valid_hold(account="acct 1")),
            ("account_non_ascii", _valid_hold(account="acct-\u00e9")),
            ("run_id_short", _valid_hold(run_id="1" * 63)),
            ("run_id_upper", _valid_hold(run_id="A" * 64)),
            ("run_id_non_hex", _valid_hold(run_id="g" * 64)),
            ("run_id_newline", _valid_hold(run_id="1" * 64 + "\n")),
            ("reference_short", _valid_hold(reference="2" * 63)),
            ("reference_upper", _valid_hold(reference="B" * 64)),
            ("fingerprint_long", _valid_hold(fingerprint="3" * 65)),
            ("fingerprint_upper", _valid_hold(fingerprint="C" * 64)),
            ("commitment_short", _valid_hold(commitment="4" * 63)),
            ("commitment_upper", _valid_hold(commitment="D" * 64)),
            ("model_empty", _valid_hold(model_id="")),
            ("model_long", _valid_hold(model_id="m" * 257)),
            ("model_space", _valid_hold(model_id="model 1")),
            ("model_ctrl", _valid_hold(model_id="model\x1f")),
            ("model_del", _valid_hold(model_id="model\x7f")),
            ("model_non_ascii", _valid_hold(model_id="model-\u00e9")),
            ("provider_empty", _valid_hold(provider="")),
            ("provider_long", _valid_hold(provider="p" * 65)),
            ("provider_space", _valid_hold(provider="prov 1")),
            ("provider_tab", _valid_hold(provider="prov\t1")),
            ("provider_non_ascii", _valid_hold(provider="prov-\u00e9")),
            ("max_zero", _valid_hold(maximum=0)),
            ("max_neg", _valid_hold(maximum=-1)),
            ("max_overflow", _valid_hold(maximum=(1 << 53) + 1)),
            ("max_bool_true", _valid_hold(maximum=True)),
            ("max_bool_false", _valid_hold(maximum=False)),
            ("max_float", _valid_hold(maximum=1.0)),  # type: ignore[arg-type]
            ("max_str", _valid_hold(maximum="1")),  # type: ignore[arg-type]
            ("max_int_sub", _valid_hold(maximum=_IntSubclass(1))),
        ]
        for label, bad in bad_holds:
            with self.subTest(label=label):
                tx = _FakeTx(result=1)
                result = start_held(tx, self.pt, hold=bad, until=self.until)
                self.assertIsNone(result)
                self.assertEqual(tx.calls, [])

    def test_non_utc_or_invalid_until_refused_before_statement(self) -> None:
        bad_untils: list[tuple[str, Any]] = [
            ("naive", datetime(2026, 6, 1, 12, 0, 0)),
            ("plus_one_hour", datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone(timedelta(hours=1)))),
            ("minus_one_sec", datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone(timedelta(seconds=-1)))),
            ("nonzero_dst", datetime(2026, 6, 1, 12, 0, 0, tzinfo=_ZeroOffsetNonZeroDst())),
            ("null_offset", datetime(2026, 6, 1, 12, 0, 0, tzinfo=_NullOffsetTz())),
            ("fold_one", datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC, fold=1)),
            ("date_only", date(2026, 6, 1)),
            ("string", "2026-06-01T12:00:00Z"),
            ("none", None),
        ]
        for label, bad_until in bad_untils:
            with self.subTest(label=label):
                tx = _FakeTx(result=1)
                result = start_held(tx, self.pt, hold=_valid_hold(), until=bad_until)
                self.assertIsNone(result)
                self.assertEqual(tx.calls, [])

    def test_database_error_propagates(self) -> None:
        class _DbAborted(RuntimeError):
            pass

        err = _DbAborted("transaction aborted")
        tx = _FakeTx(error=err)

        with self.assertRaises(_DbAborted) as ctx:
            start_held(tx, self.pt, hold=_valid_hold(), until=self.until)

        self.assertIs(ctx.exception, err)
        self.assertEqual(len(tx.calls), 1)

    def test_hold_is_frozen_and_omits_fields_from_repr(self) -> None:
        hold = _valid_hold()
        with self.assertRaises(FrozenInstanceError):
            hold.maximum = 2  # type: ignore[misc]

        for text in (repr(hold), str(hold)):
            for secret in (
                hold.reservation,
                hold.authorization,
                hold.workspace,
                hold.account,
                hold.run_id,
                hold.reference,
                hold.fingerprint,
                hold.commitment,
                hold.model_id,
                hold.provider,
            ):
                self.assertNotIn(secret, text)


if __name__ == "__main__":
    unittest.main()
