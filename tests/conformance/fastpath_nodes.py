"""Python driver for the Go fastpath test server (TestServeForPython).

Builds the Go service test binary once per session with `go test -c`, starts it
against the Spanner emulator database owned by the conformance fixture, and
exposes its JSON-line stdin/stdout commands as methods on FastpathNodes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import IO, Any

ROOT = Path(__file__).resolve().parents[2]
FASTPATH_DIR = ROOT / "fastpath"
DEFAULT_ENVELOPE_KEY = b"k" * 32


def build_serve_binary(output_dir: Path) -> Path:
    """Compile the fastpath/internal/service test binary once into output_dir."""
    local = ROOT / ".goroot" / "bin" / "go"
    go_bin = str(local) if local.is_file() else shutil.which("go")
    if go_bin is None:
        raise RuntimeError("go toolchain not found")
    binary = output_dir / "service.test"
    env = dict(os.environ)
    env.setdefault("GOPROXY", "off")
    env.setdefault("GOSUMDB", "off")
    env.setdefault("GOTOOLCHAIN", "local")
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
    ) -> None:
        self.envelope_key = envelope_key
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
            text=True,
            bufsize=1,
        )
        try:
            ready = self._read_json()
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

    def _read_json(self) -> dict[str, Any]:
        assert self._proc.stdout is not None
        line = self._proc.stdout.readline()
        if not line:
            code = self._proc.poll()
            raise RuntimeError(
                f"fastpath server closed stdout (exit={code}); stderr:\n{self._stderr_text()}"
            )
        decoded = json.loads(line)
        if not isinstance(decoded, dict):
            raise RuntimeError(f"fastpath server wrote non-object JSON: {line!r}")
        return decoded

    def _send(self, payload: dict[str, Any]) -> dict[str, Any]:
        assert self._proc.stdin is not None
        self._proc.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
        self._proc.stdin.flush()
        answer = self._read_json()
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
        try:
            if self._proc.stdin is not None and not self._proc.stdin.closed:
                self._proc.stdin.close()
            try:
                code = self._proc.wait(timeout=300)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=10)
                if not ignore_exit:
                    raise RuntimeError(
                        f"fastpath server did not exit on EOF; stderr:\n{self._stderr_text()}"
                    ) from None
                return
            if code != 0 and not ignore_exit:
                raise RuntimeError(
                    f"fastpath server exited with {code}; stderr:\n{self._stderr_text()}"
                )
        finally:
            self._stderr.close()
