#!/usr/bin/env python3
"""pool_burn.py — level, burn per hour and hours left of every quota pool you configure.

    python tools/pool_burn.py table [--json]

A pool is any quota with a percentage. It is declared in producer.toml; the command prints the USED percent
(a number, or JSON {"used_pct": 41, "resets_at": "<ISO time>"}) and is the only thing that knows a provider:

    [[usage.pools]]
    name = "<pool>"
    command = "<command that prints the used percent>"

The burn per hour comes from the log `tools/usage_log.py tick` writes. A negative step is a reset and is
never averaged into a rate. Read-only; prints no key.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None

ROOT = Path(__file__).resolve().parent.parent
TIMEOUT = 60


def log_path(root: Path = ROOT) -> Path:
    return root / ".runtime" / "usage_hourly.jsonl"


def parse_ts(text: str) -> datetime:
    stamp = datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def pools(root: Path = ROOT) -> list[dict]:
    path = root / "producer.toml"
    if not tomllib or not path.is_file():
        return []
    rows = tomllib.loads(path.read_text(encoding="utf-8")).get("usage", {}).get("pools", [])
    return [r for r in rows if isinstance(r, dict) and r.get("name") and r.get("command")]


def parse_reading(out: str) -> tuple[float, str] | None:
    """(used percent, reset time or "") from a command's output; None when it says nothing usable."""
    out = out.strip()
    try:
        value = json.loads(out)
        if isinstance(value, dict):
            used, resets = float(value["used_pct"]), str(value.get("resets_at") or "")
        else:
            used, resets = float(value), ""
    except (ValueError, KeyError, TypeError):
        return None
    return (used, resets) if 0 <= used <= 100 else None


def read(pool: dict, run=subprocess.run) -> tuple[float, str] | None:
    try:
        done = run(pool["command"], shell=True, capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_reading(done.stdout) if done.returncode == 0 else None


def history(root: Path = ROOT) -> list[dict]:
    path = log_path(root)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
            row["_at"] = parse_ts(row["ts"])
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(row.get("pools"), dict):
            rows.append(row)
    return rows


def latest(name: str, root: Path = ROOT) -> float | None:
    for row in reversed(history(root)):
        if row["pools"].get(name) is not None:
            return float(row["pools"][name])
    return None


def burn_per_hour(rows: list[dict], name: str, now: datetime, hours: float = 24) -> float | None:
    """Percent per hour over the last `hours`, counting only rises; None with under an hour of readings."""
    seen = [(r["_at"], float(r["pools"][name])) for r in rows
            if r["pools"].get(name) is not None and r["_at"] >= now - timedelta(hours=hours)]
    if len(seen) < 2:
        return None
    moved = seconds = 0.0
    for (t0, v0), (t1, v1) in zip(seen, seen[1:]):
        if v1 >= v0:
            moved += v1 - v0
            seconds += (t1 - t0).total_seconds()
    return moved / (seconds / 3600) if seconds >= 3600 else None


def table(root: Path = ROOT, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    rows = history(root)
    out = []
    for pool in pools(root):
        name = pool["name"]
        used = latest(name, root)
        rate = burn_per_hour(rows, name, now)
        left = (100 - used) / rate if used is not None and rate else None
        out.append({"pool": name, "used_pct": used, "pct_per_hour": rate, "hours_left": left})
    return out


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    ap = argparse.ArgumentParser(description="level, burn per hour and hours left of each pool")
    ap.add_argument("cmd", nargs="?", default="table", choices=["table"])
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    rows = table(root)
    if args.json:
        print(json.dumps(rows))
        return 0
    if not rows:
        print("no [[usage.pools]] in producer.toml")
    for r in rows:
        used = "no reading" if r["used_pct"] is None else f"{r['used_pct']:.0f}% used"
        rate = "rate unknown" if r["pct_per_hour"] is None else f"{r['pct_per_hour']:.2f} %/h"
        left = "" if r["hours_left"] is None else f" · {r['hours_left']:.0f} h left"
        print(f"{r['pool']}: {used} · {rate}{left}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
