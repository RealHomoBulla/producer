#!/usr/bin/env python3
"""night_report.py — the night's evidence in one file, assembled from what the repository already records.

The report must not be written from memory: it reads git commits, the mailbox actionable log, the worker queue with
the Guardian's state and the digest page, and writes one markdown file.

    python tools/night_report.py                      # since 20:00Z today
    python tools/night_report.py --since <ISO time> --out <path>
    python tools/night_report.py --print              # stdout only

Read-only: it never edits a register. Standard library only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path(__file__).resolve().parent.parent
MAILBOX = ROOT / ".runtime" / "mailbox" / "actionable.jsonl"
QUEUE = ROOT / "work" / "agents" / "registers" / "WORKER_QUEUE.jsonl"
STATE = ROOT / ".runtime" / "guardian-state.json"
import paths

DIGEST = paths.DIGEST_PAGE


def iso(value: str) -> dt.datetime:
    text = value.strip().replace("Z", "+00:00")
    parsed = dt.datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                              timeout=60).stdout.strip()
    except Exception:
        return ""


def commits(since: dt.datetime) -> list[dict]:
    raw = git("log", f"--since={since.isoformat()}", "--format=%h%x1f%ad%x1f%an%x1f%s", "--date=iso-strict")
    out = []
    for line in raw.splitlines():
        parts = line.split("\x1f")
        if len(parts) == 4:
            out.append({"sha": parts[0], "when": parts[1], "by": parts[2], "subject": parts[3]})
    return out


def mailbox(since: dt.datetime) -> list[dict]:
    if not MAILBOX.exists():
        return []
    out = []
    for line in MAILBOX.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except Exception:
            continue
        try:
            when = iso(str(row.get("at") or ""))
        except Exception:
            continue
        if when < since:
            continue
        row["_when"] = when
        out.append(row)
    return out


def queue_state() -> list[dict]:
    """Queue rows plus the Guardian's status; a line without ``id`` and ``seat`` is skipped, as the Guardian does."""
    rows = []
    if QUEUE.exists():
        for line in QUEUE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            if (isinstance(row, dict) and str(row.get("id") or "").strip()
                    and str(row.get("seat") or "").strip()):
                rows.append(row)
    state = {}
    if STATE.exists():
        try:
            state = (json.loads(STATE.read_text(encoding="utf-8")).get("queue") or {})
        except Exception:
            state = {}
    for row in rows:
        row["state"] = (state.get(row.get("id")) or {}).get("status", "pending")
    return rows


def digest_since(since: dt.datetime) -> list[str]:
    if not DIGEST.exists():
        return []
    text = DIGEST.read_text(encoding="utf-8")
    chunks = [c.strip() for c in text.split("\n\n") if c.strip()]
    out = []
    for chunk in chunks:
        stamp = None
        for token in chunk.replace("·", " ").split():
            try:
                if token[:4].isdigit() and "-" in token:
                    stamp = dt.date.fromisoformat(token[:10])
                    break
            except Exception:
                continue
        if stamp is None:
            continue
        when = dt.datetime.combine(stamp, dt.time(0, 0, tzinfo=dt.timezone.utc))
        if when >= since.replace(hour=0, minute=0, second=0, microsecond=0) - dt.timedelta(days=1):
            out.append(chunk.splitlines()[0][:160])
    return out[-12:]


def build(commits_rows, mailbox_rows, queue_rows, digest_rows, since: dt.datetime, now: dt.datetime) -> str:
    done = [r for r in mailbox_rows if (r.get("type") or "") == "worker_done"]
    asks = [r for r in mailbox_rows if (r.get("type") or "") in ("question", "escalation")]
    closed = [r for r in queue_rows if r.get("state") == "closed"]
    live = [r for r in queue_rows if r.get("state") in ("launching", "launched")]
    pending = [r for r in queue_rows if r.get("state") == "pending"]
    # a row with `seat: "retired"` is a retirement record, not waiting work
    tombstones = [r for r in pending if str(r.get("seat") or "") == "retired"]
    waiting = [r for r in pending if str(r.get("seat") or "") != "retired"]
    lines = []
    lines.append(f"# Night work — {now:%Y-%m-%d %H:%M} UTC")
    lines.append("")
    lines.append(f"Window: {since:%Y-%m-%d %H:%M} UTC to {now:%Y-%m-%d %H:%M} UTC.")
    lines.append("")
    lines.append("## Commits")
    if commits_rows:
        for c in commits_rows:
            lines.append(f"- `{c['sha']}` {c['subject']} — {c['by']}")
    else:
        lines.append("- (no commits in the window)")
    lines.append("")
    lines.append(f"## Delivered by workers: {len(done)}")
    for r in done[-40:]:
        lines.append(f"- {r.get('_when'):%H:%M} {(r.get('subject') or '')[:120]}")
    if asks:
        lines.append("")
        lines.append(f"## Needs a decision or attention: {len(asks)}")
        for r in asks[-15:]:
            lines.append(f"- {r.get('_when'):%H:%M} {r.get('type')}: {(r.get('subject') or '')[:110]}")
    lines.append("")
    lines.append(f"## Queue: {len(waiting)} waiting, {len(live)} running, {len(closed)} closed · "
                 f"retired rows not counted: {len(tombstones)}")
    for r in waiting[:12]:
        lines.append(f"- waiting: {r.get('id')} → {r.get('seat')}")
    lines.append("")
    lines.append(f"## Already told to the owner (latest digest entries): {len(digest_rows)}")
    for row in digest_rows:
        lines.append(f"- {row}")
    return "\n".join(lines) + "\n"


def show_path(out: Path) -> str:
    """The path for the human line: repo-relative inside the tree, absolute outside it.

    ``--out`` accepts any path, so ``out.relative_to(ROOT)`` is not always defined; the old
    unconditional call raised ``ValueError`` after the report had already been written.
    """
    resolved = out.resolve()
    try:
        return str(resolved.relative_to(ROOT))
    except ValueError:
        return str(resolved)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="assemble the night's evidence into one report")
    parser.add_argument("--since", default=None, help="ISO time (default: 20:00Z of the current day)")
    parser.add_argument("--out", default=None)
    parser.add_argument("--print", action="store_true", dest="to_stdout")
    args = parser.parse_args(argv)

    now = dt.datetime.now(dt.timezone.utc)
    since = iso(args.since) if args.since else now.replace(hour=20, minute=0, second=0, microsecond=0)
    if since > now:
        since -= dt.timedelta(days=1)
    report = build(commits(since), mailbox(since), queue_state(), digest_since(since), since, now)
    if args.to_stdout:
        sys.stdout.write(report)
        return 0
    out = Path(args.out) if args.out else ROOT / ".runtime" / "night" / f"{now:%Y_%m_%d}_NIGHT.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    print(f"night report: {show_path(out)} ({len(report.splitlines())} lines)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
