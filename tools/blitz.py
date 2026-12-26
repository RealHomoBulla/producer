#!/usr/bin/env python3
r"""blitz.py — the paperwork of an owner decision blitz: open the next queue, cross-check the last one."""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import paths

REGISTERS = paths.AGENT_REGISTERS
READY_RE = re.compile(r"^BLITZ(\d+)_READY(?:_[^/]*)?\.md$")
ACTIVE_RE = re.compile(r"^BLITZ(\d+)_ACTIVE\.md$")
QUESTION_RE = re.compile(r"^#{2,3}\s*Q(\d+)\b(.*)$")
ANSWER_RE = re.compile(r"^\s*(?:\*\*)?(?:Answer|Ответ)\b(?:\s*\([^)\n]*\))?[^:\n]*:(?:\*\*)?\s*(.*)$", re.IGNORECASE)
CLOSURE_LINE_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:BLITZ\s*\d*\s*[^\w\s]*\s*)?"
    r"(?:CLOSURE|CLOSED|ЗАКРЫТИЕ|ЗАКРЫТО|ЗАКРЫТ)\b", re.IGNORECASE)
CLOSURE_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}(?:T?\d{2}:\d{2}(?::\d{2})?Z?)?")
CROSSCHECK_HEADING_RE = re.compile(r"^#{1,3}\s*(?:Cross-check of past blitzes|Сверка прошлых блицев)\s*$",
                                   re.IGNORECASE | re.MULTILINE)
CLOSED_MARKERS = ("✅", "closed", "done", "ruled", "решено", "закрыто", "выполнено")


@dataclass
class Question:
    blitz: int
    number: int
    title: str
    answer: str  # "" = unanswered


def numbered(directory: Path, pattern: re.Pattern) -> dict[int, Path]:
    found: dict[int, Path] = {}
    if directory.is_dir():
        for path in sorted(directory.iterdir()):
            match = pattern.match(path.name)
            if match:
                found[int(match.group(1))] = path
    return found


def _title(rest: str) -> str:
    """The question title from the rest of a `Q<n>` heading, in either shipped heading style."""
    paren = re.search(r"\(([^()]*)\)\s*$", rest)
    if paren:
        return paren.group(1).strip()
    return re.sub(r"^[\s·—–:-]+", "", rest).strip()


def parse_questions(path: Path, blitz: int) -> list[Question]:
    questions: list[Question] = []
    current: Question | None = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        heading = QUESTION_RE.match(line)
        if heading:
            current = Question(blitz, int(heading.group(1)), _title(heading.group(2)), "")
            questions.append(current)
            continue
        answer = ANSWER_RE.match(line)
        if answer and current is not None:
            text = answer.group(1).strip().strip("«»").strip()
            if text and not text.startswith(("<", "…")) and text.strip("_* ").lower() not in ("(pending)", "pending"):
                current.answer = text
    return questions


def closure_marker(path: Path) -> str:
    """The line that closes a blitz log, or "" when the log carries none (any of the four spellings, see CLOSURE_LINE_RE)."""
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if CLOSURE_LINE_RE.match(line):
            return line.strip().lstrip("#").strip()
    return ""


def closure_date(marker: str) -> str:
    found = CLOSURE_DATE_RE.search(marker)
    return found.group(0) if found else ""


def is_closed(path: Path) -> bool:
    return bool(closure_marker(path))


@dataclass
class BlitzState:
    """One blitz number and whether anything still waits in it.

    `closed` has two independent proofs, because most closed blitzes carry only one of them: a closure
    marker in the log, or a LATER log — blitzes are strictly sequential (`new` writes the next queue while
    the previous session ends), so once BLITZ37 ran, nothing in BLITZ35/36/40 can still be waiting for him
    even though those READY files were never opened and carry no closure of their own.
    """
    number: int
    ready: Path | None = None
    active: Path | None = None
    closure: str = ""
    superseded_by: int | None = None

    @property
    def closed(self) -> bool:
        return bool(self.closure) or self.superseded_by is not None

    def why_closed(self) -> str:
        if self.closure:
            return f"closed {closure_date(self.closure) or ''}".strip()
        if self.superseded_by is not None:
            return f"superseded by BLITZ{self.superseded_by}"
        return "open"


