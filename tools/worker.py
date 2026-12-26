#!/usr/bin/env python3
r"""worker.py - launch a Worker tab WITH PROOF, close only settled ones, reap what is left.

The Producer's three Worker chores, each of which has cost hours when done by hand:

python tools/worker.py launch --task <task_id> --route <roster name> [--title "..."] [--brief <path>] [--product <path>]
python tools/worker.py close  --terminal <handle> [--product <path>]
python tools/worker.py triage --terminal <handle> --by <your identity> --note "<what was routed>"
python tools/worker.py reap   [--apply]
python tools/worker.py load                      # what the [limits] say right now
python tools/worker.py heavy -- COMMAND ...      # one of two machine-wide heavy slots, waits in line (heavy.py)

Everything goes through the Guardian's one Orca seam, so ownership is the Guardian's: only tabs of THIS project's
worktree are ever read, typed into or closed. Stdlib only (Windows + Linux).

Exit codes: 0 done / 2 launch FAILED (tab left open) / 3 refused (machine busy, bad input, protected tab)."""
from __future__ import annotations

import argparse
import contextlib
import shutil
import subprocess
import json
import os
import re
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable

import guardian
import heavy as slots
import lead
import paths
import producer_mailbox
from guardian import (
    Guardian, GuardianConfig, LoadVerdict, Seat, _first_handle, _has_pasted, _is_busy, _screen_digest, _tail,
    _unwrap, compose_command, load_config, read_machine,
    IDLE_KEPT_NAME, LIMIT_RE, WORKING_RE, read_idle_kept, screen_is_idle, write_idle_kept,
)

SETTLED = frozenset({"completed", "failed", "cancelled", "canceled"})
READY_SECONDS = 60.0         # wait for the TUI prompt after the tab is created
RECEIPT_SECONDS = 90.0       # proof of receipt must arrive within this
POLL_SECONDS = 3.0
STUCK_SECONDS = 8.0          # wait this long before retrying a paste in the composer
TRANSCRIPT_FILES = 25        # newest Claude transcripts scanned for the task id
TRANSCRIPT_BYTES = 2_000_000
LEDGER = "worker-launches.jsonl"
REINJECT_TEXT = ("Your Orca task is {task}. Your brief is {brief} and nobody else's: read it COMPLETELY first and "
                 "execute it exactly.")
NO_LOOKUP_TEXT = ("That path is your own task and nobody else's: never look your task up in "
                  "work/agents/registers/WORKER_QUEUE.jsonl, in a .runtime/briefs listing or in an Orca task list — "
                  "the rows there are other workers' lanes, and taking one burns two seats.")
BRIEFLESS_TEXT = ("This dispatch names no brief path: read the Task block of YOUR OWN dispatch with "
                  "`orca orchestration brief --dispatch {ctx}`, and never adopt a brief found in "
                  "work/agents/registers/WORKER_QUEUE.jsonl, in a .runtime/briefs folder or in an Orca task "
                  "list.")
EXIT_OK, EXIT_FAILED, EXIT_REFUSED = 0, 2, 3
ADOPTED_DISPATCH = "dispatch+terminal send (adopted task: its Task block may name another brief)"

WORKER_NICE = 10
NICE_PREFIX = f"renice -n {WORKER_NICE} -p $$ >/dev/null 2>&1; "


def nice_prefix(command: str, windows: bool | None = None) -> str:
    """The tab line with the renice in front: POSIX tabs only, never doubled."""
    if (os.name == "nt") if windows is None else windows:
        return command
    return command if command.startswith(NICE_PREFIX) else NICE_PREFIX + command


HEAVY_ENV_DIR = Path(__file__).resolve().parent / "heavy_env"


def main_root(tools_file: str | os.PathLike = __file__) -> Path:
    """The main checkout this file belongs to: from a linked worktree, the repository's own tree."""
    root = Path(tools_file).resolve().parents[1]
    try:
        text = (root / ".git").read_text(encoding="utf-8").strip()
    except OSError:
        return root                  # the main tree (.git is a folder) or a copy without git
    gitdir = Path(text.partition("gitdir:")[2].strip())
    return gitdir.parents[2].resolve() if gitdir.parent.name == "worktrees" else root


_TOOLS = (main_root() / "tools").as_posix()
HEAVY_NOTE = (
    "Heavy runs: this machine takes 2 heavy runs at a time unless its slot file says more (full vitest, tsc, vite "
    "build, whole python suites, headless browsers) and your tab gates them by itself. «heavy: waiting in line» is not "
    "an error. Browser runs use a Chromium installed on this machine (for example Playwright's), never a "
    "Flatpak or Snap browser: its sandboxed processes cannot be inspected. Call the tools by the main tree's absolute "
    "path (an older worktree's own copy waits in another line). "
    f"A run that may wait or last: `python3 {_TOOLS}/worker.py heavy --detach --log <file> -- COMMAND`, then read the "
    "log until its last line «heavy: exit=N»; some agent CLIs end their own shell with exit 143 while a command waits. "
    "Changed: a heavy run killed while it waited in line (nothing ran) may be started again; first check that its "
    "process and log are really still, so the same run does not stand in line twice. "
    "Time in that line does not count against your brief's time box: at night it can be two hours. Never cancel a "
    "waiting run because of the clock; chain your heavy commands into one script so you wait once, and do other work. "
    f"Allocate a proof copy with `python3 {_TOOLS}/clean_copy.py make <name>` or a Git worktree with "
    f"`python3 {_TOOLS}/clean_copy.py worktree <name>`; node_modules for an existing worktree: "
    f"`python3 {_TOOLS}/clean_copy.py link <wt>`; never symlink node_modules by hand. "
    "A copy takes minutes to make: never end your turn while it is being made, wait for it and poll it yourself; "
    "if it is not ready in 10 minutes, take a worktree instead. Ending a turn without worker_done stalls the lane.")


def heavy_prefix(command: str, windows: bool | None = None) -> str:
    """The tab line with the heavy gate exported in front: POSIX tabs only, never doubled."""
    if (os.name == "nt") if windows is None else windows:
        return command
    folder = HEAVY_ENV_DIR.as_posix()
    if not (HEAVY_ENV_DIR / "heavy_gate.cjs").is_file():
        return command
    prefix = (f'export NODE_OPTIONS="--require \\"{folder}/heavy_gate.cjs\\" ${{NODE_OPTIONS:-}}" '
              f'PYTHONPATH="{folder}${{PYTHONPATH:+:$PYTHONPATH}}"; ')
    return command if command.startswith(prefix) else prefix + command

# The model a roster seat really runs, out of its own command. `claude --model X` and `codex -m X`
# are the two shapes producer.toml uses; the opencode TUI pins its model in the seat's opencode.json
# and has no flag, so that file is read instead (see SEAT_DIR_RE) and a seat whose file is missing or
# unreadable reports "" and the note says so instead of guessing.
MODEL_FLAG_RE = re.compile(r"--model\s+([A-Za-z0-9._/\-]+)")
VIBE_MODEL_RE = re.compile(r"(?:^|\s)VIBE_ACTIVE_MODEL=([A-Za-z0-9._\-]+)")
CODEX_MODEL_RE = re.compile(r"(?:^|\s)-m\s+([A-Za-z0-9._/\-]+)")
# `cd tools/opencode_seats/<dir> && opencode …` — the OpenCode seat shape. The model lives in that
# directory's opencode.json: `model` = `<provider>/<alias>`, and `provider.<provider>.models.<alias>`
# carries the real id (`id`, else `name`).
SEAT_DIR_RE = re.compile(r"(?:^|&&|;)\s*cd\s+tools/opencode_seats/([A-Za-z0-9._\-]+)\s*(?:&&|;)\s*opencode\b")
# Display names we have seen in real trailers. Unknown ids fall back to a deterministic title-case.
MODEL_DISPLAY = {
    "claude-opus-5-5": "Claude Opus 5.5",
    "claude-sonnet-5-5": "Claude Sonnet 5.5",
    "claude-haiku-5-5": "Claude Haiku 5.5",
    "deepseek-v4.1-flash": "DeepSeek V4.1 Flash",
    "deepseek-v4-1-flash-1017": "DeepSeek V4.1 Flash",
    "deepseek-v4-pro": "DeepSeek V4 Pro",
    "glm-5.3-flash": "GLM 5.3 Flash",
    "glm 5.3 flash": "GLM 5.3 Flash",
    "glm-5.3": "GLM 5.3",
    "glm 5.3": "GLM 5.3",
    "mistral-small": "Mistral Small",
    "mistral-small-latest": "Mistral Small",
    "mistral small": "Mistral Small",
    "devstral-latest": "Devstral",
    "mistral-medium-3-5": "Mistral Medium 3.5",
    "zai-glm-5-3-flash": "GLM 5.3 Flash",
    "zai-glm-5-4": "GLM 5.4",
    "glm-5.4": "GLM 5.4",
    "mistral-5-flash": "Mistral 5 Flash",
    "mistral-5-nano": "Mistral 5 Nano",
    "mistral-large-4-0-3": "Mistral Large 4",
    "mistral-large-4": "Mistral Large 4",
    "mistral-large-latest": "Mistral Large",
    "mistral medium 3.5": "Mistral Medium 3.5",
    "gpt-6-luna": "GPT-6 Luna",
    "gpt-6.1-sol": "GPT-6.1 Sol",
    "gpt-6.1-terra": "GPT-6.1 Terra",
    "muse-spark-1.3-contributor": "Muse Spark 1.3 Contributor",
    "mimo-v2.6-flash-free": "MiMo-V2.6-Flash (mimo-v2.6-flash-free)",
    "kimi-k3.1-pro": "Kimi K3.1 Pro",
    "gemini-3.8-flash-high": "Gemini 3.8 Flash High",
    "gemini-4-hydrogen-high": "Gemini 4 Hydrogen High",
}
# A trailer needs an address; the domain only says which vendor's model it was, never who ran it.
TRAILER_DOMAINS = (
    ("claude", "anthropic.com"), ("opus", "anthropic.com"), ("sonnet", "anthropic.com"),
    ("haiku", "anthropic.com"), ("gpt", "openai.com"), ("codex", "openai.com"),
    ("gemini", "google.com"), ("deepseek", "opencode.ai"), ("kimi", "opencode.ai"),
    ("glm", "opencode.ai"), ("muse", "opencode.ai"), ("mimo", "opencode.ai"),
)


class Refused(Exception):
    """The action is not allowed (machine busy, bad input, protected or unsettled tab). Nothing was changed."""


@dataclass
class Receipt:
    ok: bool
    signal: str = ""              # busy | transcript | product | screen
    reason: str = ""              # why not, when not ok
    enter_sent: bool = False
    reinjected: bool = False


@dataclass
class TaskView:
    id: str
    status: str
    assignee: str
    created_by: str
    title: str = ""
    user_owned: bool = False
    dispatch: str = ""      # this tab's OWN dispatch status (completed / failed / dispatched / "" unknown)
    dispatch_id: str = ""
    result: str | dict | None = None  # Orca's own persisted completion, independent of mailbox consumption
    created_at: str = ""


