r"""lead.py inbox [--lane L]      # this lane's unread rows (after its cursor)
lead.py ack <line> [--lane L] # handled through <line>; the cursor never moves back
lead.py status [--lane L]     # one line: cursor, unread count

The lane comes from ``--lane``, else ``LEAD_LANE``, else the caller's terminal handle (launch ledger seat -> lead).
No lane resolved = exit 2. With no ``[[leads]]`` row nothing is ever tagged, so today's mailbox is unchanged."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import brief_points
import paths
import producer_mailbox

_NON_QUESTIONS = "worker_done"


def _payload(message) -> dict:
    payload = message.get("payload") if isinstance(message, dict) else None
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return {}
    return payload if isinstance(payload, dict) else {}


def tag_for(message, queue_state) -> str:
    if not isinstance(message, dict) or message.get("type") != "worker_done":
        return ""
    task = str(_payload(message).get("taskId") or "")
    if not task or not isinstance(queue_state, dict):
        return ""
    for record in queue_state.values():
        if isinstance(record, dict) and record.get("task") == task:
            return str(record.get("lead") or "")
    return ""


def owner(row, lanes_live, lane_cursors) -> str:
    lane = str((row or {}).get("lead") or "")
    if not lane:
        return ""
    if lane in (lanes_live or ()):
        return lane
    try:
        if int(row.get("line") or 0) <= int((lane_cursors or {}).get(lane) or 0):
            return lane
    except (TypeError, ValueError):
        pass
    return ""


def unread(rows, lane, cursor_line) -> list:
    """Rows tagged for ``lane`` after its cursor."""
    return [row for row in rows if row.get("lead") == lane and int(row.get("line") or 0) > int(cursor_line or 0)]


def producer_rows(rows, lanes_live, lane_cursors) -> list:
    """What the Producer reads: every row not owned by a lane, order kept."""
    return [row for row in rows if not owner(row, lanes_live, lane_cursors)]


def _cursor_path(runtime, lane) -> Path:
    return Path(runtime) / "leads" / f"{lane}.cursor"


def read_cursor(runtime, lane) -> int:
    try:
        raw = _cursor_path(runtime, lane).read_text(encoding="utf-8").split()
    except OSError:
        return 0
    return int(raw[0]) if raw and raw[0].isdigit() else 0


def write_cursor(runtime, lane, line, message_id) -> None:
    """Move the lane's cursor forward (atomic); a backwards move raises ValueError."""
    current = read_cursor(runtime, lane)
    if int(line) < current:
        raise ValueError(f"refusing to move cursor of {lane} back {current} -> {line}")
    path = _cursor_path(runtime, lane)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(f"{int(line)} {message_id or '-'}\n", encoding="utf-8")
    os.replace(temporary, path)


def live_lanes(runtime) -> set:
    """Lanes whose lead tab is live: ``guardian-state.json`` key ``leads`` = {lane: {"live": true}}.

    Absent/unreadable = none live, so every row falls to the Producer (today's behaviour)."""
    try:
        data = json.loads((Path(runtime) / "guardian-state.json").read_text(encoding="utf-8"))
        leads = data.get("leads") or {}
        return {str(k) for k, v in leads.items() if isinstance(v, dict) and v.get("live")}
    except (OSError, ValueError, AttributeError):
        return set()


def queue_state(runtime) -> dict:
    """``guardian-state.json`` key ``queue``: a Worker's task id -> its row (``brief``, ``product``). Absent = {}."""
    try:
        data = json.loads((Path(runtime) / "guardian-state.json").read_text(encoding="utf-8"))
        queue = data.get("queue") or {}
        return queue if isinstance(queue, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def lane_cursors(runtime) -> dict:
    folder = Path(runtime) / "leads"
    try:
        return {p.stem: read_cursor(runtime, p.stem) for p in folder.glob("*.cursor")}
    except OSError:
        return {}


def queue_tagger(runtime):
    """A tagger for the drainer, reading ``guardian-state.json`` fresh on each call (raises if unreadable)."""
    def tagger(message):
        data = json.loads((Path(runtime) / "guardian-state.json").read_text(encoding="utf-8"))
        return tag_for(message, data.get("queue") or {})
    return tagger


def read_rows(log) -> list:
    rows = []
    try:
        text = Path(log).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return rows
    for number, raw in enumerate(text.split("\n")[:-1], 1):
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict):
            row.setdefault("line", number)
            rows.append(row)
    return rows


def _resolve_lane(explicit) -> str:
    lane = explicit or os.environ.get("LEAD_LANE", "")
    if lane:
        return lane
    try:
        import guardian
        config = guardian.load_config(paths.PROJECT)
        ledger = guardian.Guardian(config, runtime=guardian.runtime_dir(), project=paths.PROJECT)._launch_ledger()
        return guardian.caller_lead(os.environ.get("ORCA_TERMINAL_HANDLE", ""), ledger, config)
    except Exception:  # noqa: BLE001
        return ""


def main(argv=None, log=None, runtime=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("inbox", "status", "ack"))
    parser.add_argument("line", nargs="?", type=int)
    parser.add_argument("--lane", default="")
    args = parser.parse_args(argv)
    runtime = runtime or paths.RUNTIME
    log = log or producer_mailbox.actionable_log()
    lane = _resolve_lane(args.lane)
    if not lane:
        print("no lane: pass --lane or run from a lead tab", file=sys.stderr)
        return 2
    rows = read_rows(log)
    cursor = read_cursor(runtime, lane)
    if args.command == "ack":
        if args.line is None:
            print("ack needs a line number", file=sys.stderr)
            return 2
        match = [r for r in rows if r.get("line") == args.line]
        if not match:
            print(f"line {args.line} is not in the log", file=sys.stderr)
            return 2
        try:
            write_cursor(runtime, lane, args.line, match[0].get("id"))
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"cursor {lane} {args.line} {match[0].get('id')}")
        return 0
    mine = unread(rows, lane, cursor)
    if args.command == "status":
        print(f"lane {lane}: cursor {cursor} · {len(mine)} unread")
        return 0
    print(f"lane {lane}: cursor {cursor} · {len(mine)} unread")
    queue = queue_state(runtime)
    for row in mine:
        body = " ".join(str(row.get("body") or "").split())[:300]
        print(f"{row['line']:>6} {row.get('at', '?')} {row.get('id', '?')} · {row.get('subject', '')}")
        if body:
            print(f"       {body}")
        if row.get("type") == "worker_done":
            mismatch = brief_points.product_mismatch(row.get("message") or row, queue, paths.PROJECT)
            if mismatch:
                print(f"       {mismatch}")
            verdict = brief_points.row_verdict(row.get("message") or row, queue, paths.PROJECT)
            if verdict:
                print(f"       {verdict}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
