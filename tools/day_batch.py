#!/usr/bin/env python3
r"""The batch of day D lives in `.runtime/briefs/D/daybatch/`: the CUT lane (night before) writes one brief per task plus
`INDEX.json` = [{"id", "seat", "title", "brief", "product", "after"?}]; `release` turns each row into a WORKER_QUEUE line
(once: rows already queued are skipped by id); `verify` queues one lane that re-reads every product of the index.
Run it from a timer or by hand. Only queue rows are written; the Guardian launches."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    tomllib = None

ROOT = Path(__file__).resolve().parent.parent
QUEUE = ROOT / 'work' / 'agents' / 'registers' / 'WORKER_QUEUE.jsonl'
ROSTER_TOML = ROOT / 'producer.toml'


def _day_batch_config() -> dict:
    """`[day_batch]` of producer.toml: `judge_seat` (cuts and verifies) and `build_seats` (cheap seats, best first)."""
    if tomllib is None or not ROSTER_TOML.is_file():
        return {}
    with ROSTER_TOML.open("rb") as handle:
        section = tomllib.load(handle).get("day_batch")
    return section if isinstance(section, dict) else {}


JUDGE_SEAT = str(_day_batch_config().get("judge_seat") or "sonnet")
BUILD_SEATS = tuple(str(x) for x in (_day_batch_config().get("build_seats") or ("deepseek",)))


def is_build_seat(seat) -> bool:
    return isinstance(seat, str) and seat in BUILD_SEATS

CUT = """# DAY-BATCH-CUT {day} — cut the next day batch

English. Read `work/agents/orca/DISPATCH.md` «Brief template» and `work/agents/orca/WORKER_CARD.md` first.

## Why
A strong seat cuts many small tasks with clear frames, tests and specs; cheap seats build them; the strong seat verifies
them and cuts again. You are the cut for **{day}**.

## Do
1. Read the TODO top block, recent OPEN rulings, `work/ROADMAP.md`, the newest verify report
   (`work/agents/reports/plans/*_DAY_BATCH_VERIFY.md`) and its REDO list, and `python tools/guardian.py queue`.
2. Choose 10-25 tasks a cheap seat can finish alone in <= 2 h each, by product value. No owner-gated work, no design
   choices, nothing that needs taste.
3. One brief per task in `.runtime/briefs/{day}/daybatch/<ID>.md`: product path first; context with paths and lines you
   READ; the exact deliverable; the zone (no two briefs share a file); a red-first test with the commands and predicted
   numbers; a mutant check; stop conditions; the commit recipe (`git commit --only -m "..." -- <paths>`).
4. Write `.runtime/briefs/{day}/daybatch/INDEX.json`: a JSON list of {{"id": "DB-{dayc}-NN-<NAME>", "seat", "title",
   "brief", "product", "after" (optional id)}} with repo-relative paths. Build seats: {seats}.
5. Queue nothing yourself: `tools/day_batch.py release` queues the index.

## Proof (paste)
The index count by seat; for 3 random briefs, the red-first command you ran and its red output.

## Zone
`.runtime/briefs/{day}/daybatch/` and the report `work/agents/reports/plans/{dayu}_DAY_BATCH_CUT.md`.
"""

VERIFY = """# DAY-BATCH-VERIFY {day} — re-read what the build seats delivered

English; read-only except the report.

## Do
For every row of `.runtime/briefs/{day}/daybatch/INDEX.json` ({n} rows): find its delivery (product file and commits),
read the DIFF against its brief, re-run its key check, and give a verdict: ACCEPT / FIX (name the exact change) / REDO
(write the corrected brief into `.runtime/briefs/{next}/daybatch/redo/<ID>.md`) / NOT-DONE. Look for weakened tests, pins
changed without evidence, files outside the zone, and claims the diff does not show.

## Proof (paste)
One table row per task with the command you re-ran and its number. Counts per verdict.