@dataclass
class Bench:
    """The Guardian's seam plus the few extras the Worker chores need. Everything is injectable for tests."""

    guardian: Guardian
    own_handle: str = ""
    transcript_dirs: list[Path] = field(default_factory=list)
    supervisor: Path = paths.SUPERVISOR
    wall: Callable[[], float] = time.time           # real time, for file mtimes
    receipt_seconds: float = RECEIPT_SECONDS
    ready_seconds: float = READY_SECONDS
    admission_dir: Path | None = None
    heavy_dir: Path | None = None    # the heavy slot folder; None = the machine's own (tests point it at a temp folder)
    actionable: Path | None = None   # the drainer's mailbox log; None = this project's own (producer_mailbox)

    @property
    def config(self) -> GuardianConfig:
        return self.guardian.config

    def orca(self, *args: str, allow_error: bool = False, timeout: int = guardian.ORCA_TIMEOUT) -> dict:
        return self.guardian.orca(*args, allow_error=allow_error, timeout=timeout)


def make_bench(**over) -> Bench:
    config = load_config()
    machine = over.pop("machine", read_machine)
    g = Guardian(config, machine=machine)
    own = os.environ.get("ORCA_TERMINAL_HANDLE", "")
    dirs = [Path.home() / ".claude" / "projects"]
    return Bench(guardian=g, own_handle=own, transcript_dirs=dirs, admission_dir=guardian.agent_tmp_dir().parent, **over)


WORKER_PAGE_MAX = 140           # 8 855 today / 100 = 89 pages; headroom without an unbounded loop
WORKER_MAP_NAME = "worker-map.json"
WORKER_MAP_FULL_SECONDS = 6 * 3600.0


def worker_map_path(bench: Bench) -> Path:
    """The durable handle→dispatch cache, in the Guardian runtime next to reap-idle.json."""
    return Path(bench.guardian.runtime) / WORKER_MAP_NAME


def _read_worker_map(bench: Bench) -> tuple[dict[str, dict], float, bool]:
    raw = guardian._read_json(worker_map_path(bench))
    records = raw.get("handles")
    if not isinstance(records, dict):
        records = {}
    clean: dict[str, dict] = {}
    for handle, record in records.items():
        if isinstance(handle, str) and isinstance(record, dict) and record.get("task"):
            clean[handle] = {"task": str(record.get("task")), "dispatch": str(record.get("dispatch") or ""),
                             "dispatchId": str(record.get("dispatchId") or ""),
                             "owned": bool(record.get("owned"))}
    try:
        scanned = float(raw.get("scannedAt") or 0.0)
    except (TypeError, ValueError):
        scanned = 0.0
    return clean, scanned, bool(raw.get("complete"))


def _write_worker_map(bench: Bench, mapping: dict[str, dict], *, scanned_at: float, complete: bool) -> None:
    try:
        guardian._write_json(worker_map_path(bench), {
            "scannedAt": float(scanned_at), "complete": bool(complete),
            "handles": {handle: dict(record) for handle, record in mapping.items() if record.get("task")},
        })
    except OSError:
        pass  # a cache is an optimisation: an unwritable runtime never blocks a sweep


def _worker_page(bench: Bench, run: str, cursor: str = "") -> tuple[list, str, bool]:
    """One worker-list page: (rows, nextCursor, hasMore)."""
    argv = ["orchestration", "worker-list", "--run", run, "--full"]
    if cursor:
        argv += ["--cursor", cursor]
    result = _unwrap(bench.orca(*argv))
    workers = result.get("workers")
    if not isinstance(workers, list):
        raise Refused("Orca worker-list returned no workers array - cannot map supervised tasks to tabs")
    page = result.get("page") if isinstance(result.get("page"), dict) else {}
    following = str(page.get("nextCursor") or result.get("nextCursor") or "")
    more = page.get("hasMore")
    return workers, following, (bool(following) and more is not False)


def _merge_worker_page(rows: list, mapping: dict[str, dict]) -> None:
    # newest first: the first record for a handle is its current dispatch, later pages never overwrite it
    for worker in rows:
        if not isinstance(worker, dict):
            continue
        task_id = str(worker.get("taskId") or "")
        handle = str(worker.get("agentTerminalHandle") or worker.get("terminal") or "")
        if not task_id or not handle or handle in mapping:
            continue
        resource = worker.get("resource")
        mapping[handle] = {"task": task_id, "dispatch": str(worker.get("dispatchStatus") or ""),
                           "dispatchId": str(worker.get("dispatchId") or ""),
                           "owned": isinstance(resource, dict)
                           and resource.get("ownershipState") == "user_owned"}


def _worker_map(bench: Bench, run: str, wanted: set[str], *, pages: int = 1,
                cache: bool = False) -> dict[str, dict]:
    """handle → {task, dispatch, owned} for the workers Orca remembers, following `page.nextCursor`.

    ``wanted`` is the set of live terminal handles the caller must resolve; paging stops as soon as all are
    found (the common case: everything on page one). With ``cache`` the map is persisted, and a deep scan is
    re-run only when an unresolved handle is not covered by a fresh, complete cache.
    """
    mapping: dict[str, dict] = {}
    cached: dict[str, dict] = {}
    scanned_at, complete = 0.0, False
    if cache:
        cached, scanned_at, complete = _read_worker_map(bench)
    page = 0
    cursor = ""
    seen: set[str] = set()
    exhausted = False
    while page < max(1, pages):
        rows, cursor, more = _worker_page(bench, run, cursor)
        _merge_worker_page(rows, mapping)
        page += 1
        if not more or not cursor or cursor in seen:
            exhausted = True
            break
        if wanted and wanted <= set(mapping):
            break
        seen.add(cursor)
    if cache:
        unresolved = {handle for handle in wanted if handle not in mapping}
        deep = (not complete) or (bench.wall() - scanned_at) >= WORKER_MAP_FULL_SECONDS
        if unresolved and deep and not exhausted:
            while page < WORKER_PAGE_MAX:
                rows, cursor, more = _worker_page(bench, run, cursor)
                _merge_worker_page(rows, mapping)
                page += 1
                if not more or not cursor or cursor in seen:
                    exhausted = True
                    break
                if wanted <= set(mapping):
                    break
                seen.add(cursor)
            scanned_at = bench.wall()
        complete = bool(complete or exhausted)
        for handle, record in cached.items():
            mapping.setdefault(handle, record)
        _write_worker_map(bench, mapping, scanned_at=scanned_at, complete=complete)
    return mapping


def run_tasks(bench: Bench, run: str, *, handles: set[str] | None = None,
              pages: int = 1, cache: bool = False) -> list[TaskView]:
    """Tasks of a Run, with one TaskView per (task, worker handle).

    HEAD mapped task→ONE handle from the first worker-list page; a tab whose own dispatch was older, or whose
    task was re-dispatched to a successor, lost its task and could never settle. Here the mapping is
    handle→dispatch (paged), so every tab keeps its own task AND its own dispatch status. ``handles`` names the
    live tabs the caller must resolve; ``pages`` bounds the walk; ``cache`` persists the deep scan's result.
    """
    # The compact view lacks the creator handle used to protect the coordinator's terminal.
    payload = bench.orca("orchestration", "task-list", "--run", run, "--full")
    rows = _unwrap(payload).get("tasks")
    if not isinstance(rows, list):
        raise Refused("Orca task-list returned no tasks array - cannot tell which tabs are settled")
    mapping = _worker_map(bench, run, {str(h) for h in (handles or set()) if h}, pages=pages, cache=cache)
    pairs: dict[str, list[tuple[str, str]]] = {}
    for handle, record in mapping.items():
        pairs.setdefault(record["task"], []).append((handle, record["dispatch"]))
    tasks: list[TaskView] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        task_id = str(row.get("id") or "")
        own = str(row.get("assignee_handle") or row.get("assignee") or "")
        seen: set[str] = set()
        task_pairs = pairs.get(task_id, [])
        own_dispatch = next((dispatch for handle, dispatch in task_pairs if handle == own), "")
        found = ([(own, own_dispatch)] if own else []) + task_pairs
        for handle, dispatch in found:
            if not handle or handle in seen:
                continue
            seen.add(handle)
            record = mapping.get(handle, {})
            tasks.append(TaskView(id=task_id, status=str(row.get("status") or "").casefold(), assignee=handle,
                                  created_by=str(row.get("created_by_terminal_handle") or ""),
                                  title=str(row.get("task_title") or row.get("title") or ""),
                                  user_owned=record.get("owned", False), dispatch=dispatch,
                                  dispatch_id=record.get("dispatchId", ""),
                                  result=row.get("result"), created_at=str(row.get("created_at") or "")))
        if not seen:
            tasks.append(TaskView(id=task_id, status=str(row.get("status") or "").casefold(), assignee="",
                                  created_by=str(row.get("created_by_terminal_handle") or ""),
                                  title=str(row.get("task_title") or row.get("title") or "")))
    return tasks


def inventory(bench: Bench) -> list[dict]:
    rows = bench.guardian._inventory()
    if rows is None:
        raise Refused("terminal list is unverifiable (Orca unreachable?) - no tab is touched")
    return rows


def resolve_run(explicit: str | None) -> str:
    run = paths.resolve_run(explicit)
    if not run:
        raise Refused("no Orca Run bound: pass --run or set producer.toml [orca] run (or `producer.py bind-run`)")
    return run


def _coordinator_handle(bench: Bench, run_id: str) -> str:
    r"""The handle Orca will accept as the caller of this Run's orchestration mutations."""
    payload = bench.orca("orchestration", "run-show", "--id", run_id, "--json", "--full",
                         allow_error=True, timeout=60)
    run = _unwrap(payload).get("run")
    handle = str((run or {}).get("coordinator_handle") or "") if isinstance(run, dict) else ""
    if not handle:
        handle = _supervisor_handle(bench)
    return handle


# ------------------------------------------------------------------ ownership
def _supervisor_handle(bench: Bench) -> str:
    value = guardian._read_json(bench.supervisor).get("activeHandle")
    return value if isinstance(value, str) else ""


def _still_coordinates(handle: str, tasks: list[TaskView]) -> bool:
    r"""A tab that created tasks is kept, except a Worker whose own task and every task it created are over."""
    over = SETTLED | {"stopped"}

    def ended(task: TaskView) -> bool:
        return task.status in over or task.dispatch in over

    created = [t for t in tasks if t.created_by == handle]
    if not created:
        return False
    mine = [t for t in tasks if t.assignee == handle]
    given = any(t.created_by and t.created_by != handle for t in mine)   # a Worker's task comes from somebody else
    return not (given and all(map(ended, mine)) and all(map(ended, created)))


def protected_reason(bench: Bench, row: dict, tasks: list[TaskView] | None = None) -> str | None:
    """Why this tab must never be closed (or counted as a Worker), or None. Title alone is never enough to PROVE a Worker."""
    g, cfg = bench.guardian, bench.config
    handle = str(row.get("handle"))
    if bench.own_handle and handle == bench.own_handle:
        return "your own tab"
    if handle == g.producer_handle:
        return "the Producer (bound by the Guardian)"
    if handle and handle == _supervisor_handle(bench):
        return "the Producer (producer-supervisor.json activeHandle)"
    if _still_coordinates(handle, tasks or []):
        return "a coordinator tab (it created tasks in this Run)"
    title = str(row.get("title") or "").casefold().strip()
    names = {cfg.producer_title, *(r.title for r in cfg.routes), *cfg.remote_control.titles, "Blitz"}
    for name in names:
        name = name.casefold().strip()
        if name and (title == name or title.startswith((name + " ", name + "#", name + " #"))):
            return f"an owner/Producer tab by title ('{row.get('title')}')"
    if g._ignored(row):
        return "an owner tab (guardian.ignore_titles)"
    if handle in set(g.state["retired"]):
        return "a retired Producer seat (the Guardian closes those after HANDOVER proof)"
    return None


