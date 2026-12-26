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
QUEUE_REGISTER = "work/agents/registers/WORKER_QUEUE.jsonl"
PRODUCT_TOKEN = re.compile(r"work/agents/reports/[A-Za-z0-9_./-]+\.md")
RETIRED = "retired"
LANE_SPLIT = re.compile(r"[:\u2014]")
BRACKET_NOTE = re.compile(r"^\s*\[[^\]]*\]\s*")
BARE_REPORT = re.compile(r"(?<![A-Za-z0-9_./-])(\d{4}_\d{2}_\d{2}_[A-Za-z0-9_.-]+\.md)")
EXECUTED_BRIEF = re.compile(r"(?i)\b(?:verified|executed|ran|did|completed|finished|implemented|applied|carried out)"
                            r"\s+the\s+([A-Za-z0-9_-]+)\s+brief\b")
LANE_TOKEN = re.compile(r"[A-Za-z0-9_-]+")
LANE_WORD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)+$")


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


def queue_register(project):
    r"""row id -> its row in ``work/agents/registers/WORKER_QUEUE.jsonl``; {} when the register is not there."""
    rows = {}
    try:
        text = (Path(project) / QUEUE_REGISTER).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return rows
    for raw in text.splitlines():
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("id"):
            row_id = str(row["id"])
            if _kept_over(row, rows.get(row_id)):   # a retired duplicate never hides the live row (F3)
                rows[row_id] = row
    return rows


def is_retired(row):
    if not isinstance(row, dict):
        return False
    return RETIRED in (str(row.get("seat") or "").strip().lower(), str(row.get("status") or "").strip().lower())


def _kept_over(row, kept):
    """Does ``row`` replace ``kept`` for the same id? A live row beats a retired duplicate, and a row with a product
    beats one without; otherwise the later line wins, as the append-only register means it to."""
    if kept is None:
        return True
    if is_retired(row) and not is_retired(kept):
        return False
    if is_retired(kept) and not is_retired(row):
        return True
    if not str(row.get("product") or "").strip() and str(kept.get("product") or "").strip():
        return False
    return True


def lane_words(title, brief):
    words = set()
    head = BRACKET_NOTE.sub("", " ".join(str(title or "").split()))
    head = LANE_SPLIT.split(head)[0].strip().strip("*«»\"'` ")
    tokens = head.split() or [""]
    first = tokens[0].strip("*«»\"'` ,;.")
    if len(tokens) > 1 and sum(c.isupper() for c in first) < sum(c.islower() for c in first):
        first = ""
    for candidate in (first, Path(str(brief or "")).stem):
        if len(candidate) >= 8 and LANE_WORD.match(candidate) and re.search(r"[A-Z]", candidate):
            words.add(lane_key(candidate))
    return words


def lane_key(word):
    """One spelling per lane: casefolded, ``_`` read as ``-``."""
    return str(word or "").casefold().replace("_", "-")


def lane_index(rows):
    """lane word -> the row ids that answer to it."""
    index = {}
    for row_id, row in (rows or {}).items():
        if not isinstance(row, dict) or is_retired(row):
            continue
        for word in lane_words(row.get("title"), row.get("brief")):
            index.setdefault(word, set()).add(str(row_id))
    return index


def named_lanes(text, index):
    r"""The lane words of ``index`` that ``text`` names, in reading order, each once."""
    return list(dict.fromkeys(token for token in LANE_TOKEN.findall(text or "") if lane_key(token) in index))


def product_owns(product, path):
    r"""Is ``path`` the row's own product — the file itself, one file of a space-separated product list, a file inside
    a product directory, or a companion of the product file (``CR-x_REVIEW.md`` beside ``CR-x.md``)?"""
    for token in re.split(r"[\s,]+", str(product or "")):
        token = token.strip().strip("`'\"")
        if not token:
            continue
        token = token[2:] if token.startswith("./") else token
        if path == token or path == token.rstrip("/"):
            return True
        base = token.rstrip("/")
        if path.startswith(base + "/"):          # a directory product owns the files inside it
            return True
        stem = base[:-3] if base.endswith(".md") else base
        if stem and stem != base and path.startswith(stem) and path[len(stem):][:1] in ("_", "-", "."):
            return True                          # a companion file next to the product
    return False


def named_products(text):
    """The report paths a worker_done text names, in reading order, each once."""
    found = (m.group(0).rstrip(".,;:") for m in PRODUCT_TOKEN.finditer(text or ""))
    return list(dict.fromkeys(path[2:] if path.startswith("./") else path for path in found))


