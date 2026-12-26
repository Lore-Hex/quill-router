"""Which model checks one of CI's proof shards runs.

`check.sh --shard K/N` asks this for its configurations, and check_mutants.py
for the mutants and survivors. All of them are placed together, the longest
first, each in the shard with the least to do, so every one is in exactly one
shard. shard-seconds.json holds what those of five seconds or more took in CI
(run 51749496380, 2026-12-25); every other counts as USUAL. A missing or stale
name there costs balance, never a check.

    python3 shards.py K/N

prints every configuration, one to a line, with `mine` or `other`.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path

PROOFS = Path(__file__).resolve().parent
USUAL = 2.0


def shard(text: str) -> tuple[int, int]:
    """K/N: which of how many shards."""
    match = re.fullmatch(r"([1-9][0-9]*)/([1-9][0-9]*)", text)
    if not match or int(match[1]) > int(match[2]):
        raise argparse.ArgumentTypeError(f"expected K/N with 1 <= K <= N, not {text!r}")
    return int(match[1]), int(match[2])


def place(names: Iterable[str], seconds: Mapping[str, float], shards: int) -> dict[str, int]:
    """The shard, from 1, of each name."""
    loads = [0.0] * shards
    placed: dict[str, int] = {}
    for name in sorted(set(names), key=lambda name: (-seconds.get(name, USUAL), name)):
        at = min(range(shards), key=lambda index: (loads[index], index))
        loads[at] += seconds.get(name, USUAL)
        placed[name] = at + 1
    return placed


def configurations() -> list[str]:
    return sorted(path.name.removesuffix(".cfg") for path in PROOFS.glob("*.cfg"))


def placement(shards: int) -> dict[str, int]:
    """The shard of every configuration (Spec or Spec.variant) and of every
    mutant and survivor (Spec/name)."""
    manifest = tomllib.loads((PROOFS / "manifest.toml").read_text(encoding="utf-8"))
    entries = [f"{spec}/{entry['name']}" for spec, its in manifest.items()
               for entry in (*its.get("mutants", []), *its.get("survivors", []))]
    seconds = json.loads((PROOFS / "shard-seconds.json").read_text(encoding="utf-8"))
    return place([*configurations(), *entries], seconds, shards)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("shard", type=shard, metavar="K/N")
    own, shards = parser.parse_args(argv).shard
    placed = placement(shards)
    for name in configurations():
        print(name, "mine" if placed[name] == own else "other")
    return 0


if __name__ == "__main__":
    sys.exit(main())