def worker_rows(bench: Bench, rows: list[dict], tasks: list[TaskView] | None = None) -> list[dict]:
    r"""Connected agent tabs count until closed; a settled task alone does not free its tab."""
    kept = bench.guardian._idle_kept_now()
    return [r for r in rows if r.get("connected") and bench.guardian._is_agent(r)
            and str(r.get("handle")) not in kept and protected_reason(bench, r, tasks) is None]


def user_owned_reason(handle: str, tasks: list[TaskView]) -> str | None:
    """Retained tabs stay open until their owner explicitly closes them."""
    return "a user-owned Worker tab" if any(t.assignee == handle and t.user_owned for t in tasks) else None


# A tab opened by `worker.py launch` carries our dispatch preamble (or, on the Claude seats, the seat header).
# The screen text is the only proof we accept that a tab is a WORKER and not the owner's own session: a
# title never proves it (see protected_reason), and a tab without a task is otherwise indistinguishable.
WORKER_MARKERS = ("=== TASK ===", "x-opencode-session: worker-", "worker.py launch")
# The seen-sweep state (a tab must look idle on an earlier sweep too) lives in the Guardian's runtime folder, next to
# the kept-idle marker guardian.IDLE_KEPT_NAME. WORKING_RE / LIMIT_RE (busy-screen shapes) are the Guardian's, in guardian.py.
IDLE_STATE_NAME = "reap-idle.json"
TRIAGE_NAME = "reap-triaged.jsonl"


def worker_signature(screen: str) -> bool:
    text = screen or ""
    return any(marker in text for marker in WORKER_MARKERS)


def seat_models(project: Path) -> set[str]:
    """Model names this project's [[roster]] launches with (`--model <name>` in producer.toml)."""
    try:
        text = (Path(project) / "producer.toml").read_text(encoding="utf-8")
    except Exception:
        return set()
    return {m for m in re.findall(r"--model\s+([A-Za-z0-9._\-]+)", text)
            if not m.lower().startswith("claude")}   # a claude-model tab may be the owner's own session


def model_signature(screen: str, models: set[str]) -> bool:
    head = "\n".join([ln for ln in (screen or "").splitlines() if ln.strip()][:6]).lower()
    return any(m.lower() in head for m in models)


def idle_worker(bench: "Bench", handle: str, *, seen: dict[str, float] | None = None,
                now: float | None = None, settle_seconds: float = 60.0) -> bool:
    """True when this tab PROVES it is one of our Worker launches, has no task, and is not working.

    Two proofs are accepted: our dispatch preamble / seat header on screen, or the CLI banner naming a
    roster model (never a claude model — that may be the owner's own session). With ``seen`` the tab must
    also have looked idle on an earlier sweep (``settle_seconds`` ago), so a dispatch in flight is safe.
    """
    try:
        text, _draft = bench.guardian._view(handle, fresh=True)
    except Exception:
        return False
    if not screen_is_idle(text):   # busy, spinner or limit sleep: never idle
        return False
    proven = worker_signature(text) or model_signature(text, seat_models(Path(bench.guardian.project)))
    if not proven:
        return False
    if seen is None:
        return True
    first = seen.get(handle)
    stamp = time.time() if now is None else now
    if first is None or stamp - float(first) < settle_seconds:
        seen[handle] = stamp if first is None else first
        return False
    seen.pop(handle, None)
    return True


def mailbox_rows(bench: Bench) -> list:
    path = bench.actionable if bench.actionable is not None else producer_mailbox.actionable_log()
    return lead.read_rows(path)


def delivered_outcomes(bench: Bench, *, rows: list | None = None) -> dict[str, str]:
    r"""task id -> outcome of its LATEST worker_done that reached the Producer's mailbox (the drainer's actionable log)."""
    found: dict[str, str] = {}
    for row in mailbox_rows(bench) if rows is None else rows:
        if row.get("type") != "worker_done":
            continue
        payload = lead._payload(row.get("message"))
        task = str(payload.get("taskId") or "")
        if task:
            found[task] = str(payload.get("outcome") or "")
    return found


def handled_outcomes(bench: Bench, *, rows: list | None = None) -> dict[str, tuple[str, str, str]]:
    """Task -> (reviewer, sender, dispatch) if the latest worker_done is past its own reviewer's cursor."""
    runtime = Path(bench.guardian.runtime)
    try:
        cursor = int((runtime / "actionable.cursor").read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        cursor = 0
    lanes = lead.lane_cursors(runtime)
    latest: dict[str, tuple[str, str, str]] = {}
    for row in mailbox_rows(bench) if rows is None else rows:
        message = row.get("message")
        if row.get("type") != "worker_done" or not isinstance(message, dict):
            continue
        payload = lead._payload(message)
        task = str(payload.get("taskId") or "")
        if not task:
            continue
        latest.pop(task, None)
        lane = str(row.get("lead") or "")
        sender = str(message.get("from") or message.get("from_handle") or "")
        line = row.get("line")
        if isinstance(line, int) and 0 < line <= (lanes.get(lane, 0) if lane else cursor):
            latest[task] = (f"lead {lane}" if lane else "the Producer", sender, str(payload.get("dispatchId") or ""))
    return latest


def repo_report_path(raw: object) -> str:
    if not isinstance(raw, str) or not raw or any(char in raw for char in ("\\", ":", "\x00")):
        return ""
    path = PurePosixPath(raw)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        return ""
    return path.as_posix()


def undelivered_report(bench: Bench, task: TaskView, handle: str) -> tuple[bool, str]:
    """Find a report committed during this task, backed by an Orca success from this very dispatch."""
    result = lead._payload({"payload": getattr(task, "result", None)})
    if (task.dispatch != "completed" or result.get("provenance") != "worker_report"
            or result.get("outcome") != "succeeded" or not result.get("messageId")
            or result.get("reportedBy") != handle or result.get("completedBy") != handle):
        return False, ""  # Preserve the undelivered reason for tasks without a matching success receipt.
    g = bench.guardian
    product = repo_report_path(result.get("reportPath"))
    if not product:
        queue = g.state["queue"]
        row = next((item for item in g._queue_items()
                    if (queue.get(item["id"]) or {}).get("task") == task.id), {})
        product = repo_report_path(row.get("product"))
    if not product:
        return False, "no repo-relative report identified"
    created = guardian._epoch(task.created_at + ("+00:00" if re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d",
                                                                        task.created_at) else ""))
    if not created:
        return False, "task start is unverified"
    # A worker may commit on a branch in another worktree. Only an add/change to the exact file during
    # this task counts, and a dirty copy in the current checkout still prevents closure.
    code, out, _ = g.git_runner(g.project, ["--literal-pathspecs", "log", "-1", "--format=%H",
                                            "--branches", "HEAD", f"--since-as-filter={guardian._iso(created)}",
                                            "--no-renames", "--diff-filter=AM", "--", product])
    sha = out.strip()
    if code or not re.fullmatch(r"[a-f0-9]{40,64}", sha):
        return False, f"{product} has no verified report commit since task start"
    code, out, _ = g.git_runner(g.project, ["--literal-pathspecs", "ls-tree", sha, "--", product])
    if code or not out.startswith(("100644 blob ", "100755 blob ")):
        return False, f"{product} is absent from {sha[:12]}"
    code, out, _ = g.git_runner(g.project, ["--literal-pathspecs", "status", "--porcelain", "--untracked-files=all",
                                            "--", product])
    if code or out.strip():
        return False, f"{product} is dirty or its status is unreadable"
    return True, f"report {product} committed at {sha[:12]}"


def settled_reason(bench: Bench, row: dict, tasks: list[TaskView], product: str | None = None, *,
                   delivered: dict[str, str] | None = None,
                   handled: dict[str, tuple[str, str, str]] | None = None,
                   triaged: dict[tuple[str, str], dict] | None = None) -> tuple[bool, str]:
    r"""Is the Worker behind this tab done? (settled?, why). Unknown is never settled.

    The `product` path (a Worker without dispatch capability) is unchanged: an explicitly named, committed product still
    settles a tab."""
    handle = str(row.get("handle"))
    mine = [t for t in tasks if t.assignee == handle]
    open_tasks = [t for t in mine if t.status not in SETTLED]
    product_note = ""
    if product:
        committed, why = product_committed(bench, product)
        product_note = f"; product {product} is not committed ({why})"
        if committed:
            text, _draft = bench.guardian._view(handle, fresh=True)
            if _is_busy(text):
                return False, f"product {product} is committed but the tab is still working"
            return True, f"product {product} is committed ({why})"
        if not mine:
            return False, f"no registered task and product not committed ({why})"
    if not mine:
        return False, "no Orca task is assigned to this tab - cannot prove it is a finished Worker"
    if open_tasks:
        t = open_tasks[0]
        return False, f"task {t.id} is {t.status or 'unknown'}{product_note}"
    last = mine[-1]
    if delivered is None:
        mailbox = mailbox_rows(bench)
        delivered = delivered_outcomes(bench, rows=mailbox)
        handled = handled_outcomes(bench, rows=mailbox)
    state = keep_state(last, delivered)
    if not state:
        idle, detail, _text = tab_idle_proof(bench, handle)
        if not idle:
            return False, f"task {last.id} is completed and its worker_done was delivered, but {detail}"
        if not same_tab(bench, row):
            return False, (f"task {last.id} is completed and its worker_done was delivered, "
                           f"but its tab incarnation is unproven")
        return True, (f"task {last.id} is completed; worker_done delivered (outcome succeeded); {detail}")
    keep = keep_why(last, delivered)
    if triaged is None:
        triaged = read_triaged(bench)
    record = triaged.get((last.id, handle))
    if record is None:
        if state == "undelivered":
            committed, detail = undelivered_report(bench, last, handle)
            if not committed:
                return False, f"{keep}; {detail}" if detail else keep
            ok, proof = triage_idle_proof(bench, handle, row=row)
            if ok and not same_tab(bench, row):
                return False, f"{keep}; {detail}, but its tab incarnation is unproven"
            return (True, f"task {last.id} succeeded without mailbox worker_done; {detail}; {proof}") if ok else (False, f"{keep}; {proof}")
        if state.startswith("outcome:") or state == "task:failed":
            receipts = handled_outcomes(bench) if handled is None else handled
            reviewer, sender, dispatch = receipts.get(last.id, ("", "", ""))
            if not reviewer or not sender or (sender != handle and reviewer != "the Producer"):
                return False, f"{keep}; the receipt names no sender" if reviewer and not sender else keep
            if getattr(last, "dispatch_id", "") and dispatch != last.dispatch_id:
                return False, f"{keep}; the receipt names a different dispatch" if dispatch else f"{keep}; the receipt names no dispatch for this tab"
            ok, proof = triage_idle_proof(bench, handle, row=row)
            if ok and not same_tab(bench, row):
                return False, f"{keep}; its tab incarnation is unproven"
            return (True, f"task {last.id} {state}; {reviewer} handled its worker_done; {proof}") if ok else (False, f"{keep}; {proof}")
        return False, keep
    if str(record.get("state") or "") != state:
        return False, f"{keep}; the triage marker names {record.get('state') or 'no state'}, not {state}"
    wanted = str(record.get("incarnation") or "")
    seen = str(row.get("incarnationId") or "")
    if not wanted or not seen:
        return False, f"kept: task {last.id} is {state} and triaged, but its tab incarnation is unproven"
    if wanted != seen:
        return False, f"kept: task {last.id} is {state} and triaged, but {handle} is a different incarnation ({seen})"
    ok, proof = triage_idle_proof(bench, handle, row=row)
    if not ok:
        return False, f"kept: task {last.id} is {state} and triaged ({record.get('by') or 'unknown'}), but {proof}"
    return True, (f"task {last.id} is {last.status or 'unknown'}; triaged as {state} by "
                  f"{record.get('by') or 'unknown'} at {record.get('at') or 'an unrecorded time'}; {proof}")


