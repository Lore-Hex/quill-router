"""Runbook contract tests for docs/runbooks/fastpath-deploy.md's
"Backfilling `lease_id` and running the lease census" section and
docs/runbooks/fastpath-key-rotation.md.

Verifies that:
- every production fastpathctl command block runs in a subshell under set -eu
  and stops without invoking fastpathctl when SPANNER_EMULATOR_HOST is set;
- the rotation apply block is self-contained, matches the rotation dry-run
  block's key arguments (and the standard pair matches without accepted keys),
  uses full resource-name placeholders, and every key-secret / accepted-key
  entry produced by the runbook blocks matches pinnedSecretVersion from
  fastpath/internal/frontdoor/keys.go;
- the census block invokes -yes only after its dry run exits 0;
- the Monitoring script, recovery script, and instance-listing block require
  timeout, run every gcloud call under timeout -k 10 60 (killing children that
  ignore TERM), fetch the token before curl, stop on hangs or failures without
  printing CHECKED_AT, require uppercase Z UTC timestamps on
  STOPPED_AT/START/END, validate RFC 3339 offset components independently of
  window bounds, and require Monitoring point intervals to be non-empty, inside
  [START, END], and cover the full requested window without gaps or overlaps;
- ancillary shell blocks stop on their first failure and require a positive
  integer MainPID (refusing empty, zero, leading-zero, signed, spaced, or
  non-digit values even when set -e is inactive);
- every bash block parses with bash -n, incomplete-pass recovery specifies a
  fresh STOPPED_AT after writer verification in order, shared retired leases
  and the reverse-link stated limit are documented, and no em or en dashes
  appear.

No test here is decided by how long anything took. The stand-in for timeout
lets a limit pass when the stubbed command says that it hangs, and the tests
read what became of each such call: which signal ended it, or that nothing
would have. The one real limit, HANG_GUARD_SECONDS, only ends a hang.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_RUNBOOK = ROOT / "docs" / "runbooks" / "fastpath-deploy.md"
ROTATION_RUNBOOK = ROOT / "docs" / "runbooks" / "fastpath-key-rotation.md"
FRONTDOOR_KEYS_GO = ROOT / "fastpath" / "internal" / "frontdoor" / "keys.go"
SECTION_HEADING = "## Backfilling `lease_id` and running the lease census"
# The limit of every command that these tests run. None comes near it: it only
# ends a hang, and no test's result depends on how long a command took.
HANG_GUARD_SECONDS = 300


def _pinned_secret_version_re() -> re.Pattern[str]:
    source = FRONTDOOR_KEYS_GO.read_text(encoding="utf-8")
    match = re.search(r"var\s+pinnedSecretVersion\s*=\s*regexp\.MustCompile\(`([^`]+)`\)", source)
    assert match, f"pinnedSecretVersion regex not found in {FRONTDOOR_KEYS_GO}"
    return re.compile(match.group(1))


def _bash() -> str:
    bash = shutil.which("bash")
    assert bash, "bash is required"
    return bash


def _backfill_section() -> str:
    text = DEPLOY_RUNBOOK.read_text(encoding="utf-8")
    start = text.index(SECTION_HEADING)
    rest = text[start + len(SECTION_HEADING) :]
    end = rest.find("\n## ")
    return text[start : start + len(SECTION_HEADING) + end] if end != -1 else text[start:]


def _bash_blocks(markdown: str) -> list[str]:
    blocks: list[str] = []
    for match in re.finditer(r"^( *)```bash\n(.*?)^\1```", markdown, re.M | re.S):
        blocks.append(textwrap.dedent(match.group(2)))
    return blocks


def _heredoc_scripts(blocks: list[str]) -> list[str]:
    scripts: list[str] = []
    for block in blocks:
        match = re.search(r"bash <<'EOF'\n(.*?)\nEOF\s*$", block, re.S)
        if match:
            scripts.append(match.group(1) + "\n")
    return scripts


def _monitoring_script() -> str:
    scripts = [
        script
        for script in _heredoc_scripts(_bash_blocks(_backfill_section()))
        if "monitoring.googleapis.com" in script
    ]
    assert len(scripts) == 1, len(scripts)
    return scripts[0]


def _recovery_rev_script() -> str:
    scripts = [
        script
        for script in _heredoc_scripts(_bash_blocks(_backfill_section()))
        if "monitoring.googleapis.com" not in script and "active_revision_json" in script
    ]
    assert len(scripts) == 1, len(scripts)
    return scripts[0]


def _prod_fastpathctl_blocks() -> list[str]:
    return [
        block
        for block in _bash_blocks(_backfill_section())
        if "fastpathctl" in block or "SPANNER_EMULATOR_HOST" in block
    ]


def _write_exec(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _head_commit() -> str:
    git = shutil.which("git")
    assert git, "git is required"
    return subprocess.run(  # noqa: S603 - read-only git rev-parse on repository HEAD
        [git, "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True, timeout=HANG_GUARD_SECONDS
    ).stdout.strip()


def _install_timeout_wrapper(bin_dir: Path, log_path: Path, ends_path: Path) -> None:
    """A stand-in for timeout(1) whose limit passes when the command says that
    it hangs, and never by the clock.

    It takes what timeout(1) takes here, `[-k DURATION] DURATION COMMAND...`,
    each a word of its own, and refuses anything else with 125, as timeout(1)
    does. It logs its arguments, runs the command in a process group of its own
    with the writing end of a pipe (TIMEOUT_FD), and reads the pipe. A command
    that is about to hang writes `hung` there (bin/hang, below): the limit has
    passed, and the group gets TERM. One that goes on after TERM writes
    `termed`, and the group gets KILL. With -k that is timeout(1)'s own. With
    none, timeout(1) would wait for good: the stand-in ends the command only so
    that the test goes on and fails by what it reads. What became of each
    command whose limit passed is a line in ends_path, taken from the status
    that the command ended with: TERM (exit 124); KILL, or STUCK where no -k
    was given (exit 137); and EXITED for one that the signal did not end. A
    command that never says `hung` ends by itself, and its status is passed on.
    """
    _write_exec(
        bin_dir / "timeout",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, re, signal, subprocess, sys

            args = sys.argv[1:]
            duration = re.compile(r"[0-9]+(\\.[0-9]+)?[smhd]?")
            kills = args[:1] == ["-k"]
            limits, cmd = (args[1:3], args[3:]) if kills else (args[:1], args[1:])
            valid = len(limits) == (2 if kills else 1) and all(duration.fullmatch(word) for word in limits) and bool(cmd)
            with open({str(log_path)!r}, "a", encoding="utf-8") as fh:
                fh.write((" ".join(args) if valid else "INVALID " + json.dumps(args)) + "\\n")
            if not valid:
                sys.exit(125)
            reading, writing = os.pipe()
            try:
                proc = subprocess.Popen(
                    cmd, start_new_session=True, pass_fds=(writing,), env={{**os.environ, "TIMEOUT_FD": str(writing)}}
                )
            except OSError:
                sys.exit(127)
            os.close(writing)
            said = os.fdopen(reading, encoding="utf-8")


            def signal_group(number):
                try:
                    os.killpg(proc.pid, number)
                except ProcessLookupError:
                    pass  # all of it has gone already, and its status says how


            def ended(code, number, how, status):
                # Called so only if this signal is what ended the command.
                if code != -number:
                    how, status = "EXITED", code if code >= 0 else 128 - code
                with open({str(ends_path)!r}, "a", encoding="utf-8") as fh:
                    fh.write(how + "\\n")
                sys.exit(status)


            if said.readline() != "hung\\n":
                code = proc.wait()
                sys.exit(code if code >= 0 else 128 - code)
            signal_group(signal.SIGTERM)
            if said.readline() != "termed\\n":
                ended(proc.wait(), signal.SIGTERM, "TERM", 124)
            signal_group(signal.SIGKILL)
            ended(proc.wait(), signal.SIGKILL, "KILL" if kills else "STUCK", 137)
            """
        ),
    )


