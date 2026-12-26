#!/usr/bin/env python3
"""python tools/load_mode.py day|night|quiet|full|release|status

Rewrites ONLY the value of `max_load = N` under [limits] in producer.toml; the Guardian re-reads the
config when the file changes. `day`/`night` also set the [night] seat counts (tools/claude_night.py).
The levels come from [load_modes]. `quiet` and `full` write a hold that
`day`/`night` calls (for example from a timer) respect until `release`.
"""
import re
import sys
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODES = {"day": 85, "night": 90, "quiet": 30, "full": 100}
LINE = re.compile(r"^max_load = (\d+(?:\.\d+)?)", re.M)


def modes(text: str) -> dict:
    table = tomllib.loads(text).get("load_modes", {}) if tomllib else {}
    return {**DEFAULT_MODES, **table}


def main(argv, root: Path = ROOT) -> int:
    if any(arg in ("-h", "--help") for arg in argv[1:]):
        print(__doc__)
        return 0
    toml, hold = root / "producer.toml", root / ".runtime" / "load_mode.hold"
    mode = argv[1] if len(argv) > 1 else "status"
    text = toml.read_text(encoding="utf-8")
    found = LINE.search(text)
    if not found:
        print("max_load line not found", file=sys.stderr)
        return 2
    if mode == "status":
        print("max_load", found.group(1))
        return 0
    levels = modes(text)
    if mode == "release":
        hold.unlink(missing_ok=True)
        mode = "day"
    elif mode in ("day", "night") and hold.exists():
        print(f"held by {hold.read_text(encoding='utf-8').strip()!r}; {mode} ignored (load_mode.py release lifts it)")
        return 0
    if mode not in levels:
        print(f"usage: load_mode.py {'|'.join(levels)}|release|status", file=sys.stderr)
        return 2
    if mode not in ("day", "night"):
        hold.parent.mkdir(parents=True, exist_ok=True)
        hold.write_text(mode + "\n", encoding="utf-8")
    want = levels[mode]
    toml.write_text(text[: found.start(1)] + str(want) + text[found.end(1):], encoding="utf-8")
    print("max_load", found.group(1), "->", want)
    return seats(mode, root) if mode in ("day", "night") else 0


def seats(mode: str, root: Path) -> int:
    """Night completeness: the [night] seat counts follow the load mode; no profile = nothing to do."""
    if not tomllib or "night" not in tomllib.loads((root / "producer.toml").read_text(encoding="utf-8")):
        return 0
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import claude_night
    return claude_night.main(["claude_night.py", mode], root)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