def keep_state(last: TaskView, delivered: dict[str, str]) -> str:
    r"""The exact state code of a tab that is not settled yet ("" when a delivered success settles it)."""
    if last.status != "completed":
        return f"task:{last.status or 'unknown'}"
    if last.id not in delivered:
        return "undelivered"
    outcome = delivered[last.id]
    if outcome != "succeeded":
        return f"outcome:{outcome or 'missing'}"
    if last.dispatch and last.dispatch != "completed":
        return f"dispatch:{last.dispatch}"
    return ""


def keep_why(last: TaskView, delivered: dict[str, str]) -> str:
    if last.status != "completed":
        return f"kept for the owner: task {last.id} is {last.status or 'unknown'}"
    if last.id not in delivered:
        return f"kept for the owner: task {last.id} is completed but its worker_done was never delivered"
    if delivered[last.id] != "succeeded":
        return (f"kept for the owner: task {last.id} is completed but its worker_done outcome is "
                f"{delivered[last.id] or 'missing'}")
    if last.dispatch and last.dispatch != "completed":
        return (f"kept for the owner: task {last.id} is completed but this tab's dispatch is {last.dispatch}")
    return ""


def tab_idle_proof(bench: Bench, handle: str) -> tuple[bool, str, str]:
    """Fresh read of the tab: is it idle with no draft? (ok?, why not, the screen text).

    This is the half of every closure proof that answers "is the tab in use": no busy marker, no spinner, no limit
    sleep on screen, no draft and no paste in the composer. The read is always fresh (never the sweep's cache), and an
    unreadable tab is never closed. ``triage_idle_proof`` adds the Worker-identity half on top for the paths that have
    no task/receipt binding of their own; the delivered-success path needs only this half, because a completed task
    assigned to this handle plus a delivered succeeded worker_done from this same handle already prove whose tab it is.
    """
    try:
        text, draft = bench.guardian._view(handle, fresh=True)
    except Exception as exc:  # noqa: BLE001 - an unreadable tab is never closed, the reason is reported
        return False, f"its screen is unreadable ({type(exc).__name__})", ""
    if _is_busy(text) or not screen_is_idle(text):
        return False, "the tab is still working", text
    if draft.strip() or _stuck_in_composer(text, draft):
        return False, "its composer still holds a draft or a paste", text
    return True, "the exact tab is idle and has no draft", text


def triage_idle_proof(bench: Bench, handle: str, *, row: dict | None = None) -> tuple[bool, str]:
    ok, detail, text = tab_idle_proof(bench, handle)
    if not ok:
        return False, detail
    proven = worker_signature(text) or model_signature(text, seat_models(Path(bench.guardian.project)))
    shell = bool(row) and guardian._confirmed_shell_prompt(str(row.get("title") or ""), text)
    if not proven and not shell:
        return False, "the tab does not prove it is a Worker"
    proof = "the exact tab is idle, has no draft and proves a Worker"
    return True, (proof + " (its CLI exited: confirmed shell prompt)") if shell else proof


def same_tab(bench: Bench, row: dict) -> bool:
    """Confirm the terminal still has the incarnation the sweep inspected."""
    handle, incarnation = row.get("handle"), row.get("incarnationId")
    if not handle or not incarnation:
        return False
    try:
        terminal = _unwrap(bench.orca("terminal", "show", "--terminal", handle, allow_error=True)).get("terminal")
    except guardian.orca_cli.OrcaCliError:
        return False
    return (isinstance(terminal, dict) and terminal.get("connected") is True
            and terminal.get("handle") == handle and terminal.get("incarnationId") == incarnation)


def triage_path(bench: Bench) -> Path:
    """The durable triage marker, in the Guardian's runtime folder (tests point the runtime at a temp folder)."""
    return Path(bench.guardian.runtime) / TRIAGE_NAME


def read_triaged(bench: Bench) -> dict[tuple[str, str], dict]:
    """(task id, handle) -> the LATEST triage record. Append-only: a later row for the same pair wins.

    A missing file is an empty marker; a torn or foreign line is skipped, never raised — a corrupt marker must not stop
    the reaper or close anything it does not name."""
    found: dict[tuple[str, str], dict] = {}
    try:
        stream = triage_path(bench).open(encoding="utf-8")
    except OSError:
        return found
    with stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            task, handle = str(row.get("task") or ""), str(row.get("handle") or "")
            if task and handle:
                found[(task, handle)] = row
    return found


def record_triage(bench: Bench, task: str, handle: str, state: str, *, by: str, note: str = "",
                  incarnation: str = "") -> dict:
    """Append one triage row (fsynced: the marker must outlive the process that wrote it). Returns the row."""
    row = {"task": task, "handle": handle, "incarnation": incarnation, "state": state, "by": by, "note": note,
           "at": guardian._iso(time.time())}
    path = triage_path(bench)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        stream.flush()
        try:
            os.fsync(stream.fileno())
        except OSError:
            pass                              # a filesystem without fsync still has the appended line
    return row


def triage(bench: Bench, handle: str, *, by: str, note: str = "", run: str | None = None) -> dict:
    r"""Record that this tab's exact outcome was triaged, so the reaper may close it once the tab is proven idle."""
    run_id = resolve_run(run)
    tasks = run_tasks(bench, run_id, handles={handle}, pages=WORKER_PAGE_MAX, cache=True)
    row = next((r for r in inventory(bench) if str(r.get("handle")) == handle), None)
    if row is None:
        raise Refused(f"{handle} is not a tab of this project's worktree (or is already gone)")
    if why := protected_reason(bench, row, tasks):
        raise Refused(f"{handle} is {why} - its outcome is never triaged for closure")
    if owned := user_owned_reason(handle, tasks):
        raise Refused(f"{handle} is {owned} - use the owner's explicit close instruction")
    mine = [t for t in tasks if t.assignee == handle]
    if not mine:
        raise Refused(f"no Orca task is assigned to {handle} - nothing to triage")
    open_tasks = [t for t in mine if t.status not in SETTLED]
    if open_tasks:
        raise Refused(f"task {open_tasks[0].id} is still {open_tasks[0].status or 'unknown'} - a working task is never"
                      " triaged for closure")
    last = mine[-1]
    state = keep_state(last, delivered_outcomes(bench))
    if not state:
        raise Refused(f"task {last.id} is completed with a delivered succeeded outcome - it settles by itself")
    incarnation = str(row.get("incarnationId") or "")
    if not incarnation:
        raise Refused(f"{handle} has no proven tab incarnation - nothing to triage")
    return record_triage(bench, last.id, handle, state, by=by, note=note, incarnation=incarnation)


def product_committed(bench: Bench, product: str) -> tuple[bool, str]:
    g = bench.guardian
    code, out, _err = g.git_runner(g.project, ["log", "-1", "--format=%h", "--", product])
    sha = out.strip()
    if code != 0 or not sha:
        return False, "no commit touches it"
    code, out, _err = g.git_runner(g.project, ["status", "--porcelain", "--", product])
    if code != 0:
        return False, "git status failed"
    if out.strip():
        return False, "uncommitted changes in it"
    return True, sha


# ------------------------------------------------------------------ machine limits
def machine_verdict(bench: Bench, rows: list[dict], tasks: list[TaskView] | None = None) -> LoadVerdict:
    g = bench.guardian
    g._verdict = g._machine = None
    structured = g._structured_leads(guardian.lead_batch.ownership(g.runtime))
    return g.load_verdict(len(worker_rows(bench, rows, tasks)) + len(structured))


# ------------------------------------------------------------------ receipt
def _stuck_in_composer(text: str, draft: str) -> bool:
    if _has_pasted(draft):
        return True
    # OpenCode renders `[Pasted ~N lines]` above its status footer, so the marker may
    # sit just outside the old four-line tail while still being visibly in the composer.
    return not draft.strip() and not _is_busy(text) and _has_pasted(_tail(text, 12))


def _transcript_hit(bench: Bench, task: str, since: float) -> bool:
    files: list[tuple[float, Path]] = []
    for base in bench.transcript_dirs:
        try:
            for path in base.glob("*/*.jsonl"):
                try:
                    mtime = path.stat().st_mtime
                except OSError:
                    continue
                if mtime >= since:
                    files.append((mtime, path))
        except OSError:
            continue
    for _mtime, path in sorted(files, reverse=True)[:TRANSCRIPT_FILES]:
        try:
            with path.open("rb") as stream:
                if task.encode() in stream.read(TRANSCRIPT_BYTES):
                    return True
        except OSError:
            continue
    return False


def _product_changed(bench: Bench, product: str | None, before: float | None) -> bool:
    if not product:
        return False
    try:
        mtime = (bench.guardian.project / product).stat().st_mtime
    except OSError:
        return False
    return before is None or mtime > before


def _product_mtime(bench: Bench, product: str | None) -> float | None:
    try:
        return (bench.guardian.project / product).stat().st_mtime if product else None
    except OSError:
        return None


def prove_receipt(bench: Bench, handle: str, task: str, *, baseline: str, since: float,
                  product: str | None = None, product_before: float | None = None, brief: str = "") -> Receipt:
    """Wait for proof that the Worker RECEIVED and started its brief; retry a stalled paste at most three times and re-inject at most once."""
    g = bench.guardian
    receipt = Receipt(ok=False)
    waited = 0.0
    enter_count = 0
    last_enter_at = -STUCK_SECONDS
    last_state = "no sign of work"
    while True:
        text, draft = g._view(handle, fresh=True)
        if not g.agent_input_available(handle, text):
            receipt.reason = "agent TUI unavailable after dispatch"
            return receipt
        stuck = _stuck_in_composer(text, draft)
        signal = ""
        if not stuck:
            if _is_busy(text):
                signal = "busy"
            elif _transcript_hit(bench, task, since):
                signal = "transcript"
            elif _product_changed(bench, product, product_before):
                signal = "product"
            elif not draft.strip() and _screen_digest(text) != baseline:
                signal = "screen"
        if signal:
            receipt.ok, receipt.signal = True, signal
            return receipt
        last_state = ("the brief is still in the composer" + (" after Enter" if receipt.enter_sent else "")
                      if stuck else "no sign of work: screen unchanged, task id not in a fresh transcript, no product change")
        if stuck and enter_count < 3 and waited >= STUCK_SECONDS and waited - last_enter_at >= POLL_SECONDS:
            bench.orca("terminal", "send", "--terminal", handle, "--enter", timeout=60)
            g._view_cache.pop(handle, None)
            receipt.enter_sent = True
            enter_count += 1
            last_enter_at = waited
        elif (not stuck and not receipt.reinjected and waited >= bench.receipt_seconds / 2.0):
            g._type(handle, reinject_text(task, brief))
            receipt.reinjected = True
        if waited >= bench.receipt_seconds:
            receipt.reason = last_state
            return receipt
        g.sleep(POLL_SECONDS)
        waited += POLL_SECONDS


