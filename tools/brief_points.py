#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""python3 tools/brief_points.py --brief <brief.md> --product <report.md> [--json]
python3 tools/brief_points.py --points P1,P2 --product <report.md> [--json]

Verdicts (exit code in brackets):

FULL     (0)  every required point appears exactly once with a disposition that carries what it needs
PARTIAL  (0)  some point is not disposed, AND the product carries an explicit partial-acceptance line
NOT FULL (1)  anything else — a missing, duplicated, unknown or unsupported point
(2)           an input could not be read

## Required points

- P1 the check exists — `python3 tools/brief_points.py --help`
- P2 wired into the acceptance path

The product side — one line per point:

- P2 proved — evidence: tools/lead.py inbox prints it
| P3 | blocked | reason: the seat is not launched yet |

proved                        needs ``evidence: <ref>``
failed / blocked / pending    needs ``reason: …`` or ``next: …`` (``next step:`` too)

Anywhere in the product, a line that starts with ``PARTIAL ACCEPTED`` (or ``PARTIAL ACCEPTANCE``) is the
partial-acceptance line: the Producer or the owner agreed that part of the work waits. Without that line a partial
product is NOT FULL, and partial acceptance is never inferred from the dispositions alone.

Whether this is printed or blocking: the Producer runs it as a printed verdict — ``tools/lead.py inbox`` prints one
line under every ``worker_done`` row whose task has a queue row with both ``brief`` and ``product``, and
``tools/lead_batch.py review`` prints it before recording a decision. Neither refuses the work yet; the verdict and
the reasons are what a human decides on."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

MARKERS = " \t>#|*_-"
ID_AT_START = re.compile(r"([Pp][0-9]+)(?![0-9A-Za-z_])")
HEADING = re.compile(r"^(#+)\s*(.*?)\s*$")
DISPOSITION = re.compile(r"(?i)\b(proved|proven|failed|blocked|pending)\b")
EVIDENCE = re.compile(r"(?i)\bevidence\s*:[ \t]*\S")
HOLE = re.compile(r"(?i)\b(?:reason|next(?:\s+step)?|why|action)\s*:[ \t]*\S")
PARTIAL = re.compile(r"(?im)^[\s>#|*_\-]*\**partial[\s\-]*accept(?:ed|ance)?\b[\s:\-]*(.*)$")
CANON = {"proved": "proved", "proven": "proved", "failed": "failed", "blocked": "blocked", "pending": "pending"}


def point_line(line):
    """(ID, rest-of-line) when the line starts with a point id, else None.

    Leading list/heading/table markers are dropped first; the id must then start the line and end on a
    non-identifier character, so ``P10`` is never read as ``P1``.
    """
    body = line.lstrip()
    body = body.lstrip(MARKERS).lstrip()
    m = ID_AT_START.match(body)
    if not m:
        return None
    return m.group(1).upper(), body[m.end():]


def declared_points(text):
    """The ids a brief declares, in reading order (duplicates kept, so the caller can name the defect)."""
    ids = []
    open_level = None
    for line in text.splitlines():
        m = HEADING.match(line.strip())
        if m:
            level, title = len(m.group(1)), m.group(2).strip().rstrip(":").lower()
            if open_level is not None and level <= open_level:
                open_level = None
            if open_level is None and title.startswith("required points"):
                open_level = level
            continue
        if open_level is not None:
            hit = point_line(line)
            if hit:
                ids.append(hit[0])
    return ids


def disposition_of(rest):
    """(disposition, needs) for the rest of a point line: what it says and what it still lacks."""
    m = DISPOSITION.search(rest)
    if not m:
        return None, "no disposition"
    kind = CANON[m.group(1).lower()]
    if kind == "proved" and not EVIDENCE.search(rest):
        return kind, "proved without evidence:"
    if kind != "proved" and not HOLE.search(rest):
        return kind, f"{kind} without reason:"
    return kind, ""


def reference(rest):
    """The marker that satisfied the disposition and its text (``evidence: …`` / ``next step: …``), one line."""
    m = re.search(r"(?i)\b(?:evidence|reason|next(?:\s+step)?|why|action)\s*:.*$", rest)
    return (m.group(0) if m else rest).strip().strip("|").strip()


