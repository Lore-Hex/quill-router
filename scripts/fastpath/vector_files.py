"""The command line of a generator that writes several golden files."""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from scripts.ci.shard_common import fraction


def write(argv: Sequence[str], renders: Mapping[str, tuple[Path, Callable[..., str]]], root: Path) -> None:
    """[NAME ...]: which files, all of them by default. --out DIR writes below
    DIR, not in the repository; --print writes to stdout; --part K/N asks for
    part K of N of one file, whose render takes the two numbers. The
    repository's files are whole, so a part is only written outside of it."""
    parser = argparse.ArgumentParser(description=write.__doc__)
    parser.add_argument("names", nargs="*", metavar="NAME")
    parser.add_argument("--out", type=Path, default=root)
    parser.add_argument("--print", action="store_true", dest="stdout")
    parser.add_argument("--part", type=fraction, metavar="K/N")
    args = parser.parse_args(argv)
    if unknown := set(args.names) - set(renders):
        parser.error(f"not one of {', '.join(renders)}: {', '.join(sorted(unknown))}")
    if args.part and len(args.names) != 1:
        parser.error("--part needs the one file it is a part of")
    if args.part and not args.stdout and _inside((args.out / renders[args.names[0]][0]).parent, root):
        parser.error("--part needs --print, or an --out that is not in the repository")
    for name in args.names or renders:
        relative, render = renders[name]
        text = render(*args.part) if args.part else render()
        if args.stdout:
            sys.stdout.write(text)
            continue
        target = args.out / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        # A new file, not new contents: another name of the old one keeps them.
        handle, written = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
        with open(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.chmod(written, 0o644)
        os.replace(written, target)
        print(f"wrote {target}")


def _inside(directory: Path, root: Path) -> bool:
    """By what the paths lead to: a disk may know a directory by several names."""
    directory = directory.resolve()
    if not root.exists():
        return directory.is_relative_to(root.resolve())
    return any(above.exists() and above.samefile(root) for above in (directory, *directory.parents))
