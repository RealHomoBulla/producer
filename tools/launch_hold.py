#!/usr/bin/env python3
"""A break the owner asks for: the Guardian starts no new Worker until the hold is lifted.

    python tools/launch_hold.py on       hold launches; Workers that already run go on to their end
    python tools/launch_hold.py off      lift it
    python tools/launch_hold.py boot     lift a hold older than the last boot (Linux; run it from a timer after a
                                         boot when the break was "until I have restarted the computer")
    python tools/launch_hold.py status   held | free
"""
from __future__ import annotations

import sys
from pathlib import Path

import paths

HOLD = paths.RUNTIME / "launch_hold"


def boot_time(stat: str = "/proc/stat") -> int:
    for line in Path(stat).read_text(encoding="utf-8").splitlines():
        if line.startswith("btime "):
            return int(line.split()[1])
    raise SystemExit("no btime in " + stat)


def lift_after_boot(hold: Path, booted: float) -> bool:
    """True when the hold was older than the boot and is gone now."""
    if not hold.exists() or hold.stat().st_mtime >= booted:
        return False
    hold.unlink()
    return True


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd in ("-h", "--help"):
        print(__doc__)
        return 0
    if cmd == "on":
        HOLD.parent.mkdir(parents=True, exist_ok=True)
        HOLD.write_text("owner break\n", encoding="utf-8")
    elif cmd == "off":
        HOLD.unlink(missing_ok=True)
    elif cmd == "boot":
        if not Path("/proc/stat").exists():
            print("boot: only on Linux; use `off`", file=sys.stderr)
            return 2
        print("lifted" if lift_after_boot(HOLD, boot_time()) else "nothing to lift")
        return 0
    elif cmd != "status":
        print(__doc__, file=sys.stderr)
        return 2
    print("held" if HOLD.exists() else "free")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
