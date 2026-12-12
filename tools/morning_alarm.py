#!/usr/bin/env python3
"""Type «MORNING REPORT DUE» into the Producer pane. Run it from any scheduler at the hour the owner wakes.

The prompt is [night] morning_prompt in producer.toml, or the default below. The send is checked: a failure is
retried once after RETRY_WAIT seconds and then exits 1, so a lost report is never printed as sent.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import claude_night  # noqa: E402
import producer  # noqa: E402

TEXT = ("MORNING REPORT DUE — write the owner a short report in their language: what got better, the night in numbers, "
        "at most 3 decisions they have to make, at most 2 risks; no hashes or paths. Sources: python tools/night_report.py "
        "--print, python tools/night_page.py, git log since last evening.")
RETRY_WAIT = 5.0


def deliver(handle: str, text: str, send=None, pause=None) -> tuple[bool, str]:
    send = producer._orca if send is None else send
    pause = time.sleep if pause is None else pause
    for attempt in (1, 2):
        if send("terminal", "send", "--terminal", handle, "--text", text, "--enter") is not None:
            return True, f"attempt {attempt}"
        if attempt == 1:
            pause(RETRY_WAIT)
    return False, "terminal send returned nothing twice"


def main() -> int:
    handle, detail = producer._rotation_target()
    if not handle:
        print("morning alarm: no target", detail)
        return 1
    sent, why = deliver(handle, str(claude_night.config().get("morning_prompt") or TEXT))
    print("morning alarm:", "sent" if sent else "FAILED", why)
    return 0 if sent else 1


if __name__ == "__main__":
    sys.exit(main())
