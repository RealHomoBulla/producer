#!/usr/bin/env python3
r"""Keep `work/agents/state/HANDOVER.md` to what a new seat reads: the newest `# NOW` blocks + Standing.

python tools/handover_rotate.py            # dry run: what would stay, what would move
python tools/handover_rotate.py --apply    # move the older blocks to the month archive
python tools/handover_rotate.py --auto     # after a committed handover over 30 KB, rotate and commit
python tools/handover_rotate.py --keep 3   # keep three top-level blocks instead of two

Nothing is deleted: before a byte is written the tool proves that every line of the old file is in the
new file or in the moved text. The file is read whole first, the archive is written first, both through
a temp file + rename. The Producer writes this file live: run it right before you write your own
`# NOW`, and commit both files in ONE commit (`git commit --only -- <both paths>`).

Stdlib only. Exit 0 = done or nothing to move, 2 = the file is missing or has no top-level block."""
from __future__ import annotations

import argparse
import datetime
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HANDOVER = REPO / "work" / "agents" / "state" / "HANDOVER.md"
KEPT_SECTIONS = ("## Standing until changed", "## Previous generation")
POINTER_SECTION = "## Previous generation"
# The commit gate refuses a commit from an agent terminal that names no author; no model wrote this one, it only moves text.
TRAILER = "Co-Authored-By: Guardian handover rotation <noreply@localhost>"
DEFAULT_KEEP = 2
AUTO_LIMIT = 30_000  # bytes; a longer HANDOVER.md costs every new Producer seat its reading


def split_blocks(text: str) -> tuple[str, list[str]]:
    """(preamble, top-level blocks). A block starts at a line beginning with `# ` and runs to the next one."""
    lines = text.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.startswith("# ")]
    if not starts:
        return text, []
    blocks = ["".join(lines[a:b]) for a, b in zip(starts, starts[1:] + [len(lines)])]
    return "".join(lines[:starts[0]]), blocks


def split_kept_sections(block: str) -> tuple[str, str]:
    """(text that moves, kept `##` sections) of one block that is leaving the page."""
    moved, kept, keeping = [], [], False
    for line in block.splitlines(keepends=True):
        if line.startswith("## ") or line.startswith("# "):
            keeping = line.strip() in KEPT_SECTIONS or any(line.startswith(s + " ") for s in KEPT_SECTIONS)
        (kept if keeping else moved).append(line)
    return "".join(moved), "".join(kept)


def plan(text: str, keep: int = DEFAULT_KEEP) -> tuple[str, str]:
    """(new HANDOVER text without the pointer line, moved text). Moved text is empty when nothing leaves."""
    preamble, blocks = split_blocks(text)
    head, tail = blocks[:keep], blocks[keep:]
    moved, kept = [], []
    for block in tail:
        m, k = split_kept_sections(block)
        if m.strip():
            moved.append(m if m.endswith("\n") else m + "\n")
        if k.strip():
            kept.append(k if k.endswith("\n") else k + "\n")
    body = preamble + "".join(b if b.endswith("\n") else b + "\n" for b in head)
    if kept:
        body = body.rstrip("\n") + "\n\n" + "".join(kept)
    return body, "".join(moved)


def add_pointer(body: str, pointer: str) -> str:
    if pointer in body:
        return body
    if POINTER_SECTION not in body:
        return body.rstrip("\n") + "\n\n" + POINTER_SECTION + "\n" + pointer + "\n"
    lines = body.splitlines(keepends=True)
    at = next(i for i, line in enumerate(lines) if line.startswith(POINTER_SECTION))
    lines.insert(at + 1, pointer + "\n")
    return "".join(lines)