# ------------------------------------------------------------------ launch
def find_seat(config: GuardianConfig, name: str) -> Seat:
    seats = [s for s in config.roster if name.casefold() in (s.name.casefold(), s.title_prefix.casefold())]
    if not seats:
        known = ", ".join(s.name for s in config.roster) or "none - add a [[roster]] seat to producer.toml"
        raise Refused(f"unknown route {name!r}; roster seats: {known}")
    seat = seats[0]
    if not seat.command.strip():
        raise Refused(f"roster seat {seat.name!r} has no command")
    return seat


def _close_undispatched(bench: Bench, handle: str, result: dict) -> None:
    try:
        bench.orca("terminal", "close", "--terminal", handle, "--tab", allow_error=True)
        result["closed"] = True
    except Exception as exc:  # noqa: BLE001 - recorded in the ledger row
        result["closed"] = False
        result["close_error"] = str(exc)[:200]


def _ledger(bench: Bench, row: dict) -> None:
    path = bench.guardian.runtime / LEDGER
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"at": guardian._iso(bench.guardian.clock()), **row}, ensure_ascii=False) + "\n")
    except OSError:
        pass  # the ledger is an aid; the launch result is printed either way


def seat_model(seat: Seat) -> str:
    """The model this seat's command really runs, or "" when it cannot be read from the seat itself."""
    command = seat.command or ""
    match = MODEL_FLAG_RE.search(command) or CODEX_MODEL_RE.search(command)
    if match:
        return match.group(1)
    vibe = VIBE_MODEL_RE.search(command)
    if vibe and re.search(r"\bvibe\b", command):
        return vibe.group(1)
    return opencode_seat_model(command)


def opencode_seat_model(command: str, project: Path | None = None) -> str:
    """The model an OpenCode seat pins in `tools/opencode_seats/<dir>/opencode.json`, or "".

    `model` is `<provider>/<alias>`; the real id is `provider.<provider>.models.<alias>.id` (the
    Mistral seats have no `id`, only `name`). Without a `provider` key, the alias is the CLI's model id.
    Anything missing or malformed returns "" — never a guess.
    """
    match = SEAT_DIR_RE.search(command or "")
    if not match:
        return ""
    root = Path(project) if project is not None else paths.PROJECT
    try:
        config = json.loads((root / "tools" / "opencode_seats" / match.group(1) / "opencode.json")
                            .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(config, dict):
        return ""
    pinned = config.get("model")
    if not isinstance(pinned, str) or "/" not in pinned:
        return ""
    provider, alias = pinned.split("/", 1)
    if "provider" not in config and provider.strip() and alias.strip():
        return alias
    providers = config.get("provider")
    models = providers.get(provider) if isinstance(providers, dict) else None
    models = models.get("models") if isinstance(models, dict) else None
    entry = models.get(alias) if isinstance(models, dict) else None
    if not isinstance(entry, dict):
        return ""
    for key in ("id", "name"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def model_display(model: str) -> str:
    """`deepseek-v4.1-flash` -> `DeepSeek V4.1 Flash`, for a trailer a human can read."""
    key = model.strip().lower()
    if key in MODEL_DISPLAY:
        return MODEL_DISPLAY[key]
    parts = [p for p in re.split(r"[-_/\s]+", key) if p]
    if len(set(parts)) > 1:
        parts = list(dict.fromkeys(parts))  # `deepseek/deepseek-v4.1-flash` -> not "Deepseek Deepseek …"
    out = []
    for part in parts:
        if part in ("gpt", "glm", "api", "llm"):
            out.append(part.upper())
        elif re.fullmatch(r"v?\d+(?:\.\d+)*", part):
            out.append(part.upper() if part.startswith("v") else part)
        else:
            out.append(part[:1].upper() + part[1:])
    return " ".join(out) or model


def trailer_for(seat: Seat) -> str:
    """The exact `Co-Authored-By` line this seat's Worker must put in every commit."""
    model = seat_model(seat)
    if not model:
        return ""
    low = model.lower()
    domain = next((d for key, d in TRAILER_DOMAINS if key in low), "agents.local")
    return f"Co-Authored-By: {model_display(model)} <noreply@{domain}>"


def trailer_note(seat: Seat) -> str:
    """What launch tells the Worker: the trailer comes from the route, never from the CLI default."""
    model = seat_model(seat)
    if not model:
        return (f"Commit attribution: the seat {seat.name!r} pins its model outside its command "
                f"(an OpenCode seat folder); name the model that really wrote the commit in the "
                f"Co-Authored-By trailer, never the CLI default.")
    return (f"Commit attribution: producer.toml seat {seat.name!r} runs {model!r}. Use exactly this "
            f"trailer in every commit message: {trailer_for(seat)}. Some agent CLIs default to a "
            f"'Claude …' trailer (or none); ignore that default — your model is {model_display(model)}.")


def _announce_trailer(bench: Bench, handle: str, seat: Seat) -> bool:
    """Send the trailer note once the launch is proved, so it cannot fake the receipt's screen proof."""
    if not bench.guardian.agent_input_available(handle, bench.guardian._view(handle, fresh=True)[0]):
        return False
    note = f"{trailer_note(seat)} {HEAVY_NOTE}"
    try:
        bench.orca("terminal", "send", "--terminal", handle, "--text", note, "--enter", "--json", timeout=60)
        return True
    except Exception:  # noqa: BLE001 - a launch proved by its receipt is not undone by a lost note
        return False


@contextlib.contextmanager
def admission(bench: Bench, wait: float = 0.0):
    r"""Share one admission gate across Producer, leads and workers using this runtime."""
    lock = guardian.InstanceLock((bench.admission_dir or bench.guardian.runtime) / "machine-admission.lock")
    deadline = time.monotonic() + wait
    while not lock.acquire():
        if time.monotonic() < deadline:
            time.sleep(1.0)
            continue
        raise Refused("Machine busy (another launch or heavy command holds the admission lock)")
    try:
        yield
    finally:
        lock.release()




SCRIPT_SUFFIXES = frozenset({".sh", ".bash", ".py", ".js", ".mjs", ".cjs", ".ts", ".cmd", ".bat"})
SCRIPT_READ_LIMIT = 2_000_000      # a file bigger than this is not read for the own-folder question
SELF_PATH_RE = re.compile(r"\$0\b|\$\{0[}:%]|\$BASH_SOURCE|__file__|sys\.argv\[0\]|__filename")
OWN_FOLDER_RE = re.compile(r"__dirname|import\.meta\.url|%~dp0")
FOLDER_WORD_RE = re.compile(r"dirname|\.parent\b|abspath|realpath|resolve\(\)")


def working_folder() -> Path | None:
    """The folder this run was told to wait in; None when it is gone (tests point this at a folder they remove)."""
    try:
        return Path.cwd()
    except OSError:
        return None


def _script_in(argv: list[str]) -> tuple[int, Path] | None:
    """The script file the command names, with its place in argv.

    `./x.sh` run by itself, or the file right after its interpreter (`bash x.sh`, `python3 tools/x.py`). A bare word
    such as `npx` or `tsc` is a program, not a script; a flag is never a script.
    """
    for index in (0, 1):
        if index >= len(argv) or argv[index].startswith("-"):
            continue
        word = argv[index]
        path = Path(word)
        if index == 0 and "/" not in word and path.suffix.lower() not in SCRIPT_SUFFIXES:
            continue
        try:
            if not path.is_file():
                continue
            if path.suffix.lower() in SCRIPT_SUFFIXES:
                return index, path
            with open(path, "rb") as fh:
                if fh.read(2) == b"#!":
                    return index, path
        except OSError:
            continue
    return None


def _own_folder(script: Path) -> bool:
    """True when the script finds its neighbours through its own path (`dirname "$0"`, `Path(__file__).parent`).

    A copy in another folder would run from there, so such a script cannot be handed a copy at all.
    """
    try:
        with open(script, "rb") as fh:
            text = fh.read(SCRIPT_READ_LIMIT).decode("utf-8", "replace")
    except OSError:
        return False
    return bool(OWN_FOLDER_RE.search(text) or (SELF_PATH_RE.search(text) and FOLDER_WORD_RE.search(text)))


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _sweep_keep(keep: Path) -> None:
    """Copies left by runs that are dead: a SIGKILL leaves a run no chance to remove its own."""
    try:
        names = sorted(os.listdir(keep))
    except OSError:
        return
    for name in names:
        match = re.fullmatch(r"(\d+)-\d+", name)
        if match is None or _pid_alive(int(match.group(1))):
            continue                    # not a name of this tool, or the run still lives: never remove blindly
        with contextlib.suppress(OSError):
            shutil.rmtree(keep / name, ignore_errors=True)


def _remember(script: Path, slot_folder: Path) -> Path | None:
    """A private copy of one script beside the ticket (0700 inside 0700), so a turn hours later still has text to run."""
    keep = slot_folder / "keep"
    _sweep_keep(keep)
    try:
        keep.mkdir(parents=True, exist_ok=True)
        os.chmod(keep, 0o700)
        folder = keep / f"{os.getpid()}-{time.time_ns()}"
        folder.mkdir(mode=0o700)
        copy = folder / script.name
        shutil.copyfile(script, copy)
        os.chmod(copy, 0o700)
    except OSError as exc:
        print(f"heavy: script: no copy of {script} kept ({exc}); the line works as it did before", flush=True)
        return None
    print(f"heavy: script: keeping a copy of {script} while this run waits", flush=True)
    return copy


def _forget(copy: Path | None) -> None:
    """The copy goes when the run ends or is killed (a SIGKILL's is swept by the next run)."""
    if copy is not None:
        with contextlib.suppress(OSError):
            shutil.rmtree(copy.parent, ignore_errors=True)


def _at_the_turn(held, argv: list[str], named: tuple[int, Path] | None, copy: Path | None, here: Path) -> int:
    """Run the command now that the slot is ours: from the folder that was named, with the script's newest text."""
    folder = working_folder()
    if folder is None or not folder.is_dir():
        raise Refused(f"working folder {here} is gone; nothing was started, the slot is free again")
    if named is None:
        return held.call(argv)
    index, script = named
    if script.exists():
        print(f"heavy: script: ran {script}, the file itself (its newest text)", flush=True)
        return held.call(argv)
    if copy is None or not copy.exists():
        raise Refused(f"the script {script} is gone and no copy was kept; nothing was started, the slot is free again")
    print(f"heavy: script: ran the copy kept for the wait ({copy}); {script} itself is gone", flush=True)
    swapped = list(argv)
    swapped[index] = str(copy)
    return held.call(swapped)


def with_node_heap(options: str) -> str:
    """NODE_OPTIONS with an 8 GB heap added, unless the caller already names a size."""
    if re.search(r"--max[-_]old[-_]space[-_]size", options):
        return options
    return f"{options.strip()} --max-old-space-size=8192".strip()


LINE_REPEAT_SECONDS = 300.0
CPU_STARVATION_SECONDS = 600.0


def _now_ns() -> int:
    return time.time_ns()


def _when(seconds: float) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(seconds)))
    except (TypeError, ValueError, OSError):
        return "?"


