#!/usr/bin/env python3
"""Knowledge gate: a product change cannot be committed without its knowledge write-back.

A discovery, a changed behaviour or a ruling that is not written down dies with the session that
found it. This gate makes the write-back part of the commit.

Rules, checked by the git `commit-msg` hook on the STAGED set (so `commit --only` is judged by
what it commits):
  1. A commit that stages a path matching a glob in `producer.toml [knowledge] product_globs`
     must also stage a page under `work/agents/knowledge/` or `work/systems/`, or carry a trailer
     line `Knowledge: <page path>` (updated in an earlier commit of the same change) or
     `Knowledge: n/a — <reason>`.
  2. Empty `product_globs` (the default) means the gate is OFF and nothing is refused.

Commands:
  knowledge_gate.py install          write the git hooks (idempotent). commit-msg: this gate, the commit-review
                                     authorship check, the message guard (tools/commit_msg_guard.py).
                                     pre-commit, prepare-commit-msg, post-commit, post-merge: one commit at a
                                     time (tools/commit_mutex.py). A hook of your own is never replaced.
  knowledge_gate.py status           one line: hook installed? + product commits in the last 7 days with no knowledge
  knowledge_gate.py debt [--days N]  list those commits (sha, date, subject)
  knowledge_gate.py check-msg FILE   the hook body (exit 1 = commit refused)
Bypassing with --no-verify is forbidden.
"""
from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path

import paths

ROOT = paths.PROJECT
KNOWLEDGE_PREFIXES = ("work/agents/knowledge/", "work/systems/")
TRAILER = re.compile(r"^Knowledge:\s*\S", re.M)
HOOK_MARK = "# knowledge_gate"


def _git(*args: str) -> str:
    return subprocess.run(["git", "-c", "core.fsmonitor=false", *args], cwd=ROOT,
                          capture_output=True, text=True, encoding="utf-8", errors="replace").stdout


# Never a product, whatever the globs say: the skeleton's own working memory, runtime state and
# tests. Everything else - Markdown and prose included - is a product when a configured glob
# matches it, so a documentation or research project's real deliverables are gated too.
SERVICE_PREFIXES = ("work/", ".runtime/", ".claude/", ".git/")
TEST_NAME = re.compile(r"(^|/)(tests?/|test_[^/]*$|[^/]*_test\.[a-z]+$)")


def is_service(path: str) -> bool:
    return path.startswith(SERVICE_PREFIXES) or bool(TEST_NAME.search(path))


def is_product(path: str) -> bool:
    if is_service(path):
        return False
    return paths.matches_product(path)


def is_knowledge(path: str) -> bool:
    return path.startswith(KNOWLEDGE_PREFIXES)


def verdict(paths_list: list[str], message: str) -> list[str]:
    """Return the refusal reasons (empty = allowed)."""
    if not paths.product_globs():
        return []  # gate off
    product = [p for p in paths_list if is_product(p)]
    reasons = []
    if product and not any(is_knowledge(p) for p in paths_list) and not TRAILER.search(message):
        reasons.append("product change without knowledge: " + ", ".join(product[:5])
                       + (" …" if len(product) > 5 else "")
                       + "\n  → stage the owning page under work/agents/knowledge/ (fact + command"
                       + " + date) or work/systems/, or add a trailer line"
                       + "\n    «Knowledge: <page>» / «Knowledge: n/a — <reason>»")
    return reasons


def check_msg(msg_file: str) -> int:
    message = Path(msg_file).read_text(encoding="utf-8", errors="replace")
    changed = [p for p in _git("diff", "--cached", "--name-only").splitlines() if p]
    reasons = verdict(changed, message)
    if reasons:
        sys.stderr.write("\nKNOWLEDGE GATE refused this commit:\n- " + "\n- ".join(reasons) + "\n\n")
        return 1
    return 0


def _hook_path() -> Path:
    hooks = Path(_git("rev-parse", "--git-path", "hooks").strip() or ".git/hooks")
    return (hooks if hooks.is_absolute() else ROOT / hooks) / "commit-msg"


HOOK_HEAD = ("PY=python; command -v python >/dev/null 2>&1 || PY=python3  # Windows: python; POSIX: python3\n"
             'ROOT="$(git rev-parse --show-toplevel)"\n')


def _mutex(*steps: str) -> str:
    """Hook lines that call tools/commit_mutex.py; a tree without the tool keeps committing.

    `$PPID` is the git process: the lock and the message check belong to it, not to the hook's shell.
    """
    lines = "".join(f'  PRODUCER_COMMIT_PID="$PPID" "$PY" "$ROOT/tools/commit_mutex.py" {step}\n' for step in steps)
    return 'if [ -f "$ROOT/tools/commit_mutex.py" ]; then\n' + lines + "fi\n"


def _hook(name: str, why: str, body: str) -> str:
    return f"#!/bin/sh\n{HOOK_MARK} — {name}: {why}\n" + HOOK_HEAD + body + "exit 0\n"


