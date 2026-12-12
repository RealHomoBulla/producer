#!/usr/bin/env python3
"""Worker seats of one subscription pool by day and by night (vendor-neutral despite the file name).

    python tools/claude_night.py day|night|status

producer.toml names the pool and the seat counts of each mode; only the `count` lines of those [[roster]] seats change
(a ceiling: running workers finish). `tools/load_mode.py day|night` calls this too.

    [night]
    pool = "<pool>"              # a [[usage.pools]] name, used by tools/claude_pace.py
    [night.day]
    "<seat>" = 1
    [night.night]
    "<seat>" = 3

While the pacer is in slow-down, a mode switch may only lower a seat.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import guardian  # noqa: E402  (restore_roster_counts: the one roster surgeon)
import pool_burn  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
MODES = ("day", "night")


def config(root: Path = ROOT) -> dict:
    path = root / "producer.toml"
    if not pool_burn.tomllib or not path.is_file():
        return {}
    return pool_burn.tomllib.loads(path.read_text(encoding="utf-8")).get("night", {})


def counts(root: Path = ROOT) -> dict[str, int]:
    return {seat.name: seat.count for seat in guardian.load_config(root).roster}


def set_counts(wanted: dict[str, int], root: Path = ROOT) -> None:
    path = root / "producer.toml"
    text = path.read_text(encoding="utf-8")
    new = guardian.restore_roster_counts(text, wanted)
    if new != text:
        tmp = path.with_suffix(".toml.tmp")
        tmp.write_text(new, encoding="utf-8")
        os.replace(tmp, path)


def read_state(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def write_state(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def mode_of(root: Path = ROOT) -> str:
    return read_state(root / ".runtime" / "night_mode.json").get("mode") or "day"


def apply(mode: str, root: Path = ROOT, now: datetime | None = None) -> dict[str, int]:
    """Set the mode's seat counts; returns the counts written. Unknown seats are an error, not skipped."""
    import claude_pace
    profile = config(root).get(mode, {})
    if not profile:
        return {}
    current = counts(root)
    slow = claude_pace.slowing(root, mode, now or datetime.now(timezone.utc))
    wanted = {seat: min(int(n), current.get(seat, int(n))) if slow else int(n) for seat, n in profile.items()}
    set_counts(wanted, root)
    write_state(root / ".runtime" / "night_mode.json", {"mode": mode})
    return wanted


def main(argv: list[str], root: Path = ROOT) -> int:
    mode = argv[1] if len(argv) > 1 else "status"
    if mode == "status":
        print("mode", mode_of(root), counts(root))
        return 0
    if mode not in MODES:
        print("usage: claude_night.py day|night|status", file=sys.stderr)
        return 2
    try:
        wanted = apply(mode, root)
    except KeyError as exc:
        print(f"claude_night: {exc}", file=sys.stderr)
        return 1
    print(mode, wanted or "no [night] profile in producer.toml: nothing changed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
