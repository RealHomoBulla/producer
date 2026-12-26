#!/usr/bin/env python3
"""Seats and limits as producer.toml holds them now: the only place a page may point to for a count.

    python3 tools/seats.py          # Producer routes, open seats, limits
    python3 tools/seats.py --all    # closed seats too (count 0)

It reads the file, not the pools: whether a pool answers is `python3 tools/usage.py`, whether the machine has room is
`python3 tools/worker.py load`, how many run now is `python3 tools/guardian.py status`.
"""
from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

CONFIG = Path(__file__).resolve().parent.parent / "producer.toml"
MODEL = re.compile(r"(?:--model[ =]|(?<=\s)-m |VIBE_ACTIVE_MODEL=)\"?([\w./#-]+)")
EFFORT = re.compile(r"(?:--effort|model_reasoning_effort=)[ =]?\"?(\w+)")


def model_of(command: str) -> str:
    """Model and effort named in a launch command; a command that keeps them elsewhere says so."""
    model, effort = MODEL.search(command), EFFORT.search(command)
    return " ".join(m.group(1) for m in (model, effort) if m) or "(set by the seat's own config)"


def lines(config: dict, everything: bool = False) -> list[str]:
    roster = config.get("roster", [])
    seats = [seat for seat in roster if everything or seat.get("count", 0) > 0]
    routes = [route for route in config.get("producer_routes", []) if route.get("enabled", True)]
    limits = config.get("limits", {})
    out = ["Producer, first live route wins: " + ", ".join(f"{r['name']} ({model_of(r.get('command', ''))})" for r in routes)]
    out.append(f"Seats: {sum(s.get('count', 0) for s in roster)} places on {sum(s.get('count', 0) > 0 for s in roster)} open seats; "
               f"{sum(s.get('count', 0) <= 0 for s in roster)} seats closed")
    out += [f"  {s.get('count', 0):>3}  {s['name']:<26} {model_of(s.get('command', ''))}" for s in seats]
    out.append("Limits: " + ", ".join(f"{k} = {v}" for k, v in limits.items() if not isinstance(v, (list, dict))))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--all", action="store_true", help="closed seats too")
    parser.add_argument("--config", type=Path, default=CONFIG)
    args = parser.parse_args(argv)
    try:
        config = tomllib.loads(args.config.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        print(f"cannot read {args.config}: {error}", file=sys.stderr)
        return 2
    print("\n".join(lines(config, args.all)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
