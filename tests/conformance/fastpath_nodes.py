"""Python driver for the Go fastpath test server (TestServeForPython).

Builds the Go service test binary once per session with `go test -c`, starts it
against the Spanner emulator database owned by the conformance fixture, and
exposes its JSON-line stdin/stdout commands as methods on FastpathNodes.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import IO, Any

from tests.patience import HANG

ROOT = Path(__file__).resolve().parents[2]
FASTPATH_DIR = ROOT / "fastpath"
DEFAULT_ENVELOPE_KEY = b"k" * 32
REPLY_HANG_GUARD_SECONDS = 300.0

FAULT_TEST_CLASSNAME = "tests.conformance.test_fastpath_faults_native"
REQUIRED_FAULT_CASES: tuple[str, ...] = (
    "test_marked_stream_matches_python_rows_and_followups[spanner-emulator-older]",
    "test_marked_stream_matches_python_rows_and_followups[spanner-emulator-async-v1]",
    "test_non_stream_request_is_unmarked_and_written_by_python[spanner-emulator]",
    "test_marked_stream_refund_before_first_heartbeat[spanner-emulator]",
    "test_duplicate_and_competing_settle_keeps_first_winner[spanner-emulator-older]",
    "test_duplicate_and_competing_settle_keeps_first_winner[spanner-emulator-async-v1]",
    "test_late_settle_after_owner_reap_answers_reap_winner[spanner-emulator-older]",
    "test_late_settle_after_owner_reap_answers_reap_winner[spanner-emulator-async-v1]",
    "test_graceful_owner_stop_hands_off_and_drains_without_alert[spanner-emulator]",
    "test_killed_owner_drains_live_settles_and_closes_by_time[spanner-emulator]",
    "test_unreachable_front_doors_retry_then_settle_on_restart[spanner-emulator]",
    "test_abandoned_gateway_reaps_and_reconciles[spanner-emulator-serving]",
    "test_abandoned_gateway_reaps_and_reconciles[spanner-emulator-killed]",
    "test_authority_epoch_and_journal_region_change[spanner-emulator-epoch]",
    "test_authority_epoch_and_journal_region_change[spanner-emulator-journal_region]",
)


CORPUS_TEST_CLASSNAME = "tests.conformance.test_fastpath_corpus_native"
REQUIRED_CORPUS_CASES: tuple[str, ...] = (
    "test_corpus_cases_are_all_accounted_for",
    "test_corpus_vector_rows_match_seeded_helpers",
    "test_corpus_live_endpoints_match_handler_catalog",
    "test_edge_settle_vectors_match_async_v1_corpus",
    "test_asyncsettle_compose_auditor_and_estimator_match_async_v1_corpus",
    "test_mutated_recorded_answer_fails_go_tests",
    "test_duplicated_vector_case_fails_name_check",
    "test_checked_in_vectors_pass_without_env_var",
)


def _verify_junit(
    xml_path: str | Path,
    *,
    label: str,
    expected_classname: str,
    required_cases: tuple[str, ...],
) -> list[str]:
    root = ET.parse(xml_path).getroot()  # noqa: S314 - parses pytest's own local JUnit output.
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    if not suites:
        raise AssertionError(f"no testsuite elements in {xml_path}")
    for suite in suites:
        for attr in ("skipped", "failures", "errors"):
            if int(suite.get(attr, "0")) != 0:
                raise AssertionError(f"{label} testsuite reported {attr}={suite.get(attr)}")
    cases = [case for suite in suites for case in suite.findall("testcase")]
    bad = [
        case.get("name", "")
        for case in cases
        if case.find("skipped") is not None
        or case.find("failure") is not None
        or case.find("error") is not None
    ]
    if bad:
        raise AssertionError(f"{label} tests did not all pass: {bad}")
    wrong_class = [
        (case.get("classname"), case.get("name"))
        for case in cases
        if case.get("classname") != expected_classname
    ]
    if wrong_class:
        raise AssertionError(f"unexpected {label} test classnames: {wrong_class}")
    seen = [case.get("name", "") for case in cases]
    expected = list(required_cases)
    if sorted(seen) != sorted(expected) or len(seen) != len(expected):
        missing = sorted(set(expected) - set(seen))
        extra = sorted(set(seen) - set(expected))
        raise AssertionError(
            f"{label} test matrix mismatch: count={len(seen)} expected={len(expected)} "
            f"missing={missing} extra={extra}"
        )
    return seen


# The parts of ci.yml's fastpath-faults job, each on a runner of its own: the
# class name of a part's tests in a JUnit report, and its cases. The faults
# took six minutes as one part.
FAULT_PARTS = 3
PARTS: dict[str, tuple[str, tuple[str, ...]]] = {
    **{f"faults-{part}": (FAULT_TEST_CLASSNAME, REQUIRED_FAULT_CASES[part - 1::FAULT_PARTS])
       for part in range(1, FAULT_PARTS + 1)},
    "corpus": (CORPUS_TEST_CLASSNAME, REQUIRED_CORPUS_CASES),
}


def part_cases(part: str) -> list[str]:
    """pytest's IDs of the part's cases."""
    classname, cases = PARTS[part]
    return [f"{classname.replace('.', '/')}.py::{case}" for case in cases]


def verify_part(part: str, xml_path: str | Path) -> list[str]:
    """Verify a JUnit report ran exactly the part's cases with no skips,
    failures, or errors."""
    classname, cases = PARTS[part]
    return _verify_junit(xml_path, label=part, expected_classname=classname, required_cases=cases)


def build_serve_binary(output_dir: Path) -> Path:
    """Compile the fastpath/internal/service test binary once into output_dir."""
    go_bin = shutil.which("go")
    if go_bin is None:
        raise RuntimeError("go toolchain not found")
    binary = output_dir / "service.test"
    env = dict(os.environ)
    env["GOPROXY"] = "off"
    env["GOSUMDB"] = "off"
    env["GOTOOLCHAIN"] = "local"
    subprocess.run(  # noqa: S603 - compiles the repo's own Go test binary with fixed arguments.
        [go_bin, "test", "-c", "-o", str(binary), "./internal/service"],
        cwd=FASTPATH_DIR,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return binary


def _b64url_decode(part: str) -> bytes:
    padding = "=" * (-len(part) % 4)
    return base64.urlsafe_b64decode(part + padding)


class FastpathNodes:
    """Handle to a running TestServeForPython subprocess."""

    def __init__(
        self,
        binary: Path,
        *,
        database_path: str,
        envelope_key: bytes = DEFAULT_ENVELOPE_KEY,
        reply_timeout: float = REPLY_HANG_GUARD_SECONDS,
    ) -> None:
        self.envelope_key = envelope_key
        self._binary = binary
        self._reply_timeout = float(reply_timeout)
        self._stdout_buf = bytearray()
        self._timed_out = False
        env = dict(os.environ)
        # Leave FASTPATH_SPANNER_EMULATOR unset so service_test.go's TestMain
        # neither creates nor deletes an emulator instance or database.
        env.pop("FASTPATH_SPANNER_EMULATOR", None)
        env.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
        env.pop("GCP_SERVICE_ACCOUNT_KEY_JSON", None)
        env["FASTPATH_SERVE_DATABASE"] = database_path
        env["FASTPATH_SERVE_KEY"] = base64.b64encode(envelope_key).decode("ascii")

        self._stderr: IO[bytes] = tempfile.TemporaryFile(mode="w+b")
        self._proc = subprocess.Popen(  # noqa: S603 - launches the test binary built by build_serve_binary.
            [str(binary), "-test.run=^TestServeForPython$", "-test.timeout=30m"],
            cwd=FASTPATH_DIR,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr,
        )
        try:
            ready = self._read_json(waiting_for="server startup")
        except Exception:
            self.close(ignore_exit=True)
            raise
        nodes = ready.get("nodes")
        if not isinstance(nodes, list) or len(nodes) != 2:
            self.close(ignore_exit=True)
            raise RuntimeError(f"unexpected startup line from fastpath server: {ready!r}")
        self.addresses: tuple[str, str] = (str(nodes[0]), str(nodes[1]))
        self._running: set[str] = set(self.addresses)
        self.clock_advanced: bool = False

    def _stderr_text(self) -> str:
        self._stderr.flush()
        self._stderr.seek(0)
        return self._stderr.read().decode("utf-8", errors="replace")

    def _kill_on_timeout(self) -> None:
        self._timed_out = True
        if self._proc.poll() is None:
            self._proc.kill()
            try:
                self._proc.wait(timeout=HANG)
            except subprocess.TimeoutExpired:
                pass

    def _read_line(self, *, waiting_for: str) -> str:
        assert self._proc.stdout is not None
        fd = self._proc.stdout.fileno()
        deadline = time.monotonic() + self._reply_timeout
        while True:
            nl = self._stdout_buf.find(b"\n")
            if nl != -1:
                raw = bytes(self._stdout_buf[: nl + 1])
                del self._stdout_buf[: nl + 1]
                return raw.decode("utf-8")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._kill_on_timeout()
                raise TimeoutError(
                    f"fastpath server did not reply within {self._reply_timeout:.0f}s "
                    f"while waiting for {waiting_for}; stderr:\n{self._stderr_text()}"
                )
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                if self._stdout_buf:
                    raw = bytes(self._stdout_buf)
                    self._stdout_buf.clear()
                    return raw.decode("utf-8")
                return ""
            self._stdout_buf.extend(chunk)

    def _read_json(self, *, waiting_for: str) -> dict[str, Any]:
        line = self._read_line(waiting_for=waiting_for)
        if not line:
            try:
                code: int | None = self._proc.wait(timeout=HANG)
            except subprocess.TimeoutExpired:
                code = self._proc.poll()
            raise RuntimeError(
                f"fastpath server closed stdout while waiting for {waiting_for} "
                f"(exit={code}); stderr:\n{self._stderr_text()}"
            )
        try:
            decoded = json.loads(line)
        except json.JSONDecodeError as exc:
            try:
                code = self._proc.wait(timeout=HANG)
            except subprocess.TimeoutExpired:
                code = self._proc.poll()
            rest = ""
            if code is not None and self._proc.stdout is not None:
                rest = (bytes(self._stdout_buf) + self._proc.stdout.read()).decode("utf-8", errors="replace")
                self._stdout_buf.clear()
            raise RuntimeError(
                f"fastpath server wrote non-JSON while waiting for {waiting_for} "
                f"(exit={code}):\n{line}{rest}\nstderr:\n{self._stderr_text()}"
            ) from exc
        if not isinstance(decoded, dict):
            raise RuntimeError(f"fastpath server wrote non-object JSON: {line!r}")
        return decoded

    def _send(self, payload: dict[str, Any]) -> dict[str, Any]:
        assert self._proc.stdin is not None
        waiting_for = f"command {payload!r}"
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            self._proc.stdin.write(encoded)
            self._proc.stdin.flush()
        except BrokenPipeError:
            pass
        answer = self._read_json(waiting_for=waiting_for)
        if not answer.get("ok"):
            raise RuntimeError(
                f"fastpath server refused {payload!r}: {answer!r}; stderr:\n{self._stderr_text()}"
            )
        return answer

    def stop(self, node: str) -> None:
        """Stop an admission node gracefully with its hand-off."""
        self._send({"cmd": "stop", "node": node})
        self._running.discard(node)

    def kill(self, node: str) -> None:
        """End an admission node with no hand-off, as a kill does."""
        self._send({"cmd": "kill", "node": node})
        self._running.discard(node)

    def start(self, node: str) -> None:
        """Start a stopped or killed admission node again at its address."""
        self._send({"cmd": "start", "node": node})
        self._running.add(node)

    def stop_auditor(self) -> None:
        """Stop the auditor member so settled holds wait to project into Spanner."""
        self._send({"cmd": "stop_auditor"})

    def start_auditor(self) -> None:
        """Start the auditor member again so queued settles project into Spanner."""
        self._send({"cmd": "start_auditor"})

    def advance(self, seconds: float) -> None:
        """Advance both admission nodes' owner clocks and the auditor's clock."""
        if seconds < 0:
            raise ValueError("seconds must be non-negative")
        self._send({"cmd": "advance", "seconds": float(seconds)})
        if seconds > 0:
            self.clock_advanced = True

    def ensure_all_running(self) -> None:
        """Start any admission node that is not currently running."""
        for address in self.addresses:
            if address not in self._running:
                self.start(address)

    def alerts(self) -> list[dict[str, str]]:
        """Return every alert recorded by the Go nodes and auditor so far."""
        answer = self._send({"cmd": "alerts"})
        return list(answer["alerts"])

    def leases(self, workspace: str) -> dict[str, Any]:
        """Read a workspace's leases, books, and accounting checks from Go."""
        return self._send({"cmd": "leases", "workspace": workspace})

    def clock(self) -> dt.datetime:
        """Read the Go nodes' and auditor's current injected UTC clock."""
        answer = self._send({"cmd": "clock"})
        return dt.datetime.fromisoformat(str(answer["now"])).astimezone(dt.UTC)

    def wait_tick(self, lease_id: str, after: dt.datetime) -> dt.datetime | None:
        """Wait until the auditor acknowledges a tick for lease_id at or after
        after, or return None early if the lease has already closed."""
        after_utc = after.astimezone(dt.UTC) if after.tzinfo is not None else after.replace(tzinfo=dt.UTC)
        answer = self._send({
            "cmd": "wait_tick",
            "lease": lease_id,
            "after": after_utc.isoformat().replace("+00:00", "Z"),
        })
        if answer.get("closed"):
            return None
        return dt.datetime.fromisoformat(str(answer["tick_at"])).astimezone(dt.UTC)

    def verify_default_window_expiry(self) -> None:
        """Run the isolated Go check of production Defaults().Store 30-second expiry."""
        env = dict(os.environ)
        env["FASTPATH_SPANNER_EMULATOR"] = "1"
        env.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
        env.pop("GCP_SERVICE_ACCOUNT_KEY_JSON", None)
        result = subprocess.run(  # noqa: S603 - launches the test binary built by build_serve_binary.
            [
                str(self._binary),
                "-test.run=^TestServeDefaultWindowExpiry$",
                "-test.v",
                "-test.count=1",
                "-test.timeout=5m",
            ],
            cwd=FASTPATH_DIR,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0 or "--- PASS: TestServeDefaultWindowExpiry" not in result.stdout:
            raise AssertionError(
                f"default window expiry check failed (exit={result.returncode}):\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )

    def open_envelope(self, sealed: str) -> dict[str, Any]:
        """Verify and decode a sealed v1 fastpath envelope using the shared key."""
        parts = sealed.split(".")
        if len(parts) != 3 or parts[0] != "v1":
            raise ValueError("unexpected envelope format")
        payload = _b64url_decode(parts[1])
        sig = _b64url_decode(parts[2])
        mac = hmac.new(self.envelope_key, b"v1\x00" + payload, hashlib.sha256).digest()
        if not hmac.compare_digest(sig, mac):
            raise ValueError("envelope seal verification failed")
        decoded = json.loads(payload.decode("utf-8"))
        if not isinstance(decoded, dict):
            raise ValueError("envelope payload must be a JSON object")
        return decoded

    def close(self, *, ignore_exit: bool = False) -> None:
        """End the server by closing stdin and wait for clean shutdown."""
        ignore = ignore_exit or self._timed_out
        try:
            if self._proc.stdin is not None and not self._proc.stdin.closed:
                try:
                    self._proc.stdin.close()
                except OSError:
                    pass
            try:
                code = self._proc.wait(timeout=300)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=HANG)
                if not ignore:
                    raise RuntimeError(
                        f"fastpath server did not exit on EOF; stderr:\n{self._stderr_text()}"
                    ) from None
                return
            if code != 0 and not ignore:
                raise RuntimeError(
                    f"fastpath server exited with {code}; stderr:\n{self._stderr_text()}"
                )
        finally:
            if self._proc.stdout is not None and not self._proc.stdout.closed:
                self._proc.stdout.close()
            self._stderr.close()


if __name__ == "__main__":
    if sys.argv[1] == "cases":
        print("\n".join(part_cases(sys.argv[2])))
    else:
        assert sys.argv[1] == "verify"
        print(f"{len(verify_part(*sys.argv[2:]))} cases ran")