def _line_sidecars(directory: Path) -> dict[int, dict]:
    """The capacity/queue records the waiting `worker.py heavy` runs write beside the slot folders."""
    folder = Path(directory) / "line"
    out: dict[int, dict] = {}
    try:
        names = os.listdir(folder)
    except OSError:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        path = folder / name
        try:
            if path.is_symlink():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("pid"), int):
            continue
        if not _pid_alive(data["pid"]):
            with contextlib.suppress(OSError):
                path.unlink()
            continue
        out[data["pid"]] = data
    return out


def _merged_line(bench: Bench) -> list[dict]:
    """Every waiting run in line order: heavy.py tickets (owner rule included) plus capacity-waiting sidecars."""
    directory = slots.slot_dir(bench.heavy_dir)
    sidecars = _line_sidecars(Path(directory))
    entries: list[dict] = []
    seen: set[int] = set()
    for entry in slots.line_entries(directory):
        item = dict(entry)
        sidecar = sidecars.pop(entry["pid"], None)
        item["state"] = (sidecar or {}).get("state") or "queued"
        item["stored_reason"] = (sidecar or {}).get("reason") or ""
        if not item.get("command"):
            item["command"] = (sidecar or {}).get("command") or ""
        if not item.get("owner"):
            item["owner"] = (sidecar or {}).get("owner") or ""
        entries.append(item)
        seen.add(entry["pid"])
    for pid, sidecar in sidecars.items():
        if pid in seen or sidecar.get("state") == "running":
            continue
        entries.append({"path": "", "pid": pid, "owner": sidecar.get("owner") or "",
                        "command": sidecar.get("command") or "", "since": sidecar.get("since") or 0,
                        "first": bool(sidecar.get("priority")), "state": sidecar.get("state") or "capacity",
                        "stored_reason": sidecar.get("reason") or ""})
    entries.sort(key=lambda e: (0 if e.get("first") else 1, e.get("since") or 0, e.get("pid") or 0))
    return entries


def _place_of(bench: Bench, pid: int, since: int, first: bool) -> int:
    entries = _merged_line(bench)
    for index, entry in enumerate(entries, 1):
        if entry.get("pid") == pid:
            return index
    key = (0 if first else 1, since, pid)
    place = 1
    for entry in entries:
        if (0 if entry.get("first") else 1, entry.get("since") or 0, entry.get("pid") or 0) < key:
            place += 1
    return place


def _verdict_reason(verdict) -> str:
    parts = []
    for block in (getattr(verdict, "block", None) or []):
        low = str(block).lower()
        if "cpu" in low:
            parts.append(f"CPU ({block})")
        elif "ram" in low or "memory" in low:
            parts.append(f"memory ({block})")
        else:
            parts.append(str(block))
    return "; ".join(parts) or str(verdict.text())


def _line_reason(entry: dict, holders_now: list[dict], count: int, verdict) -> str:
    owner = entry.get("owner") or ""
    for holder in holders_now:
        if owner and holder.get("owner") == owner:
            return f"same owner ({owner} holds slot {holder.get('slot')})"
    if entry.get("state") == "capacity" and entry.get("stored_reason"):
        return entry["stored_reason"]
    if entry.get("state") == "same_owner":
        return entry.get("stored_reason") or "same owner"
    if len(holders_now) >= count:
        return f"slots ({len(holders_now)}/{count} busy)"
    if verdict is not None and getattr(verdict, "busy", False):
        return _verdict_reason(verdict)
    if entry.get("stored_reason"):
        return entry["stored_reason"]
    return "slots (waiting for a free slot)"


def heavy_line(bench: Bench) -> list[str]:
    """The line as `worker.py heavy --line` prints it: holders and each waiting run's place, owner, command, since,
    and why it does not start now."""
    directory = slots.slot_dir(bench.heavy_dir)
    holders_now = slots.holders(directory)
    count = slots.slot_count(directory)
    entries = _merged_line(bench)
    try:
        verdict = bench.guardian._launch_gate(0, launch=False)
    except Exception:              # noqa: BLE001 - a line view must not fail because the gate cannot be read
        verdict = None
    lines = [f"heavy line: {len(holders_now)}/{max(count, len(holders_now))} busy, {len(entries)} waiting ({directory})"]
    for holder in holders_now:
        owner = holder.get("owner") or "?"
        command = holder.get("what") or "?"
        lines.append(f"  slot {holder.get('slot')}: owner {owner}, command {command}, "
                     f"running since {_when(holder.get('since'))}")
    for place, entry in enumerate(entries, 1):
        reason = _line_reason(entry, holders_now, count, verdict)
        lines.append(f"  place {place}: owner {entry.get('owner') or '?'}, "
                     f"command {entry.get('command') or '?'}, "
                     f"waiting since {_when((entry.get('since') or 0) / 1e9)}, reason {reason}")
    return lines


def _cpu_starvation_waiver(bench: Bench, since: int, first_in_line: bool, held) -> bool:
    """Rule 3: with no heavy run live at all, the first in line starts after ten minutes whatever the CPU says."""
    if getattr(held, "fd", None) is None:
        return False
    if _now_ns() - since < CPU_STARVATION_SECONDS * 1e9:
        return False
    if _place_of(bench, os.getpid(), since, first_in_line) != 1:
        return False
    mine = os.getpid()
    return all(holder.get("pid") == mine for holder in slots.holders(slots.slot_dir(bench.heavy_dir)))


def _may_start(bench: Bench, verdict, label: str, first_in_line: bool, since: int, held) -> bool:
    if not verdict.busy:
        return True
    if not getattr(verdict, "cpu_only", False):
        return False               # memory, disk, temp and the worker count stay hard
    if slots.priority(label, bench.heavy_dir):
        return True
    return _cpu_starvation_waiver(bench, since, first_in_line, held)


def heavy(bench: Bench, argv: list[str], wait: bool = True) -> int:
    r"""Run a build/test/browser inside one of the two machine-wide heavy slots (tools/heavy.py), waiting in line."""
    if not argv:
        raise Refused("heavy needs a command after --")
    os.environ["NODE_OPTIONS"] = with_node_heap(os.environ.get("NODE_OPTIONS", ""))
    if slots.fcntl is not None and slots.inside(directory=bench.heavy_dir):
        return slots.Held(None).call(argv)     # its place is held already: no second line, no wait for memory
    here = working_folder()
    if here is None or not here.is_dir():
        raise Refused("the folder this tab stands in is gone; nothing was started")
    named = _script_in(argv)
    copy = None
    if named is not None:
        _index, script = named
        if _own_folder(script):
            # it runs from where it lies, as it always did; only a copy of it would look for its neighbours elsewhere
            print(f"heavy: script: {script} finds its own folder, so no copy is kept: keep that folder until the run ends",
                  flush=True)
        else:
            copy = _remember(script, Path(slots.slot_dir(bench.heavy_dir)))
    path = bench.guardian.runtime / "capacity" / f"{os.getpid()}.json"
    directory = Path(slots.slot_dir(bench.heavy_dir))
    owner = slots.owner_id()
    label = Path(argv[0]).name
    command_text = " ".join(str(word) for word in argv)
    if len(command_text) > 300:
        command_text = command_text[:297] + "..."
    info = {"pid": os.getpid(), "handle": bench.own_handle, "command": label, "owner": owner}
    sidecar = directory / "line" / f"{os.getpid()}.json"
    since = _now_ns()           # one place in line for the whole wait: a refusal for CPU must not send it to the end
    first_in_line = bool(slots.priority(label, bench.heavy_dir))
    last = {"at": 0}

    def publish(state: str, reason: str) -> None:
        guardian._write_json(sidecar, {"pid": os.getpid(), "owner": owner, "command": command_text,
                                       "since": since, "state": state, "reason": reason,
                                       "priority": first_in_line})

    def announce(state: str, reason: str) -> None:
        publish(state, reason)
        now = _now_ns()
        if last["at"] and now - last["at"] < LINE_REPEAT_SECONDS * 1e9:
            return
        last["at"] = now
        place = _place_of(bench, os.getpid(), since, first_in_line)
        print(f"heavy: line: place {place}, owner {owner}, command {command_text}, "
              f"waiting since {_when(since / 1e9)}, reason {reason}", flush=True)

    def queue_state(busy_reason: str) -> tuple[str, str]:
        for holder in slots.holders(directory):
            if holder.get("owner") == owner:
                return "same_owner", f"same owner ({owner} holds slot {holder.get('slot')})"
        detail = busy_reason if busy_reason and busy_reason != "-" else "slots busy"
        return "queued", f"slots ({detail})"

    def waiting(reason: str) -> None:
        guardian._write_json(path, {**info, "status": "waiting", "reason": reason})
        state, why = queue_state(reason)
        announce(state, why)

    try:
        while True:
            try:
                with slots.slot(label, directory=bench.heavy_dir, wait=wait, on_wait=waiting,
                                since=since, owner=owner) as held:
                    verdict = bench.guardian._launch_gate(0, launch=False)
                    if _may_start(bench, verdict, label, first_in_line, since, held):
                        guardian._write_json(path, {**info, "status": "running"})
                        publish("running", "")
                        return _at_the_turn(held, argv, named, copy, here)
            except (slots.Busy, slots.Gone) as exc:
                raise Refused(f"Machine busy ({exc})") from None
            # no headroom: give the slot back while we wait, so a run that can start is not queued behind a sleeper
            if not wait:
                raise Refused(verdict.text())
            announce("capacity", _verdict_reason(verdict))
            time.sleep(guardian.REFILL_SECONDS)
    finally:
        path.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            sidecar.unlink()
        _forget(copy)


def detach_heavy(argv: list[str], log: str | None) -> int:
    if not argv:
        raise Refused("heavy needs a command after --")
    if not log:
        raise Refused("heavy --detach needs --log <file>")
    Path(log).resolve().parent.mkdir(parents=True, exist_ok=True)
    env = {key: value for key, value in os.environ.items() if key != slots.HELD_ENV}   # it takes a slot of its own
    with open(log, "ab") as out:
        child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "heavy", "--report-exit", "--", *argv],
                                 stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
                                 env=env)
    print(f"heavy: detached as pid {child.pid}; log {os.path.abspath(log)}. It waits in line and runs by itself; it is "
          f"done when the log ends with «heavy: exit=N». No such line and no pid {child.pid}: it was killed.")
    return EXIT_OK


def launch(bench: Bench, task: str, route: str, *, title: str | None = None, run: str | None = None,
           product: str | None = None, brief: str | None = None, wait: float = 0.0,
           adopted: bool = False) -> tuple[int, dict]:
    with admission(bench, wait):
        return _launch(bench, task, route, title=title, run=run, product=product, brief=brief, adopted=adopted)


