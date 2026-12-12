r"""worker.py: a tab whose TUI never took a brief is closed, not left holding a seat."""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import worker  # noqa: E402

bad = []


class FakeBench:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def orca(self, *args, allow_error=False, timeout=0):
        self.calls.append(list(args))
        if self.fail:
            raise RuntimeError("orca down")
        return {"ok": True}


b = FakeBench()
r = {}
worker._close_undispatched(b, "term_x", r)
if b.calls != [["terminal", "close", "--terminal", "term_x", "--tab"]] or r.get("closed") is not True:
    bad.append(f"close call/result wrong: {b.calls} {r}")

b = FakeBench(fail=True)
r = {}
worker._close_undispatched(b, "term_y", r)
if r.get("closed") is not False or "orca down" not in r.get("close_error", ""):
    bad.append(f"failure not recorded: {r}")

src = (ROOT / "tools" / "worker.py").read_text(encoding="utf-8")
for reason in ("the TUI did not reach a prompt", "agent TUI unavailable before dispatch"):
    m = re.search(re.escape(reason) + r'.*?\n(.*?)return EXIT_FAILED', src, re.S)
    if not m or "_close_undispatched(" not in m.group(1):
        bad.append(f"branch «{reason}» does not close its tab")

print("FAIL: " + "; ".join(bad) if bad else "ok: 4 checks")
sys.exit(1 if bad else 0)
