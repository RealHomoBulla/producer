"""Ownership and acceptance for Producer-assigned batches using the ordinary Guardian queue."""
import argparse
from pathlib import Path
import subprocess

import brief_points
import state_io


def ownership(runtime, rows=()):
    batches = state_io.load_json(Path(runtime) / "lead-batches.json", {})
    for row in rows:
        task = row.get("batch")
        if task in batches:
            batches[task]["rows"].setdefault(row["id"], {})
    return batches


def record(runtime, project, rows, args):
    state_path = Path(runtime) / "lead-batches.json"
    with state_io.locked(state_path):
        batches = ownership(runtime, rows.values())
        batch = batches.get(args.task)
        if args.command == "claim":
            if batch and batch["session"] != args.session:
                raise ValueError("use handoff to transfer an existing batch")
            batch = batches.setdefault(args.task, {"session": args.session, "rows": {}, "handoffs": [], "lead_task": args.task})
            for row_id in args.row or []:
                if row_id not in rows:
                    raise ValueError(f"unknown queue row {row_id}")
                if rows[row_id].get("lead") or any(row_id in b["rows"] for key, b in batches.items() if key != args.task):
                    raise ValueError(f"{row_id} already has a lead")
                batch["rows"].setdefault(row_id, {})
        elif not batch:
            raise ValueError("unknown batch")
        elif args.command == "handoff":
            batch["handoffs"].append({"from": batch["session"], "to": args.session, "note": args.note})
            batch["session"] = args.session
            batch["lead_task"] = args.lead_task
        else:
            if args.row not in batch["rows"]:
                raise ValueError("row belongs to another batch")
            product = rows[args.row].get("product")
            if not product:
                raise ValueError("review requires a named product")
            rev = subprocess.check_output(["git", "rev-parse", "--verify", "--end-of-options", args.rev + "^{commit}"],
                                          cwd=project, text=True).strip()
            changed = subprocess.check_output(["git", "diff-tree", "--root", "-m", "--no-commit-id", "--name-only",
                                               "-r", rev, "--", product], cwd=project, text=True).splitlines()
            if product not in changed or not (Path(project) / product).is_file():
                raise ValueError("revision must change the named product")
            if subprocess.run(["git", "diff", "--quiet", rev, "--", product], cwd=project).returncode:
                raise ValueError("the current product differs from the reviewed revision")
            batch["rows"][args.row] = {"decision": args.decision, "revision": rev, "evidence": args.note}
        state_io.save_json(state_path, batches)


def status_lines(batches, rows, state, machine):
    for task, batch in batches.items():
        yield f"batch {task} · lead {batch['session']}"
        for key, review in batch["rows"].items():
            row = rows.get(key, {})
            rec = state.get("queue", {}).get(key, {})
            progress = rec.get("status", "pending")
            reason = rec.get("lastFailure", "")
            if progress == "pending":
                reason = reason or ", ".join(machine.get("reasons", [])) or "awaiting eligible seat and launch gate"
            if progress == "closed":
                reason = "needs product review or recovery"
            if review:
                progress, reason = review["decision"], f"{review['revision'][:9]} {review['evidence']}"
            yield f"  {key} {row.get('seat', '?')} {progress} {rec.get('task', '-')} {reason}".rstrip()
        if batch["handoffs"]:
            yield f"  handoff: {batch['handoffs'][-1]['note']}"


def main(argv=None):
    import guardian
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    for name in ("claim", "review", "handoff"):
        p = commands.add_parser(name)
        p.add_argument("--task", required=True, help="parent lead task ID")
        if name != "review":
            p.add_argument("--session", required=True)
        if name == "handoff":
            p.add_argument("--lead-task", required=True, help="successor Orca task registered in this Run")
        if name == "claim":
            p.add_argument("--row", action="append", help="adopt an existing ordinary queue row")
        else:
            p.add_argument("--note", required=True)
        if name == "review":
            p.add_argument("--row", required=True)
            p.add_argument("--rev", required=True)
            p.add_argument("--decision", choices=["accepted", "rework"], required=True)
    args = parser.parse_args(argv)
    g = guardian.Guardian(guardian.load_config())
    rows = {r["id"]: r for r in g._queue_items()}
    if args.command != "status":
        try:
            record(g.runtime, g.project, rows, args)
        except (ValueError, subprocess.CalledProcessError) as exc:
            parser.error(str(exc))
    machine = guardian._read_json(g.runtime / "guardian.json").get("machine") or {}
    if args.command == "review":
        row = rows[args.row]
        print(brief_points.pair_verdict(row.get("brief"), row.get("product"), g.project)
              or "brief-points: no brief/product pair on disk to check")
    print("\n".join(status_lines(ownership(g.runtime, rows.values()), rows, g.state, machine)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