def _launch(bench: Bench, task: str, route: str, *, title: str | None, run: str | None,
            product: str | None, brief: str | None = None, adopted: bool = False) -> tuple[int, dict]:
    g = bench.guardian
    lane = guardian.caller_lead(bench.own_handle, g._launch_ledger(), bench.config) if bench.own_handle else ""
    if lane:
        return EXIT_FAILED, {"task": task, "route": route, "ok": False, "handle": "", "reason": (
            f"this tab is the {lane} lead - a lead never launches Workers; append a row with "
            f"`python3 tools/guardian.py queue --add --lead {lane} ...` and the Guardian launches it")}
    seat = find_seat(bench.config, route)
    guardian.ensure_agent_tmp_dir()
    run_id = resolve_run(run)
    tasks = run_tasks(bench, run_id)
    mine = next((t for t in tasks if t.id == task), None)
    if mine is None:
        raise Refused(f"task {task} is not in Run {run_id}")
    if mine.status in SETTLED:
        raise Refused(f"task {task} is already {mine.status}")
    rows = inventory(bench)
    if mine.assignee and any(str(r.get("handle")) == mine.assignee and r.get("connected") for r in rows):
        raise Refused(f"task {task} already has a live Worker tab ({mine.assignee})")
    verdict = machine_verdict(bench, rows, tasks)
    if verdict.busy_for(route, bench.config.limits.cpu_light_seats):
        raise Refused(verdict.text())
    tab_title = title or f"{seat.title_prefix} · {mine.title or task}"[:60]
    command = nice_prefix(heavy_prefix(compose_command(seat.command, seat.keys, bench.config.keys_file_raw)))
    if os.name == "nt":
        problem = guardian.windows_shell_problem(command, seat.keys, seat.shell_windows)
        if problem:
            raise Refused(problem)
    args = ["terminal", "create", "--worktree", f"path:{g.project_posix}", "--title", tab_title,
            "--command", command]
    if os.name == "nt" and seat.shell_windows:
        args += ["--shell", seat.shell_windows]
    payload = bench.orca(*args, allow_error=True)
    handle = _first_handle(_unwrap(payload)) or _first_handle(payload)
    result = {"task": task, "route": seat.name, "run": run_id, "handle": handle or "", "title": tab_title,
              "trailer": trailer_for(seat)}
    if not handle:
        result.update(ok=False, reason="Orca returned no terminal handle for the new tab")
        _ledger(bench, result)
        return EXIT_FAILED, result
    if not g.wait_agent_ready(handle, bench.ready_seconds):
        result.update(ok=False, reason=f"the TUI did not reach a prompt within {int(bench.ready_seconds)} s")
        _close_undispatched(bench, handle, result)
        _ledger(bench, result)
        return EXIT_FAILED, result
    screen, _ = g._view(handle, fresh=True)
    if not g.agent_input_available(handle, screen):
        result.update(ok=False, reason="agent TUI unavailable before dispatch")
        _close_undispatched(bench, handle, result)
        _ledger(bench, result)
        return EXIT_FAILED, result
    baseline = _screen_digest(screen)
    since = bench.wall() - 1.0
    before = _product_mtime(bench, product)
    fallback = ""
    coord = _coordinator_handle(bench, run_id)
    from_args = ["--from", coord] if coord else []
    if adopted:
        text = ""
        try:
            fallback = dispatch_then_type(bench, handle, task, run_id, coord, note=trailer_note(seat),
                                          brief=brief or "", product=product or "")
        except Exception as inner:  # noqa: BLE001 - a launch reports its failure, never a traceback
            fallback = ""
            text = f"adopted task: the typed dispatch failed: {inner}"
        if not fallback:
            result.update(ok=False, reason=(text or "adopted task: dispatch+terminal send typed nothing")[:400])
            _close_undispatched(bench, handle, result)
            _ledger(bench, result)
            return EXIT_FAILED, result
        result["dispatch"] = fallback
        result["fallback"] = ADOPTED_DISPATCH
    else:
        try:
            bench.orca("orchestration", "dispatch", "--run", run_id, "--task", task, "--to", handle, "--inject", *from_args, timeout=90)
        except Exception as exc:  # noqa: BLE001 - reported with the tab handle, never swallowed
            text = str(exc)
            try:
                fallback = dispatch_then_type(bench, handle, task, run_id, coord, note=trailer_note(seat),
                                              brief=brief or "", product=product or "")
            except Exception as inner:  # noqa: BLE001 - the FALLBACK must not crash the launch either
                fallback = ""
                text = f"{text}; the fallback dispatch failed too: {inner}"
            if not fallback:
                result.update(ok=False, reason=f"dispatch --inject failed: {text}"[:400])
                _close_undispatched(bench, handle, result)
                _ledger(bench, result)
                return EXIT_FAILED, result
            result["dispatch"] = fallback
    result["dispatched"] = True
    receipt = prove_receipt(bench, handle, task, baseline=baseline, since=since, product=product,
                            product_before=before, brief=brief or "")
    result.update(ok=receipt.ok, signal=receipt.signal, reason=receipt.reason,
                  enterSent=receipt.enter_sent, reinjected=receipt.reinjected)
    if receipt.ok and not fallback:
        # AFTER the proof: a typed note changes the screen, and the launch must not prove itself.
        result["trailerSent"] = _announce_trailer(bench, handle, seat)
    if fallback and not adopted:
        result["fallback"] = "dispatch+terminal send (agent not recognised by --inject)"
    _ledger(bench, result)
    return (EXIT_OK if receipt.ok else EXIT_FAILED), result


def _existing_dispatch(bench: Bench, task: str, handle: str) -> str:
    r"""The Dispatch this task already has, if it is assigned to ``handle`` (else "")."""
    payload = bench.orca("orchestration", "dispatch-show", "--task", task, "--json", allow_error=True, timeout=60)
    dispatch = _unwrap(payload).get("dispatch")
    if not isinstance(dispatch, dict):
        return ""
    assignee = str(dispatch.get("assignee_handle") or "")
    if assignee and assignee != handle:
        return ""
    return str(dispatch.get("id") or "")


def landing_text(ctx: str, task: str, handle: str, brief: str = "", product: str = "", note: str = "") -> str:
    r"""The whole line a Worker receives when Orca's ``--inject`` is not recognised: ids, its OWN brief, and the chores."""
    text = f"Orca dispatch {ctx} · task {task}."
    if brief:
        text += (f" Your brief is {brief} — read it COMPLETELY first and execute it exactly as written; do not widen"
                 f" the task. {NO_LOOKUP_TEXT}")
        if product:
            text += f" Your product is {product}."
    else:
        text += (" " + BRIEFLESS_TEXT.format(ctx=ctx) + " Execute the task title exactly; do not widen the task.")
    text += (
        f" Heartbeat every 5 min: orca orchestration send --from {handle} --type heartbeat --subject alive --task-id"
        f" {task} --dispatch-id {ctx} --phase implementing. When the work is done send exactly once: orca"
        f" orchestration send --from {handle} --type worker_done --subject '<short status>' --body '<3-sentence"
        f" summary: what you did, what you found, what is left>' --task-id {task} --dispatch-id {ctx} --outcome"
        f" succeeded  (--outcome failed if you did not finish). Then stop."
    )
    if note:
        text = f"{text}\n\n{note}"
    return text


def reinject_text(task: str, brief: str = "") -> str:
    """The short line typed when the first dispatch left no sign of work: it names the same own brief, never a path
    to go looking for."""
    if brief:
        return REINJECT_TEXT.format(task=task, brief=brief)
    return f"Your Orca task is {task}. Read the Task block of this dispatch COMPLETELY first and execute it exactly."


def dispatch_then_type(bench: Bench, handle: str, task: str, run_id: str, coord: str = "",
                       note: str = "", brief: str = "", product: str = "") -> str:
    """Dispatch without ``--inject`` and TYPE the prompt into the pane. Returns the dispatch id, or ""."""
    g = bench.guardian
    if not g.agent_input_available(handle, g._view(handle, fresh=True)[0]):
        return ""
    from_args = ["--from", coord] if coord else []
    payload = bench.orca("orchestration", "dispatch", "--run", run_id, "--task", task, "--to", handle, "--json",
                         *from_args, allow_error=True, timeout=90)
    dispatch = _unwrap(payload).get("dispatch")
    ctx = str((dispatch or {}).get("id") or "") if isinstance(dispatch, dict) else ""
    if not ctx:
        ctx = _existing_dispatch(bench, task, handle)
    if not ctx:
        return ""
    text = landing_text(ctx, task, handle, brief=brief, product=product, note=note)
    if not g.agent_input_available(handle, g._view(handle, fresh=True)[0]):
        return ""
    bench.orca("terminal", "send", "--terminal", handle, "--text", text, "--enter", "--json", timeout=60)
    return ctx


# ------------------------------------------------------------------ close / reap
def close(bench: Bench, handle: str, *, run: str | None = None, product: str | None = None) -> str:
    """Close ONE settled Worker tab. Returns why it was allowed; raises Refused otherwise."""
    run_id = resolve_run(run)
    tasks = run_tasks(bench, run_id, handles={handle}, pages=WORKER_PAGE_MAX, cache=True)
    row = next((r for r in inventory(bench) if str(r.get("handle")) == handle), None)
    if row is None:
        raise Refused(f"{handle} is not a tab of this project's worktree (or is already gone)")
    why_not = protected_reason(bench, row, tasks)
    if why_not:
        raise Refused(f"{handle} is {why_not} - never closed by this tool")
    if owned := user_owned_reason(handle, tasks):
        raise Refused(f"{handle} is {owned} - use the owner's explicit close instruction")
    settled, why = settled_reason(bench, row, tasks, product)
    if not settled:
        raise Refused(f"{handle} is not settled: {why}")
    if not bench.guardian._close(handle):
        raise Refused(f"Orca refused to close {handle}")
    return why


IDLE_KEPT_WHY = ("kept for the owner: idle Worker tab (launch preamble on screen, no Orca task, not working) "
                 "- it is not a busy seat any more")
FINISHED_TABS_NAME = "finished-tabs.json"


def finished_tabs_line(runtime: Path) -> str:
    r"""A read-only status line from the last successful apply sweep."""
    snapshot = guardian._read_json(runtime / FINISHED_TABS_NAME)
    rows = snapshot.get("tabs")
    if not isinstance(rows, list) or not snapshot.get("at"):
        return "finished tabs open: unknown (awaiting an apply sweep)"
    routes = handles_route(runtime)
    details = []
    for row in rows:
        if not isinstance(row, dict):
            return "finished tabs open: unknown (unreadable sweep receipt)"
        handle = str(row.get("handle", ""))
        stored = str(row.get("route") or "")
        if stored and stored != "-":
            routes[handle] = stored
        text = f"{handle} {row.get('title', '')} — {row.get('why', '')}"
        details.append(" ".join(text.split()) + route_field(routes, handle))
    return f"finished tabs open: {len(rows)} (last sweep {snapshot['at']})" + (
        " · " + " · ".join(details) if details else "")