def _install_hang(bin_dir: Path, hung_log: Path, ends_path: Path) -> None:
    """What the stubbed gcloud becomes when a test has it hang: a call that
    never answers.

    It tells the stand-in for timeout, whose limit passes then. It takes TERM
    in turn and not as an interruption, so nothing depends on when the signal
    arrives: an ordinary hang leaves TERM to end it; one that ignores TERM
    holds it back, waits for it, says that it went on, and is left for KILL.
    Whatever the test's own process was started with, TERM ignored or held
    back, is undone first. Its child holds the caller's stdout, so a caller
    that reads the command's output waits until the whole group is gone, and it
    is there before the limit passes: a signal to a group can miss a child that
    is being made just then.

    Under no stand-in nothing would ever end the call: that is written down as
    UNBOUNDED, and the call gives up before it has started anything, so that
    the test fails by what it reads and not by its guard. The child's sleep
    outlasts any test's guard and then ends by itself, so that a run that
    failed leaves nothing behind for good.
    """
    _write_exec(
        bin_dir / "hang",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import os, signal, sys, time

            mode, ignores = sys.argv[1], sys.argv[2:] == ["ignore-term"]
            with open({str(hung_log)!r}, "a", encoding="utf-8") as fh:
                fh.write(mode + "\\n")
            if not os.environ.get("TIMEOUT_FD"):
                with open({str(ends_path)!r}, "a", encoding="utf-8") as fh:
                    fh.write("UNBOUNDED\\n")
                sys.exit(1)
            says = int(os.environ["TIMEOUT_FD"])
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            signal.pthread_sigmask(signal.SIG_BLOCK if ignores else signal.SIG_UNBLOCK, [signal.SIGTERM])
            child = os.fork()
            if child == 0:
                if ignores:
                    signal.signal(signal.SIGTERM, signal.SIG_IGN)
                time.sleep({HANG_GUARD_SECONDS * 4})
                os._exit(0)
            os.write(says, b"hung\\n")
            if ignores:
                signal.sigwait([signal.SIGTERM])
                os.write(says, b"termed\\n")
            os.waitpid(child, 0)
            """
        ),
    )


def _timeout_ends(env: dict[str, str]) -> list[str]:
    """What became of each call that hung, in order: TERM or KILL where its
    limit ended it; STUCK where TERM was not enough and no -k asked for more;
    EXITED where the signal sent is not what ended it; UNBOUNDED where it ran
    under no limit at all."""
    ends = Path(env["STATE_DIR"]) / "timeout.ends"
    return ends.read_text(encoding="utf-8").splitlines() if ends.exists() else []


def _install_monitoring_stubs(
    tmp_path: Path,
    *,
    commit: str,
    gcloud_mode: str = "ok",
    curl_exit: int = 0,
    curl_interval_mode: str = "valid",
    include_timeout: bool = True,
) -> tuple[dict[str, str], Path, Path, Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    timeout_log = tmp_path / "timeout.log"
    gcloud_log = tmp_path / "gcloud.log"
    curl_log = tmp_path / "curl.log"
    hung_log = tmp_path / "hung.log"
    state_dir = tmp_path / "state"
    state_dir.mkdir()

    for tool in ("bash", "python3", "git", "mktemp", "sort", "cat", "diff", "rm", "sleep", "env"):
        found = shutil.which(tool)
        if found and not (bin_dir / tool).exists():
            os.symlink(found, bin_dir / tool)

    if include_timeout:
        _install_timeout_wrapper(bin_dir, timeout_log, state_dir / "timeout.ends")
    _install_hang(bin_dir, hung_log, state_dir / "timeout.ends")

    _write_exec(
        bin_dir / "gcloud",
        textwrap.dedent(
            f"""\
            #!{_bash()}
            set -eu
            printf '%s\\n' "$*" >> {str(gcloud_log)!r}
            mode="$GCLOUD_MODE"
            state_dir="$STATE_DIR"

            bump() {{
              local p="$state_dir/$1" n=0
              if [ -f "$p" ]; then read -r n < "$p"; fi
              n=$((n + 1))
              printf '%s\\n' "$n" > "$p"
              printf '%s' "$n"
            }}

            # A call that never answers, and one that ignores TERM too.
            hang() {{ exec {str(bin_dir / "hang")!r} "$1"; }}
            hang_ignore_term() {{ exec {str(bin_dir / "hang")!r} "$1" ignore-term; }}

            if [ "${{1:-}}" = "compute" ] && [ "${{2:-}}" = "instances" ] && [ "${{3:-}}" = "list" ]; then
              case "$mode" in
                hang_instances) hang hang_instances ;;
                hang_instances_ignore_term) hang_ignore_term hang_instances_ignore_term ;;
                *) echo "NAME ZONE STATUS"; exit 0 ;;
              esac
            fi

            if [ "${{1:-}}" = "auth" ] && [ "${{2:-}}" = "print-access-token" ]; then
              case "$mode" in
                hang_token) hang hang_token ;;
                hang_token_ignore_term) hang_ignore_term hang_token_ignore_term ;;
                fail_token) echo "auth failed" >&2; exit 1 ;;
                empty_token) exit 0 ;;
                space_token) echo "bad token"; exit 0 ;;
                *) echo "fake-token-123"; exit 0 ;;
              esac
            fi

            region=""
            for a in "$@"; do
              case "$a" in
                --region=*) region="${{a#--region=}}" ;;
              esac
            done

            if [ "${{3:-}}" = "run" ] && [ "${{4:-}}" = "services" ] && [ "${{5:-}}" = "describe" ]; then
              n="$(bump svc)"
              if [ "$mode" = "hang_before_service" ] && [ "$n" -eq 1 ]; then hang hang_before_service; fi
              if [ "$mode" = "hang_before_service_ignore_term" ] && [ "$n" -eq 1 ]; then hang_ignore_term hang_before_service_ignore_term; fi
              if [ "$mode" = "hang_after_service" ] && [ "$n" -eq 5 ]; then hang hang_after_service; fi
              printf '{{"status":{{"traffic":[{{"percent":100,"revisionName":"trusted-router-%s-1"}}]}}}}' "$region"
              echo
              exit 0
            fi

            if [ "${{3:-}}" = "run" ] && [ "${{4:-}}" = "revisions" ] && [ "${{5:-}}" = "describe" ]; then
              n="$(bump rev)"
              rev="${{6:-}}"
              if [ "$mode" = "hang_before_revision" ] && [ "$n" -eq 1 ]; then hang hang_before_revision; fi
              if [ "$mode" = "hang_after_revision" ] && [ "$n" -eq 5 ]; then hang hang_after_revision; fi
              printf '{{"metadata":{{"name":"%s"}},"spec":{{"containers":[{{"env":[{{"name":"TR_RELEASE","value":"rel-1"}},{{"name":"TR_SOURCE_REVISION","value":"%s"}}]}}]}}}}' "$rev" {commit!r}
              echo
              exit 0
            fi

            echo "unexpected gcloud args: $*" >&2
            exit 2
            """
        ),
    )

    _write_exec(
        bin_dir / "curl",
        textwrap.dedent(
            f"""\
            #!{_bash()}
            set -eu
            printf '%s\\n' "$*" >> {str(curl_log)!r}
            if [ "$CURL_EXIT" -ne 0 ]; then
              echo "curl failed" >&2
              exit "$CURL_EXIT"
            fi
            start=""
            end=""
            for a in "$@"; do
              case "$a" in
                interval.startTime=*) start="${{a#interval.startTime=}}" ;;
                interval.endTime=*) end="${{a#interval.endTime=}}" ;;
              esac
            done
            python3 - "$start" "$end" "$CURL_INTERVAL_MODE" <<'PY'
            import datetime as d, json, sys
            start = d.datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00"))
            end = d.datetime.fromisoformat(sys.argv[2].replace("Z", "+00:00"))
            mode = sys.argv[3]
            fmt_z = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
            fmt_n = lambda t: t.strftime("%Y-%m-%dT%H:%M:%S")
            if mode == "valid":
                ivs = [(fmt_z(start), fmt_z(end))]
            elif mode == "valid_offset":
                ivs = [(fmt_n(start + d.timedelta(hours=2)) + "+02:00", fmt_n(end - d.timedelta(hours=3)) + "-03:00")]
            elif mode == "split_contiguous":
                mid = start + d.timedelta(seconds=1800)
                ivs = [(fmt_z(start), fmt_z(mid)), (fmt_z(mid), fmt_z(end))]
            elif mode == "equal":
                ivs = [(fmt_z(start), fmt_z(start))]
            elif mode == "inverted":
                ivs = [(fmt_z(end), fmt_z(start))]
            elif mode == "bad_offset":
                ivs = [(fmt_n(start + d.timedelta(minutes=65)) + "+00:65", fmt_z(end))]
            elif mode == "bad_hour_offset":
                ivs = [(fmt_n(start + d.timedelta(hours=24)) + "+24:00", fmt_z(end))]
            elif mode == "short_tail":
                ivs = [(fmt_z(end - d.timedelta(seconds=1)), fmt_z(end))]
            elif mode == "short_head":
                ivs = [(fmt_z(start), fmt_z(end - d.timedelta(seconds=1)))]
            elif mode == "gapped":
                ivs = [
                    (fmt_z(start), fmt_z(start + d.timedelta(seconds=1800))),
                    (fmt_z(start + d.timedelta(seconds=1801)), fmt_z(end)),
                ]
            elif mode == "overlapping":
                ivs = [
                    (fmt_z(start), fmt_z(start + d.timedelta(seconds=2400))),
                    (fmt_z(start + d.timedelta(seconds=1200)), fmt_z(end)),
                ]
            else:
                raise SystemExit(f"unexpected CURL_INTERVAL_MODE: {{mode}}")
            pts = [{{"interval": {{"startTime": s, "endTime": e}}, "value": {{"int64Value": "5"}}}} for s, e in ivs]
            series = [
                {{"resource": {{"labels": {{"location": r, "revision_name": f"trusted-router-{{r}}-1"}}}}, "points": pts}}
                for r in ("us-central1", "us-east4", "europe-west4")
            ]
            print(json.dumps({{"timeSeries": series}}))
            PY
            """
        ),
    )

    env = {
        "PATH": str(bin_dir),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "GCLOUD_MODE": gcloud_mode,
        "CURL_EXIT": str(curl_exit),
        "CURL_INTERVAL_MODE": curl_interval_mode,
        "STATE_DIR": str(state_dir),
    }
    return env, timeout_log, gcloud_log, curl_log, hung_log


def test_all_backfill_and_rotation_bash_blocks_parse_and_have_no_wide_dashes() -> None:
    section = _backfill_section()
    rotation = ROTATION_RUNBOOK.read_text(encoding="utf-8")
    for label, text in (("fastpath-deploy backfill section", section), ("fastpath-key-rotation", rotation)):
        assert "\u2014" not in text and "\u2013" not in text, f"wide dash in {label}"
        assert 'test -z "${SPANNER_EMULATOR_HOST:-}"' not in text, f"unguarded test -z in {label}"
        blocks = _bash_blocks(text)
        assert blocks, label
        for block in blocks:
            subprocess.run([_bash(), "-n"], input=block, text=True, check=True, timeout=HANG_GUARD_SECONDS)  # noqa: S603
        for script in _heredoc_scripts(blocks):
            subprocess.run([_bash(), "-n"], input=script, text=True, check=True, timeout=HANG_GUARD_SECONDS)  # noqa: S603
    assert not any(
        "fastpathctl" in block or "SPANNER_EMULATOR_HOST" in block
        for block in _bash_blocks(rotation)
    )


def test_emulator_guard_stops_every_production_fastpathctl_block(tmp_path: Path) -> None:
    blocks = _prod_fastpathctl_blocks()
    assert len(blocks) == 5, len(blocks)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fastpathctl.log"
    _write_exec(
        bin_dir / "fastpathctl",
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -eu
            printf '%s\\n' "$*" >> {str(log_path)!r}
            if [ "${{DRY_RC:-0}}" -ne 0 ] && [[ " $* " != *" -yes "* ]]; then
              exit "$DRY_RC"
            fi
            exit 0
            """
        ),
    )
    base_env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
    }

    for idx, block in enumerate(blocks):
        stripped = block.strip()
        assert stripped.startswith("(") and stripped.endswith(")"), idx
        assert "set -eu" in stripped, idx
        assert stripped.index("SPANNER_EMULATOR_HOST") < stripped.index("/opt/fastpath/fastpathctl"), idx
        rewritten = block.replace("/opt/fastpath/fastpathctl", "fastpathctl")
        assert rewritten != block, idx

        # With SPANNER_EMULATOR_HOST set, ordinary bash (no -e) exits non-zero
        # and the stub never executes.
        log_path.unlink(missing_ok=True)
        guarded = subprocess.run(  # noqa: S603 - runbook snippet with stubbed PATH
            [_bash()],
            input=rewritten,
            text=True,
            capture_output=True,
            env={**base_env, "SPANNER_EMULATOR_HOST": "localhost:9010"},
            timeout=HANG_GUARD_SECONDS,
        )
        assert guarded.returncode != 0, (idx, guarded.stdout, guarded.stderr)
        assert not log_path.exists(), (idx, "stub ran despite SPANNER_EMULATOR_HOST")
        assert "SPANNER_EMULATOR_HOST" in guarded.stderr, (idx, guarded.stderr)

        # Because the block runs in a subshell, exiting on failure does not kill
        # the caller shell or leak set -e into it.
        caller = subprocess.run(  # noqa: S603 - runbook snippet with stubbed PATH
            [_bash()],
            input=f"{rewritten}\nrc=$?\necho AFTER:$rc\nfalse\necho STILL_ALIVE\n",
            text=True,
            capture_output=True,
            env={**base_env, "SPANNER_EMULATOR_HOST": "localhost:9010"},
            timeout=HANG_GUARD_SECONDS,
        )
        assert caller.returncode == 0, (idx, caller.stdout, caller.stderr)
        assert "AFTER:1" in caller.stdout and "STILL_ALIVE" in caller.stdout, (idx, caller.stdout)
        assert not log_path.exists(), (idx, "stub ran in caller test")

        # Positive control: with SPANNER_EMULATOR_HOST unset, the stub runs.
        log_path.unlink(missing_ok=True)
        allowed = subprocess.run(  # noqa: S603 - runbook snippet with stubbed PATH
            [_bash()],
            input=rewritten,
            text=True,
            capture_output=True,
            env=base_env,
            timeout=HANG_GUARD_SECONDS,
        )
        assert allowed.returncode == 0, (idx, allowed.stdout, allowed.stderr)
        assert log_path.exists() and log_path.read_text(encoding="utf-8").splitlines(), idx