# What a READY file writes into a question it no longer wants answered: the owner decided it elsewhere, the
# Producer carried it into another register, or it never became a question at all.
SETTLED_IN_READY_RE = re.compile(
    r"(?i)\b(?:снят\w*|решено|решена|решены|решён\w*|перенесен\w*|перенесён\w*|отменен\w*|отменён\w*|не\s+спрашиваю|"
    r"withdrawn|withdrew|dropped|already\s+(?:decided|answered|settled|ruled)|moved\s+to)\b|✅")
PLACEHOLDER_RE = re.compile(r"<[^<>\n]{2,}>")


def blitz_states(registers: Path) -> list[BlitzState]:
    ready, active = numbered(registers, READY_RE), numbered(registers, ACTIVE_RE)
    states = []
    for number in sorted(set(ready) | set(active)):
        state = BlitzState(number, ready.get(number), active.get(number))
        if state.active is not None:
            state.closure = closure_marker(state.active)
        if not state.closure:
            later = [n for n in active if n > number]
            state.superseded_by = min(later, default=None)
        states.append(state)
    return states


def question_block(path: Path, number: int) -> tuple[int, str]:
    r"""(line, text) of one `Q<n>` heading AND its body, from a READY file; (0, "") when the heading is gone."""
    line, buffer = 0, []
    for index, text in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        heading = QUESTION_RE.match(text)
        if heading:
            if line:
                return line, "\n".join(buffer)
            if int(heading.group(1)) == number:
                line = index
                buffer.append(text)
            continue
        if line:
            buffer.append(text)
    return (line, "\n".join(buffer)) if line else (0, "")


def _answered_in(block: str) -> str:
    for line in block.splitlines():
        answer = ANSWER_RE.match(line)
        if answer and answer.group(1).strip().strip("«»"):
            return answer.group(1).strip()
    return ""


ROW_CLOSED_RE = re.compile(r"^(?:-\s*)?(?:\[[xX]\]|✅)")


def row_starts_closed(block: str) -> bool:
    first = next((line for line in block.splitlines() if line.strip()), "")
    return bool(ROW_CLOSED_RE.match(first.strip()))


def owner_register_rows() -> list[dict]:
    try:
        import unanswered
    except ImportError:
        return []
    try:
        return list(unanswered.load().get("rows", []))
    except OSError:
        return []


def register_blocks(registers: Path) -> list[tuple[str, int, str]]:
    blocks: list[tuple[str, int, str]] = []
    for name in ("OPEN.md", "TODO.md"):
        path = registers / name
        if path.is_file():
            blocks.extend((name, line, block) for line, block in _blocks(path, by_heading=name == "OPEN.md"))
    return blocks


def settlement(question: Question, state: BlitzState, registers: Path,
               blocks: list[tuple[str, int, str]], rows: list[dict]) -> str:
    r"""Where a READY question was settled OUTSIDE its own ACTIVE log; "" means it still waits for him."""
    if state.ready is not None:
        line, block = question_block(state.ready, question.number)
        if line:
            if PLACEHOLDER_RE.search(question.title):
                return f"{state.ready.name}:{line} (template placeholder, never asked)"
            note = SETTLED_IN_READY_RE.search(block)
            if note:
                return f"{state.ready.name}:{line} («{note.group(0).strip()}» in the READY file)"
    refs = _ref_patterns(question.blitz, question.number)
    for row in rows:
        if row.get("status") != "answered":
            continue
        text = f"{row.get('question', '')} {row.get('reason', '')}"
        if any(ref.search(text) for ref in refs):
            return f"unanswered {row.get('id', '?')} (answered)"
    for name, line, block in blocks:
        if not any(ref.search(block) for ref in refs):
            continue
        if name == "OPEN.md" and _open_block_ruled(block):
            return f"{name}:{line} (ruled)"
        if name == "TODO.md" and row_starts_closed(block):
            return f"{name}:{line} (closed row)"
    return ""


CLOSURE_ANSWER_RE = re.compile(r"^\s*[-*]\s*Q(\d+)\b(.*)$")


def closure_answers(path: Path) -> set[int]:
    numbers: set[int] = set()
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    start = next((index for index, line in enumerate(lines) if CLOSURE_LINE_RE.match(line)), None)
    if start is None:
        return numbers
    for line in lines[start:]:
        found = CLOSURE_ANSWER_RE.match(line)
        if found and ("«" in found.group(2) or re.search(r"(?i)\banswer", found.group(2))):
            numbers.add(int(found.group(1)))
    return numbers