def nothing_lost(old: str, new: str, moved: str) -> list[str]:
    """Lines of the old file that are in neither output (must be empty before anything is written)."""
    have = Counter(new.splitlines()) + Counter(moved.splitlines())
    lost = Counter(old.splitlines()) - have
    return [line for line in lost if line.strip()]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp-rotate")
    with open(tmp, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def archive_path(repo: Path, today: datetime.date) -> Path:
    month = "%04d-%02d" % (today.year, today.month)
    return repo / "work" / "archive" / month / ("HANDOVER_rotated_%s.md" % month)


def rotate(handover: Path, archive: Path, keep: int = DEFAULT_KEEP, apply: bool = False,
           stamp: str = "", *, expected: str | None = None) -> dict:
    old = handover.read_text(encoding="utf-8")          # read whole BEFORE anything is opened for write
    if expected is not None and old != expected:
        raise RuntimeError("HANDOVER changed since the clean check")
    if not split_blocks(old)[1]:
        return {"error": "no top-level `# ` block in %s" % handover}
    body, moved = plan(old, keep)
    result = {"old_bytes": len(old.encode("utf-8")), "moved_bytes": len(moved.encode("utf-8")),
              "archive": str(archive), "applied": False}
    if not moved.strip():
        result["new_bytes"] = result["old_bytes"]
        return result
    rel = os.path.relpath(archive, handover.parent).replace(os.sep, "/")
    new = add_pointer(body, "- older `# NOW` blocks, newest first: [%s](%s)" % (archive.name, rel))
    lost = nothing_lost(old, new, moved)
    if lost:
        return {"error": "refusing to write: %d line(s) would be lost, first: %r" % (len(lost), lost[0][:120])}
    result["new_bytes"] = len(new.encode("utf-8"))
    if not apply:
        return result
    header = "# HANDOVER — rotated `# NOW` blocks (newest first; moved byte for byte by tools/handover_rotate.py)\n"
    before = archive.read_text(encoding="utf-8") if archive.exists() else header
    first, _, rest = before.partition("\n")
    entry = "\n<!-- rotated %s -->\n%s" % (stamp or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%MZ"), moved)
    if handover.read_text(encoding="utf-8") != old:
        raise RuntimeError("HANDOVER changed during rotation")
    _write(archive, first + "\n" + entry + rest)
    if handover.read_text(encoding="utf-8") != old:
        raise RuntimeError("HANDOVER changed during rotation, inspect the archive before retrying")
    _write(handover, new)
    result["applied"] = True
    return result


def auto_rotate(repo: Path) -> str:
    """Run after handover proof. Leave any pending edits for the Producer to reconcile."""
    page = repo / "work/agents/state/HANDOVER.md"
    if page.stat().st_size <= AUTO_LIMIT:
        return ""
    archive = archive_path(repo, datetime.datetime.now(datetime.timezone.utc).date())
    paths = [p.relative_to(repo).as_posix() for p in (page, archive)]

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=repo, text=True, timeout=30)

    original = page.read_text(encoding="utf-8")
    if git("status", "--porcelain", "--untracked-files=all", "--", *paths):
        raise RuntimeError("uncommitted HANDOVER or archive edits, inspect both paths")
    # Prefer two recent seats. If the pair alone is too large, retain the current seat and Standing.
    preview = rotate(page, archive)
    if "error" in preview:
        raise RuntimeError(preview["error"])
    keep = DEFAULT_KEEP if preview["new_bytes"] <= AUTO_LIMIT else 1
    result = rotate(page, archive, keep=keep, apply=True, expected=original)
    if "error" in result or not result["applied"]:
        raise RuntimeError(result.get("error", "no older blocks to rotate above 30 KB"))
    summary = "Rotate HANDOVER from {old_bytes} to {new_bytes} bytes".format(**result)
    git("add", "--intent-to-add", "--", paths[1])
    git("commit", "--only", "-m", summary + "\n\n" + TRAILER, "--", *paths)
    return summary


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="write the two files (default: dry run)")
    mode.add_argument("--auto", action="store_true", help="rotate and commit a clean HANDOVER above 30 KB")
    parser.add_argument("--keep", type=int, default=DEFAULT_KEEP, help="top-level blocks to keep (default 2)")
    args = parser.parse_args(argv)
    if args.keep < 1:
        parser.error("--keep must be at least 1")
    if not HANDOVER.exists():
        print("handover_rotate: %s not found" % HANDOVER)
        return 2
    if args.auto:
        try:
            print("handover_rotate: " + (auto_rotate(REPO) or "within 30 KB"))
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            print(f"handover_rotate: {exc}", file=sys.stderr)
            return 2
        return 0
    result = rotate(HANDOVER, archive_path(REPO, datetime.datetime.now(datetime.timezone.utc).date()), args.keep, args.apply)
    if "error" in result:
        print("handover_rotate: " + result["error"])
        return 2
    if not result["moved_bytes"]:
        print("handover_rotate: nothing to move (%d bytes)" % result["old_bytes"])
        return 0
    print("handover_rotate: %s %d -> %d bytes, %d bytes %s %s"
          % ("rotated" if result["applied"] else "would rotate", result["old_bytes"], result["new_bytes"],
             result["moved_bytes"], "moved to" if result["applied"] else "would move to",
             os.path.relpath(result["archive"], REPO)))
    if result["applied"]:
        print("handover_rotate: commit BOTH files in one commit: git commit --only -m \"…\" -- "
              "work/agents/state/HANDOVER.md %s" % os.path.relpath(result["archive"], REPO))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
