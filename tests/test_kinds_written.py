"""scripts/fastpath/kinds_written.py: has every process written what it counted?"""

from __future__ import annotations

import importlib.util
import runpy
import shlex
import sys
from pathlib import Path
from typing import Any

import pytest

from trusted_router.services import shape_counts

ROOT = Path(__file__).resolve().parents[1]
_PATH = ROOT / "scripts/fastpath/kinds_written.py"
_SPEC = importlib.util.spec_from_file_location("kinds_written", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
written = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = written
_SPEC.loader.exec_module(written)

START, END = "2026-12-31T20:00:00Z", "2026-12-31T20:20:00Z"


def settle(at: str, process: str = "p1", took: str = "0.25s") -> str:
    return f"2026-12-31T{at}Z\t{process}\t{took}\t"


def count(at: str, process: str = "p1", more: int = 0) -> str:
    """A line as the router itself writes it."""
    many = {f"kind-{n}-{'x' * 60}": 1 for n in range(100 if more else 2)}
    packed = shape_counts.line("settle_shapes", many, None)
    assert packed is not None and f" more={more} " in packed[0]
    return f"2026-12-31T{at}Z\t{process}\t\t{packed[0].rstrip()}"


def run(tmp_path: Path, *lines: str, start: str = START, end: str = END) -> int:
    file = tmp_path / "read.txt"
    file.write_text("".join(f"{line}\n" for line in lines))
    code: int = written.main([str(file), "--start", start, "--end", end])
    return code


@pytest.mark.parametrize("lines", [
    [settle("20:05:00"), count("20:05:01")],
    [count("20:05:01"), settle("20:05:00")],  # a read has the newest first
    [settle("20:05:00"), count("20:05:30", more=1), count("20:06:30")],
    # What came after all was written is of later settles.
    [settle("20:05:00"), count("20:05:30"), count("20:06:30", more=1)],
    [settle("20:05:00"), count("20:05:30"), settle("20:20:01"), settle("19:59:59")],
    [settle("20:05:00"), count("20:05:30"), settle("20:07:00", "p2"), count("20:21:00", "p2")],
    [settle("20:20:00.000000"), count("20:20:00.250001")],
])
def test_every_process_has_written_all(lines: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(tmp_path, *lines) == 0
    assert capsys.readouterr().out == f"{2 if 'p2' in str(lines) else 1} processes settled then, 0 of them have not written all\n"


@pytest.mark.parametrize(("lines", "says"), [
    ([settle("20:05:00")], "p1 settled until 20:05:00 and has written nothing since"),
    ([settle("20:05:00"), count("20:04:59")], "p1 settled until 20:05:00 and has written nothing since"),
    # The count may have been taken while the settle was still being done.
    ([settle("20:05:00", took="3.5s"), count("20:05:02")], "p1 settled until 20:05:03 and has written nothing since"),
    ([settle("20:05:00", took="3.5s"), settle("20:05:01"), count("20:05:02")], "p1 settled until 20:05:03 and has written nothing since"),
    ([settle("20:05:00"), count("20:05:30"), settle("20:06:00")], "p1 settled until 20:06:00 and has written nothing since"),
    ([count("20:06:30", more=1), settle("20:05:00"), count("20:05:30", more=1)], "p1 settled until 20:05:00 and has more to write at 20:06:30"),
    # One process doesn't speak for another.
    ([settle("20:05:00"), count("20:05:30"), settle("20:05:00", "p2")], "p2 settled until 20:05:00 and has written nothing since"),
    ([settle("20:00:00"), settle("20:05:00", "p2"), count("20:05:30", "p2")], "p1 settled until 20:00:00 and has written nothing since"),
])
def test_one_that_has_not(lines: list[str], says: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(tmp_path, *lines) == 1
    said = capsys.readouterr().out.splitlines()
    assert said == [f"...{says}", f"{2 if 'p2' in str(lines) else 1} processes settled then, 1 of them have not written all"]


@pytest.mark.parametrize("lines", [
    [], [count("20:05:01")], [settle("19:59:59"), count("20:05:01")],
    [settle("20:05:00"), count("20:05:01"), "2026-12-31T20:06:00Z\tp1"],
    [settle("20:05:00"), count("20:05:01"), settle("20:06:00", took="")],
    [settle("20:05:00"), count("20:05:01"), settle("20:06:00", took="long")],
    [settle("20:05:00"), count("20:05:01"), settle("20:06:00", process="")],
    [settle("20:05:00"), count("20:05:01"), count("20:06:01")[:-1]],
    [settle("20:05:00"), count("20:05:01"), count("20:06:01") + " and more"],
    [settle("20:05:00"), count("20:05:01"), count("20:06:01").replace("settle_shapes", "leased_wire")],
    [settle("20:05:00"), count("20:05:01"), count("20:06:01").replace("Z\t", "\t")],
    [settle("20:05:00"), count("20:05:01"), count("20:06:01").replace("2026-", "26-")],
])
def test_what_shows_nothing_is_no_answer(lines: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(tmp_path, *lines) == 2
    said = capsys.readouterr()
    assert said.out == "" and said.err.startswith("not shown: ")


def test_a_read_at_its_limit_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """It leaves out the oldest, and says nothing of it."""
    lines = [count("20:05:30"), settle("20:05:00")]
    monkeypatch.setattr(written, "LIMIT", 3)
    assert run(tmp_path, *lines) == 0
    monkeypatch.setattr(written, "LIMIT", 2)
    assert run(tmp_path, *lines) == 2
    assert written.main([str(tmp_path / "none.txt"), "--start", START, "--end", END]) == 2


@pytest.mark.parametrize(("line", "code"), [(count("20:05:01"), 0), (count("20:05:01", more=1), 1), ("", 2)])
def test_the_script_ends_with_what_it_found(line: str, code: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    file = tmp_path / "read.txt"
    file.write_text(f"{settle('20:05:00') if line else ''}\n{line}\n")
    monkeypatch.setattr(sys, "argv", [str(_PATH), str(file), "--start", START, "--end", END])
    with pytest.raises(SystemExit) as ended:
        runpy.run_path(str(_PATH), run_name="__main__")
    assert ended.value.code == code


def test_the_runbook_reads_what_the_script_takes() -> None:
    """Its command names the four fields in their order, and the script's limit."""
    book = (ROOT / "docs/runbooks/fastpath-deploy.md").read_text()
    part = book[book.index("### Traffic of our own"):book.index("### Closing off a day, or a size")]
    block = next(block for block in part.split("```bash\n")[1:] if "kinds_written.py" in block).split("```")[0]
    read, check = (shlex.split(command) for command in block.replace("\\\n", " ").strip().split("\n"))
    said: dict[str, Any] = dict(word.split("=", 1) for word in read if word.startswith("--"))
    assert said["--format"] == "value(timestamp,labels.instanceId,httpRequest.latency,textPayload)"
    assert said["--limit"] == str(written.LIMIT) and read[-2:] == [">", "kinds_written.txt"]
    assert shape_counts.PREFIX.partition("INFO ")[2] + "metric=settle_shapes" in read[3]
    assert check[:3] == ["python3", "scripts/fastpath/kinds_written.py", "kinds_written.txt"]
    assert check[3:] == ["--start", "$START", "--end", "$END"] and "$START" in read[3]