# One commit at a time per git directory: taken before git writes the message, given back after the commit exists.
MUTEX_HOOKS = {
    "pre-commit": _hook("pre-commit", "one commit at a time in this git directory", _mutex("acquire || exit 1")),
    "prepare-commit-msg": _hook("prepare-commit-msg", "the same lock for a merge or cherry-pick, which run no "
                                "pre-commit", _mutex("acquire || exit 1")),
    "post-commit": _hook("post-commit", "HEAD carries this commit's own message, then the lock is free",
                         _mutex("check-head || true", "release || true")),
    "post-merge": _hook("post-merge", "release the lock a merge took", _mutex("release || true")),
}


def commit_msg_hook_body() -> str:
    """The `commit-msg` hook: knowledge write-back, authorship, then the shared message file."""
    return _hook("commit-msg", "knowledge write-back, authorship, message guard",
                 '"$PY" "$ROOT/tools/knowledge_gate.py" check-msg "$1" || exit 1\n'
                 '"$PY" "$ROOT/tools/commit_review.py" check-msg "$1" || exit 1\n'
                 'if [ -f "$ROOT/tools/commit_msg_guard.py" ]; then\n'
                 '  PRODUCER_COMMIT_PID="$PPID" "$PY" "$ROOT/tools/commit_msg_guard.py" check-msg "$1" || exit 1\n'
                 "fi\n" + _mutex("expect || true"))


def _is_foreign(hook: Path) -> bool:
    return hook.exists() and HOOK_MARK not in hook.read_text(encoding="utf-8", errors="replace")


def _write_hook(hook: Path, body: str) -> None:
    """Write one hook of ours; other content it replaces is kept under <git dir>/producer-hooks-backup/<time>/."""
    hook.parent.mkdir(parents=True, exist_ok=True)
    note = ""
    old = hook.read_text(encoding="utf-8", errors="replace") if hook.exists() else body
    if old != body:
        keep = hook.parent.parent / "producer-hooks-backup" / time.strftime("%Y-%m-%dT%H-%M-%SZ", time.gmtime())
        keep.mkdir(parents=True, exist_ok=True)
        (keep / hook.name).write_text(old, encoding="utf-8", newline="\n")
        note = f" (old one kept in {keep / hook.name})"
    hook.write_text(body, encoding="utf-8", newline="\n")
    try:
        hook.chmod(0o755)
    except OSError:
        pass
    print(f"installed {hook}{note}")


def install_mutex_hooks(hooks_dir: Path) -> bool:
    """All four or none: a hook of the user's own is never replaced, and half a mutex helps nobody."""
    hooks = {Path(hooks_dir) / name: body for name, body in MUTEX_HOOKS.items()}
    foreign = [hook.name for hook in hooks if _is_foreign(hook)]
    if foreign:
        print(f"commit mutex not installed: your own {', '.join(foreign)} hook stays. The message guard still works.")
        return False
    for hook, body in hooks.items():
        _write_hook(hook, body)
    return True


def install() -> int:
    hook = _hook_path()
    if _is_foreign(hook):
        print(f"refusing: {hook} exists and is not ours — merge by hand")
        return 1
    _write_hook(hook, commit_msg_hook_body())
    install_mutex_hooks(hook.parent)
    return 0


def debt(days: int) -> list[str]:
    out = []
    log = _git("log", f"--since={days} days ago", "--format=%x00%h%x09%ad%x09%s%n%b",
               "--date=short", "--name-only")
    for block in log.split("\x00")[1:]:
        head, _, rest = block.partition("\n")
        lines = rest.splitlines()
        changed = [line for line in lines if "/" in line or line.endswith((".py", ".json", ".toml"))]
        body = "\n".join(line for line in lines if line not in changed)
        if any(is_product(p) for p in changed) and not any(is_knowledge(p) for p in changed) \
                and not TRAILER.search(body):
            out.append(head)
    return out


def status() -> int:
    hook = _hook_path()

    def has(path: Path, word: str) -> bool:
        return path.exists() and word in path.read_text(encoding="utf-8", errors="replace")

    installed = has(hook, HOOK_MARK)
    guard = has(hook, "commit_msg_guard.py")
    mutex = all(has(hook.parent / name, "commit_mutex.py") for name in MUTEX_HOOKS)
    rows = debt(7)
    print(f"knowledge gate: hook {'installed' if installed else 'MISSING (knowledge_gate.py install)'}"
          f" · message guard {'installed' if guard else 'MISSING (run install again)'}"
          f" · commit mutex {'installed' if mutex else 'off (run install; a hook of your own keeps it off)'}"
          f" · product_globs {'off' if not paths.product_globs() else len(paths.product_globs())}"
          f" · 7-day product commits without knowledge: {len(rows)}")
    return 0 if installed and guard else 1


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd = argv[0]
    if cmd == "check-msg" and len(argv) == 2:
        return check_msg(argv[1])
    if cmd == "install":
        return install()
    if cmd == "status":
        return status()
    if cmd == "debt":
        days = int(argv[argv.index("--days") + 1]) if "--days" in argv else 7
        for row in debt(days):
            print(row)
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
