r"""worker.py: a Dispatch created by a failed `--inject` must be REUSED, not abandoned.

This test drives the real `dispatch_then_type` with a fake Orca:
* case 1 — the second dispatch is refused and `dispatch-show` names OUR terminal: the prompt must be typed;
* case 2 — `dispatch-show` names ANOTHER terminal: typing here would talk to the wrong seat, so refuse;
* case 3 — nothing exists at all: refuse (unchanged behaviour).
Run: python3 tests/worker_dispatch_reuse_test.py"""
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import worker  # noqa: E402

HANDLE = "term_test_handle"
TASK = "task_test_1"
RUN = "run_test"

ok = 0
bad = []


def check(name, cond, detail=""):
    global ok
    if cond:
        ok += 1
        print(f"  ok {name}")
    else:
        bad.append(name)
        print(f"  FAIL {name} {detail}")


# 3230206918 checks live agent input both before dispatch and before send.
class FakeGuardian:
    def __init__(self):
        self.available = True

    def _view(self, handle, fresh=False):
        return ("fake agent", "")

    def agent_input_available(self, handle, screen):
        return self.available


class FakeBench:
    """Just enough of worker.Bench: `orca()` records the calls and answers like the real CLI."""

    def __init__(self, dispatch_show, ctx="ctx_existing"):
        self.guardian = FakeGuardian()
        self.calls = []
        self.dispatch_show = dispatch_show
        self.ctx = ctx

    def orca(self, *args, allow_error=False, timeout=0):
        self.calls.append(list(args))
        if tuple(args[:2]) == ("orchestration", "dispatch"):
            return {"ok": False, "error": {"message": f"Task {TASK} is dispatched; only ready tasks can be dispatched"}}
        if tuple(args[:2]) == ("orchestration", "dispatch-show"):
            return {"ok": True, "result": {"dispatch": self.dispatch_show}}
        if tuple(args[:2]) == ("terminal", "send"):
            return {"ok": True, "result": {}}
        raise AssertionError(f"unexpected orca call: {args}")

    def sends(self):
        return [c for c in self.calls if tuple(c[:2]) == ("terminal", "send")]


print("worker.dispatch_then_type — reuse a Dispatch the failed --inject already created")

# A vanished agent must not receive a dispatch or typed input.
unavailable = FakeBench({"id": "ctx_existing", "assignee_handle": HANDLE})
unavailable.guardian.available = False
check("unavailable agent is refused before dispatch", not worker.dispatch_then_type(unavailable, HANDLE, TASK, RUN) and not unavailable.calls)

# If the tab disappears after dispatch, the existing dispatch is not typed to it.
disappeared = FakeBench({"id": "ctx_existing", "assignee_handle": HANDLE})
checks = iter((True, False))
disappeared.guardian.agent_input_available = lambda handle, screen: next(checks)
check("agent disappearing after dispatch is not typed to", not worker.dispatch_then_type(disappeared, HANDLE, TASK, RUN) and not disappeared.sends())

# case 1: the existing Dispatch belongs to this terminal -> type the brief
b = FakeBench({"id": "ctx_existing", "assignee_handle": HANDLE})
got = worker.dispatch_then_type(b, HANDLE, TASK, RUN)
check("1 returns the existing dispatch id", got == "ctx_existing", got)
send = b.sends()
check("1 typed into the pane exactly once", len(send) == 1, len(send))
if send:
    text = send[0][send[0].index("--text") + 1]
    check("1 the typed text names the task", TASK in text)
    check("1 the typed text names the dispatch", "ctx_existing" in text)
    check("1 the typed text asks for worker_done", "worker_done" in text)
    check("1 it pressed Enter", "--enter" in send[0])

# case 2: the Dispatch belongs to somebody else -> never type into this tab
b = FakeBench({"id": "ctx_other", "assignee_handle": "term_somebody_else"})
got = worker.dispatch_then_type(b, HANDLE, TASK, RUN)
check("2 refuses another seat's dispatch", got == "", got)
check("2 typed nothing", len(b.sends()) == 0, len(b.sends()))

# case 3: no dispatch at all -> refuse
b = FakeBench(None)
got = worker.dispatch_then_type(b, HANDLE, TASK, RUN)
check("3 refuses when no dispatch exists", got == "", got)
check("3 typed nothing", len(b.sends()) == 0, len(b.sends()))

print()
if bad:
    print(f"FAILED: {len(bad)} check(s): {', '.join(bad)}")
    sys.exit(1)
print(f"worker dispatch reuse: ok ({ok} проверок)")
