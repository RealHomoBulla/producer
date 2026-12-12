#!/usr/bin/env python3
"""usage_log.py — one row per call in .runtime/usage_hourly.jsonl with the used percent of every pool.

    python tools/usage_log.py tick    # run it hourly from any scheduler (cron, a user timer, Task Scheduler)
    python tools/usage_log.py tail

Pools are declared as [[usage.pools]] in producer.toml (see tools/pool_burn.py). A pool that cannot be read is
written as null, never guessed.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pool_burn  # noqa: E402


def tick(root: Path = pool_burn.ROOT, run=None) -> dict:
    values = {}
    for pool in pool_burn.pools(root):
        got = pool_burn.read(pool, **({"run": run} if run else {}))
        values[pool["name"]] = None if got is None else got[0]
    row = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "pools": values}
    path = pool_burn.log_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row) + "\n")
    return row


def main(argv: list[str], root: Path = pool_burn.ROOT) -> int:
    mode = argv[1] if len(argv) > 1 else "tail"
    if mode == "tick":
        print(json.dumps(tick(root)))
        return 0
    if mode == "tail":
        path = pool_burn.log_path(root)
        print("\n".join(path.read_text(encoding="utf-8").splitlines()[-12:]) if path.exists() else "no rows yet")
        return 0
    print("usage: usage_log.py tick|tail", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