def test_backfill_dry_run_and_apply_blocks_pass_matching_key_args(tmp_path: Path) -> None:
    pinned_re = _pinned_secret_version_re()
    prefix = "projects/quill-cloud-proxy/secrets/fastpath-envelope-key/versions"

    def is_pinned(value: str) -> bool:
        return "\n" not in value and pinned_re.fullmatch(value) is not None

    for refused in (
        "",
        "10",
        "11,10",
        f"{prefix}/0",
        f"{prefix}/latest",
        f"{prefix}/11,10",
        f"{prefix}/11\n",
    ):
        assert not is_pinned(refused), refused

    backfill_blocks = [b for b in _prod_fastpathctl_blocks() if "lease-id-backfill" in b]
    assert len(backfill_blocks) == 4, len(backfill_blocks)
    std_dry = [b for b in backfill_blocks if "-accept-key-secrets" not in b and "-yes" not in b]
    rot_dry = [b for b in backfill_blocks if "-accept-key-secrets" in b and "-yes" not in b]
    std_apply = [b for b in backfill_blocks if "-accept-key-secrets" not in b and "-yes" in b]
    rot_apply = [b for b in backfill_blocks if "-accept-key-secrets" in b and "-yes" in b]
    assert [len(std_dry), len(rot_dry), len(std_apply), len(rot_apply)] == [1, 1, 1, 1]

    # Rotation placeholders must not append a bare version placeholder to a
    # single resource path, and key-rotation.md must not suggest versions/M,...
    for block in (rot_dry[0], rot_apply[0]):
        assert "versions/PREV_VERSION" not in block, block
        assert "ACCEPT_KEY_SECRETS=ACCEPT_KEY_SECRET_VERSIONS" in block, block
    assert "versions/M,..." not in ROTATION_RUNBOOK.read_text(encoding="utf-8")

    def sub(block: str, accept_value: str) -> str:
        return (
            block.replace("/opt/fastpath/fastpathctl", "fastpathctl")
            .replace("CURRENT_VERSION", "12")
            .replace("ACCEPT_KEY_SECRET_VERSIONS", accept_value)
            .replace("CHECKED_AT_RFC3339_UTC", "2026-12-15T12:00:00Z")
        )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "argv.jsonl"
    _write_exec(
        bin_dir / "fastpathctl",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, sys
            with open({str(log_path)!r}, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(sys.argv[1:]) + "\\n")
            """
        ),
    )
    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
    }

    def run_snippet(snippet: str) -> list[list[str]]:
        log_path.unlink(missing_ok=True)
        res = subprocess.run(  # noqa: S603 - runbook snippet with stubbed PATH
            [_bash()], input=snippet, text=True, capture_output=True, env=env, timeout=HANG_GUARD_SECONDS
        )
        assert res.returncode == 0, (res.stdout, res.stderr)
        return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]

    def flag_value(argv: list[str], flag: str) -> str:
        return argv[argv.index(flag) + 1]

    def assert_valid_key_flags(argv: list[str]) -> None:
        key_val = flag_value(argv, "-key-secret")
        assert is_pinned(key_val), key_val
        if "-accept-key-secrets" in argv:
            accept_val = flag_value(argv, "-accept-key-secrets")
            assert accept_val, argv
            for entry in accept_val.split(","):
                assert is_pinned(entry), (accept_val, entry)

    single_accept = f"{prefix}/11"
    multi_accept = f"{prefix}/11,{prefix}/10"

    std_calls = run_snippet(f"{sub(std_dry[0], single_accept)}\n{sub(std_apply[0], single_accept)}\n")
    assert len(std_calls) == 2 and std_calls[1] == [*std_calls[0], "-yes"], std_calls
    for call in std_calls:
        assert "-accept-key-secrets" not in call
        assert_valid_key_flags(call)
    assert flag_value(std_calls[0], "-key-secret") == f"{prefix}/12"

    for accept_value in (single_accept, multi_accept):
        rot_calls = run_snippet(f"{sub(rot_dry[0], accept_value)}\n{sub(rot_apply[0], accept_value)}\n")
        assert len(rot_calls) == 2 and rot_calls[1] == [*rot_calls[0], "-yes"], rot_calls
        for call in rot_calls:
            assert_valid_key_flags(call)
        assert flag_value(rot_calls[0], "-key-secret") == f"{prefix}/12"
        assert flag_value(rot_calls[0], "-accept-key-secrets") == accept_value
        assert flag_value(rot_calls[1], "-key-secret") == flag_value(rot_calls[0], "-key-secret")
        assert flag_value(rot_calls[1], "-accept-key-secrets") == flag_value(rot_calls[0], "-accept-key-secrets")

        # Rotation apply block must also succeed alone in a fresh shell with no
        # prior ACCEPT_KEY_SECRETS variable defined.
        solo_calls = run_snippet(sub(rot_apply[0], accept_value))
        assert solo_calls == [rot_calls[1]], solo_calls


def test_census_block_applies_only_after_dry_run_exits_zero(tmp_path: Path) -> None:
    census_blocks = [b for b in _prod_fastpathctl_blocks() if "lease-census" in b]
    assert len(census_blocks) == 1
    rewritten = census_blocks[0].replace("/opt/fastpath/fastpathctl", "fastpathctl")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "census.log"
    _write_exec(
        bin_dir / "fastpathctl",
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -eu
            printf '%s\\n' "$*" >> {str(log_path)!r}
            if [[ " $* " != *" -yes "* ]]; then
              exit "$DRY_RC"
            fi
            exit 0
            """
        ),
    )
    base_env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
    }

    ok = subprocess.run(  # noqa: S603 - runbook snippet with stubbed PATH
        [_bash()], input=rewritten, text=True, capture_output=True, env={**base_env, "DRY_RC": "0"}, timeout=HANG_GUARD_SECONDS
    )
    assert ok.returncode == 0, ok.stderr
    calls = log_path.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 2 and "-yes" not in calls[0] and calls[1].endswith(" -yes"), calls

    for dry_rc in (1, 2, 3):
        log_path.unlink(missing_ok=True)
        res = subprocess.run(  # noqa: S603 - runbook snippet with stubbed PATH
            [_bash()],
            input=rewritten,
            text=True,
            capture_output=True,
            env={**base_env, "DRY_RC": str(dry_rc)},
            timeout=HANG_GUARD_SECONDS,
        )
        assert res.returncode == dry_rc, (dry_rc, res.returncode, res.stderr)
        calls = log_path.read_text(encoding="utf-8").splitlines()
        assert len(calls) == 1 and "-yes" not in calls[0], (dry_rc, calls)