def check(required, product_text):
    """The whole gate as one dict: verdict, the points it read, and why it is not full."""
    required = [pid.upper() for pid in required]
    problems, points, seen = [], {}, {}
    for number, line in enumerate(product_text.splitlines(), 1):
        hit = point_line(line)
        if not hit:
            continue
        pid, rest = hit
        seen.setdefault(pid, []).append((number, rest))
    partial_hit = PARTIAL.search(product_text)
    partial = partial_hit is not None
    partial_note = (partial_hit.group(1) or "").strip() if partial_hit else ""

    if not required:
        problems.append("the brief declares no required points (§6)")
    for pid in dict.fromkeys(required):
        if required.count(pid) > 1:
            problems.append(f"the brief declares {pid} twice")
    for pid in required:
        if not seen.get(pid):
            problems.append(f"{pid} missing")
    for pid, lines in seen.items():
        if len(lines) > 1:
            problems.append(f"{pid} twice")
        if pid not in required:
            problems.append(f"{pid} unknown")
    for pid in dict.fromkeys(required):
        if len(seen.get(pid, [])) != 1:
            continue
        _, rest = seen[pid][0]
        kind, lacks = disposition_of(rest)
        points[pid] = {"disposition": kind, "reference": reference(rest) if kind else "", "lacks": lacks}
        if lacks:
            problems.append(f"{pid} {lacks}")

    disposed = sum(1 for point in points.values() if not point["lacks"])
    if not problems:
        verdict = "FULL"
    else:
        verdict = "PARTIAL" if partial else "NOT FULL"
    return {
        "verdict": verdict,
        "full": verdict == "FULL",
        "partial": partial,
        "partial_note": partial_note,
        "required": required,
        "required_count": len(required),
        "disposed": disposed,
        "points": points,
        "problems": problems,
    }


def verdict_line(result):
    """The one printed line the acceptance path shows: verdict, how many of how many, and every reason."""
    head = "brief-points: %s %d/%d" % (result["verdict"], result["disposed"], result["required_count"])
    if result["problems"]:
        head += " — " + "; ".join(result["problems"])
    return head


def detail_lines(result):
    out = [verdict_line(result)]
    for pid in dict.fromkeys(result["required"]):
        point = result["points"].get(pid)
        if not point:
            continue
        tail = point["reference"] or point["lacks"] or "-"
        out.append("  %s %s — %s" % (pid, point["disposition"], tail))
    if result["verdict"] == "PARTIAL":
        out.append("  partial acceptance: %s" % (result["partial_note"] or "agreed"))
    return out


def row_verdict(message, queue_state, project):
    """One line for a worker_done row, resolved through its queue row's ``brief`` and ``product``; None if unknown.

    A row that cannot be resolved (no queue row, no brief, no product, a file that is not there) says nothing rather
    than guess: the printed verdict is a courtesy of the acceptance step, never a claim about work it cannot see.
    """
    payload = message.get("payload") if isinstance(message, dict) else None
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = None
    task = str((payload or {}).get("taskId") or "") if isinstance(payload, dict) else ""
    if not task:
        return None
    for record in (queue_state or {}).values():
        if not isinstance(record, dict) or record.get("task") != task:
            continue
        return pair_verdict(record.get("brief"), record.get("product"), project)
    return None


def pair_verdict(brief, product, project):
    """One line for a ``brief``/``product`` pair named by a queue row; None when either is not on disk."""
    if not brief or not product:
        return None
    brief_path, product_path = Path(project) / str(brief), Path(project) / str(product)
    if not (brief_path.is_file() and product_path.is_file()):
        return None
    try:
        return verdict_line(check(declared_points(brief_path.read_text(encoding="utf-8", errors="replace")),
                                  product_path.read_text(encoding="utf-8", errors="replace")))
    except OSError:
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--brief", help="the brief that lists the required points")
    parser.add_argument("--points", help="the required ids themselves, comma or space separated (instead of --brief)")
    parser.add_argument("--product", required=True, help="the report that must carry every point")
    parser.add_argument("--json", action="store_true", help="the same verdict as one JSON object")
    args = parser.parse_args(argv)
    try:
        if args.brief:
            required = declared_points(Path(args.brief).read_text(encoding="utf-8", errors="replace"))
        elif args.points:
            required = [pid.strip().upper() for pid in re.split(r"[,\s]+", args.points) if pid.strip()]
        else:
            parser.error("pass --brief or --points")
        product_text = Path(args.product).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"cannot read {exc.filename}: {exc.strerror}", flush=True)
        return 2
    result = check(required, product_text)
    print(json.dumps(result, ensure_ascii=False, indent=1) if args.json else "\n".join(detail_lines(result)))
    return 0 if result["verdict"] in ("FULL", "PARTIAL") else 1


if __name__ == "__main__":
    raise SystemExit(main())
