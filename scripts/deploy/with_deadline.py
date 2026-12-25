#!/usr/bin/env python3
"""Run a command that may hang: `with_deadline.py 10 gcloud run services describe ...`.

Prints what it wrote and exits as it did, or says nothing and exits 124 once
the seconds are over. Unlike timeout(1) it leaves the command in the caller's
process group, so that whoever ends that group ends the command too.
"""

from __future__ import annotations

import subprocess
import sys


def main() -> int:
    try:
        done = subprocess.run(  # noqa: S603 - the calling script's own command.
            sys.argv[2:], stdout=subprocess.PIPE, timeout=float(sys.argv[1]), check=False)
    except subprocess.TimeoutExpired:
        return 124
    sys.stdout.buffer.write(done.stdout)
    return 1 if done.returncode < 0 else done.returncode


if __name__ == "__main__":
    raise SystemExit(main())