def answered_numbers(state: BlitzState) -> set[int]:
    numbers = {q.number for q in parse_questions(state.active, state.number) if q.answer} if state.active else set()
    if state.active is not None and state.closure:
        numbers |= closure_answers(state.active)
    return numbers


def open_counts(state: BlitzState, registers: Path, blocks: list[tuple[str, int, str]],
                rows: list[dict]) -> tuple[int, int, int, list[tuple[Question, str]]]:
    """(open, asked, answered, [(question, where it was settled)]) for one blitz."""
    answered = answered_numbers(state)
    if state.ready is None:
        return 0, len(answered), len(answered), []
    asked = parse_questions(state.ready, state.number)
    settled: list[tuple[Question, str]] = []
    opened = 0
    for question in asked:
        if question.number in answered:
            continue
        where = settlement(question, state, registers, blocks, rows)
        if where:
            settled.append((question, where))
        else:
            opened += 1
    known = len([question for question in asked if question.number in answered])
    return opened, len(asked), known, settled


# ------------------------------------------------------------------ tracing an answer
def _ref_patterns(blitz: int, number: int) -> list[re.Pattern]:
    return [re.compile(rf"\bBLITZ\s*-?\s*{blitz}\s*[-_ ·]?\s*Q\s*{number}\b", re.IGNORECASE),
            re.compile(rf"\bB{blitz}\s*[-_ ]?\s*Q{number}\b", re.IGNORECASE)]


def _blocks(path: Path, by_heading: bool) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    buffer: list[str] = []
    start = 1
    for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if by_heading:
            new_block = line.startswith("## ")
        else:
            new_block = line.startswith(("- ", "| ", "* ")) or not line.strip()
        if new_block and buffer:
            out.append((start, "\n".join(buffer)))
            buffer = []
        if line.strip() or by_heading:
            if not buffer:
                start = number
            buffer.append(line)
    if buffer:
        out.append((start, "\n".join(buffer)))
    return out


def _open_block_ruled(block: str) -> bool:
    import ruling_gate
    heading = block.splitlines()[0] if block else ""
    if "✅" in heading:
        return True
    return any(ruling_gate.label_content(line, ruling_gate._RULING_LABELS) is not None for line in block.splitlines())


def _todo_row_closed(block: str) -> bool:
    low = block.lower()
    return any(marker in low for marker in CLOSED_MARKERS)


def todo_archives(registers: Path) -> list[Path]:
    import register_archive
    parents = registers.resolve().parents
    return register_archive.archive_files(parents[2]) if len(parents) > 2 else []


def open_archives(registers: Path) -> list[Path]:
    parents = registers.resolve().parents
    if len(parents) <= 2:
        return []
    archive = parents[2] / "work" / "archive"
    return sorted(p for pattern in ("*/OPEN_closed_*.md", "*/OPEN_20[0-9][0-9]-[0-9][0-9].md") for p in archive.glob(pattern) if p.is_file())


def trace(question: Question, todo: Path, open_register: Path, briefs: list[Path],
          archives: list[Path] | tuple = (), open_archived: list[Path] | tuple = ()) -> tuple[str, str]:
    r"""(verdict, where) for one answered question: done / queued / MISSING."""
    refs = _ref_patterns(question.blitz, question.number)
    title = question.title.lower()
    best: tuple[str, str] | None = None
    sources = (("OPEN.md", open_register), *[("OPEN.md", a) for a in open_archived],
               ("TODO.md", todo), *[("TODO.md", a) for a in archives],
               *[("brief", b) for b in briefs])
    for label, path in sources:
        if not path.is_file():
            continue
        for line, block in _blocks(path, by_heading=label != "TODO.md"):
            hit = any(r.search(block) for r in refs) or (len(title) >= 6 and title in block.lower())
            if not hit:
                continue
            where = f"{path.name}:{line}"
            if label == "brief":
                return "done", where
            if label == "OPEN.md":
                if _open_block_ruled(block):
                    return "done", where
                best = best or ("queued", f"{where} (open decision, not ruled yet)")
            elif _todo_row_closed(block):
                return "done", where
            else:
                best = ("queued", where) if not best or best[0] != "done" else best
    return best or ("MISSING", "no trace in TODO / OPEN / brief")


