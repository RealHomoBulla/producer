#!/usr/bin/env python3
"""Keep a subscription pool's weekly burn on a straight line to a chosen end time (vendor-neutral).

    python tools/claude_pace.py set --end <ISO time> [--reserve 5]
    python tools/claude_pace.py run       # hourly, after tools/usage_log.py tick
    python tools/claude_pace.py status

The line runs from (now, used %) to (end, 100 - reserve %). `run` moves ONE seat of [night] by ONE step: ahead of the
line by more than AHEAD points a seat is taken away (in the order written), behind by more than BEHIND it is given back
up to the current mode's count. Night gets NIGHT_MARGIN extra points. The floor is [night.floor] "<seat>" = n (default 0).
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claude_night  # noqa: E402
import pool_burn  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
AHEAD = 2.0
BEHIND = 5.0
NIGHT_MARGIN = 8.0


def state_path(root: Path) -> Path:
    return root / ".runtime" / "pace.json"


def line(state: dict, now: datetime) -> float:
    start, end = pool_burn.parse_ts(state["start"]), pool_burn.parse_ts(state["end"])
    top = 100.0 - float(state.get("reserve", 5))
    first = float(state["start_pct"])
    if now >= end:
        return top
    share = max(0.0, (now - start).total_seconds() / max(1.0, (end - start).total_seconds()))
    return first + (top - first) * share


def _margin(mode: str) -> float:
    return AHEAD + (NIGHT_MARGIN if mode == "night" else 0.0)


def slowing(root: Path, mode: str, now: datetime) -> bool:
    """True while the pool is ahead of its line. An unset or unreadable pace means no."""
    pool = claude_night.config(root).get("pool")
    state = claude_night.read_state(state_path(root))
    if not pool or not state:
        return False
    used = pool_burn.latest(pool, root)
    try:
        return used is not None and used > line(state, now) + _margin(mode)
    except (ValueError, KeyError, TypeError):
        return False


def step(root: Path, used: float, now: datetime) -> str:
    conf = claude_night.config(root)
    state = claude_night.read_state(state_path(root))
    mode = claude_night.mode_of(root)
    caps = {seat: int(n) for seat, n in conf.get(mode, {}).items()}
    floors = conf.get("floor", {})
    current = claude_night.counts(root)
    allowed = line(state, now)
    if used > allowed + _margin(mode):
        for seat in caps:
            have = current.get(seat, 0)
            if have > int(floors.get(seat, 0)):
                claude_night.set_counts({seat: have - 1}, root)
                return f"down {seat} {have}->{have - 1}"
        return "ahead of the line, every paced seat already at its floor"
    if used < allowed - BEHIND:
        for seat in reversed(list(caps)):
            have = current.get(seat, 0)
            if have < caps[seat]:
                claude_night.set_counts({seat: have + 1}, root)
                return f"up {seat} {have}->{have + 1}"
        return "behind the line, every paced seat at this mode's count"
    return "on the line"


def main(argv: list[str], root: Path = ROOT) -> int:
    ap = argparse.ArgumentParser(description="pace a subscription pool's week")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("run")
    setter = sub.add_parser("set")
    setter.add_argument("--end", required=True)
    setter.add_argument("--reserve", type=float, default=5)
    args = ap.parse_args(argv)
    now = datetime.now(timezone.utc)
    pool = claude_night.config(root).get("pool")
    if not pool:
        print("no [night] pool in producer.toml", file=sys.stderr)
        return 1
    used = pool_burn.latest(pool, root)
    if used is None:
        print(f"no reading of {pool} yet: run tools/usage_log.py tick", file=sys.stderr)
        return 1
    if args.cmd == "set":
        state = {"start": now.isoformat(), "start_pct": used, "end": pool_burn.parse_ts(args.end).isoformat(),
                 "reserve": args.reserve}
        claude_night.write_state(state_path(root), state)
        print(state)
        return 0
    state = claude_night.read_state(state_path(root))
    if not state:
        print("not set: claude_pace.py set --end <ISO time>", file=sys.stderr)
        return 1
    if args.cmd == "status":
        print(f"{pool} {used:.0f}% · line {line(state, now):.1f}% · end {state['end']} · mode {claude_night.mode_of(root)}")
        return 0
    print(step(root, used, now))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