def test_the_timeout_stand_in_says_what_became_of_a_command(tmp_path: Path) -> None:
    """The hang tests read the stand-in's word for what ended a call. It is held
    to that word here: taken from the status the command ended with, and never
    said of a command that something else ended."""
    env, timeout_log, _gcloud_log, _curl_log, hung_log = _install_monitoring_stubs(tmp_path, commit="0" * 40)
    stand_in, hang = str(tmp_path / "bin" / "timeout"), str(tmp_path / "bin" / "hang")
    ends = Path(env["STATE_DIR"]) / "timeout.ends"

    def became(*args: str, limit: bool = True) -> tuple[int, list[str]]:
        ends.unlink(missing_ok=True)
        res = subprocess.run(  # noqa: S603 - the tests' own stand-in and stubs
            [stand_in, *args] if limit else list(args),
            capture_output=True,
            text=True,
            env=env,
            timeout=HANG_GUARD_SECONDS,
        )
        return res.returncode, _timeout_ends(env)

    assert became("-k", "10", "60", hang, "a") == (124, ["TERM"])
    assert became("-k", "10", "60", hang, "b", "ignore-term") == (137, ["KILL"])
    assert became("60", hang, "c") == (124, ["TERM"])
    # TERM is not enough and no -k asks for more: timeout(1) would wait for good.
    assert became("60", hang, "d", "ignore-term") == (137, ["STUCK"])
    # Under no limit at all nothing ends a hang.
    assert became(hang, "e", limit=False) == (1, ["UNBOUNDED"])
    assert hung_log.read_text(encoding="utf-8").split() == ["a", "b", "c", "d", "e"]

    # A command that ends by itself passes its status on, and nothing is said of it.
    assert became("-k", "10", "60", _bash(), "-c", "exit 7") == (7, [])
    # One that says it hangs, takes TERM and then ends by itself was not ended
    # by TERM: its own status, and EXITED.
    leaves = tmp_path / "leaves.py"
    leaves.write_text(
        textwrap.dedent(
            """\
            import os, signal, sys

            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM])
            os.write(int(os.environ["TIMEOUT_FD"]), b"hung\\n")
            signal.sigwait([signal.SIGTERM])
            sys.exit(3)
            """
        ),
        encoding="utf-8",
    )
    assert became("-k", "10", "60", sys.executable, str(leaves)) == (3, ["EXITED"])

    # What timeout(1) refuses is refused: options and durations are words of
    # their own, and there is a command.
    timeout_log.unlink()
    for bad in (["-k 10 60", hang, "f"], ["-k", "10", hang, "f"], ["-k", "10", "60"], ["soon", hang, "f"], []):
        assert became(*bad) == (125, []), bad
    assert [line.split(" ", 1)[0] for line in timeout_log.read_text(encoding="utf-8").splitlines()] == ["INVALID"] * 5
    assert became("-k", "10", "60", str(tmp_path / "bin" / "no-such-command")) == (127, [])
    assert hung_log.read_text(encoding="utf-8").split() == ["a", "b", "c", "d", "e"]


