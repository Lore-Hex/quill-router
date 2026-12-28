"""What the planner (shard_files.py) and the pytest plugin (shard_plugin.py) of
CI's shards read alike."""

from __future__ import annotations

import argparse

# The xdist workers of each job that runs shards (`-n 4` in ci.yml).
WORKERS = 4
# The least a test takes: about the shortest that was ever recorded. Without it,
# tests recorded at no time at all would all go to one shard.
LEAST = 0.0005


def fraction(text: str) -> tuple[int, int]:
    """K/N: which of how many."""
    part, separator, parts = text.partition("/")
    if not (separator and part.isascii() and part.isdigit() and parts.isascii() and parts.isdigit()
            and 1 <= int(part) <= int(parts)):
        raise argparse.ArgumentTypeError(f"expected K/N with 1 <= K <= N, not {text!r}")
    return int(part), int(parts)


def cost(nodeid: str, seconds: float) -> float:
    """What a test takes of a shard. The tests of an xdist group, whose recorded
    IDs end in "@<group>", all run on one worker, so a second of one can cost
    the shard a second of every worker."""
    seconds = max(seconds, LEAST)
    return seconds * WORKERS if "@" in nodeid.rpartition("]")[2] else seconds
