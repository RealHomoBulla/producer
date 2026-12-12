#!/usr/bin/env python3
"""Queue configured lead batches, once per UTC day, from the Guardian tick."""
import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

import guardian
import state_io


def queue_rows(path):
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    rows = []
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise ValueError(f"invalid queue row: {exc}") from exc
        if isinstance(row, dict):
            rows.append(row)
    return rows


def run_once(project=None, now=None, *, enqueue=None):
    project = Path(project or guardian.paths.PROJECT)
    runtime = project / ".runtime"
    now = now or dt.datetime.now(dt.timezone.utc)
    now = now.astimezone(dt.timezone.utc)
    today = now.date().isoformat()
    config_path = runtime / "lead_cadence.json"
    if not config_path.exists():
        return 0
    config = state_io.load_json(config_path, {})
    with state_io.locked(runtime / "queue-add"):
        state_path = runtime / "lead_cadence_state.json"
        state = state_io.load_json(state_path, {})
        guardian_state = state_io.load_json(runtime / "guardian-state.json", {})
        statuses = guardian_state.get("queue", {})
        rows = queue_rows(project / guardian.WORKER_QUEUE)
        count = 0
        for item in config.get("lanes", []):
            lane, clock, template = item["lane"], item["time"], item["template"]
            if not re.fullmatch(r"[a-z][a-z0-9-]*", lane):
                raise ValueError("invalid lane")
            if not guardian.leads_on(runtime, lane):
                continue
            if clock != "continuous" and now.time().replace(tzinfo=None) < dt.time.fromisoformat(clock):
                continue
            previous = [r for r in rows if r.get("seat") == "lead-" + lane]
            if any((statuses.get(str(r.get("id"))) or {}).get("status") not in ("closed", "failed") for r in previous):
                continue
            if clock == "continuous" and previous and (statuses.get(str(previous[-1].get("id"))) or {}).get("status") != "closed":
                continue
            if state.get(lane, {}).get("date") == today or any(str(r.get("id", "")).startswith(f"cadence-{lane}-{today}-") for r in previous):
                continue
            batch = max(len(previous), int(state.get(lane, {}).get("batch", 0))) + 1
            brief = f".runtime/briefs/{today}/lead-{lane}-batch-{batch}.md"
            dest = project / brief
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text((project / template).read_text(encoding="utf-8").format(date=today, batch=batch), encoding="utf-8")
            row = {"id": f"cadence-{lane}-{today}-batch-{batch}", "seat": "lead-" + lane,
                   "title": f"{lane} lead {today} batch {batch}", "brief": brief,
                   "product": f"work/agents/state/leads/{lane}.md", "lead": lane}
            if enqueue is None:
                args = guardian.build_parser().parse_args(["queue", "--add", "--id", row["id"], "--seat", row["seat"], "--title", row["title"], "--brief", brief, "--product", row["product"], "--lead", lane])
                accepted = guardian._command_queue(args) == 0
            else:
                accepted = enqueue(row)
            if accepted:
                rows.append(row)
                state[lane] = {"date": today, "batch": batch, "id": row["id"]}
                state_io.save_json(state_path, state)
                count += 1
        return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", required=True)
    parser.parse_args()
    try:
        print(f"lead cadence: {run_once()} queued")
    except (OSError, ValueError, KeyError, TypeError, state_io.StateCorrupt) as exc:
        print(f"lead cadence: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