def crosscheck(registers: Path, blitz: int, briefs: list[Path]) -> tuple[list[tuple[Question, str, str]], list[Question]]:
    """Rows (question, verdict, where) for every answered Q of `blitz`, plus its unanswered questions."""
    active = numbered(registers, ACTIVE_RE).get(blitz)
    if active is None:
        raise FileNotFoundError(f"no BLITZ{blitz}_ACTIVE.md in {registers}")
    questions = parse_questions(active, blitz)
    archives = todo_archives(registers)
    opened = open_archives(registers)
    rows = [(q, *trace(q, registers / "TODO.md", registers / "OPEN.md", briefs, archives, opened))
            for q in questions if q.answer]
    return rows, [q for q in questions if not q.answer]


def render_table(rows: list[tuple[Question, str, str]], unanswered: list[Question]) -> list[str]:
    lines = []
    for question, verdict, where in rows:
        excerpt = " ".join(question.answer.split())
        excerpt = excerpt[:60] + ("…" if len(excerpt) > 60 else "")
        mark = {"done": "✅ done", "queued": "🟡 queued", "MISSING": "🔴 MISSING"}[verdict]
        title = question.title.replace("|", "\\|")
        lines.append(f"| BLITZ{question.blitz} Q{question.number} · {title} | {excerpt.replace('|', chr(92) + '|')} | "
                     f"{mark} — {where} |")
    for question in unanswered:
        lines.append(f"| BLITZ{question.blitz} Q{question.number} · {question.title.replace('|', chr(92) + '|')} | "
                     f"_(not answered)_ | ⏳ unanswered — carry into this READY file |")
    return lines


def write_crosscheck(ready: Path, lines: list[str]) -> bool:
    text = ready.read_text(encoding="utf-8").replace("\r\n", "\n")
    heading = CROSSCHECK_HEADING_RE.search(text)
    if not heading:
        return False
    before, after = text[:heading.end()], text[heading.end():].split("\n")
    # after[0] is the rest of the heading line; the table is the first run of lines starting with "|".
    index = 1
    while index < len(after) and not after[index].lstrip().startswith("|"):
        index += 1
    start = index
    while index < len(after) and after[index].lstrip().startswith("|"):
        index += 1
    table = after[start:index]
    header = table[:2] if len(table) >= 2 else ["| blitz · question | answer | where it is now |", "|---|---|---|"]
    rebuilt = after[:start] + header + lines + after[index:]
    ready.write_text(before + "\n".join(rebuilt), encoding="utf-8", newline="\n")
    return True


# ------------------------------------------------------------------ commands
def brief_pages() -> list[Path]:
    return [paths.owner_page("brief", lang) for lang in paths.PAGE_NAMES]


def next_number(registers: Path) -> int:
    found = set(numbered(registers, READY_RE)) | set(numbered(registers, ACTIVE_RE))
    return max(found, default=0) + 1


def pending_owner_questions() -> list[str]:
    """Copy open decision questions into the next Blitz without reissuing their IDs."""
    import unanswered

    rows = [row for row in unanswered.load()["rows"] if row["status"] == "open"]
    lines = ["## Без ответа", "", "| Вопрос | Что решаем | Что блокирует |", "|---|---|---|"]
    for row in sorted(rows, key=lambda item: (item["priority"], item["id"])):
        lines.append(f"| {row['id']} | {unanswered.cell(row['question'])} | {unanswered.cell(row['blocks'])} |")
    return lines if rows else []


def command_new(args: argparse.Namespace) -> int:
    registers = Path(args.registers)
    template = Path(args.template) if args.template else registers / "BLITZ_READY_TEMPLATE.md"
    if not template.is_file():
        print(f"no template at {template}", file=sys.stderr)
        return 2
    number = args.number or next_number(registers)
    target = registers / f"BLITZ{number}_READY.md"
    if target.exists():
        print(f"{target.name} already exists; not overwriting", file=sys.stderr)
        return 1
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    text = template.read_text(encoding="utf-8").replace("\r\n", "\n").replace("<N>", str(number)).replace("<date>", today)
    if registers.resolve() == REGISTERS.resolve():
        waiting = pending_owner_questions()
        if waiting:
            text = text.rstrip() + "\n\n" + "\n".join(waiting) + "\n"
    registers.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")
    print(f"created {target.name}")
    previous = max((n for n in numbered(registers, ACTIVE_RE) if n < number), default=None)
    if previous is None:
        print("no earlier BLITZ*_ACTIVE.md: nothing to cross-check")
        return 0
    return _crosscheck_into(registers, previous, target, brief_pages())


