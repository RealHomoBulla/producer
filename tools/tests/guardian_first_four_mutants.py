# -*- coding: utf-8 -*-
"""Mutants of the draft (F2), the open turn (F1) and the busy screen (F3): each rule must be what turns its test red. Not a test.

    python3 tools/tests/guardian_first_four_mutants.py

One scratch copy under the system temp dir (the working tree is never edited), the unmutated copy GREEN first, then one
mutant per rule against its own test file. A mutant whose anchor is absent or present twice is STALE and fails the run.
"""
from __future__ import annotations

import pathlib
import shutil
import subprocess
import sys
import tempfile

REPO = pathlib.Path(__file__).resolve().parents[2]
GUARDIAN, HOOKS = "tools/guardian.py", "tools/hooks.py"
DRAFT = "tools/tests/test_guardian_owner_draft.py"
TURN = "tools/tests/test_guardian_open_turn.py"
SCREEN = "tools/tests/test_guardian_quoted_marker.py"

MUTANTS = [
    ("F2 the draft is not read again before the paste", GUARDIAN, DRAFT,
     "        if draft.strip() or (not menu and composer_text(screen)):", "        if False:"),
    ("F2 the free check believes Orca's draft field alone", GUARDIAN, DRAFT,
     "not _has_pasted(text) and not composer_text(text)", "not _has_pasted(text)"),
    ("F2 no quiet time after an owner message", GUARDIAN, DRAFT,
     "        if hooks.owner_wrote_recently(self.runtime, handle, now):", "        if False:"),
    ("F2 the Guardian's own text counts as an owner message", HOOKS, DRAFT,
     "        if prompt.strip() and not typed_by_machine(prompt):", "        if prompt.strip():"),
    ("F1 the close does not ask whether the turn is open", GUARDIAN, TURN,
     "            if hooks.turn_open(self.runtime, handle, now):", "            if False:"),
    ("F1 an open turn holds the tab for ever", GUARDIAN, TURN, "TURN_CLOSE_CAP = 20 * 60.0 ", "TURN_CLOSE_CAP = 1e12 "),
    ("F1 a stale stamp still counts as an open turn", HOOKS, TURN, "TURN_STALE_SECONDS = 3600.0", "TURN_STALE_SECONDS = 1e9"),
    ("F1 any session's Stop ends the turn", HOOKS, TURN,
     '        stamp["open"].pop(str(payload.get("session_id") or ""), None)', '        stamp["open"].clear()'),
    ("F3 today's Claude screen is not read (the reported fault returns)", GUARDIAN, SCREEN,
     "    if _claude_working(screen):\n        return True\n", ""),
    ("F3 the footer marker counts anywhere on the screen", GUARDIAN, SCREEN, "for row in rows[box[1]:]):", "for row in rows):"),
    ("F3 an indented spinner row, a quote in a reply, counts", GUARDIAN, SCREEN,
     "            return bool(_CLAUDE_SPINNER_RE.fullmatch(row))\n    return False",
     "            break\n    return any(_CLAUDE_SPINNER_RE.fullmatch(row.strip()) for row in rows[:box[0]])"),
    ("F3 a stuck line in a busy Claude tab gets Codex's Tab key", GUARDIAN, SCREEN,
     "            if _is_busy(screen) and not claude_composer(screen):", "            if _is_busy(screen):"),
]


def run(copy: pathlib.Path, test: str) -> tuple[bool, str]:
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", test],
                          cwd=str(copy), capture_output=True, text=True, timeout=900)
    lines = [line for line in done.stdout.strip().splitlines() if line.strip()]
    return done.returncode == 0, " ".join(lines[-1:] or done.stderr.strip().splitlines()[-1:])


def main() -> int:
    copy = pathlib.Path(tempfile.mkdtemp(prefix="guardian_first_four_mutants_"))
    try:
        for folder in ("tools",):
            shutil.copytree(REPO / folder, copy / folder, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        clean = {name: (copy / name).read_text(encoding="utf-8") for name in {mutant[1] for mutant in MUTANTS}}
        for test in sorted({mutant[2] for mutant in MUTANTS}):
            green, why = run(copy, test)
            print("baseline %s: %s — %s" % (test, "GREEN" if green else "RED", why), flush=True)
            if not green:
                return 1
        survived = 0
        for name, module, test, old, new in MUTANTS:
            target, text = copy / module, clean[module]
            if text.count(old) != 1:
                print("MUTANT %r: anchor found %d times in %s — the mutant is stale" % (name, text.count(old), module))
                return 1
            target.write_text(text.replace(old, new, 1), encoding="utf-8")
            green, why = run(copy, test)
            print("%-72s %s  (%s)" % (name, "SURVIVED" if green else "killed", why), flush=True)
            survived += green
            target.write_text(text, encoding="utf-8")
        print("\nmutants killed: %d of %d" % (len(MUTANTS) - survived, len(MUTANTS)))
        return 1 if survived else 0
    finally:
        shutil.rmtree(copy, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