def reap(bench: Bench, *, run: str | None = None, apply: bool = False, idle: bool = False) -> list[dict]:
    r"""Classify this project's agent tabs: settled (closable) or kept with the reason. Dry unless ``apply``."""
    run_id = resolve_run(run)
    rows = inventory(bench)
    # Ask for every connected handle: the map pages only as far as it must, and its cache makes the deep
    # scan a one-off. A tab that fell back to a shell is still OUR Worker when Orca remembers its dispatch.
    tasks = run_tasks(bench, run_id, handles={str(r.get("handle")) for r in rows if r.get("handle")},
                      pages=WORKER_PAGE_MAX, cache=True)
    assigned: dict[str, list[TaskView]] = {}
    for task in tasks:
        if task.assignee:
            assigned.setdefault(task.assignee, []).append(task)
    mailbox = mailbox_rows(bench)
    delivered = delivered_outcomes(bench, rows=mailbox)
    handled = handled_outcomes(bench, rows=mailbox)
    triaged = read_triaged(bench)
    seen: dict[str, float] = {}
    if idle:
        try:
            seen = json.loads(idle_state_path(bench).read_text(encoding="utf-8")) or {}
        except Exception:
            seen = {}
    kept_idle: set[str] = set()
    out: list[dict] = []
    finished_open: list[dict] = []
    finished_states = SETTLED | {"stopped"}
    for row in rows:
        handle = str(row.get("handle"))
        mine = assigned.get(handle, [])
        if not row.get("connected") or not (bench.guardian._is_agent(row) or mine):
            continue
        entry = {"handle": handle, "title": str(row.get("title") or "")}
        protected = protected_reason(bench, row, tasks)
        if protected:
            entry.update(action="keep", why=f"protected: {protected}")
        elif owned := user_owned_reason(handle, tasks):
            entry.update(action="keep", why=f"protected: {owned}")
        else:
            settled, why = settled_reason(bench, row, tasks, delivered=delivered, handled=handled, triaged=triaged)
            if not settled and idle and not mine and idle_worker(bench, handle, seen=seen):
                kept_idle.add(handle)
                entry.update(action="keep", why=IDLE_KEPT_WHY)
            else:
                entry.update(action="close" if settled else "keep", why=why)
        if apply and entry["action"] == "close":
            entry["closed"] = bool(bench.guardian._close(handle))
        if (apply and mine and not entry.get("closed")
                and all(task.status in finished_states or task.dispatch in finished_states for task in mine)):
            why = entry["why"]
            if entry["action"] == "close":
                why = f"Orca refused to close the tab; {why}"
            finished_open.append(dict(handle=handle, title=entry["title"], why=why))
        out.append(entry)
    if apply:
        routes = handles_route(Path(bench.guardian.runtime))   # the ledger's own field, the same lookup the lines use
        for entry in finished_open:
            entry["route"] = routes.get(entry["handle"]) or "-"   # appended last; '-' = no launch row for this tab
        try:
            guardian._write_json(Path(bench.guardian.runtime) / FINISHED_TABS_NAME,
                                 {"at": guardian._iso(time.time()), "tabs": finished_open})
        except OSError:
            pass  # a failed status write must not interrupt closure or erase the last completed sweep
    if idle:
        try:
            guardian._write_json(idle_state_path(bench), seen)
        except Exception:
            pass
        write_idle_kept(bench.guardian.runtime, kept_idle)
    return out


def idle_state_path(bench: Bench) -> Path:
    """The seen-sweep state file, in the Guardian's runtime folder (tests point the runtime at a temp folder)."""
    return Path(bench.guardian.runtime) / IDLE_STATE_NAME


# ------------------------------------------------------------------ CLI
def handles_route(runtime: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    try:
        stream = (Path(runtime) / LEDGER).open(encoding="utf-8")
    except OSError:
        return found
    with stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            handle, route = str(row.get("handle") or ""), str(row.get("route") or "")
            if handle and route:
                found[handle] = route
    return found


def route_field(routes: dict[str, str], handle: str) -> str:
    """The appended column, with its leading space: `` route=<seat>`` (``route=-`` for a tab the ledger never wrote)."""
    return f" route={routes.get(handle) or '-'}"


def _print_result(code: int, result: dict) -> None:
    routes = handles_route(Path(make_bench().guardian.runtime))
    route = route_field(routes, str(result.get("handle") or "")) if result.get("handle") else ""
    if result.get("ok"):
        notes = []
        if result.get("enterSent"):
            notes.append("stalled paste: Enter pressed up to three times")
        if result.get("reinjected"):
            notes.append("paste never arrived: short re-injection sent once")
        print(f"Worker {result['handle']} ({result['title']}) received task {result['task']}: proof = {result['signal']}"
              + (f" [{'; '.join(notes)}]" if notes else "") + route)
        print(f"RESULT: ok handle={result['handle']} signal={result['signal']}{route}")
        return
    print(f"LAUNCH FAILED for task {result['task']}: {result.get('reason')}{route}")
    if result.get("handle"):
        print(f"The tab {result['handle']} was left open: read it with `orca terminal read --terminal {result['handle']} --screen`,"
              " fix or close it, then re-run. Orca still holds the task as dispatched.")
    print(f"RESULT: FAILED handle={result.get('handle') or '-'} reason={result.get('reason')}{route}")


def _print_reap(rows: list[dict], apply: bool, routes: dict[str, str] | None = None) -> int:
    """Print one reap sweep: a tab row carries its seat appended; the summary and the copies line report no tab."""
    for row in rows:
        state = ("CLOSED" if row.get("closed") else "close-FAILED") if apply and row["action"] == "close" \
            else ("would close" if row["action"] == "close" else "keep")
        print(f"{state:12} {row['handle']}  {row['title'][:40]:40}  {row['why']}"
              + route_field(routes or {}, row["handle"]))
    return sum(1 for row in rows if row["action"] == "close")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="worker.py", description="Launch with proof, close settled, reap Worker tabs.")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("launch", help="create a Worker tab, dispatch a task into it and prove receipt")
    p.add_argument("--task", required=True)
    p.add_argument("--route", required=True, help="a [[roster]] seat name from producer.toml")
    p.add_argument("--title")
    p.add_argument("--run")
    p.add_argument("--product", help="repo-relative file the Worker will write; a change counts as proof of work")
    p.add_argument("--brief", help="repo-relative brief the Worker must execute; typed into the tab verbatim when Orca's --inject is not recognised")
    p.add_argument("--wait", type=float, default=0.0, help="seconds to stand in line for the admission lock (default 0)")
    p.add_argument("--adopted", action="store_true",
                   help="the task already existed and was reused (adopted): type the brief instead of trusting the Task block it was created with")
    p.add_argument("--receipt-seconds", type=float, default=RECEIPT_SECONDS)
    p = sub.add_parser("close", help="close one SETTLED Worker tab")
    p.add_argument("--terminal", required=True)
    p.add_argument("--run")
    p.add_argument("--product", help="repo-relative product; committed + clean + tab idle = settled")
    p = sub.add_parser("reap", help="list (and with --apply close) this project's settled Worker tabs")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--run")
    p.add_argument("--idle", action="store_true",
                   help="classify idle Worker launch tabs (preamble on screen, no task) - KEPT for the owner, never closed")
    p = sub.add_parser("triage", help="record that a failed/stopped/undelivered tab's outcome was routed: "
                                      "the reaper then closes it once the exact tab is proven idle")
    p.add_argument("--terminal")
    p.add_argument("--by", help="who triaged it, an explicit identity such as producer:term_xxxx or <name>")
    p.add_argument("--note", default="", help="what was routed: the queue row, the report, or 'no work to re-route'")
    p.add_argument("--run")
    p.add_argument("--list", action="store_true", help="print the recorded triage rows and exit")
    p = sub.add_parser("heavy", help="run a heavy command in one of the two machine-wide slots (waits in line)")
    p.add_argument("--wait", action="store_true", help="wait in line (the default; kept for old briefs)")
    p.add_argument("--no-wait", action="store_true", help="refuse instead of waiting")
    p.add_argument("--line", action="store_true",
                   help="print the heavy line: holders and each waiting run's place, owner, command, since and reason")
    p.add_argument("--detach", action="store_true", help="start it in its own session and return at once (needs --log)")
    p.add_argument("--log", help="--detach: the file that takes the run's output and its «heavy: exit=N» line")
    p.add_argument("--report-exit", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("argv", nargs=argparse.REMAINDER)
    sub.add_parser("load", help="show the [limits] verdict for this machine now")
    return parser


def main(argv: list[str] | None = None, bench: Bench | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        bench = bench or make_bench()
        if args.command == "heavy":
            command = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
            if args.line:
                print("\n".join(heavy_line(bench)))
                return EXIT_OK
            if args.detach:
                return detach_heavy(command, args.log)
            if not args.report_exit:
                return heavy(bench, command, not args.no_wait)
            try:
                code = heavy(bench, command, not args.no_wait)
            except Refused as exc:
                print(f"REFUSED: {exc}")
                code = EXIT_REFUSED
            except Exception:  # noqa: BLE001 - a detached log must still end with its exit line
                traceback.print_exc()
                code = 1
            print(f"heavy: exit={code}", flush=True)
            return code
        if args.command == "launch":
            bench.receipt_seconds = args.receipt_seconds
            code, result = launch(bench, args.task, args.route, title=args.title, run=args.run, product=args.product,
                                  brief=args.brief, wait=args.wait, adopted=args.adopted)
            _print_result(code, result)
            return code
        if args.command == "close":
            why = close(bench, args.terminal, run=args.run, product=args.product)
            print(f"closed {args.terminal}: {why}")
            return EXIT_OK
        if args.command == "triage":
            if args.list:
                for (task, handle), record in sorted(read_triaged(bench).items()):
                    print(f"triaged {handle}  task {task}  {record.get('state') or '-'}  "
                          f"by {record.get('by') or '-'} at {record.get('at') or '-'}  {record.get('note') or ''}")
                return EXIT_OK
            if not (args.terminal and args.by):
                print("REFUSED: triage needs --terminal <handle> and --by <your identity> - an anonymous triage record"
                      " is not proof of anything")
                return EXIT_REFUSED
            record = triage(bench, args.terminal, by=args.by, note=args.note, run=args.run)
            print(f"triaged {record['handle']} task {record['task']} as {record['state']} by {record['by']};"
                  f" the reaper closes it on a sweep that finds this exact tab idle, with no draft"
                  f" (reap --apply --idle)")
            return EXIT_OK
        if args.command == "reap":
            rows = reap(bench, run=args.run, apply=args.apply, idle=getattr(args, "idle", False))
            settled = _print_reap(rows, args.apply, handles_route(Path(bench.guardian.runtime)))
            if args.apply:  # EVERY apply-reap sweeps, zero rows too: a copy outlives the tab that made it
                pass  # clean copies are reaped by tools/disk_guard.py
            print(f"{settled} settled of {len(rows)} agent tab(s)" + ("" if args.apply or not settled else " - run with --apply to close them"), flush=True)
            return EXIT_OK
        rows = inventory(bench)
        tasks = None
        try:
            tasks = run_tasks(bench, resolve_run(None))
        except Refused as exc:
            if "no Orca Run bound" not in str(exc):
                raise
        verdict = machine_verdict(bench, rows, tasks)
        machine = bench.guardian._machine
        limits = bench.config.limits
        print(f"limits: max_workers={limits.max_workers or 'off'} min_free_ram_gb={limits.min_free_ram_gb or 'off'} "
              f"max_load={limits.max_load or 'off'}")
        print(f"machine: free RAM {machine.free_ram_gb if machine else '-'} GB, CPU {machine.cpu_percent if machine else '-'}%, "
              f"live workers {len(worker_rows(bench, rows, tasks))}")
        for note in verdict.notes:
            print(f"note: {note}")
        print("BUSY - " + verdict.text() if verdict.busy else "ok - new Workers may be launched")
        return EXIT_REFUSED if verdict.busy else EXIT_OK
    except Refused as exc:
        print(f"REFUSED: {exc}")
        return EXIT_REFUSED
    except guardian.orca_cli.OrcaCliError as exc:
        print(f"ORCA ERROR: {exc}")
        return EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
