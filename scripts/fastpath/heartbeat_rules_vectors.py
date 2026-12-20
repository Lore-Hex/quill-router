"""Golden streams: what the authorization's row says of each heartbeat by the
rules that its lease's owner has too (docs/design/fast-admission-terminals.md
section 5.2).

Each stream is put to `heartbeat_gateway_atomic`, one heartbeat after another.
`TestAnOwnersRulesAreTheRows` (fastpath/internal/frontdoor) puts the same to an
owner by its front door, checked and then sent, and keeps what is answered in
`heartbeat_rules_answers_v1.json`; `tests/test_fastpath_heartbeat_vectors.py`
holds this file to the script and compares those answers with the row's, as a
router does.

    uv run python scripts/fastpath/heartbeat_rules_vectors.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from tests import test_stage_d_heartbeat as row  # noqa: E402

OUTPUT = ROOT / "fastpath" / "testdata" / "heartbeat_rules_v1.json"
SERVED, OTHER = "anthropic/test", "anthropic/other"
COUNTS = {
    "cache_creation_input_tokens": 2,
    "cache_read_input_tokens": 3,
    "input_tokens": 40,
    "output_tokens": 10,
    "price_tier_input_tokens": 45,
    "reasoning_tokens": 4,
}


def _beat(seq: int, digest: str = "", endpoint: str = SERVED, **counts: int) -> dict[str, Any]:
    """A heartbeat, its body's digest told by a letter (its sequence's, or else
    `digest`) and its counts as COUNTS but for `counts`."""
    letter = digest or "0123456789abcdef"[seq]
    return {"seq": seq, "digest": letter * 64, "endpoint": endpoint, "counts": {**COUNTS, **counts}}


STREAMS: dict[str, list[dict[str, Any]]] = {
    "each more than the one before": [_beat(1), _beat(2, output_tokens=11), _beat(5, output_tokens=12, reasoning_tokens=5)],
    "as many as before": [_beat(1), _beat(2)],
    "the first again, and then another with its sequence": [_beat(1), _beat(1), _beat(1, "e")],
    "one before the last, and the last again": [_beat(1), _beat(3), _beat(2), _beat(1), _beat(3)],
    "a first that is not the first": [_beat(2), _beat(7), _beat(1), _beat(2)],
    "another endpoint, refused and then left": [_beat(1), _beat(2, endpoint=OTHER), _beat(2, "e"), _beat(3, endpoint=OTHER)],
    "another endpoint with the sequence and the digest of the last": [_beat(1), _beat(2, "e", endpoint=OTHER)],
    "another endpoint and fewer tokens": [_beat(1), _beat(2, endpoint=OTHER, output_tokens=1)],
    "an older one with another endpoint and fewer tokens": [_beat(1), _beat(2), _beat(1, "e", endpoint=OTHER, output_tokens=1)],
    **{
        f"fewer {name}": [_beat(1), _beat(2, **{name: COUNTS[name] - 1}), _beat(2, "e"), _beat(3, **{name: COUNTS[name] - 1})]
        for name in COUNTS
    },
    "fewer of one, as many in all": [_beat(1), _beat(2, input_tokens=39, output_tokens=11)],
    "none, and then some": [_beat(1, **dict.fromkeys(COUNTS, 0)), _beat(2), _beat(3, **dict.fromkeys(COUNTS, 0))],
}


def streams() -> list[dict[str, Any]]:
    made = []
    for name, beats in STREAMS.items():
        database, _ = row._seed()
        said = []
        for beat in beats:
            got = row._heartbeat(
                database, seq=beat["seq"], endpoint_id=beat["endpoint"], usage=beat["counts"], payload_hash=beat["digest"],
            )
            assert got.accepted or got.owner_rule, (name, beat, got)
            said.append({**beat, "before": got.held_seq, "rule": got.reason or ""})
        made.append({"name": name, "beats": said})
    return made


def render() -> str:
    """The file's text: one stream a line, so a change shows as the streams it changes."""
    lines = [json.dumps(stream, sort_keys=True, separators=(",", ":")) for stream in streams()]
    return "[\n" + ",\n".join(lines) + "\n]\n"


if __name__ == "__main__":
    OUTPUT.write_text(render(), encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(ROOT)}")
