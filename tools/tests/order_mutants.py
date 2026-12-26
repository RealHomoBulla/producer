#!/usr/bin/env python3
"""Mutants of the order tools: each rule taken away in a private copy of tools/ must turn test_order.py red.

    python tools/tests/order_mutants.py      # exit 0 when all are killed; the checkout is never edited
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MUTANTS = [  # name, file, old, new
    ("control: nothing changed", "order_check.py", "", ""),
    ("dead links are not asked for", "order_check.py", "for line in doc_check.check(root)]", "for line in []]"),
    ("a waiting row counts as placed", "order_check.py", 'and "needs-triage" not in line ', ""),
    ("rows are not read", "order_check.py", "    placed = routed(root).union(", "    placed = set().union("),
    ("pages are not read", "order_check.py", "for rel in pages)) if pages", "for rel in [])) if pages"),
    ("no days of grace", "order_check.py", "and age_days(rel, today) >= grace]", "]"),
    ("a page may lead to itself", "order_check.py", "for other, names in named.items() if other != rel)", "for other, names in named.items())"),
    ("a page at its cap rings", "order_check.py", 'lines > cap["page_lines"]', 'lines >= cap["page_lines"]'),
    ("no cap for a page", "order_check.py", 'lines > cap["page_lines"]', "False"),
    ("no cap for a report", "order_check.py", 'lines > cap["report_lines"]', "False"),
    ("no cap for the handbook", "order_check.py", 'size > cap["handbook_kb"] * 1024', "False"),
    ("no cap for an attachment", "order_check.py", 'size > cap["attachment_kb"] * 1024', "False"),
    ("no cap for a register", "order_check.py", 'size > cap["register_kb"] * 1024', "False"),
    ("the settings are not read", "order_check.py", "return {name: given[name] if", "return {name: default if"),
    ("branches are not asked for", "order_check.py", "for line in join_inputs.check(root, today)]", "for line in []]"),
    ("a report that left is a dead reference", "doc_check.py", "if left is None or candidate in left:", "if False:"),
    ("any missing report is fine", "doc_check.py", "if left is None or candidate in left:", "if True:"),
    ("a branch without a row is silent", "join_inputs.py", "            if age >= STALE_DAYS:\n", "            if False:\n"),
    ("a young branch rings", "join_inputs.py", "            if age >= STALE_DAYS:\n", "            if True:\n"),
    ("a moved tip is silent", "join_inputs.py", "and not tip.startswith(read) and not read.startswith(tip)", "and False"),
    ("a waiting JOIN is silent", "join_inputs.py", 'elif state == "JOIN" and age >= STALE_DAYS:', "elif False:"),
    ("an IN that Git does not see is silent", "join_inputs.py", 'elif state == "IN":', "elif False:"),
    ("a refusal needs no reason", "join_inputs.py", 'if state in ("WAITS", "REPLACED", "NOT") and not note:', "if False:"),
    ("the bundle is not read back", "join_inputs.py", "    if restored != tip:", "    if False:"),
    ("a branch goes without a final word", "join_inputs.py", 'if state not in ("IN", "REPLACED", "NOT"):', "if False:"),
    ("the title is free", "report_form_check.py", "if not TITLE.match(head[0]):", "if False:"),
    ("the verdict is free", "report_form_check.py", "if not VERDICT.match(head[1]):", "if False:"),
    ("the task line needs no date", "report_form_check.py", ' or not order_check.DATE.search(head[2])', ""),
    ("an empty section passes", "report_form_check.py", "elif not body.strip():", "elif False:"),
    ("a heading in a fence counts", "report_form_check.py", "and not fenced", ""),
    ("old reports are judged", "report_form_check.py", 'or "-".join(date.groups()) >= since]', "or True]"),
    ("an unplaced report leaves", "report_life.py", "or rel in waiting ", ""),
    ("a changed report leaves", "report_life.py", " or rel in dirty", ""),
    ("a young report leaves", "report_life.py", "or order_check.age_days(rel, today) < days", ""),
    ("a report somebody reads leaves", "report_life.py", "if name in text or any(", "if any("),
    ("evidence is left alone", "report_life.py", " or any(other.startswith(", " or all(other.startswith("),
    ("another copy is good enough", "report_life.py", " or copy.read_bytes() != (root / rel).read_bytes()", ""),
    ("a refused commit loses the files", "report_life.py", 'order_check.git(root, "restore"', 'order_check.git(root, "status"'),
    ("any file can be read", "report_read.py", "if not rel.startswith(order_check.REPORTS):", "if False:"),
    ("the history is not asked", "report_read.py", "    found = last_version(root, rel)\n", "    found = None\n"),
    ("the check runs at every tick", "guardian.py", "0 <= now - last < ORDER_SECONDS", "False"),
    ("a broken check is order", "guardian.py", "if child.returncode not in (0, 1) or (child.returncode == 1 and not found):", "if False:"),
    ("the Producer is told for ever", "guardian.py", '        _write_json(page, {**state, "told": True})\n', ""),
    ("the doctor is silent", "producer.py", "for line in found[:DOCTOR_ORDER_LINES]:", "for line in []:"),
]


def run(row) -> tuple[bool, str]:
    name, file, old, new = row
    with tempfile.TemporaryDirectory(prefix="order-mutants-") as folder:
        shutil.copytree(ROOT / "tools", Path(folder) / "tools", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(ROOT / "producer.toml", folder)
        if old:
            target = Path(folder) / "tools" / file
            text = target.read_text(encoding="utf-8")
            if text.count(old) != 1:
                return False, f"STALE    {name}: its text is there {text.count(old)} times"
            target.write_text(text.replace(old, new), encoding="utf-8")
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        done = subprocess.run([sys.executable, "-m", "pytest", "tools/tests/test_order.py", "-q", *(["-x"] if old else []),
                               "-p", "no:cacheprovider"], cwd=folder, capture_output=True, text=True, timeout=300, env=env)
        last = (done.stdout.strip().splitlines() or [done.stderr[-200:]])[-1]
        good = done.returncode == (1 if old else 0) and " error" not in last
        return good, f"{('killed' if old else 'GREEN') if good else 'SURVIVED':8} {name}: {last}"


if __name__ == "__main__":
    chosen = [row for row in MUTANTS if not sys.argv[1:] or any(word in row[0] for word in sys.argv[1:])]
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(run, chosen))
    print("\n".join(line for _good, line in results))
    print(f"{sum(good for good, _ in results)}/{len(chosen)} as they should be, the control among them")
    sys.exit(not all(good for good, _ in results))