def test_monitoring_script_happy_path_bounds_every_gcloud_call(tmp_path: Path) -> None:
    commit = _head_commit()
    stopped_at = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
    env, timeout_log, gcloud_log, curl_log, _hung_log = _install_monitoring_stubs(tmp_path, commit=commit)
    env.update({"WRITER_COMMIT": commit, "STOPPED_AT": stopped_at})

    res = subprocess.run(  # noqa: S603 - runbook Monitoring script with stubbed binaries
        [_bash()], cwd=ROOT, input=_monitoring_script(), text=True, capture_output=True, env=env, timeout=HANG_GUARD_SECONDS
    )
    assert res.returncode == 0, (res.stdout, res.stderr)
    assert "CHECKED_AT=" in res.stdout, res.stdout
    gcloud_calls = gcloud_log.read_text(encoding="utf-8").splitlines()
    timeout_calls = timeout_log.read_text(encoding="utf-8").splitlines()
    # 4 regions x 2 describe calls before + 1 access token + 4 x 2 after = 17.
    assert len(gcloud_calls) == 17, gcloud_calls
    assert timeout_calls == [f"-k 10 60 gcloud {call}" for call in gcloud_calls]
    assert not re.search(r"\btimeout\s+60\b", _backfill_section())
    assert "Authorization: Bearer fake-token-123" in curl_log.read_text(encoding="utf-8")


def test_recovery_script_happy_path_bounds_every_gcloud_call(tmp_path: Path) -> None:
    commit = _head_commit()
    env, timeout_log, gcloud_log, curl_log, _hung_log = _install_monitoring_stubs(tmp_path, commit=commit)
    env["WRITER_COMMIT"] = commit

    res = subprocess.run(  # noqa: S603 - runbook recovery script with stubbed binaries
        [_bash()], cwd=ROOT, input=_recovery_rev_script(), text=True, capture_output=True, env=env, timeout=HANG_GUARD_SECONDS
    )
    assert res.returncode == 0, (res.stdout, res.stderr)
    gcloud_calls = gcloud_log.read_text(encoding="utf-8").splitlines()
    timeout_calls = timeout_log.read_text(encoding="utf-8").splitlines()
    assert len(gcloud_calls) == 8, gcloud_calls
    assert timeout_calls == [f"-k 10 60 gcloud {call}" for call in gcloud_calls]
    assert not curl_log.exists()


def test_monitoring_and_recovery_scripts_refuse_without_timeout(tmp_path: Path) -> None:
    commit = _head_commit()
    stopped_at = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for label, script in (("monitoring", _monitoring_script()), ("recovery", _recovery_rev_script())):
        sub = tmp_path / label
        sub.mkdir()
        env, _timeout_log, gcloud_log, curl_log, _hung_log = _install_monitoring_stubs(
            sub, commit=commit, include_timeout=False
        )
        env.update({"WRITER_COMMIT": commit, "STOPPED_AT": stopped_at})
        res = subprocess.run(  # noqa: S603 - runbook script without timeout on PATH
            [_bash()], cwd=ROOT, input=script, text=True, capture_output=True, env=env, timeout=HANG_GUARD_SECONDS
        )
        assert res.returncode != 0, (label, res.stdout, res.stderr)
        assert "timeout" in res.stderr.lower(), (label, res.stderr)
        assert "CHECKED_AT=" not in res.stdout, label
        assert not gcloud_log.exists(), label
        assert not curl_log.exists(), label


@pytest.mark.parametrize(
    ("gcloud_mode", "expect_curl"),
    [
        ("hang_token", False),
        ("hang_token_ignore_term", False),
        ("fail_token", False),
        ("empty_token", False),
        ("space_token", False),
        ("hang_before_service", False),
        ("hang_before_service_ignore_term", False),
        ("hang_before_revision", False),
        ("hang_after_service", True),
        ("hang_after_revision", True),
    ],
)
def test_monitoring_script_bounds_hangs_and_suppresses_checked_at(
    tmp_path: Path, gcloud_mode: str, expect_curl: bool
) -> None:
    commit = _head_commit()
    stopped_at = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    env, _timeout_log, _gcloud_log, curl_log, hung_log = _install_monitoring_stubs(
        tmp_path, commit=commit, gcloud_mode=gcloud_mode
    )
    env.update({"WRITER_COMMIT": commit, "STOPPED_AT": stopped_at})

    res = subprocess.run(  # noqa: S603 - runbook Monitoring script with hanging stub
        [_bash()], cwd=ROOT, input=_monitoring_script(), text=True, capture_output=True, env=env, timeout=HANG_GUARD_SECONDS
    )
    assert res.returncode != 0, (gcloud_mode, res.stdout, res.stderr)
    assert "CHECKED_AT=" not in res.stdout, (gcloud_mode, res.stdout)
    assert curl_log.exists() is expect_curl, (gcloud_mode, curl_log.exists(), res.stderr)
    if gcloud_mode.startswith("hang_"):
        assert hung_log.exists() and hung_log.read_text(encoding="utf-8").strip() == gcloud_mode, (
            gcloud_mode,
            res.stderr,
        )
    # The one call that hung was ended by its limit, by KILL where TERM was not
    # enough, and the script made no other call that had to be ended.
    expected: list[str] = []
    if gcloud_mode.startswith("hang_"):
        expected = ["KILL" if gcloud_mode.endswith("_ignore_term") else "TERM"]
    assert _timeout_ends(env) == expected, (gcloud_mode, res.stderr)


