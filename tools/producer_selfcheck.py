"""Durable register of commitments by the Producer, with an audit cadence."""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

import paths
import state_io

STATE = paths.AGENT_STATE / "PROMISES_STATE.json"
PAGE = paths.owner_page("promises")
SWEEP_SECONDS = 2 * 60 * 60
AMEND_MARK = " · amended "
NUDGE = (
    "GUARDIAN: Producer promise audit is due. Review owner requests and your commitments "
    "since the last sweep. Record open items in TODO and via "
    "`python tools/producer_selfcheck.py add`, close completed items with evidence, "
    "then run `python tools/producer_selfcheck.py sweep`. Owner decisions go to unanswered.py."
)


def load(state_path: Path | None = None) -> dict:
    path = state_path or STATE
    state = state_io.load_json(path, {"rows": [], "lastSweep": None})
    if not isinstance(state.get("rows"), list) or not all(
        isinstance(row, dict) and isinstance(row.get("id"), str) and row.get("status") in {"open", "done", "dropped"}
        for row in state["rows"]
    ):
        raise state_io.StateCorrupt(f"{path}: invalid promise rows")
    stamp = state.get("lastSweep")
    if stamp is not None and not isinstance(stamp, (int, float)):
        raise state_io.StateCorrupt(f"{path}: invalid lastSweep")
    return state


def due(state: dict, now: float) -> bool:
    last_sweep = state.get("lastSweep")
    return last_sweep is None or now - last_sweep >= SWEEP_SECONDS


def status(now: float | None = None) -> str:
    state = load()
    count = sum(row["status"] == "open" for row in state["rows"])
    if now is None:
        now = datetime.now(timezone.utc).timestamp()
    return f"promises: {count} open · " + ("sweep due" if due(state, now) else "sweep current")


def cell(value: str) -> str:
    return " ".join(value.split()).replace("|", r"\|")


_PAGE_TEXT = {
    "ru": {"never": "ещё не проводилась", "title": "# Невыполненные обещания",
           "intro": "Запросы владельца и обязательства продюсера ждут выполнения здесь. Вопросы для владельца хранятся в [«Без ответа»](БЕЗ_ОТВЕТА.md).",
           "swept": "Последняя сверка переписки: **{}**.", "open": "| Задача | Что обещано | Текущий статус |",
           "closed": "## Закрытые", "closed_head": "| Задача | Итог | Подтверждение |", "done": "Выполнено", "dropped": "Снято"},
    "en": {"never": "never", "title": "# Open promises",
           "intro": "The owner's requests and the Producer's commitments that are not done yet. Questions for the owner live in [Unanswered](UNANSWERED.md).",
           "swept": "Last chat sweep: **{}**.", "open": "| Task | Promised | Current state |",
           "closed": "## Closed", "closed_head": "| Task | Result | Evidence |", "done": "Done", "dropped": "Dropped"},
}


def render(state: dict) -> None:
    words = _PAGE_TEXT[paths.owner_language()]
    stamp = state.get("lastSweep")
    checked = datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if stamp is not None else words["never"]
    lines = [words["title"], "", words["intro"], "", words["swept"].format(checked), "", words["open"], "|---|---|---|"]
    for row in state["rows"]:
        if row["status"] == "open":
            lines.append(f"| {cell(row['id'])} | {cell(row['what'])} | {cell(row['step'])} |")
    closed = [row for row in state["rows"] if row["status"] != "open"]
    if closed:
        lines += ["", words["closed"], "", words["closed_head"], "|---|---|---|"]
        for row in closed:
            lines.append(f"| {cell(row['id'])} | {words[row['status']]} | {cell(row['evidence'])} |")
    temporary = PAGE.with_name(PAGE.name + ".tmp")
    temporary.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    temporary.replace(PAGE)


def nonempty(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("non-empty text required")
    return value.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="record or update an open commitment by its TODO or request ID")
    add.add_argument("--id", required=True, type=nonempty)
    add.add_argument("--what", required=True, type=nonempty)
    add.add_argument("--step", required=True, type=nonempty)
    close = commands.add_parser("close", help="record delivery evidence or an explicit cancellation")
    close.add_argument("--id", required=True, type=nonempty)
    close.add_argument("--evidence", required=True, type=nonempty)
    close.add_argument("--dropped", action="store_true")
    amend = commands.add_parser(
        "amend", help="re-point the evidence of a CLOSED commitment, keeping the reading it replaces"
    )
    amend.add_argument("--id", required=True, type=nonempty)
    amend.add_argument("--evidence", required=True, type=nonempty)
    commands.add_parser("sweep", help="stamp that the Producer reconciled the conversation")
    commands.add_parser("status", help="show open count and audit freshness")
    commands.add_parser("render", help="rebuild the owner-facing page")
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            print(status())
            return 0
        with state_io.locked(STATE):
            state = load()
            command = args.command
            if command in {"add", "close"}:
                rows = state["rows"]
                row = next((row for row in rows if row["id"] == args.id), None)
                if command == "add" and row is None:
                    rows.append({"id": args.id, "what": args.what, "step": args.step, "status": "open"})
                elif row is None or row["status"] != "open":
                    parser.error(f"{args.id}: expected an open commitment")
                elif command == "add":
                    row.update(what=args.what, step=args.step)
                else:
                    row.update(status="dropped" if args.dropped else "done", evidence=args.evidence)
            if command == "amend":
                # A closed row's pointer can be wrong (a branch merge instead of the served commit,
                # a docs commit instead of the delivery). Only the pointer is corrected; the reading
                # it replaces stays in the row, so the history of what was believed is not lost.
                row = next((row for row in state["rows"] if row["id"] == args.id), None)
                if row is None or row["status"] == "open":
                    parser.error(f"{args.id}: expected a closed commitment")
                old = row.get("evidence", "")
                if old.split(AMEND_MARK)[0] != args.evidence:
                    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    row["evidence"] = f"{args.evidence}{AMEND_MARK}{stamp}: was {old or 'nothing recorded'}"
            if command == "sweep":
                state["lastSweep"] = datetime.now(timezone.utc).timestamp()
            if command != "render":
                state_io.save_json(STATE, state)
            render(state)
    except (OSError, ValueError, TimeoutError, state_io.StateCorrupt) as exc:
        print(exc, file=sys.stderr)
        return 2
    print(f"{args.command}: {PAGE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