def product_mismatch(message, queue_state, project, register=None):
    r"""One flag line when a worker_done hands in work that is not its OWN queue row's; "" when it does not.

    Two questions, both answered from the message text:

    A body that names its own product UNDER a subject that names its own lane has handed its own work in: a passing
    mention of a neighbour lane is then not evidence of a wrong dispatch and the line stays silent. A row whose
    product is written nowhere says nothing."""
    payload = message.get("payload") if isinstance(message, dict) else None
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = None
    task = str((payload or {}).get("taskId") or "") if isinstance(payload, dict) else ""
    if not task:
        return ""
    rows = register if register is not None else queue_register(project)
    index = lane_index(rows)
    text = " ".join(str(message.get(key) or "") for key in ("subject", "body"))
    seen = {lane_key(word) for word in named_lanes(text, index)}
    candidates = []
    for row_id, row in (queue_state or {}).items():      # a task id can be shared by two rows
        if not (isinstance(row, dict) and row.get("task") == task and not is_retired(row)):
            continue
        product = str(row.get("product") or "").strip() \
            or str(((rows or {}).get(row_id) or {}).get("product") or "").strip()
        if not product:
            continue
        own = set()
        for source in (row, (rows or {}).get(str(row_id)) or {}):
            own |= lane_words((source or {}).get("title"), (source or {}).get("brief"))
        candidates.append((str(row_id), row, product, own))
    if not candidates:
        return ""
    # The row whose own lane the text names decides; else the first row with a product (the register's order).
    chosen = next((candidate for candidate in candidates if candidate[3] & seen), candidates[0])
    row_id, row, product, own = chosen
    product = product[2:] if product.startswith("./") else product
    named = named_products(text)
    named += [path for path in _bare_reports(text, named, rows) if path not in named]
    others = [path for path in named if not product_owns(product, path)]
    subject = str(message.get("subject") or "")
    own_claimed = any(lane_key(word) in own for word in named_lanes(subject, index))
    if not others:
        return _lane_mismatch(subject, str(message.get("body") or ""), row_id, row, task, product, own, index, rows,
                              own_claimed, handed_in=bool(named))
    return ("product-mismatch: the body names %s, but row %s (task %s) has product %s - that report belongs to "
            "another row, so this worker_done was written under the wrong lane"
            % (others[0], row_id, task, product))


def _bare_reports(text, named, rows):
    """Full product paths for the bare report file names ``text`` writes (``2026_12_14_X.md``), each resolved to
    the register rows whose product carries that file name; a name nobody owns resolves to nothing."""
    bare = [name for name in dict.fromkeys(BARE_REPORT.findall(text or ""))
            if not any(path.endswith("/" + name) for path in named)]
    if not bare:
        return []
    by_name = _product_names(rows)
    return list(dict.fromkeys(path for name in bare for path in by_name.get(name, ())))


_NAMES_MEMO = {}


def _product_names(rows):
    """report file name -> the product paths that carry it, built once per register object (the inbox replays
    thousands of messages against one register: a scan per message cost 2x the whole replay)."""
    key = (id(rows), len(rows or {}))
    if key not in _NAMES_MEMO:
        names = {}
        for row in (rows or {}).values():
            if not isinstance(row, dict):
                continue
            for token in re.split(r"[\s,]+", str(row.get("product") or "")):
                token = token.strip().strip("`'\"")
                token = token[2:] if token.startswith("./") else token
                if token:
                    names.setdefault(token.rsplit("/", 1)[-1], []).append(token)
        _NAMES_MEMO.clear()
        _NAMES_MEMO[key] = {name: list(dict.fromkeys(paths)) for name, paths in names.items()}
    return _NAMES_MEMO[key]


def _lane_mismatch(subject, body, row_id, row, task, product, own, index, rows, own_claimed=False, handed_in=False):
    r"""The lane half of ``product_mismatch``: another live row's lane in the SUBJECT, nothing of its own handed in."""
    if not index:
        return ""                                        # nothing to compare against: never guess
    order = {row: position for position, row in enumerate(rows or {})}   # the register is append-only

    def rivals_of(word):
        key = lane_key(word)
        if key in own:
            return []
        return sorted(index[key] - {row_id}, key=lambda rid: order.get(rid, -1), reverse=True)

    head = (LANE_TOKEN.findall(subject or "") or [""])[0]
    for word in named_lanes(subject, index):
        if word != head and not re.search(r"[A-Z]", word):
            continue
        # The own product handed in answers for the headline: a review naming the lane it reviewed stays silent
        # (critique F1 class). The body's executed-brief claim below still reads such a message.
        if handed_in:
            continue
        rivals = rivals_of(word)
        if not rivals:
            continue
        return ("product-mismatch: this worker_done's subject names %s, the lane of row %s, and names no product of "
                "its own (its product would be %s), while the task %s it was sent under is filed as row %s - the "
                "work looks like another row's lane"
                % (word, rivals[0], product, task, row_id))
    if own_claimed:
        return ""                                        # the headline claims the own lane
    for match in EXECUTED_BRIEF.finditer(body or ""):
        word = match.group(1)
        if lane_key(word) not in index:
            continue
        rivals = rivals_of(word)
        if not rivals:
            continue
        return ("product-mismatch: this worker_done's body says it executed the %s brief, the lane of row %s, while "
                "the task %s it was sent under is filed as row %s (product %s) - the work looks like another row's "
                "lane" % (word, rivals[0], task, row_id, product))
    return ""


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