def test_recovery_script_kills_term_ignoring_gcloud(tmp_path: Path) -> None:
    commit = _head_commit()
    env, _timeout_log, _gcloud_log, _curl_log, hung_log = _install_monitoring_stubs(
        tmp_path, commit=commit, gcloud_mode="hang_before_service_ignore_term"
    )
    env["WRITER_COMMIT"] = commit

    res = subprocess.run(  # noqa: S603 - runbook recovery script with TERM-ignoring stub
        [_bash()], cwd=ROOT, input=_recovery_rev_script(), text=True, capture_output=True, env=env, timeout=HANG_GUARD_SECONDS
    )
    assert res.returncode != 0, (res.stdout, res.stderr)
    assert hung_log.exists() and hung_log.read_text(encoding="utf-8").strip() == "hang_before_service_ignore_term"
    assert _timeout_ends(env) == ["KILL"], res.stderr


@pytest.mark.parametrize(
    "bad_stopped_at",
    [
        "2026-12-15T12:00:00+00:65",
        "2026-01-01T00:00:00+00:65",
        "2026-01-01T00:00:00+00:00",
        "2026-01-01T00:00:00-05:00",
        "2026-01-01T00:00:00z",
        "2026-01-01T00:00:00",
        "2026-02-30T00:00:00Z",
    ],
)
def test_monitoring_script_requires_utc_z_stopped_at(tmp_path: Path, bad_stopped_at: str) -> None:
    commit = _head_commit()
    env, _timeout_log, _gcloud_log, curl_log, _hung_log = _install_monitoring_stubs(tmp_path, commit=commit)
    env.update({"WRITER_COMMIT": commit, "STOPPED_AT": bad_stopped_at})

    res = subprocess.run(  # noqa: S603 - runbook Monitoring script with bad timestamp
        [_bash()], cwd=ROOT, input=_monitoring_script(), text=True, capture_output=True, env=env, timeout=HANG_GUARD_SECONDS
    )
    assert res.returncode != 0, (bad_stopped_at, res.stdout)
    assert "CHECKED_AT=" not in res.stdout, bad_stopped_at
    assert not curl_log.exists(), bad_stopped_at


@pytest.mark.parametrize(
    ("interval_mode", "expected_stderr"),
    [
        ("equal", "empty or outside requested window"),
        ("inverted", "empty or outside requested window"),
        ("bad_offset", "invalid RFC 3339 offset"),
        ("bad_hour_offset", "invalid RFC 3339 offset"),
        ("short_tail", "do not cover requested window"),
        ("short_head", "do not cover requested window"),
        ("gapped", "do not cover requested window"),
        ("overlapping", "do not cover requested window"),
    ],
)
def test_monitoring_script_rejects_empty_or_malformed_point_intervals(
    tmp_path: Path, interval_mode: str, expected_stderr: str
) -> None:
    commit = _head_commit()
    stopped_at = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    env, _timeout_log, _gcloud_log, _curl_log, _hung_log = _install_monitoring_stubs(
        tmp_path, commit=commit, curl_interval_mode=interval_mode
    )
    env.update({"WRITER_COMMIT": commit, "STOPPED_AT": stopped_at})

    res = subprocess.run(  # noqa: S603 - runbook Monitoring script with bad interval
        [_bash()], cwd=ROOT, input=_monitoring_script(), text=True, capture_output=True, env=env, timeout=HANG_GUARD_SECONDS
    )
    assert res.returncode != 0, (interval_mode, res.stdout)
    assert "CHECKED_AT=" not in res.stdout, interval_mode
    assert expected_stderr in res.stderr, (interval_mode, res.stderr)


@pytest.mark.parametrize("interval_mode", ["valid_offset", "split_contiguous"])
def test_monitoring_script_accepts_valid_offsets_and_contiguous_split(tmp_path: Path, interval_mode: str) -> None:
    commit = _head_commit()
    stopped_at = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    env, _timeout_log, _gcloud_log, _curl_log, _hung_log = _install_monitoring_stubs(
        tmp_path, commit=commit, curl_interval_mode=interval_mode
    )
    env.update({"WRITER_COMMIT": commit, "STOPPED_AT": stopped_at})

    res = subprocess.run(  # noqa: S603 - runbook Monitoring script with valid interval
        [_bash()], cwd=ROOT, input=_monitoring_script(), text=True, capture_output=True, env=env, timeout=HANG_GUARD_SECONDS
    )
    assert res.returncode == 0, (interval_mode, res.stdout, res.stderr)
    assert "CHECKED_AT=" in res.stdout, (interval_mode, res.stdout)


def test_monitoring_script_suppresses_checked_at_on_curl_failure(tmp_path: Path) -> None:
    commit = _head_commit()
    stopped_at = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    env, _timeout_log, _gcloud_log, _curl_log, _hung_log = _install_monitoring_stubs(
        tmp_path, commit=commit, curl_exit=28
    )
    env.update({"WRITER_COMMIT": commit, "STOPPED_AT": stopped_at})

    res = subprocess.run(  # noqa: S603 - runbook Monitoring script with failing curl
        [_bash()], cwd=ROOT, input=_monitoring_script(), text=True, capture_output=True, env=env, timeout=HANG_GUARD_SECONDS
    )
    assert res.returncode != 0
    assert "CHECKED_AT=" not in res.stdout