## Zone
The report `work/agents/reports/plans/{dayu}_DAY_BATCH_VERIFY.md` and `.runtime/briefs/{next}/daybatch/redo/`.
"""


def day_dir(day: str) -> Path:
    return ROOT / '.runtime' / 'briefs' / day / 'daybatch'


def queued_ids() -> set[str]:
    ids = set()
    if QUEUE.exists():
        for line in QUEUE.read_text(encoding='utf-8').splitlines():
            if line.startswith('{') and ' — DB ' in line:
                try:
                    ids.add(json.loads(line).get('title', '').rsplit(' — DB ', 1)[-1].strip())
                except ValueError:
                    pass
    return ids


def queue_add(seat: str, title: str, brief: str, product: str, after: str | None = None) -> str:
    cmd = [sys.executable, str(ROOT / 'tools' / 'guardian.py'), 'queue', '--add', '--seat', seat, '--title', title,
           '--brief', brief, '--product', product]
    if after:
        cmd += ['--after', after]
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    return (r.stdout + r.stderr).strip().splitlines()[-1] if (r.stdout + r.stderr).strip() else 'queued?'


def to_front(title: str) -> None:
    lines = QUEUE.read_text(encoding='utf-8').split('\n')
    hit = [i for i, l in enumerate(lines) if l.startswith('{') and json.loads(l).get('title') == title]
    if not hit:
        return
    row = lines.pop(hit[-1])
    first = next((i for i, l in enumerate(lines) if l.startswith('{')), len(lines))
    lines.insert(first, row)
    QUEUE.write_text('\n'.join(lines), encoding='utf-8')


def write_brief(day: str, name: str, text: str) -> str:
    d = day_dir(day)
    d.mkdir(parents=True, exist_ok=True)
    path = d / name
    path.write_text(text, encoding='utf-8')
    return str(path.relative_to(ROOT))


def index_of(day: str) -> list[dict]:
    path = day_dir(day) / 'INDEX.json'
    if not path.exists():
        return []
    rows = json.loads(path.read_text(encoding='utf-8'))
    return [r for r in rows if isinstance(r, dict) and r.get('seat') and r.get('brief')]


def roster_counts(toml: Path | None = None) -> dict[str, int]:
    r"""{seat name: count} from `[[roster]]` in producer.toml; a missing or unreadable file yields {} (fail open)."""
    if tomllib is None:
        return {}
    try:
        data = tomllib.loads((toml or ROSTER_TOML).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    out: dict[str, int] = {}
    rows = data.get('roster')
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and isinstance(row.get('name'), str):
            try:
                out[row['name']] = int(row.get('count', 1))
            except (TypeError, ValueError):
                out[row['name']] = 1
    return out


def first_live_seat(counts: dict[str, int]) -> str:
    r"""The first build seat, in BUILD_SEATS order, whose roster count is above 0; '' when none is live."""
    for seat in BUILD_SEATS:
        if counts.get(seat, 0) > 0:
            return seat
    for seat in sorted(counts):
        if is_build_seat(seat) and counts.get(seat, 0) > 0:
            return seat
    return ''


def plan_release(rows: list[dict], already: set[str], counts: dict[str, int] | None = None) -> tuple[list[dict], list[str]]:
    r"""(rows to queue, refusals): a row already queued (by its id as title prefix) or on a non-build seat is refused.

    With `counts` (roster name → count), a row whose seat is written at count 0 moves to the first live build seat and
    carries `reseated_from`; when no build seat is live the row is refused. `None` or `{}` means the roster is unknown and
    nothing is checked, so a broken producer.toml never blocks the batch."""
    take, refused, taken = [], [], set()
    for r in rows:
        rid = r.get('id', '')
        if rid in already:
            refused.append(f'{rid}: already queued')
        elif rid in taken:
            refused.append(f'{rid}: repeated inside this index — queued once')
        elif not is_build_seat(r['seat']):
            refused.append(f'{rid}: seat {r["seat"]} is not a build seat (producer.toml [day_batch] build_seats)')
        elif counts and counts.get(r['seat']) == 0:
            live = first_live_seat(counts)
            if not live:
                refused.append(f'{rid}: seat {r["seat"]} has roster count 0 and no build seat is live — not queued')
            else:
                take.append({**r, 'seat': live, 'reseated_from': r['seat']})
                taken.add(rid)
        else:
            take.append(r)
            taken.add(rid)
    return take, refused


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', choices=('cut', 'release', 'verify', 'status'))
    ap.add_argument('--date')
    a = ap.parse_args(argv)
    today = date.fromisoformat(a.date) if a.date else datetime.now().date()
    if a.cmd == 'cut':
        day = (today + timedelta(days=1)).isoformat()  # cut at night for the next day
        brief = write_brief(day, '_CUT.md', CUT.format(seats=', '.join(BUILD_SEATS), day=day, dayc=day.replace('-', ''), dayu=day.replace('-', '_')))
        title = f'DAY-BATCH-CUT {day}: cut tomorrow\'s build batch'
        print(queue_add(JUDGE_SEAT, title, brief, f'work/agents/reports/plans/{day.replace("-", "_")}_DAY_BATCH_CUT.md'))
        to_front(title)
        return 0
    day = today.isoformat()
    rows = index_of(day)
    if a.cmd == 'status':
        print(f'{day}: {len(rows)} rows in {day_dir(day)}/INDEX.json')
        return 0
    if a.cmd == 'release':
        take, refused = plan_release(rows, queued_ids(), roster_counts())
        for r in take:
            title = f'{r.get("title", r["id"])} — DB {r["id"]}'
            print(queue_add(r['seat'], title, r['brief'], r.get('product', ''), r.get('after')))
            if r.get('reseated_from'):
                print(f'reseated {r["id"]}: {r["reseated_from"]} has roster count 0 in producer.toml '
                      f'-> {r["seat"]}')
        for line in refused:
            print('refused', line)
        print(f'released {len(take)} of {len(rows)}')
        return 0
    if not rows:
        print(f'{day}: no day batch, nothing to verify')
        return 0
    nxt = (today + timedelta(days=1)).isoformat()
    brief = write_brief(day, '_VERIFY.md', VERIFY.format(day=day, n=len(rows), next=nxt, dayu=day.replace('-', '_')))
    title = f'DAY-BATCH-VERIFY {day}: re-read the build day batch ({len(rows)} rows)'
    print(queue_add(JUDGE_SEAT, title, brief, f'work/agents/reports/plans/{day.replace("-", "_")}_DAY_BATCH_VERIFY.md'))
    to_front(title)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