def _crosscheck_into(registers: Path, blitz: int, ready: Path, briefs: list[Path]) -> int:
    rows, unanswered = crosscheck(registers, blitz, briefs)
    lines = render_table(rows, unanswered)
    wrote = write_crosscheck(ready, lines)
    missing = [q for q, verdict, _w in rows if verdict == "MISSING"]
    print(f"cross-check of BLITZ{blitz}: {sum(v == 'done' for _q, v, _w in rows)} done, "
          f"{sum(v == 'queued' for _q, v, _w in rows)} queued, {len(missing)} MISSING, {len(unanswered)} unanswered"
          + (f" -> table written into {ready.name}" if wrote else f" (no «Сверка» heading in {ready.name})"))
    for question in missing:
        print(f"  MISSING: BLITZ{blitz} Q{question.number} · {question.title} — route it (TODO / OPEN / brief) before the next blitz")
    return 1 if missing else 0


def command_crosscheck(args: argparse.Namespace) -> int:
    registers = Path(args.registers)
    ready = numbered(registers, READY_RE)
    active = numbered(registers, ACTIVE_RE)
    blitz = args.blitz
    if blitz is None:
        newest = max(ready, default=None)
        earlier = [n for n in active if newest is None or n < newest]
        if not earlier:
            earlier = list(active)
        blitz = max(earlier, default=None)
    if blitz is None or blitz not in active:
        print("nothing to cross-check: no BLITZ*_ACTIVE.md")
        return 0
    rows, unanswered = crosscheck(registers, blitz, brief_pages())
    for line in render_table(rows, unanswered):
        print(line)
    missing = [q for q, verdict, _w in rows if verdict == "MISSING"]
    print(f"\nBLITZ{blitz}: {len(rows)} answered, {len(missing)} MISSING, {len(unanswered)} unanswered")
    if args.write:
        target = ready.get(max(ready)) if ready else None
        if target is None or max(ready) <= blitz:
            print("no newer READY file to write into (run `blitz.py new`)", file=sys.stderr)
        else:
            write_crosscheck(target, render_table(rows, unanswered))
            print(f"table written into {target.name}")
    return 1 if missing else 0


def command_status(args: argparse.Namespace) -> int:
    registers = Path(args.registers)
    states = blitz_states(registers)
    if not states:
        print("no blitz files yet (`python tools/blitz.py new` opens BLITZ1_READY.md)")
        return 0
    blocks = register_blocks(registers) if any(not state.closed for state in states) else []
    rows = owner_register_rows()
    live = [state for state in states if not state.closed]
    closed = [state for state in states if state.closed]
    for state in live:
        opened, asked, _answered, settled = open_counts(state, registers, blocks, rows)
        line = f"BLITZ{state.number}_READY: {opened} open question(s) of {asked}"
        if state.active is None:
            line += " — no ACTIVE log yet (questions still to ask)"
        print(line)
        for question, where in settled:
            print(f"  Q{question.number} · {question.title} — not waiting: {where}")
    print("active blitz: " + (", ".join(f"BLITZ{state.number}" for state in live) if live else "none"))
    if args.all:
        for state in closed:
            opened, asked, answered, settled = open_counts(state, registers, blocks, rows)
            print(f"BLITZ{state.number} · {state.why_closed()} — {answered} of {asked} answered, "
                  f"{asked - answered - len(settled)} unaccounted")
            for question, where in settled:
                print(f"  Q{question.number} · {question.title} — settled: {where}")
    elif closed:
        print(f"closed blitzes: {len(closed)} — `blitz.py status --all` lists each with its closure and counts")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--registers", default=str(paths.todo_register().parent), help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)
    new = sub.add_parser("new", help="create the next BLITZ<N>_READY.md and its cross-check table")
    new.add_argument("--template", default=None, help="template file (default: BLITZ_READY_TEMPLATE.md beside the READY files)")
    new.add_argument("--number", type=int, help="override the next number")
    new.set_defaults(func=command_new)
    cross = sub.add_parser("crosscheck", help="where did each answer of the previous blitz go?")
    cross.add_argument("--blitz", type=int, help="blitz number (default: the latest before the newest READY)")
    cross.add_argument("--write", action="store_true", help="also write the table into the newest READY file")
    cross.set_defaults(func=command_crosscheck)
    status = sub.add_parser("status", help="open questions and the active blitz")
    status.add_argument("--all", action="store_true", help="also list every closed blitz with its closure and counts")
    status.set_defaults(func=command_status)
    args = parser.parse_args(argv)
    paths.console_safe()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