def test_ancillary_blocks_stop_on_first_failure_and_instance_list_has_deadline(tmp_path: Path) -> None:
    blocks = _bash_blocks(_backfill_section())
    inst_blocks = [b for b in blocks if "gcloud compute instances list" in b]
    rel_blocks = [b for b in blocks if "/opt/fastpath/release" in b and "sha256sum" in b]
    cmd_blocks = [b for b in blocks if "/cmdline" in b]
    stop_blocks = [
        b
        for b in blocks
        if 'STOPPED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"' in b and "monitoring.googleapis.com" not in b
    ]
    assert [len(inst_blocks), len(rel_blocks), len(cmd_blocks), len(stop_blocks)] == [1, 1, 1, 1]
    inst_block, rel_block, cmd_block, stop_block = inst_blocks[0], rel_blocks[0], cmd_blocks[0], stop_blocks[0]

    # 1. Instance listing uses timeout -k 10 60, refuses without timeout, and kills TERM-ignoring hangs.
    commit = _head_commit()
    ok_dir = tmp_path / "inst-ok"
    ok_dir.mkdir()
    env, timeout_log, gcloud_log, _curl_log, _hung_log = _install_monitoring_stubs(ok_dir, commit=commit)
    res = subprocess.run([_bash()], input=inst_block, text=True, capture_output=True, env=env, timeout=HANG_GUARD_SECONDS)  # noqa: S603
    assert res.returncode == 0, (res.stdout, res.stderr)
    gcalls = gcloud_log.read_text(encoding="utf-8").splitlines()
    tcalls = timeout_log.read_text(encoding="utf-8").splitlines()
    assert len(gcalls) == 1 and tcalls == [f"-k 10 60 gcloud {gcalls[0]}"], (gcalls, tcalls)

    no_to_dir = tmp_path / "inst-noto"
    no_to_dir.mkdir()
    env, _tlog, gcloud_log, _clog, _hlog = _install_monitoring_stubs(no_to_dir, commit=commit, include_timeout=False)
    res = subprocess.run(  # noqa: S603 - runbook snippet without timeout on PATH
        [_bash()],
        input=f"{inst_block}\nrc=$?\necho AFTER:$rc\nfalse\necho STILL_ALIVE\n",
        text=True,
        capture_output=True,
        env=env,
        timeout=HANG_GUARD_SECONDS,
    )
    assert res.returncode == 0 and "AFTER:1" in res.stdout and "STILL_ALIVE" in res.stdout, res.stdout
    assert "timeout" in res.stderr.lower() and not gcloud_log.exists(), res.stderr

    hang_dir = tmp_path / "inst-hang"
    hang_dir.mkdir()
    env, _tlog, _glog, _clog, hung_log = _install_monitoring_stubs(
        hang_dir, commit=commit, gcloud_mode="hang_instances_ignore_term"
    )
    res = subprocess.run([_bash()], input=inst_block, text=True, capture_output=True, env=env, timeout=HANG_GUARD_SECONDS)  # noqa: S603
    assert hung_log.read_text(encoding="utf-8").strip() == "hang_instances_ignore_term"
    assert res.returncode == 137 and _timeout_ends(env) == ["KILL"], (res.returncode, res.stderr)

    # 2. Release + sha256sum block stops on failed cat, failed systemctl, or any non-positive-integer MainPID.
    rel_bin = tmp_path / "rel-bin"
    rel_bin.mkdir()
    sudo_log = tmp_path / "sudo.log"
    bash = _bash()
    systemctl_stub = (
        f"#!{bash}\n"
        '[ "${SC_RC:-0}" -eq 0 ] || exit "$SC_RC"\n'
        '[ "${SC_NO_OUT:-0}" -eq 0 ] || exit 0\n'
        "printf '%s\\n' \"${SC_PID-4242}\"\n"
    )
    bad_pids = ("", "0", "00", "01", "-1", "+1", " ", " 42 ", "42 ", "abc", "12a", "12/..", "12\n34")
    _write_exec(
        rel_bin / "cat",
        f"#!{bash}\n[ \"${{CAT_RC:-0}}\" -eq 0 ] || exit \"$CAT_RC\"\necho rel-ok\n",
    )
    _write_exec(rel_bin / "systemctl", systemctl_stub)
    _write_exec(
        rel_bin / "sudo",
        f"#!{bash}\nprintf '%s\\n' \"$*\" >> {str(sudo_log)!r}\n",
    )
    rel_env = {"PATH": str(rel_bin), "HOME": str(tmp_path)}
    for extra in ({"CAT_RC": "1"}, {"SC_RC": "1"}, {"SC_NO_OUT": "1"}, *({"SC_PID": p} for p in bad_pids)):
        sudo_log.unlink(missing_ok=True)
        res = subprocess.run(  # noqa: S603 - runbook snippet with stubbed PATH
            [_bash()],
            input=f"{rel_block}\nrc=$?\necho AFTER:$rc\nfalse\necho STILL_ALIVE\n",
            text=True,
            capture_output=True,
            env={**rel_env, **extra},
            timeout=HANG_GUARD_SECONDS,
        )
        assert res.returncode == 0 and "STILL_ALIVE" in res.stdout and "AFTER:0" not in res.stdout, (extra, res.stdout)
        assert not sudo_log.exists(), (extra, sudo_log.read_text(encoding="utf-8") if sudo_log.exists() else "")
    # Also refuses empty MainPID when called on the LHS of || (where set -e is suppressed).
    sudo_log.unlink(missing_ok=True)
    res = subprocess.run(  # noqa: S603 - runbook snippet with stubbed PATH
        [_bash()],
        input=f"rc=0\n{rel_block.strip()} || rc=$?\necho AFTER:$rc\n",
        text=True,
        capture_output=True,
        env={**rel_env, "SC_PID": ""},
        timeout=HANG_GUARD_SECONDS,
    )
    assert res.returncode == 0 and "AFTER:0" not in res.stdout and not sudo_log.exists(), (res.stdout, res.stderr)
    for pid_env, want_pid in (({}, "4242"), ({"SC_PID": "1"}, "1"), ({"SC_PID": "4194304"}, "4194304")):
        sudo_log.unlink(missing_ok=True)
        res = subprocess.run(  # noqa: S603 - runbook snippet with stubbed PATH
            [_bash()], input=rel_block, text=True, capture_output=True, env={**rel_env, **pid_env}, timeout=HANG_GUARD_SECONDS
        )
        assert res.returncode == 0 and sudo_log.read_text(encoding="utf-8").strip() == (
            f"sha256sum /proc/{want_pid}/exe /opt/fastpath/fastpath"
        )

    # 3. Cmdline block stops on failed systemctl, any non-positive-integer MainPID, missing file, or failed tr.
    cmd_bin = tmp_path / "cmd-bin"
    cmd_bin.mkdir()
    tr_log = tmp_path / "tr.log"
    _write_exec(cmd_bin / "systemctl", systemctl_stub)
    _write_exec(
        cmd_bin / "tr",
        f"#!{bash}\nprintf '%s\\n' \"$*\" >> {str(tr_log)!r}\n[ \"${{TR_RC:-0}}\" -eq 0 ] || exit \"$TR_RC\"\necho cmd-ok\n",
    )
    (tmp_path / "cmdline-4242").write_bytes(b"fastpath\x00-flag\x00")
    for decoy in ("", "0", "01"):
        (tmp_path / f"cmdline-{decoy}").write_bytes(b"decoy\x00")
    rewritten_cmd = cmd_block.replace('"/proc/${pid}/cmdline"', f'"{tmp_path}/cmdline-${{pid}}"')
    assert rewritten_cmd != cmd_block
    cmd_env = {"PATH": str(cmd_bin), "HOME": str(tmp_path)}
    for extra in ({"SC_RC": "1"}, {"SC_NO_OUT": "1"}, *({"SC_PID": p} for p in bad_pids)):
        tr_log.unlink(missing_ok=True)
        res = subprocess.run(  # noqa: S603 - runbook snippet with stubbed PATH
            [_bash()],
            input=rewritten_cmd,
            text=True,
            capture_output=True,
            env={**cmd_env, **extra},
            timeout=HANG_GUARD_SECONDS,
        )
        assert res.returncode != 0 and res.stdout == "", (extra, res.returncode, res.stdout, res.stderr)
        assert not tr_log.exists(), (extra, "tr ran for invalid MainPID")
    tr_log.unlink(missing_ok=True)
    res = subprocess.run(  # noqa: S603 - runbook snippet with stubbed PATH
        [_bash()],
        input=f"rc=0\n{rewritten_cmd.strip()} || rc=$?\necho AFTER:$rc\n",
        text=True,
        capture_output=True,
        env={**cmd_env, "SC_PID": ""},
        timeout=HANG_GUARD_SECONDS,
    )
    assert res.returncode == 0 and "AFTER:0" not in res.stdout and not tr_log.exists(), (res.stdout, res.stderr)
    for extra in ({"SC_PID": "9999"}, {"TR_RC": "1"}):
        res = subprocess.run(  # noqa: S603 - runbook snippet with stubbed PATH
            [_bash()],
            input=rewritten_cmd,
            text=True,
            capture_output=True,
            env={**cmd_env, **extra},
            timeout=HANG_GUARD_SECONDS,
        )
        assert res.returncode != 0 and res.stdout == "", (extra, res.returncode, res.stdout, res.stderr)
    tr_log.unlink(missing_ok=True)
    res = subprocess.run([_bash()], input=rewritten_cmd, text=True, capture_output=True, env=cmd_env, timeout=HANG_GUARD_SECONDS)  # noqa: S603
    assert res.returncode == 0 and "cmd-ok" in res.stdout and tr_log.exists(), (res.stdout, res.stderr)

    # 4. STOPPED_AT block fails without masking, clears stale values, keeps caller alive, and sets variable on success.
    stop_bin = tmp_path / "stop-bin"
    stop_bin.mkdir()
    _write_exec(
        stop_bin / "date",
        f"#!{bash}\n[ \"${{DATE_RC:-0}}\" -eq 0 ] || exit \"$DATE_RC\"\nprintf '%s' \"${{DATE_OUT:-}}\"\n",
    )
    stop_env = {"PATH": str(stop_bin), "HOME": str(tmp_path)}
    for extra in ({"DATE_RC": "1"}, {"DATE_OUT": ""}):
        res = subprocess.run(  # noqa: S603 - runbook snippet with stubbed PATH
            [_bash()],
            input=f"STOPPED_AT=stale\n{stop_block}\nrc=$?\necho AFTER:$rc\necho VAL:${{STOPPED_AT:-UNSET}}\nfalse\necho STILL_ALIVE\n",
            text=True,
            capture_output=True,
            env={**stop_env, **extra},
            timeout=HANG_GUARD_SECONDS,
        )
        assert res.returncode == 0 and "STILL_ALIVE" in res.stdout and "AFTER:0" not in res.stdout, (extra, res.stdout)
        assert "STOPPED_AT=" not in res.stdout and "VAL:UNSET" in res.stdout, (extra, res.stdout)
    res = subprocess.run(  # noqa: S603 - runbook snippet with stubbed PATH
        [_bash()],
        input=f"{stop_block}\necho VAL:$STOPPED_AT\n",
        text=True,
        capture_output=True,
        env={**stop_env, "DATE_OUT": "2026-12-15T12:34:56Z\n"},
        timeout=HANG_GUARD_SECONDS,
    )
    assert res.returncode == 0
    assert res.stdout.splitlines() == ["STOPPED_AT=2026-12-15T12:34:56Z", "VAL:2026-12-15T12:34:56Z"], res.stdout


def test_runbook_documents_fresh_anchor_recovery_order_and_shared_retired_leases() -> None:
    section = _backfill_section()
    recovery = section[section.index("#### Recovering after an incomplete pass") :]
    recovery = recovery[: recovery.index("Handling the list for a person")]
    flat = " ".join(recovery.split())
    for phrase in (
        "interrupted or killed, failed, exited with anything other than `0` or `4`",
        "whose output was lost",
        "do **not** reuse the earlier `STOPPED_AT`",
        "Verify again that no old writer serves",
        "record a **new** `STOPPED_AT` (now)",
    ):
        assert phrase in flat, phrase
    order = [
        recovery.index("active_revision_json"),
        recovery.index("STOPPED_AT=\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\""),
        recovery.index("1 hour and 5 minutes"),
        recovery.index("step 1.2 Monitoring verification block"),
        recovery.index("lease-id-backfill"),
    ]
    # Note the intro mentions lease-id-backfill before the ordered steps; check step 5 separately.
    assert order[:4] == sorted(order[:4]), order
    assert recovery.rindex("lease-id-backfill") > order[3]

    full_flat = " ".join(section.split())
    assert "repairing the early authorization clears that lease's `retire_at`" in full_flat
    assert "late authorization causes no retirement update itself" in full_flat
    assert "linkage_mismatch_ids" in full_flat
    lower_flat = full_flat.lower()
    for phrase in (
        "stated limit:",
        "settled = true",
        "points to another authorization that points back to that reservation",
        "hand-made inconsistency",
        "payload_only",
        "python refund path",
        "settle one authorization together with another's reservation",
        "outside the walk",
        "full table scan",
        "reservation-driven reaper",
        "no production writer",
        "retired_lease_ids",
        "`missing_lease + retired_lease + unopenable + linkage_mismatch`",
        "once per distinct `(workspace_id, lease_id)` per page snapshot",
        "`payload.key_hash`",
        "tr_reservation.key_hash",
        "tr_gateway_authorization.key_hash",
        "retain its snapshot-verified envelope identity",
        "authorization row disappeared",
        "reported row's own action did not clear `retire_at`",
        "missing or retired concurrent fills do not increment `changed_before_write`",
        "fastpath_end_of_life",
        "whatever its `authorization_id` now says",
        "owner hold identity (`env.auth`)",
    ):
        assert phrase in lower_flat, phrase
    assert "before returning `changed_before_write`" not in lower_flat

    census_section = section[section.index("### 3. Running the lease census") :]
    census_exit3 = census_section[census_section.index("- `3`:") : census_section.index("- `2`:")]
    census_exit3_flat = " ".join(census_exit3.split())
    assert "rerun the complete guarded `lease-census` block above" in census_exit3_flat, census_exit3_flat
    assert "ask again with the same `T` and `-yes`" not in census_exit3_flat, census_exit3_flat


def test_runbook_documents_round8_envelope_loss_memory_and_checks() -> None:
    section = _backfill_section()
    flat = " ".join(section.split())
    lower = flat.lower()

    # Nit 1: envelope-loss exclusion from after_checked_at is qualified to absence at snapshot
    # in both the prose description and the unopenable_ids field bullet.
    assert "rather than counted as `unleased` or `after_checked_at`" not in lower
    assert "not counted as `unleased` or `after_checked_at`" not in lower
    assert "excluded from `after_checked_at` only when `fastpath_envelope` is absent or null at the snapshot" in lower
    unopenable = section[section.index("- `unopenable`, `unopenable_ids`:") : section.index("- `linkage_mismatch`,")]
    unopenable_lower = " ".join(unopenable.split()).lower()
    assert (
        "excluded from `after_checked_at` only when `fastpath_envelope` was absent or null at the snapshot"
        in unopenable_lower
    )
    assert (
        "lost its envelope between the snapshot and its fresh candidate transaction appears in both "
        "`after_checked_at_ids` and `unopenable_ids`" in unopenable_lower
    )

    # Nit 2: run-wide memory cost documented next to the pagination description.
    step2 = section[section.index("### 2. Running the final backfill on a node") : section.index("**Stated limit:**")]
    intro = " ".join(step2.split("\n\n")[1].split()).lower()
    assert "default 500" in intro
    assert "330 mib per million" in intro
    assert "page limit does not bound them" in intro
    assert "open authorizations walked" in intro

    # Round 8 checks summarized accurately.
    for phrase in (
        "on an unleased payload every present identity field must be a matching non-empty string",
        "genuinely absent legacy fields remain compatible",
        "`payload.fastpath_end_of_life` to equal the envelope's signed `endoflife` at microsecond precision",
        "never overwritten or dropped",
        "without erasing the snapshot claimant",
    ):
        assert phrase in lower, phrase
