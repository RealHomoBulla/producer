r"""One long-lived process that keeps an autonomous Producer awake and honest, for ANY project
and ANY agent CLI: it is configured from ``producer.toml`` (``[guardian]``, ``[[roster]]``,
``[[producer_routes]]``), it speaks only to Orca through :func:`_run_orca`, and it is
stdlib-only (Windows + Linux).

python tools/guardian.py autonomy on  --objective "build the site, work all night"
python tools/guardian.py start          # detached supervise loop, single instance
python tools/guardian.py status         # alive? pid, last tick, route, sleeping seats, incidents
python tools/guardian.py routes         # Producer routes + probe status
python tools/guardian.py route --primary <route>
python tools/guardian.py stop

Safety model (why it can run a night unattended):

The tool is deliberately project-agnostic — the source project's 24k-line Guardian was NOT
ported; this is a new, small tool with the same job."""
from __future__ import annotations

import argparse
import csv
import errno
import hashlib
import io
import json
import math
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - only on an older interpreter
    tomllib = None  # type: ignore[assignment]

try:  # tzdata may be missing on Windows; the parser then falls back to local time.
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

import disk_guard
import hooks  # the turn stamps the prompt and stop hooks write
import scratch_allocator
import safe_kill
import tmp_sweep
import orca_cli
import paths
import lead as _lead
import lead_batch
import state_io

# ---------------------------------------------------------------- markers and constants


def _is_windows() -> bool:
    return os.name == "nt"


def _default_tmp_watch_dir() -> str:
    return tempfile.gettempdir() if _is_windows() else "/tmp"


_STATUS_GLYPH = r"(?:[\u2800-\u28ff]{1,2}|[\u00b7\u2022*\u2722-\u273d\u25d0-\u25d3])"
_ESC_INTERRUPT = r"esc(?: to)? interrupt"
_CTRL_C = r"esc[ \t]*/[ \t]*ctrl[+-]?c"
_CTRL_C_INTERRUPT = _CTRL_C + r"[ \t]+to[ \t]+interrupt"
_STATUS_COUNTER = r"[\u00b7\u2022][ \t]*(?:[\u2193\u2191][ \t]*)?[\d.,]+[kKmM]?[ \t]*tokens\b"
_STATUS_WORD = r"\b(?:computing|working|thinking|generating)\b(?=[ \t]*[(\u2026.:])"
_STATUS_PHRASE = r"(?-i:[A-Z][A-Za-z0-9_-]*(?:[ \t]+[A-Za-z0-9_-]+){0,2})"
_STATUS_TERMINATOR = r"(?:[ \t]*\u2026|[ \t]*\.\.\.)"
_STATUS_PAD = r"[0-9smhdHMS.,:/+%()\u00b7\u2022\u2193\u2191 \t-]{0,60}"
_STATUS_PAD_WITH_DIGIT = r"[0-9smhdHMS.,:/+%()\u00b7\u2022\u2193\u2191 \t-]{0,60}\d[0-9smhdHMS.,:/+%()\u00b7\u2022\u2193\u2191 \t-]{0,60}"  # a digit somewhere in the pad


def _status_row(after_glyph: str, row_start: str) -> str:
    """The busy shapes of ONE screen row: a status glyph with its own status group, or a marker that opens the row."""
    return (rf"^[ \t]*(?:{_STATUS_GLYPH}[ \t]*(?:{_STATUS_PHRASE}(?:{_STATUS_TERMINATOR}[ \t]*{_STATUS_PAD}"
            rf"|[ \t]*\([ \t]*{_STATUS_PAD_WITH_DIGIT}){after_glyph}|{after_glyph})|{row_start})")


_BUSY_MARKER = rf"(?:{_ESC_INTERRUPT}|\bworking\b[ \t]*[(\u2026.])"
BUSY_RE = re.compile(_status_row(_BUSY_MARKER, _BUSY_MARKER), re.I | re.M)
STEER_RE = re.compile(r"enter to steer", re.I)
BACKGROUND_WORK_RE = re.compile(r"waiting for \d+ background (?:agent|task|shell)|\u2193 to manage|\b\d+ background (?:agents?|tasks?|shells?)\b", re.I)
ORDER_SECONDS = 24 * 3600.0        # the order check runs once a day ...
ORDER_TIMEOUT = 600.0              # ... and is ended when it hangs
TURN_CLOSE_CAP = 20 * 60.0         # an open turn (prompt hook without a Stop) holds a rotated tab open at most this long
BACKGROUND_CLOSE_CAP = 3 * 3600.0  # an old seat's background work may hold its tab open at most this long after rotation
SHELL_CLOSE_CAP = 15 * 60.0
BACKGROUND_AGENT_RE = re.compile(r"\b\d+ (?:background |local |running )?(?:agents?|tasks?)\b", re.I)
BACKGROUND_SHELL_RE = re.compile(r"\b\d+ (?:background )?shells?\b", re.I)


def _background_work(screen: str) -> bool:
    """True when the bottom of a pane says background work of that session is still running."""
    return bool(BACKGROUND_WORK_RE.search(_tail(screen, 12)))


def _only_shells(screen: str) -> bool:
    """The background work named on this screen is shells and nothing else."""
    tail = _tail(screen, 12)
    return bool(BACKGROUND_SHELL_RE.search(tail)) and not BACKGROUND_AGENT_RE.search(tail)


PASTED_MARKERS = ("[pasted content", "[pasted text", "[pasted")
CONNECTION_LOST_RE = re.compile(r"connection lost|connection error|reconnecting", re.I)
MODEL_SWITCH_RE = re.compile(r"select a model|switch model|model selector|choose a model", re.I)
MODEL_KEEP_RE = re.compile(r"keep|existing|current|stay|don.t|do not|not now|skip|\bno\b", re.I)
OPTION_RE = re.compile(r"^\W*(\d)[.)]\s+(.+)$", re.M)
FINISHED_RE = re.compile(r"delivery-fallback:|session ended|task complete", re.I)
WORKING_RE = re.compile(
    _status_row(rf"(?:{_STATUS_COUNTER}|{_ESC_INTERRUPT}|{_CTRL_C}|{_STATUS_WORD})",
                rf"(?:{_ESC_INTERRUPT}|{_CTRL_C_INTERRUPT}|{_STATUS_WORD})"), re.I | re.M)
LIMIT_RE = re.compile(r"usage limit|limit reached|limit resets|\b\d+-hour limit\b|"
                      r"weekly limit(?!:\s*\d+% left|\s+left\b)|"
                      r"continuing automatically|(?<!% left · )resets\s+(?:at\s+)?\d{1,2}[:.]?\d{0,2}\s*(?:am|pm)", re.I)
QUOTA_LEFT_RE = re.compile(r"\d{1,3}\s*%\s*(?:of\s+your\s+weekly\s+limit\s+)?left\b|weekly limit[^\n]*?\bleft\b", re.I)
LIMIT_HIT_RE = re.compile(r"\bhit\b|limit reached|try again|used up|exhausted|no limit left", re.I)
_QUOTA_PERCENT_RE = re.compile(r"(\d{1,3})\s*%", re.I)


def limit_sleep_text(text: str) -> str:
    r"""The screen with every forward-looking quota WARNING blanked, so LIMIT_RE judges only a real limit sleep."""
    kept = []
    for line in (text or "").splitlines():
        if QUOTA_LEFT_RE.search(line) and not LIMIT_HIT_RE.search(line):
            percents = [int(m.group(1)) for m in _QUOTA_PERCENT_RE.finditer(line)]
            if not percents or all(p > 0 for p in percents):
                line = ""
        kept.append(line)
    return "\n".join(kept)


SPENT_QUOTA_RE = re.compile(r"\b0\s*%\s*(?:of\s+your\s+[a-z0-9-]+\s+limit\s+)?left\b", re.I)


def limit_reads_sleep(text: str) -> bool:
    r"""True when the screen names a limit SLEEP — the gate `screen_is_idle` reads, warnings already discounted."""
    if SPENT_QUOTA_RE.search(text or ""):
        return True
    return bool(LIMIT_RE.search(limit_sleep_text(text)))
HASH_STRIP_RE = re.compile(r"[0-9\u2800-\u28ff\u25d0-\u25d3\u2722-\u2733\u00b7*|/\\-]+")
ROTATE_TEXT = ("ROTATE NOW: in the main Producer conversation, commit work/agents/state/HANDOVER.md and run "
               "python tools/producer.py checkpoint in the bound project, then end your turn. "
               "A side conversation must return control to the main Producer and preserve its unsaved state.")
WAKE_TEXT = "continue — the limit reset; re-read HANDOVER and resume"
WORKER_WAKE_TEXT = "continue — the limit reset; re-read your brief and resume"
LEAD_WAKE_TEXT = ("GUARDIAN LEAD {lane}: continue — the limit reset; re-read work/agents/state/leads/{lane}.md "
                  "and your inbox (python3 tools/lead.py inbox), then resume")
LEAD_NUDGE_SECONDS = 180.0        # delivery wake: once per window while rows are still unread
LEAD_IDLE_SECONDS = 600.0         # idle nudge: lead screen unchanged this long with an empty lane
LEAD_ROTATE_ASK_SECONDS = 900.0   # rotation: re-ask spacing
LEAD_ROTATE_MAX_ASKS = 3          # rotation: asks before the incident lead-rotate-ignored
LEAD_SWITCH_IDLE_SECONDS = 1200.0
KICKOFF_NOTE = (
    "work/БРИФ.md is empty — this is a first run: do the kickoff in work/agents/orca/FIRST_RUN.md first "
    "(START_PROMPT points there; §0a connect the owner's accounts, then §0 the brief interview) before any other work."
)
ACTION_KEEP = 50
INCIDENT_KEEP = 10
RETIRED_KEEP = 20
BOOTSTRAP_WAIT_MS = 60_000
ORCA_TIMEOUT = 45
MIN_INTERVAL = 5.0
MAX_RESET_AHEAD = 8 * 86400.0  # a reset further away than this is not a reset time
STATE_FILE = "guardian-state.json"
ROUTE_ENABLE_FILE = "guardian-route-enables.json"
RC_COMMAND = "/remote-control"
RC_STATUS_MARK = "/rc"             # Claude Code's status bar ends with this while Remote Control is on
RC_SETTLE_SECONDS = 10.0           # launch path: wait this long for the status bar to show it before the brief is typed
RC_VERIFY_SECONDS = 120.0          # typed but never confirmed this long -> tell the owner, do not type again
BUSY_NUDGE = "Machine busy ({reasons}) — close finished tabs, do not open new."
WORKER_QUEUE = "work/agents/registers/WORKER_QUEUE.jsonl"


def worker_queue_path(project: Path | None = None) -> Path:
    r"""The switch is `paths.active_space()`; with it unset this is `project / WORKER_QUEUE`, exactly as before."""
    root = paths.space_root()
    if root is not None:
        return root / "WORKER_QUEUE.jsonl"
    return (project or paths.PROJECT) / WORKER_QUEUE
REAP_SECONDS = 60.0         # how often the reaper is spawned (worker.py owns the safety checks)
GHOST_SEAT_MIN_AGE = 1800.0  # a session opened less than 30 min ago is left alone: the owner may be reading it
GHOST_SEAT_CLOSE_MAX = 10
CHILD_WT_REAP_SECONDS = 300.0
GIT_INDEX_LOCK_STALE_SECONDS = 120.0
CHILD_WT_ROOT = str(Path("~/orca/workspaces").expanduser() / Path(__file__).resolve().parent.parent.name)
ORCA_WT_PRUNE_SECONDS = 600.0
SCRATCH_EXPORT_SECONDS = 15.0
MERGED_BRANCH_SECONDS = 3600.0
QUOTE_IGNORE_LIMIT_TICKS = 6  # identical idle quote-ignores in a row (~30 s) = a real limit, reset unreadable
REFILL_SECONDS = 60.0       # how often a short seat may be refilled from the queue
QUEUE_LAUNCH_TRIES = 2      # a queue line whose launch FAILED goes back to pending this often, then stays failed
LAUNCH_WAIT_SECONDS = 600.0  # a spawned launch stands in line for the admission lock; must stay below STALE_LAUNCH_SECONDS
STALE_LAUNCH_SECONDS = 900.0
QUEUE_STALE_TRIES = 4       # ... and only after this many silent attempts does the line stay failed
LAUNCH_LOG = "guardian-launches.log"
LAUNCH_REFUSED_RE = re.compile(r"REFUSED:\s*([^\n]+)")
LIVE_WORKER_REFUSAL_RE = re.compile(r"refused: task (\S+) already has a live Worker tab \((term_[^\s()]+)\)")
LAUNCH_TASK_DONE_RE = re.compile(r"^refused: task \S+ is already done")
LAUNCH_LIVE_TAB_RE = re.compile(r"already has a live Worker tab \((term_[0-9a-f-]+)\)")
LAUNCH_LOAD_REFUSED_RE = re.compile(r"^refused: (?:cpu [\d.]+ %|Machine busy\b)")
LAUNCH_PRODUCT_KEY_RE = re.compile(r"^refused: seat uses a product key")
REFUSAL_LOG_SECONDS = 300.0
REFUSAL_WAIT = "admission refused at "
METRICS_SECONDS = 300.0

AGENT_TMP_DIR = "~/.cache/producer-suite/tmp"
TMP_WATCH_DIR = _default_tmp_watch_dir()
TMP_HIGH_PCT = 70.0          # incident when /tmp is this full (of the lower of tmpfs size and user quota)
TMP_RECOVER_PCT = 60.0       # the recovery line fires below this
TMP_ENTRIES = 5              # biggest top-level entries named in the incident
TMP_DU_TIMEOUT = 20.0        # `du -sk` over the top-level entries may not hold the tick longer
TMP_QUOTA_TIMEOUT = 10.0

WATCH_START_GRACE = 120.0
WATCH_INCIDENT_EVERY = 1800.0

POOL_HOLD_NUDGE_SECONDS = 3600.0  # idle-nudge window while every Worker sleeps on a pool limit
DEFAULTS = {
    "interval_seconds": 60.0,
    "idle_nudge_minutes": 10.0,
    "worker_idle_minutes": 15.0,
    "seat_max_hours": 3.0,
    "rotate_on_clock": False,
    "producer_title": "Producer",
    "producer_command": "",
    "bootstrap_prompt": "",
    "recover_minutes": 30.0,
    "probe_ttl_seconds": 300.0,
    "probe_timeout_seconds": 30.0,
    "limit_confirm_ticks": 2,
    "absent_confirm_ticks": 2,
    "rotate_ask_minutes": 15.0,
    "rotate_max_asks": 3,
    "rotate_busy_grace_minutes": 10.0,
    "mailbox_lag_minutes": 3.0,
    "busy_stuck_minutes": 30.0,
    "startup_grace_seconds": 120.0,
    "bootstrap_receipt_seconds": 45.0,
    "bootstrap_max_attempts": 3,
    "log_max_bytes": 1_000_000,
    "wake_delay_seconds": 120.0,
    "sleep_retry_minutes": 30.0,
    "wake_grace_seconds": 120.0,
}

# A small default so a Worker tab's limit message is recognised even when no route names it.
GENERIC_LIMIT_PATTERNS = (
    r"usage limit", r"\d-hour limit", r"weekly limit", r"rate limit", r"out of credits",
    r"try again (at|in)", r"limit (reached|hit)",
    # The free tiers and the promotional keys say it differently; a seat that shows one of these is DEAD until
    # the reset, and the Guardian must stop counting it live and stop letting the Producer type into it.
    r"free messages", r"used today", r"credit balance", r"weekly usage limit",
    r"key limit exceeded", r"key_limit",
)
NO_RESET_RE = re.compile(r"does not reset|resets_at[\"']?\s*:\s*null|key_limit", re.I)
_PERCENT_LEFT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*(?:left|remaining)", re.I)


# ---------------------------------------------------------------- tiny helpers
def runtime_dir() -> Path:
    """The runtime directory; ``GUARDIAN_RUNTIME`` overrides it (used by tests and the smoke)."""
    override = os.environ.get("GUARDIAN_RUNTIME")
    return Path(override) if override else paths.RUNTIME


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat(timespec="seconds")


DISK_INCIDENTS = "diskIncidents"


def incident_rows(state: dict, limit: int | None = None) -> list[dict]:
    rows: list[dict] = []
    for name in ("incidents", DISK_INCIDENTS):
        value = state.get(name) if isinstance(state, dict) else None
        if isinstance(value, list):
            rows.extend(row for row in value if isinstance(row, dict))
    rows.sort(key=lambda row: str(row.get("at") or ""))
    return rows[-limit:] if limit else rows


def _epoch(value) -> float:
    """Parse a state timestamp back to an epoch; 0.0 when it is missing or not a timestamp."""
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _safe_name(value: str) -> str:
    """A queue line id as a file-name fragment (ids come from a Producer-edited file: never trusted as a path)."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(value))[:80] or "line"


def _whoami() -> str:
    return os.environ.get("USER") or os.environ.get("USERNAME") or "owner"


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def _norm_path(value: object) -> str:
    text = str(value or "").replace("\\", "/").rstrip("/")
    return text.casefold() if os.name == "nt" else text


PRACTICE_ROLES = ("testing", "design", "ux", "content", "engineering", "operations", "teaching")


def lead_role_page(project: Path, seat: str) -> str:
    if not seat.startswith("lead-"):
        return ""
    role = seat.removeprefix("lead-").strip()
    if not role or not re.fullmatch(r"[a-z][a-z0-9_-]*", role):
        return ""
    page = f"work/agents/orca/roles/{role.upper().replace('-', '_')}_LEAD.md"
    return page if (Path(project) / page).is_file() else ""


def _practice_prompt(project: Path, item: dict, seat: str, lane: str) -> str:
    lead_role = seat.removeprefix("lead-") if seat.startswith("lead-") else ""
    tester = seat in ("opus-tester", "fable-tester")
    role = item.get("practice_role") or lead_role or ("testing" if tester else lane)
    roles = Path("work/agents/orca/roles")
    index = roles / "ROLE_DISPATCH.md"
    if role not in PRACTICE_ROLES:
        generic = (f"Choose the practice matching the brief in {index}. Return the check and observed result."
                   if (project / index).is_file() else "")
        page = lead_role_page(project, seat) if generic else ""
        return generic + (f" Follow {page}." if page else "")
    card = project / roles / "practices" / (role + ".md")
    try:
        instructions = card.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        instructions = ""
    if instructions:
        prompt = f"Practice role ({role}): {instructions}"
    else:
        prompt = (f"Practice role ({role}): instructions missing or unreadable at {card.relative_to(project)}. "
                  "Record the gap, use the brief's acceptance check and ask the Producer if it is unspecified.")
    if lead_role or tester:
        prompt += f" Read {roles}/ROLE_DISPATCH.md and put the selected practice, check and proof in each helper brief."
    if tester or lead_role == "testing":
        page = "TESTER.md" if tester else "TESTING_LEAD.md"
        prompt += f" Follow {roles}/{page}."
    elif lead_role:
        page = lead_role_page(project, seat)
        if page:
            prompt += f" Follow {page}."
    return prompt


def _row_paths(row: dict, field: str) -> list[str]:
    """Normalised, de-duplicated paths of one row field (a string or a list). Never globs: exact paths."""
    value = row.get(field, [])
    values = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    # Resolve dot segments as well as slash spelling; zones are exact paths, never globs.
    return list(dict.fromkeys(_norm_path(os.path.normpath(v.replace("\\", "/")))
                              for v in values if isinstance(v, str) and v.strip()))


def _queue_zones(row: dict) -> list[str]:
    return _row_paths(row, "zone")


_BRANCH_PRODUCTS: dict[tuple[str, str], tuple[bool, float]] = {}
BRANCH_PRODUCT_RECHECK = 300.0


def _on_a_branch(root: "Path", product: str) -> bool:
    key, now = (str(root), product), time.monotonic()
    known = _BRANCH_PRODUCTS.get(key)
    if known and (known[0] or now - known[1] < BRANCH_PRODUCT_RECHECK):
        return known[0]
    try:
        out = subprocess.run(["git", "-C", str(root), "log", "--branches", "-1", "--format=%h", "--diff-filter=AM", "--", product],
                             capture_output=True, text=True, timeout=20, check=False)
        found = out.returncode == 0 and bool(out.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False  # unknown is not delivered, and it is asked again on the next pass
    _BRANCH_PRODUCTS[key] = (found, now)
    return found


def _queue_block_reason(item: dict, items: list[dict], state: dict, root: "Path | None" = None) -> str:
    after = item.get("after")
    if after and (state.get(str(after)) or {}).get("status") != "closed":
        return f"waiting on {after}"
    if after and root is not None:
        before = next((row for row in items if str(row.get("id")) == str(after)), {})
        for product in _row_paths(before, "product"):
            if not (Path(root) / product).exists() and not _on_a_branch(Path(root), product):
                return f"waiting on {after}: its product {product} is missing"
    zones = _queue_zones(item)
    by_id = {str(row["id"]): row for row in items}
    for line_id, rec in state.items():
        if line_id == str(item.get("id")) or rec.get("status") not in ("launching", "launched"):
            continue
        held = _queue_zones(rec if "zone" in rec else by_id.get(line_id, {}))
        for zone in zones:
            if any(zone == other or zone.startswith(other + "/") or other.startswith(zone + "/")
                   for other in held):
                return f"zone busy: {zone}"
    return ""


def lane_key(title: str) -> str:
    return str(title or "").split(":", 1)[0].strip().casefold()


TASK_TITLE_MAX = 80


def task_title_key(title: str) -> str:
    text = " ".join(str(title or "").split())
    units = text.encode("utf-16-le", "surrogatepass")
    if len(units) // 2 > TASK_TITLE_MAX:
        text = units[:2 * (TASK_TITLE_MAX - 3)].decode("utf-16-le", "ignore").rstrip() + "..."
    return text


def _adoptable_task(line: str, title: str, queue_state: dict, in_flight: dict[str, str], live_ids: set[str]) -> str:
    own = str((queue_state.get(line) or {}).get("task") or "")
    if own and own in live_ids:
        return own
    task = in_flight.get(task_title_key(title), "")
    if task and any(str(rec.get("task") or "") == task for other, rec in queue_state.items()
                    if other != line and isinstance(rec, dict)):
        return ""
    return task


def caller_lead(handle: str, ledger: dict, config) -> str:
    seat = str((ledger.get(str(handle or "")) or {}).get("seat") or "") if handle else ""
    if not seat:
        return ""
    return next((lead.name for lead in getattr(config, "leads", []) or [] if lead.seat == seat), "")


def leads_on(runtime, lane: str = "") -> bool:
    r"""A missing file means ON; an unreadable one means OFF (fail closed: the plain Producer path always works)."""
    path = Path(runtime) / "leads.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    if data.get("enabled") is False:
        return False
    lanes = data.get("lanes")
    if lane and isinstance(lanes, dict) and lanes.get(lane) is False:
        return False
    return True


_LANE_FORBIDDEN_ZONES = ("work/agents/registers/", "work/agents/state/", "producer.toml", "tools/")


def queue_add_problem(line: dict, rows: list, queue_state: dict, config, caller_lead: str = "") -> str:
    leads = {lead.name: lead for lead in getattr(config, "leads", []) or []}
    seat, lane = str(line.get("seat") or ""), str(line.get("lead") or "")
    key = lane_key(str(line.get("title") or ""))
    for row in rows:
        if str(row.get("seat") or "") == "retired" or lane_key(str(row.get("title") or "")) != key:
            continue
        status = (queue_state.get(str(row.get("id"))) or {}).get("status")
        if status in ("closed", "failed"):
            continue
        return f"duplicate: row {row.get('id')} with the same name {key!r} is still live; wait for it or close it"
    lead_seats = {lead.seat for lead in leads.values()}
    if caller_lead:
        if seat in lead_seats:
            return f"lead {caller_lead!r} may not queue a lead-seat row ({seat}); only the Producer does"
        if not lane:
            return f"lead {caller_lead!r} must tag its rows with --lead {caller_lead}"
        if lane != caller_lead:
            return f"lead {caller_lead!r} may not add a row for lane {lane!r}"
    if not lane:
        return ""
    if lane not in leads:
        return f"unknown lane {lane!r}; lanes: {', '.join(sorted(leads)) or 'none'}"
    lead = leads[lane]
    if seat == lead.seat and not caller_lead:
        return ""  # Producer queues the lead itself, not a worker in its share.
    if seat not in lead.share:
        return f"seat {seat!r} is not in the share of lane {lane!r} ({', '.join(sorted(lead.share))})"
    zones = _queue_zones(line)
    if not zones:
        return f"a lane row needs --zone (exclusive paths inside {', '.join(lead.zones)})"
    for zone in zones:
        if any(zone == f or zone.startswith(f) for f in _LANE_FORBIDDEN_ZONES) or \
                not any(zone == _norm_path(z).rstrip("/") or zone.startswith(_norm_path(z).rstrip("/") + "/")
                        for z in lead.zones):
            return f"zone {zone} is outside lane {lane!r} ({', '.join(lead.zones)})"
    return ""


_NOT_PENDING_STATUSES = ("launching", "launched", "closed", "failed")


def seat_family(seat: str, seats) -> str:
    name = str(seat or "").strip()
    others = {str(other).strip() for other in seats or () if str(other).strip()}
    tokens = name.split("-")
    for take in range(len(tokens) - 1, 1, -1):
        prefix = "-".join(tokens[:take])
        if any(other == prefix or other.startswith(prefix + "-") for other in others):
            return prefix
    return name


def _paths_overlap(one: str, other: str) -> bool:
    """Two zones/products overlap when they are equal or one contains the other (a directory covers its files)."""
    return bool(one) and bool(other) and (
        one == other or one.startswith(other + "/") or other.startswith(one + "/"))


def _brief_stem(brief: object) -> str:
    name = str(brief or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    stem, dot, _ext = name.rpartition(".")
    return (stem if dot else name).strip().casefold()


QUEUE_DUP_WARNING_IDS = 5


def queue_duplicate_warning(line: dict, rows: list, queue_state: dict, seats) -> str:
    family = seat_family(str(line.get("seat") or ""), seats)
    mine_id = str(line.get("id") or "")
    mine = {"zone": _row_paths(line, "zone"), "product": _row_paths(line, "product")}
    stem = _brief_stem(line.get("brief"))
    hits: list[tuple[str, str]] = []
    for row in rows:
        row_id = str(row.get("id") or "")
        if not row_id or row_id == mine_id or str(row.get("seat") or "") == "retired":
            continue
        if (queue_state.get(row_id) or {}).get("status") in _NOT_PENDING_STATUSES:
            continue
        if seat_family(str(row.get("seat") or ""), seats) != family:
            continue
        reasons: list[str] = []
        if stem and _brief_stem(row.get("brief")) == stem:
            reasons.append(f"brief {stem}")
        for field, mine_paths in mine.items():
            if any(_paths_overlap(path, other) for path in mine_paths for other in _row_paths(row, field)):
                reasons.append(field)
        if reasons:
            hits.append((row_id, ", ".join(dict.fromkeys(reasons))))
    if not hits:
        return ""
    # A long register can carry dozens of rows with one brief stem, so the line names the first few and counts the
    # rest: a warning nobody can read is not a warning.
    named = "; ".join(f"{row_id} ({why})" for row_id, why in hits[:QUEUE_DUP_WARNING_IDS])
    if len(hits) > QUEUE_DUP_WARNING_IDS:
        named += f"; +{len(hits) - QUEUE_DUP_WARNING_IDS} more"
    return (f"WARNING: seat {line.get('seat')} is in family {family!r} with pending row(s) {named} covering the same "
            f"work; the row was added anyway — pass --strict to refuse it.")


_WINDOWS_PROCESS_TABLE_PS = r"""
$ErrorActionPreference = 'Stop'
$rows = @(Get-CimInstance Win32_Process | Where-Object {
    $_.Name -like 'python*.exe' -or $_.Name -like '*chrome*.exe' -or
    $_.Name -like '*chromium*.exe' -or $_.Name -like '*headless*.exe'
} | ForEach-Object {
    $created = ''
    if ($_.CreationDate) { $created = $_.CreationDate.ToUniversalTime().ToString('o') }
    [pscustomobject]@{
        pid = [int]$_.ProcessId
        name = $_.Name
        cmd = $_.CommandLine
        started = $created
    }
})
ConvertTo-Json -InputObject $rows -Compress -Depth 3
"""


def _windows_process_table(*, runner: Callable[..., object] | None = None) -> list[dict]:
    """Return Windows process rows from CIM, falling back to tasklist's name/PID inventory.

    CIM includes command lines and creation times. `tasklist` does not, so its fallback rows deliberately leave
    those fields empty; consumers requiring identity or age will not guess from an image name alone.
    """
    run = runner or subprocess.run
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if _is_windows() else 0
    try:
        done = run(
            ["powershell", "-NoProfile", "-Command", _WINDOWS_PROCESS_TABLE_PS],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            creationflags=flags,
        )
        if getattr(done, "returncode", 1) == 0:
            payload = json.loads(getattr(done, "stdout", "") or "[]")
            items = payload if isinstance(payload, list) else [payload] if isinstance(payload, dict) else []
            rows = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                try:
                    pid = int(item.get("pid", item.get("ProcessId", 0)))
                except (TypeError, ValueError):
                    continue
                if pid <= 0:
                    continue
                rows.append({
                    "pid": pid,
                    "name": str(item.get("name", item.get("Name", "")) or ""),
                    "cmd": str(item.get("cmd", item.get("CommandLine", "")) or ""),
                    "started": item.get("started", item.get("CreationDate")),
                })
            return rows
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        pass

    try:
        done = run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                   encoding="utf-8", errors="replace", timeout=10, creationflags=flags)
        if getattr(done, "returncode", 1) != 0:
            return []
        rows = []
        for fields in csv.reader(io.StringIO(getattr(done, "stdout", "") or "")):
            if len(fields) < 2:
                continue
            try:
                pid = int(fields[1].replace(",", "").strip())
            except (TypeError, ValueError):
                continue
            if pid > 0:
                rows.append({"pid": pid, "name": fields[0], "cmd": "", "started": None})
        return rows
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        return []








def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        # os.kill(pid, 0) is not a liveness probe on Windows; OpenProcess is.
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        safe_kill.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _run_orca(*args: str, timeout: int = ORCA_TIMEOUT, allow_error: bool = False) -> dict:
    """The ONE Orca seam: list args, no shell, timeout, parsed JSON.

    Appends ``--json`` (the CLI's machine mode). A failure is raised unless ``allow_error``,
    in which case an empty dict is returned so a flaky read never kills the tick.
    """
    argv = list(args)
    if "--json" not in argv:
        argv.append("--json")
    try:
        return orca_cli.run_json(*argv, timeout=timeout)
    except orca_cli.OrcaCliError:
        if allow_error:
            return {}
        raise


def _unwrap(payload: object) -> dict:
    if not isinstance(payload, dict):
        return {}
    result = payload.get("result")
    return result if isinstance(result, dict) else payload


def _terminals(payload: object) -> list[dict] | None:
    """The terminal rows, or ``None`` when the payload is not a readable inventory."""
    unwrapped = _unwrap(payload)
    rows = unwrapped.get("terminals")
    if not isinstance(rows, list) and isinstance(payload, dict):
        rows = payload.get("terminals")
    if not isinstance(rows, list):
        return None
    return [row for row in rows if isinstance(row, dict)]


def _child_worktree_queue_match(name: str, rows: list[dict]) -> dict | None:
    """Require an unambiguous queue-id slug match; guesses never authorize deletion."""
    slug = re.sub(r"^gen\d+-", "", name).casefold().strip("-_")
    candidates = []
    for row in rows:
        identity = re.sub(r"^\d{8}-(gen\d+-)?", "", str(row.get("id") or "")).casefold().strip("-_")
        values = [identity, str(row.get("title") or "").casefold(),
                  Path(str(row.get("product") or "")).stem.casefold()]
        slugs = [re.sub(r"[^a-z0-9]+", "-", value).strip("-") for value in values if value]
        if any(slug == value or slug.startswith(value + "-") or value.startswith(slug + "-")
               for value in slugs if value):
            candidates.append(row)
    return candidates[0] if len(candidates) == 1 else None


def _process_cwd_inside(path: Path) -> bool:
    """Fail closed if process cwd inspection is unavailable; includes the Guardian process itself."""
    proc = Path("/proc")
    if not proc.is_dir():
        return True
    target = str(path.resolve())
    try:
        entries = list(proc.iterdir())
    except OSError:
        return True
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            cwd = str((entry / "cwd").resolve())
        except FileNotFoundError:
            continue
        except OSError:
            return True
        if cwd == target or cwd.startswith(target + os.sep):
            return True
    return False


def _argv_path_inside(argv: list[str], cwd: str, inside) -> str:
    """The first argv path of a git process that resolves into the repo ('' = none).

    Every token (and the value of ``--opt=value``) is a candidate path: a relative one is joined to the PROCESS's own
    cwd (``/proc/<pid>/cwd``, never ours), ``-C <dir>`` moves that base for the tokens after it, and the result is
    ``realpath``ed, so a ``/home`` vs ``/var/home`` spelling or a symlink cannot hide the repo. The comparison is by
    path components (``inside``), so ``<repo>-old`` is not ``<repo>``. A token that is not a path (a message, a pathspec
    elsewhere) resolves outside the repo and does not count.
    """
    base = cwd
    skip_next_as_base = False
    for token in argv[1:]:  # argv[0] is the git executable
        if not token:
            continue
        candidate = token
        if skip_next_as_base:
            skip_next_as_base = False
            base = os.path.realpath(os.path.join(base, token))
        elif token == "-C":
            skip_next_as_base = True
            continue
        elif token.startswith("-"):
            _, eq, candidate = token.partition("=")
            if not eq or not candidate:
                continue
        full = os.path.realpath(os.path.join(base, candidate))
        if inside(full):
            return full
    return ""


def _live_git_in_repo(repo: Path, proc_root: Path | None = None) -> str:
    r"""Why a git process may still own ``repo``'s locks ('' = none). Fails closed on unreadable evidence.

    A process counts when its executable or comm is ``git`` (or a ``git-*`` helper) AND its cwd is inside the repo,
    OR its GIT_DIR / GIT_WORK_TREE / GIT_INDEX_FILE points inside it, OR a path on its command line (``git -C``,
    ``--git-dir=``; relative to ITS cwd, symlinks resolved, compared by path components) is inside it."""
    proc = proc_root if proc_root is not None else Path("/proc")
    if not proc.is_dir():
        return "no /proc"
    try:
        target = str(repo.resolve())
        entries = list(proc.iterdir())
    except OSError as exc:
        return f"cannot list processes: {type(exc).__name__}"

    def inside(text: str) -> bool:
        return text == target or text.startswith(target + os.sep)

    for entry in entries:
        if not entry.name.isdigit():
            continue
        names: set[str] = set()
        try:
            names.add((entry / "comm").read_text(encoding="utf-8", errors="replace").strip())
        except OSError:
            pass
        try:
            names.add(Path(os.readlink(entry / "exe")).name)
        except OSError:
            pass
        if not any(name == "git" or name.startswith("git-") for name in names):
            continue
        pid = entry.name
        try:
            cwd = os.readlink(entry / "cwd")
        except FileNotFoundError:
            continue  # exited while we looked
        except OSError:
            return f"git pid {pid}: cwd unreadable"
        if inside(cwd):
            return f"git pid {pid} cwd {cwd}"
        try:
            env = (entry / "environ").read_bytes().split(b"\0")
        except FileNotFoundError:
            continue
        except OSError:
            return f"git pid {pid}: environ unreadable"
        for item in env:
            key, _, value = item.decode("utf-8", "replace").partition("=")
            if key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE") and value:
                full = value if os.path.isabs(value) else os.path.join(cwd, value)
                if inside(os.path.realpath(full)):
                    return f"git pid {pid} {key}={value}"
        try:
            argv = (entry / "cmdline").read_bytes().decode("utf-8", "replace").split("\0")
        except OSError:
            continue
        named = _argv_path_inside(argv, cwd, inside)
        if named:
            return f"git pid {pid} names the repo on its command line ({named})"
    return ""


def reap_stale_index_lock(repo: Path, now: float, *, min_age: float = GIT_INDEX_LOCK_STALE_SECONDS,
                          proc_root: Path | None = None) -> dict | None:
    r"""Remove ``<repo>/.git/index.lock`` only when it is older than ``min_age`` and no git process is alive in the repo."""
    import stat as _stat
    lock = repo / ".git" / "index.lock"
    try:
        st = lock.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return {"status": "kept", "reason": f"stat failed: {type(exc).__name__}", "path": str(lock), "ageSeconds": 0.0}
    age = now - st.st_mtime
    row = {"path": str(lock), "ageSeconds": round(age, 1), "sizeBytes": st.st_size}
    if not _stat.S_ISREG(st.st_mode):
        return {**row, "status": "kept", "reason": "not a regular file"}
    if age < min_age:
        return {**row, "status": "kept", "reason": f"fresh ({age:.0f}s < {min_age:.0f}s)"}
    alive = _live_git_in_repo(repo, proc_root)
    if alive:
        return {**row, "status": "kept", "reason": f"git alive: {alive}"}
    try:  # the lock must be the same file we judged: a new commit may have taken it meanwhile
        again = lock.lstat()
        if (again.st_ino, again.st_mtime_ns) != (st.st_ino, st.st_mtime_ns):
            return {**row, "status": "kept", "reason": "lock changed while checking"}
        lock.unlink()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return {**row, "status": "kept", "reason": f"unlink failed: {type(exc).__name__}"}
    return {**row, "status": "reaped"}


def _screen_parts(payload: object) -> tuple[str, str]:
    """(rendered tail text, composer draft) from a ``terminal read`` payload."""
    unwrapped = _unwrap(payload)
    terminal = unwrapped.get("terminal")
    if not isinstance(terminal, dict) and isinstance(payload, dict):
        terminal = payload.get("terminal")
    if not isinstance(terminal, dict):
        return "", ""
    tail = terminal.get("tail")
    lines = [str(line) for line in tail] if isinstance(tail, list) else []
    draft = terminal.get("draft")
    return "\n".join(lines), draft if isinstance(draft, str) else ""


def _find_key(value: object, key: str) -> str | None:
    if isinstance(value, dict):
        direct = value.get(key)
        if isinstance(direct, str) and direct:
            return direct
        for child in value.values():
            found = _find_key(child, key)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _find_key(child, key)
            if found:
                return found
    return None


def _task_id(payload: object) -> str:
    r"""The task id from ``orca orchestration task-create --json``: ``{"result": {"task": {"id": "task_…"}}}``."""
    result = payload.get("result") if isinstance(payload, dict) else None
    if isinstance(result, dict) and isinstance(result.get("taskId"), str) and result["taskId"]:
        return result["taskId"]
    node: object = payload
    for key in ("result", "task"):
        node = node.get(key) if isinstance(node, dict) else None
    value = node.get("id") if isinstance(node, dict) else None
    return str(value or "")


_ORCA_ERROR_CODE_RE = re.compile(r"[\"']code[\"']\s*:\s*[\"']([A-Za-z0-9_.-]+)[\"']")
_ORCA_ERROR_PROSE_RE = re.compile(r"\b[Ee]rror:{1,2}\s*([a-z][a-z0-9]*(?:[_.-][a-z0-9]+)*)\s*:")


def _orca_error_code(exc: BaseException) -> str:
    r"""Orca's own refusal code (`consumer_fenced`, …) from the seam's exception text, or ``""``."""
    text = str(exc)
    match = _ORCA_ERROR_PROSE_RE.search(text) or _ORCA_ERROR_CODE_RE.search(text)
    return match.group(1) if match else ""


def _first_handle(value: object) -> str | None:
    if isinstance(value, dict):
        direct = value.get("handle")
        if isinstance(direct, str) and direct.startswith("term_"):
            return direct
        for child in value.values():
            found = _first_handle(child)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _first_handle(child)
            if found:
                return found
    return None


POPUP_DISMISS_RE = re.compile(r"\besc to dismiss\b", re.IGNORECASE)


def _tail(screen: str, lines: int) -> str:
    rows = [row for row in (screen or "").splitlines() if row.strip()]
    return "\n".join(rows[-lines:])


def _shell_title(title: str) -> bool:
    return bool(re.fullmatch(r"[^\s:@]+@[^\s:]+:[~/].*", str(title or "")))


def _confirmed_shell_prompt(title: str, screen: str) -> bool:
    """A shell prompt is confirmed only when Orca's running title and screen agree."""
    title = str(title or "")
    if not _shell_title(title):
        return False
    return _tail(screen, 1).rstrip() in (title + "$", title + "#")


CODEX_QUEUE_HEADER = "• Queued follow-up inputs"


# Claude Code 2.1.354 paints «✽ Galloping… (12m 57s · ↓ 10.1k
# tokens)» above its composer box and «esc to interrupt» in the footer below it, so BUSY_RE read every working tab as
# not busy. Both signs count only in their own place, never where a reply can quote them: the footer is below the box, and
# the spinner row starts in column 0 (a reply is indented or opens with `●`) with only indented rows between it and the box.
_CLAUDE_SPINNER_RE = re.compile(r"[\u00b7*\u2722-\u273d] [^\W\d_][^\n\u2026]{0,80}\u2026 \((?:\d+[dhms] ?)+(?:\u00b7 .*)?\)")
_BOX_RULE_RE = re.compile(r"^\s*\u2500{3,}")


def _composer_box(rows: list[str]) -> tuple[int, int] | None:
    """(first row, row after the last) of the composer: between the last two rules, else Claude's last `❯` row."""
    rules = [index for index, row in enumerate(rows) if _BOX_RULE_RE.match(row)]
    if len(rules) > 1 and rules[-1] - rules[-2] > 1:
        top, end = rules[-2] + 1, rules[-1]
    else:  # no rules: the prompt row and what follows it, down to the status bar
        prompts = [index for index, row in enumerate(rows) if row.lstrip().startswith("\u276f")]
        if not prompts:
            return None
        top = prompts[-1]
        end = next((index for index in range(top + 1, len(rows)) if "\u23f5\u23f5" in rows[index]
                    or "bypass permissions" in rows[index] or "for shortcuts" in rows[index]), len(rows))
    return (top, end) if rows[top].strip()[:1] in ("\u276f", ">", "!") else None


def _claude_working(screen: str) -> bool:
    """True when a Claude Code screen says, in its footer or on its spinner row, that a turn is running."""
    rows = [row.rstrip() for row in str(screen or "").splitlines()]
    box = _composer_box(rows)
    if box is None:
        return False
    if any("esc to interrupt" in [part.strip() for part in row.split("\u00b7")] for row in rows[box[1]:]):
        return True
    for row in reversed(rows[:box[0]]):
        if row and not row[0].isspace() and not _BOX_RULE_RE.match(row):
            return bool(_CLAUDE_SPINNER_RE.fullmatch(row))
    return False


def _is_busy(screen: str) -> bool:
    if _claude_working(screen):
        return True
    # A wrapped follow-up can push the live spinner out of the last eight rows.
    # Ignore the queue contents themselves, which can quote status lines.
    before, header, after = screen.rpartition("\n" + CODEX_QUEUE_HEADER + "\n")
    if header and "edit last queued message" in after:
        screen = before
    return bool(BUSY_RE.search(_tail(screen, 8)))


PROC_FS_ROOT = Path("/proc")
CLAUDE_PROJECTS_ROOT = Path.home() / ".claude" / "projects"
_RESUMED_ID_RE = re.compile(r"[0-9a-f][0-9a-f-]{7,}", re.I)
_GHOST_OWNER_LINE_RE = re.compile(r"^[>\u203a]\s+\S")
_GHOST_ASSISTANT_MARKS = ("\u25cf", "\u23fa", "\u273b", "\u2736", "\u23bf", "\u23f5")
_GHOST_AUTHORED_PREFIXES = (
    "You are working inside Orca",
    "Please carry out this task from my Orca coordinator",
    "You are the Producer",
    "ROTATE NOW",
    "[Guardian]",
    "Read work/agents/orca/START_PROMPT.md",
    "GUARDIAN LEAD",
    "continue \u2014 the limit reset",
)
_GHOST_NON_PERSON_PREFIXES = _GHOST_AUTHORED_PREFIXES + (
    "<system-reminder>",
    "<task-notification>",
    "<command-name>",
    "<local-command",
    "This session is being continued from a previous conversation",
)


def _proc_start_epoch(pid: int, proc_root: Path | str | None = None) -> float | None:
    """When /proc/<pid> started (epoch seconds), from /proc/<pid>/stat field 22 and /proc/stat btime; None if
    that cannot be read."""
    root = Path(proc_root) if proc_root is not None else Path(PROC_FS_ROOT)
    try:
        stat_text = (root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
        rest = stat_text[stat_text.rfind(")") + 2:].split()
        start_ticks = int(rest[19])  # field 22: starttime; rest[0] is field 3 (state)
        btime = None
        for line in (root / "stat").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("btime "):
                btime = int(line.split()[1])
                break
        if btime is None:
            return None
        hz = float(os.sysconf("SC_CLK_TCK")) if hasattr(os, "sysconf") else 100.0
        return btime + start_ticks / hz
    except (OSError, ValueError, IndexError):
        return None


def _ghost_process(handle: str, proc_root: Path | str | None = None) -> tuple[dict | None, str]:
    """Read /proc only: the `claude` process whose environment carries this terminal's ``ORCA_TERMINAL_HANDLE``.

    Returns ``(info, '')`` with ``info = {'pid', 'session', 'startedAt', ...}`` (``session`` is the id after
    ``--resume``, ``''`` when the process was not resumed) or ``(None, '')`` when no claude process owns the
    handle. Returns ``(None, reason)`` when /proc cannot be read well enough to be certain (kept, log only).
    """
    root = Path(proc_root) if proc_root is not None else Path(PROC_FS_ROOT)
    marker = f"ORCA_TERMINAL_HANDLE={handle}".encode()
    try:
        pids = [name for name in os.listdir(root) if name.isdigit()]
    except OSError as exc:  # noqa: BLE001 - an unreadable process table is not certainty
        return None, f"process table unreadable ({type(exc).__name__})"
    mine: list[dict] = []
    blind = False
    for name in pids:
        pdir = root / name
        try:
            comm = (pdir / "comm").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if comm != "claude":
            continue
        try:
            environ = (pdir / "environ").read_bytes()
        except OSError:
            blind = True
            continue
        if marker not in environ.split(b"\0"):
            continue
        try:
            raw = (pdir / "cmdline").read_bytes()
        except OSError:
            return None, "process cmdline unreadable"
        argv = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        if not argv or os.path.basename(argv[0]) != "claude":
            continue
        session = ""
        for index, arg in enumerate(argv):
            if arg == "--resume" and index + 1 < len(argv):
                cand = argv[index + 1]
            elif arg.startswith("--resume="):
                cand = arg.split("=", 1)[1]
            else:
                continue
            if _RESUMED_ID_RE.fullmatch(cand.strip()):
                session = cand.strip()
                break
        try:
            pid = int(name)
        except ValueError:
            continue
        mine.append({"pid": pid, "session": session, "argv": argv})
    if not mine:
        return None, "process environment unreadable" if blind else ""
    if len(mine) > 1:
        return None, "more than one claude process carries this terminal's handle"
    info = mine[0]
    info["startedAt"] = _proc_start_epoch(info["pid"], root)
    return info, ""


def _ghost_user_text(record: dict) -> str:
    """The prompt text of a transcript ``user`` record; tool results and image-only records give ''."""
    message = record.get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(block.get("text") or "") for block in content
                          if isinstance(block, dict) and block.get("type") == "text")
    return ""


def _ghost_record_epoch(value: object) -> float | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def _ghost_authored(text: str) -> bool:
    """True when the prompt begins with text the Guardian or Orca wrote (a dispatched task, START_PROMPT, ...)."""
    head = str(text or "").lstrip()
    return any(head.startswith(prefix) for prefix in _GHOST_AUTHORED_PREFIXES)


def _ghost_non_person(text: str) -> bool:
    """True when a prompt was written by automation (Guardian/Orca), not typed by a person."""
    head = str(text or "").lstrip()
    return any(head.startswith(prefix) for prefix in _GHOST_NON_PERSON_PREFIXES)


def _ghost_transcript_path(session_id: str, project_posix: str,
                           projects_root: Path | str | None = None) -> Path | None:
    if not _RESUMED_ID_RE.fullmatch(str(session_id or "")):
        return None
    root = Path(projects_root) if projects_root is not None else Path(CLAUDE_PROJECTS_ROOT)
    project = re.sub(r"[^A-Za-z0-9]", "-", str(project_posix or ""))
    return root / project / f"{session_id}.jsonl"


def _ghost_session_verdict(session_id: str, started_at: float | None, project_posix: str,
                           projects_root: Path | str | None = None) -> tuple[bool | None, str]:
    """Is the resumed session provably ours? True only when its transcript begins with a Guardian/Orca prompt
    and no message since the tab (process) opened was typed by a person. False = proven not ours; None = not
    certain (missing/unreadable transcript or unreadable timestamps). Never raises."""
    path = _ghost_transcript_path(session_id, project_posix, projects_root)
    if path is None:
        return None, "session id unreadable"
    if started_at is None:
        return None, "process start time unreadable"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None, "transcript unreadable"
    first_text: str | None = None
    person_since_open = False
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("type") != "user" or record.get("isSidechain"):
            continue
        text = _ghost_user_text(record)
        if not text.strip():
            continue  # tool results are not prompts
        if first_text is None:
            first_text = text
        ts = _ghost_record_epoch(record.get("timestamp"))
        if ts is None:
            return None, "transcript timestamp unreadable"
        if ts >= started_at and not _ghost_non_person(text):
            person_since_open = True
    if first_text is None:
        return None, "transcript has no prompt"
    if not _ghost_authored(first_text):
        return False, "transcript does not begin with a Guardian/Orca prompt"
    if person_since_open:
        return False, "a person wrote in the session since the tab opened"
    return True, ""


def _ghost_composer_text(text: str) -> str | None:
    """Text on Claude's bottom composer line; ``None`` when no composer line is readable (not certain)."""
    lines = [ln.rstrip() for ln in str(text or "").splitlines()]
    for line in reversed(lines):
        stripped = line.lstrip()
        if stripped.startswith("\u276f"):
            return stripped[1:].strip()
    return None


def _ghost_owner_message_last(text: str) -> bool:
    """True when the last message above the composer is the owner's own (a submitted ``>`` line)."""
    lines = [ln.rstrip() for ln in str(text or "").splitlines()]
    composer = len(lines)
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].lstrip().startswith("\u276f"):
            composer = index
            break
    for line in reversed([ln for ln in lines[:composer] if ln.strip()]):
        stripped = line.strip()
        if _GHOST_OWNER_LINE_RE.match(stripped) or stripped.startswith("\u276f "):
            return True
        if stripped.startswith(_GHOST_ASSISTANT_MARKS):
            return False
    return False


def _codex_prompt_free(screen: str, draft: str) -> bool:
    # Orca's PTY screen can omit the draft field. Only a visibly empty
    # composer is safe. A paste in scrollback is not a current draft.
    tail = _tail(screen, 12)
    if draft.strip() or "edit last queued message" in tail or _is_busy(screen):
        return False
    prompts = [line.strip() for line in tail.splitlines() if line.lstrip().startswith("›")]
    return bool(prompts and prompts[-1] == "› Ask Codex to do anything"
                and not _has_pasted(tail.rsplit("›", 1)[-1]))


def _turn_started(receipt: object) -> bool:
    """Only explicit submission stages count, never warning text or 'accepted'."""
    if isinstance(receipt, list):
        return any(_turn_started(item) for item in receipt)
    if not isinstance(receipt, dict):
        return False
    stages = receipt.get("stages")
    return (receipt.get("stage") == "turn_started"
            or (isinstance(stages, list) and "turn_started" in stages)
            or any(_turn_started(item) for item in receipt.values() if isinstance(item, (list, dict))))


IDLE_KEPT_NAME = "reap-idle-kept.json"


def screen_is_idle(text: str) -> bool:
    """True when the screen shows no busy marker, no spinner and no limit sleep (checked on the last 15 non-blank lines)."""
    if not text or _is_busy(text):
        return False
    tail = "\n".join([ln for ln in text.splitlines() if ln.strip()][-15:])
    return not WORKING_RE.search(tail) and not limit_reads_sleep(tail)


def read_idle_kept(runtime) -> set[str]:
    return {str(handle) for handle in _read_json(Path(runtime) / IDLE_KEPT_NAME)}


def write_idle_kept(runtime, handles) -> None:
    _write_json(Path(runtime) / IDLE_KEPT_NAME, {handle: True for handle in sorted(handles)})


def _is_finished(screen: str) -> bool:
    return bool(FINISHED_RE.search(_tail(screen, 6)))


def _has_pasted(screen: str) -> bool:
    low = (screen or "").casefold()
    return any(marker in low for marker in PASTED_MARKERS)


def _alnum(text: str) -> str:
    return re.sub(r"[^0-9a-zа-я]+", "", (text or "").casefold())


def _screen_digest(screen: str) -> str:
    stable = re.sub(r"\s+", " ", HASH_STRIP_RE.sub("", screen or "")).strip()
    return hashlib.sha1(stable.encode("utf-8", "replace")).hexdigest()


# ---------------------------------------------------------------- reset-time parsing
_ANCHOR = r"(?:will\s+)?(?:reset|try\s+again|retry|available\s+again)\w*\s*(?:at|on|in|after|:)?\s*"
_CLOCK = r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?"
_CLOCK24 = r"(\d{1,2}):(\d{2})"
_MONTHS = {
    name: index + 1
    for index, name in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    )
}
_DURATION_PART = re.compile(r"(\d+)\s*(d(?:ays?)?|h(?:ours?|rs?)?|m(?:in(?:ute)?s?)?|s(?:ec(?:ond)?s?)?)\b", re.I)
_REL_RE = re.compile(_ANCHOR + r"((?:\d+\s*[a-z]+[\s,]*(?:and\s+)?)+)", re.I)
_ISO_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?\s*(Z|[+-]\d{2}:?\d{2})?")
_DATE_RE = re.compile(
    r"([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?,?\s*(?:at\s+)?"
    r"(?:" + _CLOCK + r"|" + _CLOCK24 + r")",
    re.I,
)
_TIME_ONLY_RE = re.compile(_ANCHOR + r"(?:" + _CLOCK + r"|" + _CLOCK24 + r")", re.I)
_ZONE_RE = re.compile(r"\(\s*([A-Za-z]+(?:/[A-Za-z_+\-0-9]+)*|UTC|GMT)\s*\)")


def _tzinfo(name: str, now: float):
    """A tzinfo for an IANA name; the machine's local zone when the name is unknown or empty."""
    if name and ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:  # noqa: BLE001 - missing tzdata / bad name -> local time
            pass
    if name.upper() in ("UTC", "GMT", "Z"):
        return timezone.utc
    try:
        return datetime.fromtimestamp(now).astimezone().tzinfo
    except (OSError, OverflowError, ValueError):
        return timezone.utc


def _hm(match: re.Match, offset: int) -> tuple[int, int] | None:
    """Hour/minute from a match whose groups start at ``offset``: [h, m, a/p] or [h, m] (24 h)."""
    groups = match.groups()
    hour, minute, meridiem = groups[offset], groups[offset + 1], groups[offset + 2]
    if hour is not None:
        h, m = int(hour), int(minute or 0)
        if not 1 <= h <= 12 or m > 59:
            return None
        if meridiem.lower() == "p" and h != 12:
            h += 12
        if meridiem.lower() == "a" and h == 12:
            h = 0
        return h, m
    hour, minute = groups[offset + 3], groups[offset + 4]
    if hour is None:
        return None
    h, m = int(hour), int(minute)
    return (h, m) if h < 24 and m < 60 else None


def parse_reset_time(text: str, now: float, tz_name: str = "") -> float | None:
    """See :func:`_parse_reset_time`; a parser must never raise into the tick."""
    try:
        return _parse_reset_time(text, now, tz_name)
    except (OSError, OverflowError, ValueError, KeyError):
        return None


def _parse_reset_time(text: str, now: float, tz_name: str = "") -> float | None:
    r"""The epoch a limit message says the limit resets at, or ``None`` when it says nothing usable.

    Understood (examples):

    Anything else, or a time more than 8 days away, is garbage: the caller retries on a fixed interval."""
    flat = re.sub(r"\s+", " ", text or "")
    if not flat.strip():
        return None
    zone_match = _ZONE_RE.search(flat)
    tz = _tzinfo(zone_match.group(1) if zone_match else tz_name, now)

    result: float | None = None
    relative = _REL_RE.search(flat)
    iso = _ISO_RE.search(flat)
    dated = next(
        (m for m in _DATE_RE.finditer(flat) if m.group(1)[:3].lower() in _MONTHS and _hm(m, 3)), None
    )
    clock = _TIME_ONLY_RE.search(flat)
    total = 0.0
    if relative:
        for amount, unit in _DURATION_PART.findall(relative.group(1)):
            total += int(amount) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit[0].lower()]
    if total > 0:
        result = now + total
    elif iso:
        year, month, day, hour, minute = (int(iso.group(i)) for i in range(1, 6))
        second = int(iso.group(6) or 0)
        zone = iso.group(7)
        try:
            if zone:
                offset = timezone.utc if zone == "Z" else timezone(
                    (1 if zone[0] == "+" else -1)
                    * timedelta(hours=int(zone[1:3]), minutes=int(zone[-2:]))
                )
                result = datetime(year, month, day, hour, minute, second, tzinfo=offset).timestamp()
            else:
                result = datetime(year, month, day, hour, minute, second, tzinfo=tz).timestamp()
        except ValueError:
            result = None
    elif dated:
        h, m = _hm(dated, 3)  # type: ignore[misc]
        local_now = datetime.fromtimestamp(now, tz)
        year = int(dated.group(3)) if dated.group(3) else local_now.year
        try:
            candidate = datetime(year, _MONTHS[dated.group(1)[:3].lower()], int(dated.group(2)), h, m, tzinfo=tz)
            if not dated.group(3) and candidate.timestamp() < now - 3600:
                candidate = candidate.replace(year=year + 1)
            result = candidate.timestamp()
        except ValueError:
            result = None
    elif clock and _hm(clock, 0):
        h, m = _hm(clock, 0)  # type: ignore[misc]
        local_now = datetime.fromtimestamp(now, tz)
        candidate = local_now.replace(hour=h, minute=m, second=0, microsecond=0)
        if candidate.timestamp() <= now:
            candidate += timedelta(days=1)
        result = candidate.timestamp()
    if result is None or result > now + MAX_RESET_AHEAD:
        return None
    return result


RESET_RESTORE_DELAY_SECONDS = 300.0
RESET_PROBE_INTERVAL_SECONDS = 1800.0


@dataclass
class PoolReset:
    """An owner-set roster for one provider pool, restored once at reset + 5 minutes.

    ``counts`` is the desired per-seat roster, not the parked ``count`` values. ``reset_at``
    is epoch UTC; a bad row is dropped rather than arming an accidental launch.
    """

    name: str
    reset_at: float
    counts: dict[str, int]
    usage_route: str = ""


def parse_pool_resets(rows: object, problems: list[str]) -> list[PoolReset]:
    """Parse ``[[pool_resets]]`` rows strictly; report every dropped row."""
    result = []
    for row in rows if isinstance(rows, list) else []:
        try:
            if not isinstance(row, dict):
                raise ValueError("not a table")
            name = str(row.get("name") or "").strip()
            if not name:
                raise ValueError("missing name")
            stamp = _process_started_epoch(row.get("reset_at"))
            if stamp is None or stamp <= 0:
                raise ValueError("reset_at must be an ISO-8601 UTC timestamp")
            raw = row.get("counts")
            if not isinstance(raw, dict) or not raw:
                raise ValueError("counts must be a non-empty seat table")
            counts = {}
            for seat, value in raw.items():
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ValueError(f"invalid count for {seat!r}")
                counts[str(seat)] = value
            result.append(PoolReset(name, stamp, counts, str(row.get("usage_route") or name).strip()))
        except (TypeError, ValueError) as exc:
            problems.append(f"[[pool_resets]] row dropped ({exc}): {str(row)[:120]}")
    return result


def pool_reset_key(policy: PoolReset) -> str:
    r"""Two rows may share a name — an old row kept beside a newly appended one — and a name-keyed record let them
    erase each other's ``probeAt``, so the 30-minute throttle never held. Rows that agree on name, reset time,
    probe route and counts are the same request and still share one slot, so a restore logs once."""
    seats = ",".join(f"{seat}={count}" for seat, count in sorted(policy.counts.items()))
    return f"{policy.name}|{policy.reset_at!r}|{policy.usage_route}|{seats}"


def restore_roster_counts(text: str, counts: dict[str, int]) -> str:
    """Change only named seats' count values, preserving their dated comments and commands.

    Missing seats are an error: a partially applied policy is not an owner roster.
    """
    lines = text.splitlines()
    spans = _blocks(lines, "[[roster]]")
    seen = set()
    for start, end in spans:
        block = lines[start:end]
        name = _block_name(block)
        if name not in counts:
            continue
        for index in range(start, end):
            match = re.match(r"^(\s*count\s*=\s*)(-?\d+)(.*)$", lines[index])
            if match:
                lines[index] = match.group(1) + str(counts[name]) + match.group(3)
                seen.add(name)
                break
        else:
            raise KeyError(f"seat {name!r} has no count line")
    missing = set(counts) - seen
    if missing:
        raise KeyError(f"unknown seats: {', '.join(sorted(missing))}")
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


# ---------------------------------------------------------------- configuration
@dataclass
class Seat:
    """One wanted Worker seat: a title prefix and how many live tabs it should have."""

    name: str
    title_prefix: str
    count: int = 1
    command: str = ""
    keys: bool = False            # source [paths] keys_file into the launched shell (tools/worker.py)
    shell_windows: str = ""       # `--shell` for the tab on Windows only
    vibe_composer: bool = False   # this seat runs Mistral Vibe: read its composer (Orca names no agent for it)


FLEX_WHEN = ("codex-dead", "claude-only", "claude-burned", "key-dead", "both-dead")
FLEX_CLEAR_TEXT = {"codex-dead": "codex back", "claude-only": "not claude-only", "claude-burned": "claude alive",
                   "key-dead": "key alive", "both-dead": "codex or claude back"}
FLEX_ACTIVE_TEXT = {"codex-dead": "codex dead", "claude-only": "claude only", "claude-burned": "claude burned", "both-dead": "codex dead and claude burned"}
FLEX_REFRESH_SECONDS = 600.0
FLEX_STALE_SECONDS = 1800.0
FLEX_CLAUDE_BURN_PCT = 100.0
POOL_USAGE_TMP = "pool-usage.tmp.json"


@dataclass
class FlexRule:
    """One ``[[roster_flex.rule]]``: when ``when`` holds, ``seat`` gets ``max``; otherwise ``min`` (default: written)."""

    seat: str
    when: str
    max: int
    min: int | None = None
    key: str = ""                 # only for when = "key-dead": the OPENCODE_API_KEY* name the seat runs on


@dataclass
class FlexConfig:
    """``[roster_flex]``. ``enabled = false`` is the shipped default: the Guardian then uses the written counts."""

    enabled: bool = False
    refresh_seconds: float = FLEX_REFRESH_SECONDS
    stale_seconds: float = FLEX_STALE_SECONDS
    claude_burn_pct: float = FLEX_CLAUDE_BURN_PCT
    rules: list[FlexRule] = field(default_factory=list)


class _FlexUnknown(Exception):
    """A pool a rule depends on has no usable reading: the whole flex fails open."""


def _flex_condition(rule: FlexRule, pools: dict) -> bool:
    codex, claude = pools.get("codex"), pools.get("claude")
    go = pools.get("go") if isinstance(pools.get("go"), dict) else {}
    if rule.when == "codex-dead":
        if codex not in ("alive", "dead"):
            raise _FlexUnknown("codex")
        return codex == "dead"
    if rule.when == "claude-burned":
        if claude not in ("alive", "burned"):
            raise _FlexUnknown("claude")
        return claude == "burned"
    if rule.when == "key-dead":
        state = go.get(rule.key)
        if state not in ("alive", "limited", "expired"):
            raise _FlexUnknown(f"go key {rule.key or '?'}")
        return state != "alive"
    if rule.when == "claude-only":
        if codex not in ("alive", "dead"):
            raise _FlexUnknown("codex")
        if claude not in ("alive", "burned"):
            raise _FlexUnknown("claude")
        states = list(go.values())
        if "alive" not in states and (not states or "unknown" in states):
            raise _FlexUnknown("go keys")
        return codex == "dead" and "alive" not in states and claude == "alive"
    if rule.when == "both-dead":
        if codex not in ("alive", "dead"):
            raise _FlexUnknown("codex")
        if claude not in ("alive", "burned"):
            raise _FlexUnknown("claude")
        return codex == "dead" and claude == "burned"
    raise _FlexUnknown(f"rule {rule.when!r}")


def effective_roster(roster: list[Seat], pool_state: dict | None,
                     flex: FlexConfig | None = None) -> tuple[dict[str, int], dict[str, str]]:
    """The seat counts the Guardian should hold NOW: ``({seat: count}, {seat: reason})``. Pure: no I/O, never raises.

    ``pool_state``: ``{"codex": alive|dead|unknown, "claude": alive|burned|unknown, "claude_pct": float|None,
    "go": {KEY_NAME: alive|limited|expired|unknown}}``. Per seat the LAST active rule (file order) sets ``max``;
    with no active rule the seat gets the first ``min`` its rules name, else its written count. ``reasons`` holds one
    line per rule-named seat, plus ``"*"`` when the flex failed open (then every count is the written one).
    Rules: codex-dead -> compensator seats up; claude-only -> sonnet seats up; claude-burned -> sonnet seats 0.
    """
    try:
        written = {seat.name: max(0, int(seat.count)) for seat in roster}
    except Exception:  # noqa: BLE001 - a malformed roster must not take the Guardian down
        return {}, {"*": "flex failed open: roster unreadable"}
    if flex is None or not flex.enabled or not flex.rules:
        return dict(written), {}
    try:
        if not isinstance(pool_state, dict):
            return dict(written), {"*": "flex failed open: no pool state"}
        counts = dict(written)
        reasons: dict[str, str] = {}
        active_seats: set[str] = set()
        floor: dict[str, int] = {}     # the first `min` a seat's rules name
        clear: dict[str, str] = {}
        for rule in flex.rules:
            if rule.seat not in written:
                continue
            if _flex_condition(rule, pool_state):
                counts[rule.seat] = max(0, int(rule.max))   # the LAST active rule wins
                reasons[rule.seat] = FLEX_ACTIVE_TEXT.get(rule.when, "flex") if rule.when != "key-dead" \
                    else f"{rule.key} dead"
                active_seats.add(rule.seat)
            else:
                if rule.min is not None:
                    floor.setdefault(rule.seat, max(0, int(rule.min)))
                clear.setdefault(rule.seat, FLEX_CLEAR_TEXT.get(rule.when, "clear"))
        for seat_name, text in clear.items():
            if seat_name in active_seats:
                continue
            if seat_name in floor:
                counts[seat_name] = floor[seat_name]
            reasons[seat_name] = text
        return counts, reasons
    except _FlexUnknown as exc:
        return dict(written), {"*": f"flex failed open: {exc} unknown"}
    except Exception as exc:  # noqa: BLE001 - fail open on ANY bug in the flex logic
        return dict(written), {"*": f"flex failed open: {type(exc).__name__}: {exc}"[:160]}


def _window_expired(window: dict, now: float) -> bool:
    """True when the window's raw ``resetsAt`` (epoch s or ms) is at/before ``now``: its cached percent is pre-reset and stale.
    A window with no/unreadable reset stamp (legacy row) is never called expired."""
    raw = window.get("resetsAt")
    if raw is None or isinstance(raw, bool):
        return False
    try:
        epoch = float(raw)
    except (TypeError, ValueError):
        return False
    if epoch != epoch or epoch <= 0:
        return False
    if epoch > 10_000_000_000:
        epoch /= 1000.0
    return epoch <= now


def pool_state_from_usage(rows: object, claude_burn_pct: float = FLEX_CLAUDE_BURN_PCT,
                          now: float | None = None) -> dict:
    r"""Fold ``tools/usage.py --json`` rows into the ``pool_state`` shape (pure)."""
    if now is None:
        now = time.time()
    state: dict = {"codex": "unknown", "claude": "unknown", "claude_pct": None, "go": {}}
    if not isinstance(rows, list):
        return state
    codex_spent: list[bool] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        route = str(row.get("route") or "")
        if route in ("codex", "claude"):
            windows = row.get("windows") if isinstance(row.get("windows"), dict) else {}
            percents = [float(w["usedPercent"]) for w in windows.values()
                        if isinstance(w, dict) and isinstance(w.get("usedPercent"), (int, float))
                        and not _window_expired(w, now)]
            if row.get("state") != "ok" or not percents:
                continue
            top = max(percents)
            if route == "codex":
                codex_spent.append(top >= 100.0)
            else:
                state["claude_pct"] = top
                state["claude"] = "burned" if top >= claude_burn_pct else "alive"
        elif route.startswith("opencode-go:"):
            name = str(row.get("name") or route.split(":", 1)[1])
            status = row.get("state")
            if status == "duplicate":
                continue
            state["go"][name] = {"ok": "alive", "limited": "limited", "expired": "expired"}.get(status, "unknown")
    if codex_spent:
        state["codex"] = "dead" if all(codex_spent) else "alive"
    return state


@dataclass
class Route:
    """One way to run the Producer: a launch line, how to spot its limit, how to probe it.

    ``command`` is the exact launch shape; ``args_unattended`` is appended only while autonomy is ON
    (put ``--dangerously-skip-permissions`` there so the choice is one visible, removable line);
    ``keys = true`` sources ``[paths] keys_file`` into the launched shell (never printed);
    ``shell_windows`` is passed as ``--shell`` on Windows only (env-prefixed lines need a POSIX shell).
    """

    name: str
    command: str
    limit_patterns: list[str] = field(default_factory=list)
    probe: str = ""
    probe_timeout: float = DEFAULTS["probe_timeout_seconds"]
    title: str = ""
    agent: str = ""
    keys: bool = False
    shell_windows: str = ""
    args_unattended: str = ""
    enabled: bool = True

    def limit_regexes(self) -> list[re.Pattern]:
        compiled = []
        for pattern in self.limit_patterns:
            try:
                compiled.append(re.compile(pattern, re.I))
            except re.error:
                continue
        return compiled


@dataclass
class Limits:
    """``[limits]``: machine load gates; ``max_workers = 0`` means no numeric cap but holds at one live Worker."""

    max_workers: int = 0
    min_free_ram_gb: float = 0.0
    max_load: float = 0.0          # CPU %, whole machine
    cpu_light_seats: tuple[str, ...] = ()

    @property
    def measured(self) -> bool:
        return self.min_free_ram_gb > 0 or self.max_load > 0


@dataclass
class RemoteControlConfig:
    """``[remote_control]``: opt-in ``/remote-control`` for the owner's Claude Code tabs (off by default)."""

    enabled: bool = False
    titles: list[str] = field(default_factory=lambda: ["Producer", "Blitz"])
    settle_seconds: float = RC_SETTLE_SECONDS
    verify_seconds: float = RC_VERIFY_SECONDS


@dataclass
class Lead:

    name: str
    seat: str
    share: dict = field(default_factory=dict)
    zones: list = field(default_factory=list)
    max_unaccepted: int = 6
    batch_max_hours: float = 3.0
    enabled: bool = True


def _parse_leads(data: dict, roster: list, problems: list) -> list:
    """``[[leads]]``; a bad row is dropped with a problem, never fatal. No table = no leads."""
    rows = data.get("leads") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    counts = {seat.name: seat.count for seat in roster}
    leads: list[Lead] = []
    for row in rows:
        try:
            if not isinstance(row, dict):
                raise ValueError("not a table")
            name = str(row.get("name") or "").strip()
            seat = str(row.get("seat") or "").strip()
            if not name or not seat:
                raise ValueError("needs name and seat")
            if seat not in counts:
                raise ValueError(f"unknown lead seat {seat!r}")
            if any(lead.name == name for lead in leads):
                raise ValueError(f"duplicate lead name {name!r}")
            if any(lead.seat == seat for lead in leads):
                raise ValueError(f"duplicate lead seat {seat!r}")
            enabled = row.get("enabled", True) is not False
            raw_share = row.get("share") or {}
            if not isinstance(raw_share, dict):
                raise ValueError("share must be a table")
            share: dict = {}
            lead_seats = {seat} | {str(r.get("seat") or "").strip() for r in rows if isinstance(r, dict)}
            for share_seat, amount in raw_share.items():
                if share_seat not in counts:
                    raise ValueError(f"unknown share seat {share_seat!r}")
                if share_seat in lead_seats:
                    raise ValueError(f"lead seat {share_seat!r} inside a share")
                number = int(amount)
                if enabled and counts[share_seat] == 0 and number > 0:
                    number = 0
                if enabled and number > counts[share_seat]:
                    raise ValueError(f"share {share_seat!r} = {number} is above the seat count {counts[share_seat]}")
                share[str(share_seat)] = max(0, number)
            zones = [str(z).strip() for z in (row.get("zones") or []) if str(z).strip()]
            if not zones:
                raise ValueError("zones are required")
            leads.append(Lead(name=name, seat=seat, share=share, zones=zones,
                              max_unaccepted=max(1, int(row.get("max_unaccepted", 6))),
                              batch_max_hours=float(row.get("batch_max_hours", 3.0)),
                              enabled=enabled))
        except (TypeError, ValueError, AttributeError) as exc:
            problems.append(f"[[leads]] row dropped ({exc}): {str(row)[:120]}")
    return leads


def lead_pool_status_line(config: "GuardianConfig", state: dict, items: list[dict]) -> str:
    lanes = {lead.seat: lead.name for lead in config.leads}
    queue = state.get("queue") if isinstance(state.get("queue"), dict) else {}
    live = [lanes[rec.get("seat")] for rec in queue.values()
            if rec.get("seat") in lanes and rec.get("status") in ("launching", "launched")]
    parked: dict[str, int] = {}
    for item in items:
        seat = str(item.get("seat") or "")
        status = (queue.get(str(item.get("id"))) or {}).get("status")
        if seat in lanes and status not in ("launching", "launched", "closed", "failed") \
                and not _queue_block_reason(item, items, queue):
            parked[lanes[seat]] = parked.get(lanes[seat], 0) + 1
    pool = config.lead_pool if config.lead_pool is not None else default_lead_pool(config.roster, config.leads)
    return (f"leads: {len(live)}/{pool} live ({', '.join(sorted(set(live))) or 'none'}); parked lead rows: "
            + (", ".join(f"{lane} {count}" for lane, count in sorted(parked.items())) or "none"))


def default_lead_pool(roster: list, leads: list) -> int:
    r"""with no `[lead_pool]` table the pool is the sum of the configured lead seats' counts (= no extra cap)."""
    seats = {lead.seat for lead in leads}
    return sum(int(seat.count) for seat in roster if seat.name in seats)


def _parse_lead_pool(data: dict, roster: list, leads: list, problems: list) -> int:
    default = default_lead_pool(roster, leads)
    table = data.get("lead_pool") if isinstance(data, dict) else None
    if table is None:
        return default
    raw = table.get("live") if isinstance(table, dict) else table
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        problems.append(f"[lead_pool] live = {raw!r} is not a whole number >= 1; using {default}")
        return default
    return raw


@dataclass
class GuardianConfig:
    """Everything the Guardian reads from ``producer.toml``; defaults match the brief."""

    interval_seconds: float = DEFAULTS["interval_seconds"]
    idle_nudge_minutes: float = DEFAULTS["idle_nudge_minutes"]
    worker_idle_minutes: float = DEFAULTS["worker_idle_minutes"]
    seat_max_hours: float = DEFAULTS["seat_max_hours"]
    rotate_on_clock: bool = DEFAULTS["rotate_on_clock"]
    producer_title: str = DEFAULTS["producer_title"]
    producer_command: str = DEFAULTS["producer_command"]
    bootstrap_prompt: str = DEFAULTS["bootstrap_prompt"]
    roster: list[Seat] = field(default_factory=list)
    pool_resets: list[PoolReset] = field(default_factory=list)
    roster_flex: FlexConfig = field(default_factory=FlexConfig)
    routes: list[Route] = field(default_factory=list)
    leads: list[Lead] = field(default_factory=list)
    lead_pool: int | None = None
    ignore_titles: list[str] = field(default_factory=lambda: ["Blitz"])
    model_switch_choice: str = ""
    keys_file_raw: str = "~/.config/producer/keys.env"
    timezone_name: str = ""
    recover_minutes: float = DEFAULTS["recover_minutes"]
    probe_ttl_seconds: float = DEFAULTS["probe_ttl_seconds"]
    limit_confirm_ticks: int = DEFAULTS["limit_confirm_ticks"]
    absent_confirm_ticks: int = DEFAULTS["absent_confirm_ticks"]
    rotate_ask_minutes: float = DEFAULTS["rotate_ask_minutes"]
    rotate_max_asks: int = DEFAULTS["rotate_max_asks"]
    rotate_busy_grace_minutes: float = DEFAULTS["rotate_busy_grace_minutes"]
    mailbox_lag_minutes: float = DEFAULTS["mailbox_lag_minutes"]
    busy_stuck_minutes: float = DEFAULTS["busy_stuck_minutes"]
    startup_grace_seconds: float = DEFAULTS["startup_grace_seconds"]
    bootstrap_receipt_seconds: float = DEFAULTS["bootstrap_receipt_seconds"]
    bootstrap_max_attempts: int = DEFAULTS["bootstrap_max_attempts"]
    log_max_bytes: int = DEFAULTS["log_max_bytes"]
    wake_delay_seconds: float = DEFAULTS["wake_delay_seconds"]
    sleep_retry_minutes: float = DEFAULTS["sleep_retry_minutes"]
    wake_grace_seconds: float = DEFAULTS["wake_grace_seconds"]
    require_checkpoint: bool = True
    ghost_seats_close: bool = True
    limits: Limits = field(default_factory=Limits)
    remote_control: RemoteControlConfig = field(default_factory=RemoteControlConfig)
    disk: disk_guard.DiskConfig = field(default_factory=disk_guard.DiskConfig)
    problems: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        # Direct construction (tests, callers) gets the same sanity as a parsed file.
        self.interval_seconds = max(MIN_INTERVAL, float(self.interval_seconds))
        if self.lead_pool is None:
            self.lead_pool = default_lead_pool(self.roster, self.leads)

    @property
    def idle_nudge_seconds(self) -> float:
        return self.idle_nudge_minutes * 60.0

    @property
    def worker_idle_seconds(self) -> float:
        return self.worker_idle_minutes * 60.0

    @property
    def seat_max_seconds(self) -> float:
        return self.seat_max_hours * 3600.0

    @property
    def recover_seconds(self) -> float:
        return self.recover_minutes * 60.0

    @property
    def busy_stuck_seconds(self) -> float:
        return self.busy_stuck_minutes * 60.0

    @property
    def sleep_retry_seconds(self) -> float:
        return self.sleep_retry_minutes * 60.0

    def effective_routes(self) -> list[Route]:
        """Enabled routes in order; the legacy ``producer_command`` becomes one route when none are set."""
        routes = [route for route in self.routes if route.enabled and route.command.strip()]
        if not routes and not self.routes and self.producer_command.strip():
            routes = [Route(name="default", command=self.producer_command, title=self.producer_title)]
        return routes


class ConfigError(ValueError):
    """``producer.toml`` cannot be parsed (strict mode only)."""


def _as_float(section: dict, key: str, default: float, problems: list[str], minimum: float = 0.0,
              table: str = "guardian") -> float:
    raw = section.get(key, default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        problems.append(f"[{table}] {key} = {raw!r} is not a number; using {default}")
        return float(default)
    if value < minimum:
        problems.append(f"[{table}] {key} = {value} is below {minimum}; using {max(minimum, default if minimum == 0 else minimum)}")
        return max(minimum, float(default) if minimum == 0 else minimum)
    return value


def _as_int(section: dict, key: str, default: int, problems: list[str], minimum: int = 0) -> int:
    raw = section.get(key, default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        problems.append(f"[guardian] {key} = {raw!r} is not an integer; using {default}")
        return int(default)
    return max(minimum, value)


def _str_list(value: object) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item).strip()]
    return []


def _parse_route(row: dict, problems: list[str]) -> Route | None:
    name = str(row.get("name") or "").strip()
    command = str(row.get("command") or "").strip()
    if not name or not command:
        problems.append(f"[[producer_routes]] needs name and command: {row!r}"[:160])
        return None
    patterns = _str_list(row.get("limit_patterns"))
    for pattern in patterns:
        try:
            re.compile(pattern)
        except re.error as exc:
            problems.append(f"route {name}: bad limit pattern {pattern!r}: {exc}")
    try:
        probe_timeout = float(row.get("probe_timeout") or DEFAULTS["probe_timeout_seconds"])
    except (TypeError, ValueError):
        probe_timeout = float(DEFAULTS["probe_timeout_seconds"])
    return Route(
        name=name,
        command=command,
        limit_patterns=patterns,
        probe=str(row.get("probe") or "").strip(),
        probe_timeout=probe_timeout,
        title=str(row.get("title") or "").strip(),
        agent=str(row.get("agent") or "").strip().casefold(),
        keys=bool(row.get("keys", False)),
        shell_windows=str(row.get("shell_windows") or "").strip(),
        args_unattended=str(row.get("args_unattended") or "").strip(),
        enabled=bool(row.get("enabled", True)),
    )


def _number(section: dict, key: str, table: str, problems: list[str], *, whole: bool = False) -> float:
    raw = section.get(key, 0)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        problems.append(f"[{table}] {key} = {raw!r} is not a number; limit switched off")
        return 0.0
    if value < 0 or (whole and value != int(value)):
        problems.append(f"[{table}] {key} = {raw!r} must be {'a whole ' if whole else 'a '}number >= 0; limit switched off")
        return 0.0
    return value


def _parse_limits(raw: object, problems: list[str]) -> Limits:
    section = raw if isinstance(raw, dict) else {}
    max_load = _number(section, "max_load", "limits", problems)
    if max_load > 100:
        problems.append(f"[limits] max_load = {max_load} is a CPU percentage (0-100); limit switched off")
        max_load = 0.0
    return Limits(
        max_workers=int(_number(section, "max_workers", "limits", problems, whole=True)),
        min_free_ram_gb=_number(section, "min_free_ram_gb", "limits", problems),
        max_load=max_load,
        cpu_light_seats=tuple(_str_list(section.get("cpu_light_seats"))),
    )


def _parse_remote_control(raw: object, problems: list[str]) -> RemoteControlConfig:
    section = raw if isinstance(raw, dict) else {}
    titles = _str_list(section.get("titles")) if "titles" in section else ["Producer", "Blitz"]
    return RemoteControlConfig(
        enabled=section.get("enabled", False) is True,
        titles=titles,
        settle_seconds=_as_float(section, "settle_seconds", RC_SETTLE_SECONDS, problems, table="remote_control"),
        verify_seconds=_as_float(section, "verify_seconds", RC_VERIFY_SECONDS, problems, table="remote_control"),
    )


def _parse_flex(data: dict, problems: list[str]) -> FlexConfig:
    """``[roster_flex]`` with ``[[roster_flex.rule]]`` rows. A bad row is dropped with a problem; never fatal (fail open)."""
    section = data.get("roster_flex")
    if not isinstance(section, dict):
        return FlexConfig()
    flex = FlexConfig(
        enabled=section.get("enabled", False) is True,
        refresh_seconds=_as_float(section, "refresh_seconds", FLEX_REFRESH_SECONDS, problems, 30.0, table="roster_flex"),
        stale_seconds=_as_float(section, "stale_seconds", FLEX_STALE_SECONDS, problems, 60.0, table="roster_flex"),
        claude_burn_pct=_as_float(section, "claude_burn_pct", FLEX_CLAUDE_BURN_PCT, problems, 1.0, table="roster_flex"),
    )
    rows = section.get("rule")
    for row in rows if isinstance(rows, list) else []:
        try:
            when = str(row.get("when") or "")
            seat = str(row.get("seat") or "").strip()
            if when not in FLEX_WHEN or not seat or row.get("max") is None:
                raise ValueError("needs seat, max and a known when")
            low = row.get("min")
            rule = FlexRule(seat=seat, when=when, max=max(0, int(row["max"])),
                            min=None if low is None else max(0, int(low)), key=str(row.get("key") or "").strip())
            if when == "key-dead" and not rule.key:
                raise ValueError("key-dead needs key")
            flex.rules.append(rule)
        except (AttributeError, TypeError, ValueError) as exc:
            problems.append(f"roster_flex rule ignored ({exc}): {row!r}"[:200])
    return flex


def load_config(project: str | os.PathLike | None = None, *, strict: bool = False) -> GuardianConfig:
    """Read ``[guardian]`` / ``[[roster]]`` / ``[[producer_routes]]`` from ``producer.toml``.

    A bad file yields defaults plus a ``problems`` entry — unless ``strict``, which raises
    :class:`ConfigError` so a running Guardian keeps its last good configuration instead.
    """
    root = Path(project) if project else paths.PROJECT
    path = root / "producer.toml"
    problems: list[str] = []
    data: dict = {}
    if tomllib is None:
        problems.append("tomllib is unavailable (Python < 3.11); using defaults")
    elif path.is_file():
        try:
            loaded = tomllib.loads(path.read_text(encoding="utf-8"))
            data = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError) as exc:
            if strict:
                raise ConfigError(f"producer.toml: {exc}") from exc
            problems.append(f"producer.toml cannot be read ({exc}); using defaults")
    section = data.get("guardian")
    section = section if isinstance(section, dict) else {}
    roster: list[Seat] = []
    rows = data.get("roster")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()
            prefix = str(row.get("title_prefix") or name).strip()
            if not prefix:
                continue
            try:
                count = 1 if row.get("count") is None else int(row.get("count"))
            except (TypeError, ValueError):
                count = 1
            roster.append(
                Seat(name=name or prefix, title_prefix=prefix, count=max(0, count), command=str(row.get("command") or ""),
                     keys=bool(row.get("keys", False)), shell_windows=str(row.get("shell_windows") or "").strip(),
                     vibe_composer=bool(row.get("vibe_composer", False)))
            )
    routes: list[Route] = []
    route_rows = data.get("producer_routes")
    if isinstance(route_rows, list):
        for row in route_rows:
            if isinstance(row, dict):
                route = _parse_route(row, problems)
                if route:
                    routes.append(route)
    names = [route.name for route in routes]
    for duplicate in sorted({name for name in names if names.count(name) > 1}):
        problems.append(f"duplicate route name {duplicate!r}")
    project_section = data.get("project")
    project_section = project_section if isinstance(project_section, dict) else {}
    paths_section = data.get("paths")
    paths_section = paths_section if isinstance(paths_section, dict) else {}
    interval = _as_float(section, "interval_seconds", DEFAULTS["interval_seconds"], problems, MIN_INTERVAL)
    config = GuardianConfig(
        interval_seconds=interval,
        idle_nudge_minutes=_as_float(section, "idle_nudge_minutes", DEFAULTS["idle_nudge_minutes"], problems),
        worker_idle_minutes=_as_float(section, "worker_idle_minutes", DEFAULTS["worker_idle_minutes"], problems),
        seat_max_hours=_as_float(section, "seat_max_hours", DEFAULTS["seat_max_hours"], problems),
        rotate_on_clock=bool(section.get("rotate_on_clock", DEFAULTS["rotate_on_clock"])),
        producer_title=str(section.get("producer_title") or DEFAULTS["producer_title"]),
        producer_command=str(section.get("producer_command") or DEFAULTS["producer_command"]),
        bootstrap_prompt=str(section.get("bootstrap_prompt") or DEFAULTS["bootstrap_prompt"]),
        roster=roster,
        pool_resets=parse_pool_resets(data.get("pool_resets"), problems),
        roster_flex=_parse_flex(data, problems),
        routes=routes,
        leads=(leads := _parse_leads(data, roster, problems)),
        lead_pool=_parse_lead_pool(data, roster, leads, problems),
        ignore_titles=_str_list(section.get("ignore_titles")) if "ignore_titles" in section else ["Blitz"],
        model_switch_choice=str(section.get("model_switch_choice") or ""),
        keys_file_raw=str(paths_section.get("keys_file") or "~/.config/producer/keys.env"),
        timezone_name=str(section.get("timezone") or project_section.get("timezone") or ""),
        recover_minutes=_as_float(section, "recover_minutes", DEFAULTS["recover_minutes"], problems),
        probe_ttl_seconds=_as_float(section, "probe_ttl_seconds", DEFAULTS["probe_ttl_seconds"], problems),
        limit_confirm_ticks=_as_int(section, "limit_confirm_ticks", DEFAULTS["limit_confirm_ticks"], problems, 1),
        absent_confirm_ticks=_as_int(section, "absent_confirm_ticks", DEFAULTS["absent_confirm_ticks"], problems, 1),
        rotate_ask_minutes=_as_float(section, "rotate_ask_minutes", DEFAULTS["rotate_ask_minutes"], problems),
        rotate_max_asks=_as_int(section, "rotate_max_asks", DEFAULTS["rotate_max_asks"], problems, 1),
        rotate_busy_grace_minutes=_as_float(section, "rotate_busy_grace_minutes",
                                            DEFAULTS["rotate_busy_grace_minutes"], problems),
        mailbox_lag_minutes=_as_float(section, "mailbox_lag_minutes", DEFAULTS["mailbox_lag_minutes"], problems),
        busy_stuck_minutes=_as_float(section, "busy_stuck_minutes", DEFAULTS["busy_stuck_minutes"], problems),
        startup_grace_seconds=_as_float(section, "startup_grace_seconds", DEFAULTS["startup_grace_seconds"], problems),
        bootstrap_receipt_seconds=_as_float(
            section, "bootstrap_receipt_seconds", DEFAULTS["bootstrap_receipt_seconds"], problems),
        bootstrap_max_attempts=_as_int(section, "bootstrap_max_attempts", DEFAULTS["bootstrap_max_attempts"], problems, 1),
        log_max_bytes=_as_int(section, "log_max_bytes", DEFAULTS["log_max_bytes"], problems, 10_000),
        wake_delay_seconds=_as_float(section, "wake_delay_seconds", DEFAULTS["wake_delay_seconds"], problems),
        sleep_retry_minutes=_as_float(section, "sleep_retry_minutes", DEFAULTS["sleep_retry_minutes"], problems, 1.0),
        wake_grace_seconds=_as_float(section, "wake_grace_seconds", DEFAULTS["wake_grace_seconds"], problems),
        require_checkpoint=bool(section.get("require_checkpoint", True)),
        ghost_seats_close=bool(section.get("ghost_seats_close", True)),
        limits=_parse_limits(data.get("limits"), problems),
        remote_control=_parse_remote_control(data.get("remote_control"), problems),
        disk=disk_guard.DiskConfig(
            prune_below_gb=_as_float(section, "disk_prune_below_gb", 90.0, problems),
            prune_target_gb=_as_float(section, "disk_prune_target_gb", 110.0, problems),
            stop_launch_below_gb=_as_float(section, "disk_stop_launch_below_gb", 40.0, problems),
            warn_below_gb=_as_float(section, "disk_warn_below_gb", 25.0, problems),
            owner_pass=bool(section.get("disk_owner_pass", True)),
            owner_grace_hours=_as_float(section, "disk_owner_grace_hours", 2.0, problems),
            backup_keep_days=_as_float(section, "disk_backup_keep_days", 14.0, problems),
            backup_root=str(section.get("disk_backup_root") or disk_guard.BACKUP_ROOT),
            lane_warn_below_gb=_as_float(section, "disk_lane_warn_below_gb", 0.0, problems)),
        problems=problems,
    )
    if not config.effective_routes():
        problems.append("no Producer route: set [[producer_routes]] (or [guardian] producer_command)")
    return config


def read_autonomy(runtime: Path | None = None) -> dict:
    state = _read_json((runtime or runtime_dir()) / "autonomy.json")
    return state if state else {"enabled": False}


# ---------------------------------------------------------------- keys + probes
def load_keys_env(path: Path) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines (optional ``export``, quotes) into a dict. Never printed or logged."""
    env: dict[str, str] = {}
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return env
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key.strip():
            env[key.strip()] = value
    return env


def _bash() -> str | None:
    if _is_windows():
        for candidate in (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Git" / "bin" / "bash.exe",
        ):
            if candidate.is_file():
                return str(candidate)
        candidate = shutil.which("bash")
        if candidate and not candidate.replace("/", "\\").casefold().endswith("\\system32\\bash.exe"):
            return candidate
        return None  # System32\bash.exe is WSL; never pick it by accident
    return shutil.which("bash")


def default_probe_runner(command: str, env: dict[str, str], timeout: float) -> int:
    """Run a probe command; exit 0 = alive. Keys are passed through the environment only."""
    merged = {**os.environ, **env}
    bash = _bash()
    argv: list[str] | str = [bash, "-c", command] if bash else command
    try:
        done = subprocess.run(
            argv, shell=not bash, env=merged, capture_output=True, timeout=timeout,
            stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, subprocess.SubprocessError):
        return 127
    return done.returncode


def default_git_runner(project: Path, args: list[str]) -> tuple[int, str, str]:
    try:
        done = subprocess.run(
            ["git", "-C", str(project), "-c", "core.fsmonitor=false", *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)
    return done.returncode, done.stdout, done.stderr


# ---------------------------------------------------------------- machine load and limits
@dataclass
class Machine:
    """One reading of the machine: free RAM (GB) and whole-machine CPU load (%). ``None`` = not measurable."""

    free_ram_gb: float | None = None
    cpu_percent: float | None = None
    error: str = ""
    swap_used_gb: float | None = None
    memory_stall_percent: float | None = None


@dataclass
class TempProbe:
    """One real write into the temp volume. ``ok=None`` = the probe could not tell; ``full`` = EDQUOT/ENOSPC."""

    ok: bool | None = None
    full: bool = False          # EDQUOT or ENOSPC: the volume or this user's quota is out of space
    error: str = ""
    directory: str = ""


# EDQUOT is absent on Windows; ENOSPC exists everywhere.
_FULL_ERRNOS = tuple(code for code in (getattr(errno, "EDQUOT", None), errno.ENOSPC) if code is not None)


def probe_temp_writable(directory: str | os.PathLike | None = None,
                        opener: Callable[..., object] = open) -> TempProbe:
    r"""Write, fsync and remove one tiny file in the temp dir; never raises."""
    base = Path(directory) if directory is not None else Path(tempfile.gettempdir())
    path = base / f".guardian-temp-probe-{os.getpid()}-{secrets.token_hex(4)}"
    probe = TempProbe(ok=False, directory=str(base))
    try:
        stream = opener(str(path), "xb")
        try:
            stream.write(b"guardian temp write probe\n")
            stream.flush()
            os.fsync(stream.fileno())
        finally:
            stream.close()
    except OSError as exc:
        name = errno.errorcode.get(exc.errno or 0, "") or type(exc).__name__
        probe.error = f"{name}: {exc.strerror or exc}"[:120]
        probe.full = exc.errno in _FULL_ERRNOS
        return probe
    except Exception as exc:  # noqa: BLE001 - a broken probe must never stop the tick
        probe.ok = None
        probe.error = f"{type(exc).__name__}: {exc}"[:120]
        return probe
    finally:
        try:
            path.unlink()
        except OSError:
            pass  # never created, or already gone: the probe leaves no file either way
    probe.ok = True
    return probe


def temp_reason(temp: TempProbe) -> str:
    """The one line the Producer and ``status`` read when the temp volume is full."""
    return f"temp volume full: write failed {temp.error or 'EDQUOT/ENOSPC'} in {temp.directory or 'the temp dir'}"


QUOTA_ROW_RE = re.compile(r"^\s*\S+\s+(\d+)\s+(\d+)\s+(\d+)(?:\s|$)")
DU_ROW_RE = re.compile(r"^\s*(\d+)\s+(.+?)\s*$")


@dataclass
class TmpUsage:
    """One reading of the temp volume: ``ok=None`` = unmeasurable, ``pct`` against the lower of the two limits.

    ``size`` is the tmpfs size from ``statvfs``; ``quota`` is this user's quota on that filesystem (0 when
    ``quota -u`` could not tell); ``limit`` is the lower of the two — the number the 70 %/60 % lines use.
    ``top`` is the five biggest top-level entries, filled only when the incident would fire (``du`` is not
    free), and only ever read: nothing is deleted.
    """

    ok: bool | None = None
    path: str = TMP_WATCH_DIR
    used: int = 0
    size: int = 0
    quota: int = 0
    limit: int = 0
    pct: float = 0.0
    top: list[str] = field(default_factory=list)
    error: str = ""


def _human_bytes(value: int) -> str:
    size = float(max(int(value), 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TB"  # pragma: no cover - unreachable, kept for the type checker


def _default_runner(command: list[str], timeout: float) -> tuple[int, str, str]:
    """Run a read-only helper (``quota``/``du``); never raises, returns ``(code, stdout, stderr)``."""
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", f"{type(exc).__name__}: {exc}"
    return done.returncode, done.stdout or "", done.stderr or ""


def parse_quota_usage(text: str, used_bytes: int) -> int:
    """This user's quota in bytes on the tmpfs whose *used* size matches ``used_bytes``; 0 = unknown.

    ``quota -u`` prints one row per tmpfs and does not name the mount (``quota --filesystem=/tmp`` prints
    both rows on this box), so the row is matched by the used size ``statvfs`` measured for the watched
    directory. Both rows here carry the same quota, so even a wrong pick cannot inflate the limit.
    """
    rows: list[tuple[int, int]] = []
    for line in str(text or "").splitlines():
        match = QUOTA_ROW_RE.match(line)
        if not match:
            continue
        rows.append((int(match.group(2)) * 1024, int(match.group(3)) * 1024))
    if not rows:
        return 0
    _used, quota = min(rows, key=lambda row: abs(row[0] - int(used_bytes)))
    return max(quota, 0)


def tmp_top_entries(directory: str | os.PathLike = TMP_WATCH_DIR, *,
                    runner: Callable[[list[str], float], tuple[int, str, str]] = _default_runner,
                    limit: int = TMP_ENTRIES) -> list[str]:
    """The ``limit`` biggest top-level entries as ``"<size> <name>"``. READ ONLY: ``du -s`` deletes nothing."""
    base = Path(directory)
    try:
        children = sorted(base.iterdir())
    except OSError:
        return []
    if not children:
        return []
    command = ["du", "-sk", "--"] + [str(child) for child in children]
    code, out, _err = runner(command, TMP_DU_TIMEOUT)
    if code != 0 and not out.strip():
        return []
    sizes: list[tuple[int, str]] = []
    for line in out.splitlines():
        match = DU_ROW_RE.match(line)
        if not match:
            continue
        sizes.append((int(match.group(1)) * 1024, match.group(2)))
    sizes.sort(key=lambda pair: pair[0], reverse=True)
    return [f"{_human_bytes(size)} {Path(name).name}" for size, name in sizes[:limit]]


def read_tmp_usage(directory: str | os.PathLike = TMP_WATCH_DIR, *,
                   statvfs: Callable[[str], object] | None = getattr(os, "statvfs", None),
                   quota_runner: Callable[[list[str], float], tuple[int, str, str]] | None = _default_runner,
                   du_runner: Callable[[list[str], float], tuple[int, str, str]] | None = _default_runner
                   ) -> TmpUsage:
    r"""One reading of the temp volume against the lower of its tmpfs size and this user's quota."""
    usage = TmpUsage(path=str(directory))
    if _is_windows() and statvfs is None:
        try:
            disk = shutil.disk_usage(str(directory))
        except OSError as exc:
            usage.ok = None
            usage.error = f"{type(exc).__name__}: {exc}"[:120]
            return usage
        usage.size = max(int(disk.total), 0)
        usage.used = max(int(disk.used), 0)
        if usage.size <= 0:
            usage.ok = None
            usage.error = "disk usage returned no total size"
            return usage
        usage.limit = usage.size
        usage.pct = round(100.0 * usage.used / usage.limit, 1)
        usage.ok = True
        return usage
    if statvfs is None:  # Windows has no statvfs; the tmpfs watch is a Linux-only check
        usage.ok = None
        usage.error = "statvfs unavailable on this platform"
        return usage
    try:
        stat = statvfs(str(directory))
        block = int(getattr(stat, "f_frsize", 0) or getattr(stat, "f_bsize", 0) or 0)
        blocks = int(getattr(stat, "f_blocks", 0) or 0)
        free = int(getattr(stat, "f_bfree", 0) or 0)
    except OSError as exc:
        usage.ok = None
        usage.error = f"{type(exc).__name__}: {exc}"[:120]
        return usage
    usage.size = max(block * blocks, 0)
    usage.used = max(block * (blocks - free), 0)
    if quota_runner is not None:
        code, out, _err = quota_runner(["quota", "-u"], TMP_QUOTA_TIMEOUT)
        if code == 0:
            usage.quota = parse_quota_usage(out, usage.used)
    limits = [value for value in (usage.size, usage.quota) if value > 0]
    if not limits:
        usage.ok = None
        usage.error = "no tmpfs size and no user quota could be read"
        return usage
    usage.limit = min(limits)
    usage.pct = round(100.0 * usage.used / usage.limit, 1)
    usage.ok = True
    if usage.pct >= TMP_HIGH_PCT and du_runner is not None:
        usage.top = tmp_top_entries(directory, runner=du_runner)
    return usage


def tmp_high_reason(usage: TmpUsage) -> str:
    """The incident line: how full, against which limit, and the five biggest entries (read-only check)."""
    top = ", ".join(usage.top) if usage.top else "top entries unreadable"
    quota = _human_bytes(usage.quota) if usage.quota else "unknown"
    path = usage.path if _is_windows() and str(usage.path).casefold() == str(TMP_WATCH_DIR).casefold() else "/tmp"
    return (f"{path} at {usage.pct:.1f} % of {_human_bytes(usage.limit)} (used {_human_bytes(usage.used)}; "
            f"tmpfs {_human_bytes(usage.size)}, user quota {quota}) — biggest: {top}; "
            "read-only check, nothing is deleted")


@dataclass
class LoadVerdict:
    """What the limits say now. ``block`` = reasons new Worker tabs are refused; ``pressure`` = RAM/CPU over the line."""

    block: list[str] = field(default_factory=list)
    pressure: bool = False
    notes: list[str] = field(default_factory=list)
    cpu_reason: str = ""           # the CPU line of ``block``, when the CPU brake is one of the reasons

    @property
    def busy(self) -> bool:
        return bool(self.block)

    @property
    def cpu_only(self) -> bool:
        """Only the CPU brake is shut (RAM, disk, temp and the worker count are open)."""
        return bool(self.cpu_reason) and all(reason == self.cpu_reason for reason in self.block)

    def busy_for(self, seat: str, light: "Iterable[str]" = ()) -> bool:
        """Shut for this seat: a CPU-light seat (``[limits] cpu_light_seats``) ignores only the CPU brake."""
        if seat in set(light):
            return any(reason != self.cpu_reason for reason in self.block)
        return self.busy

    def text(self) -> str:
        return BUSY_NUDGE.format(reasons="; ".join(self.block))


_WIN_MACHINE_SCRIPT = (
    "(Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory; "
    "(Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average"
)


def default_command_runner(argv: list[str], timeout: float) -> tuple[int, str]:
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
            stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, subprocess.SubprocessError):
        return 127, ""
    return done.returncode, done.stdout


def _win_available_gb() -> float | None:
    """Available physical RAM (free + standby cache, what a new process can really get) via kernel32."""
    try:
        import ctypes

        class _MemoryStatus(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("sullAvailExtendedVirtual", ctypes.c_ulonglong)]

        status = _MemoryStatus()
        status.dwLength = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
            return None
        return round(status.ullAvailPhys / 1024.0 ** 3, 2)
    except Exception:  # noqa: BLE001 - the CIM reading below is the fallback
        return None


def _read_machine_windows(runner: Callable[[list[str], float], tuple[int, str]] = default_command_runner,
                          ram_reader: Callable[[], float | None] = _win_available_gb) -> Machine:
    """CPU load (and a fallback for RAM) from CIM through PowerShell - ``wmic`` is gone from current Windows 11.

    Free RAM prefers the kernel's *available* figure: CIM ``FreePhysicalMemory`` leaves out the standby cache and so
    reads far too low on a machine that has simply been running for a while.
    """
    code, out = runner(["powershell", "-NoProfile", "-NonInteractive", "-Command", _WIN_MACHINE_SCRIPT], 25.0)
    numbers = re.findall(r"\d+(?:[.,]\d+)?", out or "")
    if code != 0 or len(numbers) < 2:
        available = ram_reader()
        if available is None:
            return Machine(error=f"CIM read failed (exit {code}): {(out or '').strip()[:80]}")
        return Machine(free_ram_gb=available, error="CPU load unreadable (CIM failed); RAM only")
    free_kb, load = (float(item.replace(",", ".")) for item in numbers[:2])
    available = ram_reader()
    free_gb = available if available is not None else round(free_kb / 1024.0 / 1024.0, 2)
    return Machine(free_ram_gb=free_gb, cpu_percent=round(load, 1))


def _cpu_times(proc: Path) -> tuple[float, float] | None:
    try:
        first = (proc / "stat").read_text(encoding="utf-8").splitlines()[0].split()
        values = [float(item) for item in first[1:9]]
    except (OSError, IndexError, ValueError):
        return None
    if len(values) < 5:
        return None
    return sum(values), values[3] + values[4]  # total, idle + iowait


def _read_machine_linux(proc: str | os.PathLike = "/proc", sleep: Callable[[float], None] = time.sleep) -> Machine:
    root = Path(proc)
    swap = stall = None
    free = None
    try:
        values = {line.split(":")[0]: float(line.split()[1]) for line in
                  (root / "meminfo").read_text(encoding="utf-8").splitlines()
                  if line.startswith(("MemAvailable:", "SwapTotal:", "SwapFree:"))}
        if "MemAvailable" in values:
            free = round(values["MemAvailable"] / 1024**2, 2)
        if "SwapTotal" in values and "SwapFree" in values:
            swap = round((values["SwapTotal"] - values["SwapFree"]) / 1024**2, 2)
    except (OSError, IndexError, ValueError):
        pass
    cpu = None
    before = _cpu_times(root)
    if before:
        sleep(0.5)
        after = _cpu_times(root)
        if after and after[0] > before[0]:
            cpu = round(100.0 * (1.0 - (after[1] - before[1]) / (after[0] - before[0])), 1)
    if free is None and cpu is None:
        return Machine(error="/proc/meminfo and /proc/stat are unreadable")
    try:
        match = re.search(r"^full avg10=([\d.]+)", (root / "pressure/memory").read_text(), re.M)
        if match:
            stall = float(match[1])
    except (OSError, ValueError):
        pass
    return Machine(free_ram_gb=free, cpu_percent=cpu, swap_used_gb=swap, memory_stall_percent=stall)


def read_machine() -> Machine:
    """Free RAM and CPU load of this machine; any failure is returned in ``error``, never raised."""
    try:
        return _read_machine_windows() if os.name == "nt" else _read_machine_linux()
    except Exception as exc:  # noqa: BLE001 - a flaky read must not stop a launch or a tick
        return Machine(error=f"{type(exc).__name__}: {exc}"[:120])



BROWSER_STALE_SECONDS = 7200.0
BROWSER_SCAN_SECONDS = 1800.0
CHROMIUM_MARKERS = ("chrome-headless-shell", "chromium_headless_shell", "headless_shell")


def _is_headless_chromium(cmd: str) -> bool:
    if "firefox" in cmd.lower():
        return False
    return any(marker in cmd for marker in CHROMIUM_MARKERS) or (
        "--headless" in cmd and ("chrome" in cmd or "chromium" in cmd))


def _process_started_epoch(value: object) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def headless_browser_rows(root: str | os.PathLike | None = None,
                          now: float | None = None) -> list[dict]:
    r"""Age comes from `/proc` starttime + btime on POSIX and `CreationDate` on Windows. An explicit ``root`` stays
    the fake/real `/proc` seam; a tasklist fallback cannot establish command-line identity or age and is ignored."""
    now = time.time() if now is None else now
    if root is None and _is_windows():
        rows = []
        for process in _windows_process_table():
            cmd = str(process.get("cmd") or "")
            started = _process_started_epoch(process.get("started"))
            if not cmd or started is None or not _is_headless_chromium(cmd):
                continue
            try:
                pid = int(process.get("pid") or 0)
            except (TypeError, ValueError):
                continue
            if pid > 0:
                rows.append({"pid": pid, "started": started, "cmd": cmd[:160]})
        return rows

    proc = Path("/proc" if root is None else root)
    try:
        btime = None
        for line in (proc / "stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("btime "):
                btime = float(line.split()[1])
                break
        sysconf = getattr(os, "sysconf", None)
        ticks = float(sysconf("SC_CLK_TCK")) if sysconf else 100.0
    except (OSError, ValueError, AttributeError):
        return []
    if btime is None:
        return []
    rows = []
    try:
        entries = list(proc.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8")
            fields = stat[stat.rindex(")") + 2:].split()  # state ppid pgrp ... starttime=19
            started = btime + float(fields[19]) / ticks
            cmd = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        except (OSError, ValueError, IndexError):
            continue
        if not cmd or not _is_headless_chromium(cmd):
            continue
        rows.append({"pid": int(entry.name), "started": started, "cmd": cmd[:160]})
    return rows


def stale_headless_browsers(rows: list[dict], now: float,
                            older_than: float = BROWSER_STALE_SECONDS) -> list[dict]:
    return [row for row in rows if now - float(row.get("started") or now) >= older_than]


LAUNCH_HOLD_FILE = "launch_hold"   # under .runtime/: present = no new Worker launch (owner HOLD); live lanes and their heavy runs go on

def assess_load(limits: Limits, machine: Machine | None, live_workers: int,
                temp: TempProbe | None = None) -> LoadVerdict:
    """Compare the limits with a reading. An unmeasured signal is a note, never a block (a limit is a brake, not a gate).

    ``temp`` is independent of ``[limits]``: a full temp volume blocks launches even when no RAM/CPU limit is set,
    because the Producer and every Worker need ``tempfile.gettempdir()`` for their own scratch files. Any other
    probe failure is not a brake — it is reported by the Guardian and never crashes a tick.
    """
    verdict = LoadVerdict()
    if live_workers >= max(1, limits.max_workers):
        verdict.block.append(f"workers {live_workers}/{limits.max_workers}")
        verdict.pressure = live_workers > limits.max_workers
    if temp is not None and temp.ok is False and temp.full:
        verdict.block.append(temp_reason(temp))
        verdict.pressure = True
    if limits.measured:
        if machine is None or (machine.free_ram_gb is None and machine.cpu_percent is None):
            verdict.notes.append("machine load not measurable" + (f": {machine.error}" if machine and machine.error else ""))
        else:
            if limits.min_free_ram_gb and machine.free_ram_gb is not None and machine.free_ram_gb < limits.min_free_ram_gb:
                verdict.block.append(f"free RAM {machine.free_ram_gb:g} GB < {limits.min_free_ram_gb:g} GB")
                verdict.pressure = True
            if limits.max_load and machine.cpu_percent is not None and machine.cpu_percent > limits.max_load:
                verdict.cpu_reason = f"CPU {machine.cpu_percent:g}% > {limits.max_load:g}%"
                verdict.block.append(verdict.cpu_reason)
                verdict.pressure = True
    return verdict


TMPDIR_ASSIGN_RE = re.compile(r"(?<![A-Za-z0-9_])TMPDIR\s*=")
CLAUDE_TMPDIR_ASSIGN_RE = re.compile(r"(?<![A-Za-z0-9_])CLAUDE_CODE_TMPDIR\s*=")


def agent_tmp_dir() -> Path:
    """The on-disk scratch directory every launched agent tab points its TMPDIR at."""
    return Path(os.path.expanduser(AGENT_TMP_DIR))


def agent_tmp_dir_command() -> str:
    """The same directory as the shell sees it (``$HOME`` stays a variable, never becomes ``/home/x``)."""
    raw = AGENT_TMP_DIR.replace("\\", "/")
    return "$HOME" + raw[1:] if raw.startswith("~") else raw


def ensure_agent_tmp_dir(path: str | os.PathLike | None = None) -> Path:
    """Create the agent scratch directory (mode 700) if absent; never raises.

    A failed ``mkdir``/``chmod`` is not fatal: the tab still starts with the variable set, and the next
    launch tries again. Nothing is ever deleted here.
    """
    target = Path(path) if path is not None else agent_tmp_dir()
    try:
        target.mkdir(parents=True, exist_ok=True)
        os.chmod(target, 0o700)
    except OSError:
        pass
    return target


def route_agent(command: str) -> str:
    """Which agent CLI a launch command runs: ``codex`` / ``opencode`` / ``claude`` / ``""`` (unknown).

    ``CLAUDE_CODE_SIMPLE=1`` does not read as ``claude`` (a word boundary needs a non-word char, and ``_``
    is a word char), so the Go seats are still detected by the ``claude`` word in the command itself.
    """
    low = str(command or "").casefold()
    for kind in ("codex", "opencode", "claude"):
        if re.search(r"(?:^|[\s;|&(`])" + kind + r"\b", low):
            return kind
    return ""


def tmp_env_prefix(command: str, agent: str = "") -> str:
    """Prefix a tab command with the temp-dir variables; never doubles a variable the command already sets.

    ``TMPDIR`` goes to every agent (all three CLIs honour it — it is plain POSIX). ``CLAUDE_CODE_TMPDIR``
    is Claude Code's own variable and goes to Claude Code routes only; Codex and OpenCode get ``TMPDIR``
    alone so an unrelated CLI never sees a variable it does not know.
    """
    command = str(command or "")
    if os.name == "nt":  # a Windows tab shell is PowerShell; POSIX `VAR=x cmd` fails there, and /tmp is no RAM disk
        return command
    kind = (agent or route_agent(command)).strip().casefold()
    path = agent_tmp_dir_command()
    parts: list[str] = []
    if not TMPDIR_ASSIGN_RE.search(command):
        parts.append(f'TMPDIR="{path}"')
    if kind == "claude" and not CLAUDE_TMPDIR_ASSIGN_RE.search(command):
        parts.append(f'CLAUDE_CODE_TMPDIR="{path}"')
    if not parts:
        return command
    return " ".join(parts) + " " + command




def compose_command(command: str, keys: bool, keys_file_raw: str, agent: str = "") -> str:
    """The shell line for a tab: the temp-dir variables, then (with ``keys``) the keys file sourced in front.

    The variables go immediately before the agent command, never before ``set -a``: an assignment prefixed
    to a builtin applies to that one command and never reaches the CLI.
    """
    command = tmp_env_prefix(command.strip(), agent)
    if keys:
        raw = keys_file_raw.replace("\\", "/")
        if raw.startswith("~"):
            raw = "$HOME" + raw[1:]
        command = f'set -a; . "{raw}"; set +a; ' + command
    return command


ENV_ASSIGN_PREFIX_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
ENV_AS_COMMAND_RE = re.compile(r"(?:^|[;&|])\s*env(?:[\s;&|]|$)")


def windows_shell_problem(command: str, keys: bool = False, shell_windows: str = "") -> str:
    """One line naming why ``command`` cannot start in a Windows tab; ``""`` when it can.

    A non-empty ``shell_windows`` is always fine: the tab is then a POSIX shell, so any line works.
    Otherwise the line is a problem when ``keys`` is true (``compose_command`` prepends the POSIX
    ``set -a; . <file>; set +a;``), when the stripped line opens with a ``NAME=value`` prefix, when it
    uses ``env`` as a command, or when it chains with ``&&``/``||`` (PowerShell 5 has neither).
    The caller refuses the launch instead of opening a tab that prints an error and does nothing.
    """
    if str(shell_windows or "").strip():
        return ""
    line = str(command or "").strip()
    if keys:
        why = 'the `set -a; . <keys file>; set +a;` prefix (keys = true) is POSIX shell syntax'
    elif ENV_ASSIGN_PREFIX_RE.match(line):
        why = "a `NAME=value` command prefix is POSIX shell syntax, not a PowerShell command"
    elif ENV_AS_COMMAND_RE.search(line):
        why = "`env` as a command does not exist in PowerShell"
    elif "&&" in line or "||" in line:
        why = "`&&` / `||` do not chain commands in PowerShell 5"
    else:
        return ""
    return ('POSIX-only tab command on Windows: %s; set shell_windows = "git-bash" on this row, '
            'or rewrite the line for PowerShell' % why)


# ---------------------------------------------------------------- Claude Code Remote Control
# Vibe signature anywhere in the tail window: the banner, the hosted label, a Vibe
# model id (zai-glm-…) or the DeepSeek status divider (DeepSeek V4…) on the box —
# any of these proves the seat is a Vibe seat.
_VIBE_SIGNATURE_RE = re.compile(r"Mistral Vibe|\(Mistral Hosted\)|zai-glm-|DeepSeek V\d")


def _ctx_footer(row: str) -> bool:
    return ("ctx" in row and bool(re.search(r"\d[\d.,]*[kKmM]?\s*/\d", row) or re.search(r"\d\s?%", row)))


def vibe_composer(screen: str) -> bool:
    r"""Recognize the empty Vibe 3 composer even when Orca has no agent identity."""
    lines = [line.strip() for line in _tail(screen, 6).splitlines()]
    vibe_signature = _VIBE_SIGNATURE_RE.search(screen) is not None
    return any(line == ">" and i > 0 and vibe_signature
               and "auto approve" in lines[i - 1].replace("-", " ")
               and any(_ctx_footer(footer) for footer in lines[i + 1:])
               for i, line in enumerate(lines))


def claude_composer(screen: str) -> bool:
    """True when a rendered screen shows Claude Code's composer (``❯`` line plus its status bar)."""
    lines = [line.rstrip() for line in str(screen or "").splitlines() if line.strip()]
    has_prompt = any(line.lstrip().startswith("❯") for line in lines[-8:])
    has_status = any("bypass permissions" in line or "for shortcuts" in line or "⏵⏵" in line
                     for line in lines[-6:])
    return has_prompt and has_status


CODEX_TUI_RE = re.compile(r"Ask Codex to do anything|← for agents|Queued follow-up inputs")
OPENCODE_TUI_RE = re.compile(r"ctrl\+p commands|shift\+tab agents|Build auto ·")


def _screen_rows(screen: str, lines: int) -> list[str]:
    return [row.strip() for row in _tail(screen, lines).splitlines()]


def vibe_box(screen: str) -> bool:
    r"""The empty box is `vibe_composer`; this is the same box under the same chrome (the `auto approve`
    divider directly above it, a Vibe signature on the screen, a ctx footer below it) once a draft,
    a steering queue or a paste has put text inside it."""
    rows = _screen_rows(screen, 6)
    return any(row.startswith(">") and i > 0 and "auto approve" in rows[i - 1].replace("-", " ")
               and _VIBE_SIGNATURE_RE.search(screen)
               and any(_ctx_footer(footer) for footer in rows[i + 1:])
               for i, row in enumerate(rows))


def codex_composer(screen: str) -> bool:
    """Codex's `›` prompt row together with Codex's own chrome — empty, busy or holding a draft."""
    return (any(row.startswith("\u203a") for row in _screen_rows(screen, 12))
            and bool(CODEX_TUI_RE.search(screen)))


def opencode_composer(screen: str) -> bool:
    """OpenCode's `┃` box with its `ctrl+p commands` footer — empty, busy or holding a paste."""
    return (any(row.startswith("\u2503") for row in _screen_rows(screen, 12))
            and bool(OPENCODE_TUI_RE.search(screen)))


def agent_tui_screen(screen: str) -> bool:
    """True when the pane provably holds an agent TUI, whether idle, working or with text in its box."""
    return bool(vibe_composer(screen) or claude_composer(screen) or vibe_box(screen)
                or codex_composer(screen) or opencode_composer(screen))


# Orca 1.4.314 answers without a `draft` field, so
# the text the owner is typing is read from the screen too: the box between the last two rules of the pane.
_COMPOSER_PLACEHOLDER_RE = re.compile(r'Try "[^"\n]*"')     # Claude Code's own hint in the empty box of a new session


def composer_text(screen: str) -> str:
    """What stands in the composer box on the screen: Claude Code's `\u276f` row, its `!` shell mode, Vibe's `>` row.

    "" = an empty box, the CLI's placeholder, or no box on the screen (then only Orca's `draft` field can tell)."""
    rows = str(screen or "").splitlines()
    place = _composer_box(rows)
    if place is None:
        return ""
    box = [row.strip() for row in rows[place[0]:place[1]]]
    if box[0][0] != "!":  # an empty shell-mode box is not free either: typed text would run as a command
        box[0] = box[0][1:]
    text = "\n".join(box).strip()
    return "" if _COMPOSER_PLACEHOLDER_RE.fullmatch(text) else text


def _status_bar(screen: str) -> str:
    lines = [line.rstrip() for line in str(screen or "").splitlines() if line.strip()]
    for line in reversed(lines[-8:]):
        if "bypass permissions" in line or "⏵⏵" in line or "for shortcuts" in line:
            return line
    return ""


def rc_is_on(screen: str) -> bool:
    """Remote Control is on: the status bar ends with ``/rc``, or its connected-session menu is open."""
    if "Disconnect this session" in screen and "Remote Control" in screen:
        return True
    if "/remote-control is active" in screen:
        return True
    return _status_bar(screen).endswith(RC_STATUS_MARK)


def rc_is_masked(screen: str) -> bool:
    """Background work (``1 shell``, ``2 monitors``) replaces ``/rc`` in the status bar: unknown, not off.

    Typing ``/remote-control`` on a connected pane opens the Disconnect menu over the owner's chat, so a masked bar
    is never answered with a keypress.
    """
    return bool(re.search(r"(?:^|[ ,])\d+ (?:shell|monitor|agent|background)", _status_bar(screen)))


# ---------------------------------------------------------------- the Guardian
class Guardian:
    """One watchdog instance. All side effects go through ``orca``, ``clock``, ``sleep``, git and probes."""

    def __init__(
        self,
        config: GuardianConfig | None = None,
        *,
        orca: Callable[..., dict] = _run_orca,
        clock: Callable[[], float] = time.time,
        runtime: str | os.PathLike | None = None,
        project: str | os.PathLike | None = None,
        sleep: Callable[[float], None] = time.sleep,
        probe_runner: Callable[[str, dict, float], int] = default_probe_runner,
        git_runner: Callable[[Path, list[str]], tuple[int, str, str]] = default_git_runner,
        config_loader: Callable[[], GuardianConfig] | None = None,
        token: str = "",
        machine: Callable[[], Machine] = read_machine,
        temp_probe: Callable[[], TempProbe] = probe_temp_writable,
        tmp_usage_probe: Callable[[], TmpUsage] = read_tmp_usage,
        popen: Callable[..., object] = subprocess.Popen,
        tmp_sweep_dir: str | None = None,
    ) -> None:
        self.config = config or GuardianConfig()
        self.machine = machine
        self.temp_probe = temp_probe
        self.tmp_usage_probe = tmp_usage_probe
        self.tmp_sweep_dir = tmp_sweep_dir
        self.popen = popen                    # the launch seam: tests pass a fake, never a real spawn
        self.orca = orca
        self.clock = clock
        self.sleep = sleep
        self.probe_runner = probe_runner
        self.git_runner = git_runner
        self.config_loader = config_loader
        self.token = token
        self.project = Path(project) if project else paths.PROJECT
        self.project_posix = Path(self.project).resolve().as_posix()
        self.runtime = Path(runtime) if runtime else runtime_dir()
        self.log_path = self.runtime / "guardian.log"
        self.heartbeat_path = self.runtime / "guardian.json"
        self.pid_path = self.runtime / "guardian.pid"
        self.state_path = self.runtime / STATE_FILE
        self.handover_path = self.project / "work" / "agents" / "state" / "HANDOVER.md"
        self.checkpoint_path = self.runtime / "producer-checkpoint.json"

        self.actions: list[dict] = []
        self.screens: dict[str, str] = {}        # handle -> last stable screen hash
        self.changed_at: dict[str, float] = {}   # handle -> epoch of last stable-screen change
        self.lead_nudged: dict[str, float] = {}  # "<lane>:<kind>" -> epoch of the last line typed to that lead
        self.lead_rotate: dict[str, dict] = {}   # lead handle -> {"asks", "last", "reported"}
        self.lead_absent: dict[str, tuple[int, int]] = {}  # lane -> (live lane tabs, unread rows) while its lead is gone
        self.lead_dry: dict[str, dict] = {}
        self.nudged_at: dict[str, float] = {}    # handle -> epoch of last nudge to that tab
        self.codex_receipts: dict[str, dict[str, str]] = {}
        self.promise_nudged_at: float | None = None
        self.steered_at: dict[str, float] = {}   # handle -> epoch of last queue-release Enter ("Enter to steer")
        self.mailbox_since: tuple[int, float] | None = None  # (cursor, epoch it was first seen lagging the log)
        self.dialog: dict[str, dict] = {}        # handle -> {attempts, at} for dialog fixes
        self.quote_ignores: dict[str, tuple[str, int]] = {}  # handle -> (screen text, consecutive quote-ignores)
        self.limit_hits: dict[str, int] = {}     # handle -> consecutive ticks showing a limit message
        self._librarian_schedule_checked = 0.0
        self._ghost_seen: dict[str, tuple[str, int]] = {}
        self._librarian_schedule_process = None
        self.incident_at: dict[str, float] = {}  # incident key -> epoch last logged (rate limit)
        self.consecutive_errors = 0
        self.last_error = ""
        self._cfg_mtime: float | None = None
        self._view_cache: dict[str, tuple[str, str]] = {}
        self._probe_cache: dict[str, tuple[float, bool]] = {}
        self._verdict: LoadVerdict | None = None   # this tick's reading of the machine limits
        self._machine: Machine | None = None
        self._seat_status_pass: list[tuple[Seat, int]] | None = None
        self._launch_procs: dict[str, object] = {}  # queue line -> the `worker.py launch` Popen spawned for it
        self._temp: TempProbe | None = None        # this tick's one real write into the temp volume
        self._disk: dict | None = None
        self._temp_episode = False                 # a temp-full incident is open for the current episode
        self._tmp_usage: TmpUsage | None = None    # this tick's /tmp pressure reading (read-only)
        self._tmp_high_episode = False             # a tmp-high incident is open for the current episode
        self._inventory_state = "unknown"
        self.state = self._load_state()
        self._repair_state(self.clock())
        if self.config_loader:
            self._cfg_mtime = self._config_mtime()

    # ------------------------------------------------------------ state
    def _load_state(self) -> dict:
        data = _read_json(self.state_path)
        state = {
            "binding": data.get("binding") if isinstance(data.get("binding"), dict) else None,
            "rotation": data.get("rotation", None),
            "routes": data.get("routes") if isinstance(data.get("routes"), dict) else {},
            "retired": [str(h) for h in data.get("retired", [])] if isinstance(data.get("retired"), list) else [],
            "pendingClose": data.get("pendingClose") if isinstance(data.get("pendingClose"), list) else [],
            "sleeping": data.get("sleeping", {}),
            "incidents": data.get("incidents") if isinstance(data.get("incidents"), list) else [],
            DISK_INCIDENTS: data.get(DISK_INCIDENTS) if isinstance(data.get(DISK_INCIDENTS), list) else [],
            "absentTicks": int(data.get("absentTicks") or 0),
            "launchRetryAt": float(data.get("launchRetryAt") or 0.0),
            "launchFailures": int(data.get("launchFailures") or 0),
            "remoteControl": data.get("remoteControl") if isinstance(data.get("remoteControl"), dict) else {},
            "queue": data.get("queue", {}),
            "seatSleep": data.get("seatSleep", {}),
            "maintAt": data.get("maintAt", {}),
            "poolState": data.get("poolState", None),
            "rosterResets": data.get("rosterResets", {}),
            "queueWait": data.get("queueWait", {}),
        }
        return state

    def _repair_state(self, now: float) -> None:
        """Validate persisted sections before any consumer reads them; repair a whole malformed section."""
        def number(value):
            return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

        def records(value, valid):
            return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, dict) and valid(v)
                                                  for k, v in value.items())

        validators = {
            "rotation": (None, lambda v: v is None or isinstance(v, dict)
                         and v.get("phase") == "asked" and isinstance(v.get("handle"), str)
                         and number(v.get("askedAt"))
                         and all(number(v[k]) for k in ("asks", "lastAskAt") if k in v)),
            "queue": ({}, lambda v: records(v, lambda r: r.get("status") in
                      ("pending", "launching", "launched", "closed", "failed")
                      and ("attempts" not in r or isinstance(r["attempts"], int) and r["attempts"] >= 0)
                      and all(isinstance(r[k], str) for k in ("task", "handle", "seat", "at", "closedAt") if k in r))),
            "sleeping": ({}, lambda v: records(v, lambda r: number(r.get("wakeAt"))
                         and r.get("kind") in ("worker", "lead", "producer"))),
            "maintAt": ({}, lambda v: isinstance(v, dict) and all(isinstance(k, str)
                         and (n is None or number(n) or (k == "nextSeat" and isinstance(n, str))
                              or (k == "ownerGrants" and isinstance(n, dict) and all(
                                  isinstance(seat, str) and isinstance(grant, dict)
                                  and all(isinstance(name, str) and number(stamp) for name, stamp in grant.items())
                                  for seat, grant in n.items())))
                         for k, n in v.items())),
            "poolState": (None, lambda v: v is None or isinstance(v, dict) and number(v.get("at"))
                          and isinstance(v.get("pools"), dict)
                          and all(v["pools"].get(k, "unknown") in allowed for k, allowed in
                                  (("codex", ("alive", "dead", "unknown")),
                                   ("claude", ("alive", "burned", "unknown"))))
                          and isinstance(v["pools"].get("go", {}), dict)
                          and all(x in ("alive", "limited", "expired", "unknown")
                                  for x in v["pools"].get("go", {}).values())),
            "rosterResets": ({}, lambda v: records(v, lambda r: r.get("status") in
                             ("waiting", "restored") and isinstance(r.get("name"), str))),
            "seatSleep": ({}, lambda v: records(v, lambda r: number(r.get("until")))),
            "queueWait": ({}, lambda v: isinstance(v, dict) and all(isinstance(k, str) and isinstance(n, str)
                                                                     for k, n in v.items())),
        }
        repaired = []
        for name, (default, valid) in validators.items():
            try:
                ok = valid(self.state.get(name))
            except (TypeError, ValueError, OverflowError):
                ok = False
            if not ok:
                self.state[name] = default
                repaired.append(name)
        for name in repaired:
            self._incident("state-repaired", f"reset malformed section: {name}", now=now,
                           key=f"state-repaired:{name}", every=0)
        if repaired:
            self._save_state()

    def _record_tick_error(self, exc: Exception, now: float) -> None:
        frames = traceback.extract_tb(exc.__traceback__)
        frame = frames[-1] if frames else None
        where = f"{Path(frame.filename).name}:{frame.lineno} {frame.name}" if frame else "unknown frame"
        # Incidents retain at most 200 characters: reserve space for the actionable last frame.
        label = f"{type(exc).__name__}: "
        suffix = f" [{where}]"
        budget = max(0, 200 - len(label) - len(suffix))
        detail = label + str(exc)[:budget] + suffix
        self.consecutive_errors = self.consecutive_errors + 1 if detail == self.last_error else 1
        self.last_error = detail
        self._tick_failed = True
        self._action("tick-error", detail=detail)
        if self.consecutive_errors == 3:
            self._incident("tick-error-repeat", detail, now=now, every=0)

    def _step(self, callback, *args):
        """Keep unrelated chores running after a failed step."""
        try:
            return callback(*args)
        except Exception as exc:  # noqa: BLE001 - watchdog steps must be independent
            self._record_tick_error(exc, self.clock())
            return None

    def _save_state(self, *, required: bool = False) -> None:
        try:
            _write_json(self.state_path, self.state)
        except OSError:
            if required:
                raise
            # Observations are best-effort. Launches require a durable state before acting.

    @property
    def binding(self) -> dict | None:
        return self.state["binding"]

    @property
    def producer_handle(self) -> str | None:
        binding = self.binding
        return str(binding["handle"]) if binding and binding.get("handle") else None

    @property
    def producer_started_at(self) -> float | None:
        binding = self.binding
        return float(binding["startedAt"]) if binding and binding.get("startedAt") is not None else None

    # ------------------------------------------------------------ logging / heartbeat
    def _write_log(self, row: dict) -> None:
        try:
            self.runtime.mkdir(parents=True, exist_ok=True)
            try:
                if self.log_path.stat().st_size > self.config.log_max_bytes:
                    for index in (2, 1):
                        older = self.log_path.with_name(f"guardian.log.{index}")
                        newer = self.log_path.with_name(f"guardian.log.{index - 1}") if index > 1 else self.log_path
                        if newer.exists():
                            os.replace(newer, older)
            except OSError:
                pass
            with self.log_path.open("a", encoding="utf-8") as stream:
                stream.write(
                    f"{row.get('at', '?')} {row.get('kind', '?')} "
                    f"{row.get('handle') or '-'} {row.get('detail', '')}\n"
                )
        except OSError:
            pass  # a logging aid must never kill the tick

    def _action(self, kind: str, *, handle: str | None = None, detail: str = "") -> dict:
        row = {"at": _iso(self.clock()), "kind": kind, "handle": handle, "detail": detail}
        self.actions.append(row)
        del self.actions[:-ACTION_KEEP]
        self._write_log(row)
        return row

    def _incident(self, kind: str, detail: str, *, now: float, key: str = "", every: float = 600.0,
                  owner: str = "") -> None:
        r"""A visible, rate-limited problem the Guardian cannot fix itself (shown by ``status``)."""
        key = key or kind
        last = self.incident_at.get(key)
        if last is not None and now - last < every:
            return
        self.incident_at[key] = now
        self._action(f"incident-{kind}", detail=detail)
        slot = DISK_INCIDENTS if owner == "disk" else "incidents"
        incidents = self.state.get(slot)
        if not isinstance(incidents, list):
            incidents = self.state[slot] = []
        incidents.append({"at": _iso(now), "kind": kind, "detail": detail[:200]})
        del incidents[:-INCIDENT_KEEP]
        self._save_state()

    def _write_heartbeat(self, autonomy: bool, last_tick: float) -> None:
        if not getattr(self, "_tick_failed", False):
            self.consecutive_errors, self.last_error = 0, ""
        binding = self.binding or {}
        sleeping = [
            {"handle": handle, **{k: v for k, v in entry.items() if k != "text"}}
            for handle, entry in self.state["sleeping"].items()
        ]
        rotation = self.state.get("rotation") or {}
        _write_json(
            self.heartbeat_path,
            {
                "pid": os.getpid(),
                "token": self.token,
                "lastTick": _iso(last_tick),
                "lastTickEpoch": last_tick,
                "intervalSeconds": self.config.interval_seconds,
                "autonomy": autonomy,
                "inventory": self._inventory_state,
                "producerHandle": binding.get("handle"),
                "route": binding.get("route"),
                "generation": binding.get("generation"),
                "bootstrapped": binding.get("bootstrapped"),
                "rotation": rotation.get("phase"),
                "sleeping": sleeping,
                "degraded": bool(self.consecutive_errors),
                "consecutiveErrors": self.consecutive_errors,
                "lastError": self.last_error,
                "machine": self._machine_row(),
                "remoteControl": {h: r.get("state") for h, r in self.state["remoteControl"].items()},
                "incidents": incident_rows(self.state, 5),
                "actions": self.actions[-5:],
            },
        )

    def _machine_row(self) -> dict | None:
        verdict, machine, temp = self._verdict, self._machine, self._temp
        if verdict is None and temp is None:
            return None
        reasons = list(verdict.block) if verdict else []
        if temp is not None and temp.ok is False and temp.full:
            reason = temp_reason(temp)
            if reason not in reasons:
                reasons.append(reason)
        return {"freeRamGb": machine.free_ram_gb if machine else None, "cpuPercent": machine.cpu_percent if machine else None,
                "busy": bool(reasons), "reasons": reasons,
                "swapUsedGb": machine.swap_used_gb if machine else None,
                "memoryFullStall10sPercent": machine.memory_stall_percent if machine else None,
                "tempWritable": None if temp is None else temp.ok,
                "tempError": temp.error if temp is not None else ""}

    # ------------------------------------------------------------ config reload
    def _config_mtime(self) -> float | None:
        try:
            return (self.project / "producer.toml").stat().st_mtime
        except OSError:
            return None

    def _maybe_reload(self, now: float) -> None:
        if not self.config_loader:
            return
        mtime = self._config_mtime()
        if mtime == self._cfg_mtime:
            return
        self._cfg_mtime = mtime
        try:
            self.config = self.config_loader()
        except ConfigError as exc:
            self._incident("config-invalid", f"{exc}; keeping the previous configuration", now=now)
            return
        self._action("config-reloaded", detail=f"{len(self.config.effective_routes())} route(s)")

    # ------------------------------------------------------------ orca wrappers
    def _view(self, handle: str, *, fresh: bool = False) -> tuple[str, str]:
        if not fresh and handle in self._view_cache:
            return self._view_cache[handle]
        payload = self.orca("terminal", "read", "--terminal", handle, "--screen", allow_error=True)
        text, draft = _screen_parts(payload)
        if not text and not draft:
            payload = self.orca("terminal", "read", "--terminal", handle, allow_error=True)
            text, draft = _screen_parts(payload)
        self._view_cache[handle] = (text, draft)
        return text, draft

    def _read_screen(self, handle: str, *, fresh: bool = False) -> str:
        text, draft = self._view(handle, fresh=fresh)
        return text + ("\n" + draft if draft else "")

    def _vibe_ready(self, screen: str) -> bool:
        return any(seat.vibe_composer for seat in self.config.roster) and vibe_composer(screen)

    def agent_input_available(self, handle: str, screen: str) -> bool:
        """Verify the pane can still accept agent input even when its PTY survived the agent."""
        row = _unwrap(self.orca("terminal", "show", "--terminal", handle, allow_error=True)).get("terminal")
        if not isinstance(row, dict) or row.get("handle") != handle or not row.get("connected"):
            return False
        last = _tail(screen, 1).rstrip()
        shell_prompt = last.endswith(("$", "#")) and _shell_title(last[:-1].rstrip())
        return (row.get("writable") is not False and not shell_prompt
                and bool(row.get("agentIdentity") or agent_tui_screen(screen)
                         or self._vibe_ready(screen)))

    def wait_agent_ready(self, handle: str, seconds: float) -> bool:
        try:
            payload = self.orca("terminal", "wait", "--terminal", handle, "--for", "tui-idle",
                                "--timeout-ms", str(int(seconds * 1000)))
        except orca_cli.OrcaCliError:
            payload = {}
        wait = _unwrap(payload).get("wait")
        ready = isinstance(wait, dict) and wait.get("satisfied") is True and wait.get("status") == "running"
        screen, draft = self._view(handle, fresh=True)
        for _ in range(3):
            if not POPUP_DISMISS_RE.search(_tail(screen, 12)):
                break
            self.orca("terminal", "send", "--terminal", handle, "--text", "\x1b", timeout=60)
            self._view_cache.pop(handle, None)
            self.sleep(2.0)
            screen, draft = self._view(handle, fresh=True)
        if not ready and (draft.strip() or not self._vibe_ready(screen)):
            return False
        return self.agent_input_available(handle, screen)

    def _codex_producer(self, handle: str | None) -> bool:
        if not handle or handle != self.producer_handle:
            return False
        route = self._route((self.binding or {}).get("route"))
        return bool(route and (route.agent or route_agent(route.command)) == "codex")

    def _composer_free(self, handle: str) -> bool:
        text, draft = self._view(handle, fresh=True)
        if self._codex_producer(handle):
            return _codex_prompt_free(text, draft)
        return not draft.strip() and not _has_pasted(text) and not composer_text(text)

    def _type(self, handle: str, text: str, *, menu: bool = False) -> bool:
        """Paste one line and submit it. False = somebody's text stands in the composer, and nothing was sent.

        The draft is read again right before the paste (a check three Orca calls earlier let a nudge join the
        owner's half-written message). ``menu``: a key for an open dialog, where the prompt row is the menu cursor."""
        if not self.agent_input_available(handle, self._view(handle, fresh=True)[0]):
            raise orca_cli.OrcaCliError(f"{handle}: agent TUI unavailable before sending input")
        screen, draft = self._view(handle, fresh=True)
        if draft.strip() or (not menu and composer_text(screen)):
            self._action("draft-preserved", handle=handle, detail="text in the composer: nothing typed")
            return False
        self.orca("terminal", "send", "--terminal", handle, "--text", text, timeout=60)
        self.orca("terminal", "send", "--terminal", handle, "--enter", timeout=60)
        self._view_cache.pop(handle, None)
        return True

    def _codex_prompt(self, handle: str, text: str) -> bool:
        """One atomic prompt. Reobserve an uncertain receipt only by its original ID."""
        if not self.agent_input_available(handle, self._view(handle, fresh=True)[0]):
            return False
        if not self._composer_free(handle):
            return False
        pending = self.codex_receipts.setdefault(handle, {})
        args = ["terminal", "send", "--terminal", handle, "--text", text, "--enter", "--wait-submit", "5"]
        if text in pending:
            if not pending[text]:
                return False  # ambiguous transport, no safe replay ID
            args.extend(["--retry-request", pending[text]])
        pending.setdefault(text, "")
        try:
            result = _unwrap(self.orca(*args, timeout=60))
        finally:
            self._view_cache.pop(handle, None)
        request = _find_key(result, "requestId") or pending[text]
        pending[text] = request
        if _turn_started(result):
            del pending[text]
            return True
        self._incident("codex-submit-unconfirmed", f"{handle} request {request or 'unknown'}: no turn receipt",
                       now=self.clock(), key="codex-submit-" + handle)
        return False

    def _type_checked(self, handle: str, text: str) -> bool:
        """Check Codex Producer receipts. Other TUIs retain their composer and queue checks."""
        if self._codex_producer(handle):
            return self._codex_prompt(handle, text)
        if not self._type(handle, text):
            return False
        snippet = _alnum(text)[:30]
        if not snippet:
            return True
        for _ in range(2):
            self.sleep(2.0)
            screen, draft = self._view(handle, fresh=True)
            if snippet not in _alnum(draft):
                # Vibe: the text left the composer but sits in the QUEUE behind the running turn; release it.
                if not draft.strip() and STEER_RE.search(_tail(screen, 8)):
                    self.orca("terminal", "send", "--terminal", handle, "--enter", timeout=60)
                    self._view_cache.pop(handle, None)
                return True
            if _is_busy(screen) and not claude_composer(screen):  # Tab queues a line in Codex and submits nothing in Claude
                self.orca("terminal", "send", "--terminal", handle, "--text", "\t", timeout=60)
            else:
                self.orca("terminal", "send", "--terminal", handle, "--enter", timeout=60)
            self._view_cache.pop(handle, None)
        return True

    def _release_queue(self, handle: str, screen: str, now: float) -> bool:
        if self._codex_producer(handle) or not STEER_RE.search(_tail(screen, 8)):
            return False
        last = self.steered_at.get(handle)
        if last is not None and now - last < 45.0:
            return False
        text, draft = self._view(handle)
        if draft.strip() or _has_pasted(text):
            return False  # somebody is typing here: never press Enter over a draft
        self.orca("terminal", "send", "--terminal", handle, "--enter", timeout=60)
        self._view_cache.pop(handle, None)
        self.steered_at[handle] = now
        self._action("steer-queued", handle=handle, detail="queued message behind a running turn released (Enter to steer)")
        return True

    def _mailbox_lag(self) -> tuple[int, int]:
        """(complete lines in the actionable mailbox log, the Producer's cursor). Unhandled = lines - cursor."""
        try:
            lines = (self.runtime / "mailbox" / "actionable.jsonl").read_bytes().count(b"\n")
        except OSError:
            return 0, 0
        try:
            raw = (self.runtime / "actionable.cursor").read_text(encoding="utf-8").split()
        except OSError:
            return lines, lines  # no cursor yet: the Producer's own kickoff, never guessed here
        return lines, (int(raw[0]) if raw and raw[0].isdigit() else lines)

    def _producer_backlog(self, lines: int, cursor: int) -> int:
        if lines - cursor <= 0:
            return 0
        try:
            import mailbox_cursor
            _mark, mine = mailbox_cursor.new_rows(self.runtime / "mailbox" / "actionable.jsonl", self.runtime / "actionable.cursor")
        except Exception:  # noqa: BLE001 - fail open: count every line as before
            return lines - cursor
        return sum(1 for _n, row in mine if "ack only]" not in str(row.get("subject") or ""))

    def _order_step(self, now: float) -> None:
        """Once a day `tools/order_check.py` in a process of its own; what it found is an incident and one line to the Producer."""
        tool, page = self.project / "tools" / "order_check.py", self.runtime / "order.json"
        child = getattr(self, "_order_child", None)
        if child is not None:
            if child.poll() is None:
                if now - self._order_started > ORDER_TIMEOUT:
                    child.kill()
                return
            self._order_child = None
            out = self.runtime / "order.txt"
            lines = out.read_text(encoding="utf-8", errors="replace").splitlines() if out.is_file() else []
            found = lines[:-1] if child.returncode == 1 and lines and lines[-1].startswith("order: ") else []
            if child.returncode not in (0, 1) or (child.returncode == 1 and not found):
                found = [f"the order check itself failed (exit {child.returncode}): python tools/order_check.py"]
            _write_json(page, {"at": self._order_started, "found": found, "told": not found})
            if found:
                self._incident("order", f"{len(found)} thing(s) out of order, first: {found[0]}", now=now, every=0.0)
            return
        last = _read_json(page).get("at")
        if not tool.is_file() or (isinstance(last, (int, float)) and 0 <= now - last < ORDER_SECONDS):
            return
        self.runtime.mkdir(parents=True, exist_ok=True)
        with open(self.runtime / "order.txt", "wb") as out:
            self._order_child = self.popen([sys.executable, str(tool)], cwd=self.project, stdout=out,
                                           stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        self._order_started = now

    def _order_nudge(self, handle: str, now: float) -> bool:
        """Tell an idle Producer once what the daily order check found."""
        page = self.runtime / "order.json"
        state = _read_json(page)
        found = state.get("found")
        if state.get("told") is not False or not isinstance(found, list) or not found:
            return False
        if not self._can_nudge(handle, now, 300.0) or not self._composer_free(handle):
            return False
        if not self._type_checked(handle, f"GUARDIAN ORDER: {len(found)} thing(s) out of order, first: {str(found[0])[:200]} "
                                          "- run `python tools/order_check.py` and repair or queue each line."):
            return False
        _write_json(page, {**state, "told": True})
        self.nudged_at[handle] = now
        self._action("order-nudge", handle=handle, detail=str(len(found)))
        return True

    def _promise_nudge(self, handle: str, now: float) -> bool:
        """Ask an idle Producer to sweep its promises when the register says a sweep is due."""
        import producer_selfcheck

        if self.promise_nudged_at is not None and now - self.promise_nudged_at < producer_selfcheck.SWEEP_SECONDS:
            return False
        if not self._can_nudge(handle, now, 300.0) or not self._composer_free(handle):
            return False
        state_path = self.project / producer_selfcheck.STATE.relative_to(paths.PROJECT)
        if not state_path.is_file() or not producer_selfcheck.due(producer_selfcheck.load(state_path), now):
            return False
        if not self._type_checked(handle, producer_selfcheck.NUDGE):
            return False
        self.nudged_at[handle] = now
        self.promise_nudged_at = now
        self._action("promise-sweep-nudge", handle=handle)
        return True

    def _mailbox_nudge(self, handle: str, idle_for: float, now: float) -> bool:
        r"""Wake a Producer that left Worker deliveries unread: cursor stuck AND screen quiet for the lag window."""
        lines, cursor = self._mailbox_lag()
        backlog = self._producer_backlog(lines, cursor)
        if backlog <= 0:
            self.mailbox_since = None
            return False
        if self.mailbox_since is None or self.mailbox_since[0] != cursor:
            self.mailbox_since = (cursor, now)
        lag = self.config.mailbox_lag_minutes * 60.0
        waited = now - self.mailbox_since[1]
        if waited < lag or idle_for < lag or not self._can_nudge(handle, now, 300.0) or not self._composer_free(handle):
            return False
        entries = "entry" if backlog == 1 else "entries"
        message = (
            f"GUARDIAN: {backlog} actionable mailbox {entries} unhandled for {int(waited // 60)} min (cursor {cursor}, "
            f"log {lines}). Run `python tools/mailbox_cursor.py`, handle each (accept, queue the next task, refill the "
            f"roster), then `python tools/mailbox_cursor.py ack {lines}`. Never block longer than 5 minutes in one wait.")
        if self._codex_producer(handle):
            message = (f"GUARDIAN: mailbox pending after cursor {cursor}. Run python tools/mailbox_cursor.py, "
                       "verify and acknowledge each delivery, refill the queue and checkpoint.")
        sent = self._type_checked(handle, message)
        self.nudged_at[handle] = now
        if not sent:
            return False
        self._action("mailbox-nudge", handle=handle, detail=f"{backlog} unhandled after cursor {cursor} for {int(waited)}s")
        return True







    def _close(self, handle: str) -> bool:
        try:
            self.orca("terminal", "close", "--terminal", handle, "--tab", timeout=90)
        except Exception:  # noqa: BLE001 - reported to the caller, never swallowed silently
            return False
        return True

    # ------------------------------------------------------------ inventory and ownership
    def _inventory(self) -> list[dict] | None:
        """This project's connected-or-not terminal rows, or ``None`` when the list is unverifiable."""
        try:
            payload = self.orca("terminal", "list", "--worktree", f"path:{self.project_posix}", "--limit", "500")
        except Exception as exc:
            self._inventory_error = f"{type(exc).__name__}: {exc}"[:160]
            return None
        rows = _terminals(payload)
        if rows is None:
            self._inventory_error = "terminal list returned no 'terminals' array"
            return None
        mine = _norm_path(self.project_posix)
        return [row for row in rows if _norm_path(row.get("worktreePath")) == mine]

    def _is_agent(self, row: dict) -> bool:
        """A pane running an agent CLI; a confirmed shell prompt is not an agent."""
        if "agentIdentity" not in row:
            handle = str(row.get("handle") or "")
            title = str(row.get("title") or "")
            if handle and _shell_title(title):
                return not _confirmed_shell_prompt(title, self._read_screen(handle))
            return True
        return bool(row.get("agentIdentity"))

    def _queue_handles(self) -> set[str]:
        """Handles of queue lines this Guardian launched and still tracks (launching / launched)."""
        return {str(rec.get("handle")) for rec in self.state["queue"].values()
                if rec.get("handle") and rec.get("status") in ("launching", "launched")}

    def _live_dispatch_handles(self) -> set[str] | None:
        r"""Handles with an active Orca Dispatch (orchestration worker-list --terminal-state active), or None when the list cannot be read."""
        run = paths.resolve_run()
        if not run:
            return None
        args = ["orchestration", "worker-list", "--run", run, "--terminal-state", "active", "--full"]
        handles: set[str] = set()
        cursors: set[str] = set()
        try:
            while True:
                page = _unwrap(self.orca(*args))
                workers = page.get("workers")
                if not isinstance(workers, list):
                    return None
                for worker in workers:
                    if not isinstance(worker, dict):
                        continue
                    handle = str(worker.get("agentTerminalHandle") or worker.get("terminal") or "")
                    if handle:
                        handles.add(handle)
                page_info = page.get("page") if isinstance(page.get("page"), dict) else {}
                cursor = str(page_info.get("nextCursor") or page.get("nextCursor") or "")
                if not cursor:
                    return handles
                if cursor in cursors:
                    return None
                cursors.add(cursor)
                args = args[:7] + ["--cursor", cursor]
        except Exception:  # noqa: BLE001 - unverifiable: never close on a guess
            return None

    def _ghost_queue_handles(self) -> set[str]:
        """Handles named by any queue line record (or a tracked queue launch)."""
        return {str(rec.get("handle")) for rec in self.state["queue"].values() if rec.get("handle")} | self._queue_handles()

    def _is_lead_tab(self, row: dict) -> bool:
        """A configured lead seat's tab (launch-ledger seat, queue record seat, or the seat's title prefix)."""
        leads = [lead for lead in getattr(self.config, "leads", None) or [] if getattr(lead, "enabled", True)]
        if not leads:
            return False
        seats = {str(lead.seat) for lead in leads}
        handle = str(row.get("handle") or "")
        ledger = self._launch_ledger()
        if handle in ledger and str(ledger[handle].get("seat") or "") in seats:
            return True
        for rec in self.state["queue"].values():
            if str(rec.get("handle") or "") == handle and str(rec.get("seat") or "") in seats:
                return True
        prefixes = {seat.title_prefix for seat in getattr(self.config, "roster", None) or [] if seat.name in seats}
        title = str(row.get("title") or "").casefold().strip()
        for prefix in prefixes:
            prefix = str(prefix).casefold().strip()
            if prefix and (title == prefix or title.startswith((prefix + " ", prefix + "\u00b7", prefix + " \u00b7"))):
                return True
        return False

    def _ghost_uncertain(self, handle: str, why: str, now: float) -> None:
        """Not certain = never closed, log only (one line per episode)."""
        self._incident("ghost-seat-kept", f"{handle}: {why} - not closed", now=now,
                       key=f"ghost-kept:{handle}", every=6 * 3600.0)

    def _close_ghost_seats(self, inventory: list[dict] | None, now: float) -> list[str]:
        """Close a tab Orca resumed by itself (``claude --resume``), seen on two sweeps in a row.

        ALL must hold: the process is ``claude --resume <id>``, this Guardian did not launch the terminal, it is
        not the bound Producer, not Blitz/the owner's tab, not a live Dispatch, a lead or a queue line, the last
        message is not the owner's own and the composer is empty. Two consecutive sweeps with the same incarnation
        close it (at most ten a sweep) and write one line each. Unreadable inventory = no action; anything
        unverifiable = kept and logged only.
        """
        if not getattr(self.config, "ghost_seats_close", True):
            self._ghost_seen = {}
            return []
        if not isinstance(inventory, list):
            return []
        producer = self.producer_handle
        ledger = self._launch_ledger()
        queue = self._ghost_queue_handles()
        retired = set(self.state["retired"])
        dispatches: set[str] | None = None
        dispatches_loaded = False
        seen: dict[str, tuple[str, int]] = {}
        closed: list[str] = []
        for row in inventory:
            if not isinstance(row, dict):
                continue
            handle, inc = str(row.get("handle") or ""), str(row.get("incarnationId") or "")
            if not (handle and inc and row.get("connected")):
                continue
            if handle == producer or handle in retired:
                continue
            if handle in ledger or handle in queue or self._ignored(row) or self._is_lead_tab(row):
                continue
            if not dispatches_loaded:
                dispatches = self._live_dispatch_handles()
                dispatches_loaded = True
            if dispatches is None:
                self._ghost_uncertain(handle, "live Dispatch list unreadable", now)
                continue
            if handle in dispatches:
                continue
            agent = str(row.get("agentIdentity") or "").casefold()
            if agent and agent != "claude":
                continue
            try:
                text, draft = self._view(handle, fresh=True)
            except Exception:  # noqa: BLE001 - unverifiable: close nothing
                self._ghost_uncertain(handle, "screen unreadable", now)
                continue
            if not str(text or "").strip():
                self._ghost_uncertain(handle, "screen empty", now)
                continue
            composer = _ghost_composer_text(text)
            if composer is None:
                self._ghost_uncertain(handle, "composer unreadable", now)
                continue
            if _is_busy(text) or str(draft or "").strip() or composer:
                continue
            if _ghost_owner_message_last(text):
                continue
            proc, why = _ghost_process(handle)
            if why:
                self._ghost_uncertain(handle, why, now)
                continue
            if not proc or not proc.get("session"):
                continue  # not a `claude --resume <id>` process: not a ghost
            if proc.get("startedAt") and time.time() - proc["startedAt"] < GHOST_SEAT_MIN_AGE:
                continue
            verdict, why = _ghost_session_verdict(proc["session"], proc.get("startedAt"), self.project_posix)
            if verdict is not True:
                self._ghost_uncertain(handle, why or "session not provably ours", now)
                continue
            old = self._ghost_seen.get(handle)
            count = (old[1] + 1) if old and old[0] == inc else 1
            if count < 2:
                seen[handle] = (inc, count)
                continue
            if len(closed) >= GHOST_SEAT_CLOSE_MAX:
                seen[handle] = (inc, count)
                continue
            if not self._close(handle):
                self._ghost_uncertain(handle, "close refused", now)
                continue
            closed.append(handle)
            self._action("ghost-seat-closed", handle=handle, detail=str(row.get("title") or ""))
        self._ghost_seen = seen
        return closed

    def _ignored(self, row: dict) -> bool:
        r"""The owner's own tabs (title token)."""
        if str(row.get("handle")) in self._queue_handles():
            return False
        launched = self._launch_ledger().get(str(row.get("handle")))
        if launched is not None:
            created = str(launched.get("title") or "").casefold().strip()
            return any(created.startswith(token.casefold()) for token in self.config.ignore_titles if token)
        title = str(row.get("title", "")).casefold()
        return any(token.casefold() in title for token in self.config.ignore_titles if token)

    def _idle_kept_now(self) -> set[str]:
        r"""Re-read fresh on every call: a kept tab that picks up work is busy again and is counted again. An unreadable
        screen keeps the tab counted, exactly as before the rule existed."""
        kept: set[str] = set()
        for handle in read_idle_kept(self.runtime):
            try:
                text = self._view(handle, fresh=True)[0]
            except Exception:  # noqa: BLE001 -- an unreadable tab is counted, never silently dropped
                continue
            if screen_is_idle(text):
                kept.add(handle)
        return kept

    def _others(self, inventory: list[dict], producer_handle: str | None) -> list[dict]:
        """Connected agent panes of this project that are neither the Producer, retired, the owner's, nor a kept idle tab."""
        retired = set(self.state["retired"])
        kept = self._idle_kept_now()
        return [
            row for row in inventory
            if row.get("connected") and str(row.get("handle")) != producer_handle
            and str(row.get("handle")) not in retired and str(row.get("handle")) not in kept
            and self._is_agent(row) and not self._ignored(row)
        ]

    def _prune(self, inventory: list[dict]) -> None:
        live = {str(row.get("handle")) for row in inventory}
        for table in (self.screens, self.changed_at, self.nudged_at, self.steered_at, self.dialog, self.limit_hits,
                      self.codex_receipts):
            for handle in [h for h in table if h not in live]:
                del table[handle]
        retired = [h for h in self.state["retired"] if h in live]
        if retired != self.state["retired"]:
            self.state["retired"] = retired
        rc = self.state["remoteControl"]
        for handle in [h for h in rc if h not in live]:
            del rc[handle]

    # ------------------------------------------------------------ routes
    def _route(self, name: str | None) -> Route | None:
        for route in self.config.effective_routes():
            if route.name == name:
                return route
        return None

    def _route_state(self, name: str) -> dict:
        status = self.state["routes"].setdefault(name, {})
        # The CLI never races the daemon by rewriting its state: explicit enable requests are durable separately.
        if status.get("dead"):
            enabled_at = _read_json(self.runtime / ROUTE_ENABLE_FILE).get(name, 0)
            if float(enabled_at) > float(status.get("deadAt") or 0):
                for key in ("dead", "deadAt", "limitedAt", "until"):
                    status.pop(key, None)
                self._probe_cache.pop(name, None)
        return status

    def _keys_env(self) -> dict[str, str]:
        return load_keys_env(Path(os.path.expanduser(self.config.keys_file_raw)))

    def probe(self, route: Route, now: float, *, force: bool = False) -> bool | None:
        r"""Probe a route (cached ``probe_ttl_seconds``). ``None`` = no probe ran."""
        if not route.probe or not route.enabled:
            return None
        cached = self._probe_cache.get(route.name)
        if cached and not force and now - cached[0] < self.config.probe_ttl_seconds:
            return cached[1]
        code = self.probe_runner(route.probe, self._keys_env(), route.probe_timeout)
        ok = code == 0
        self._probe_cache[route.name] = (now, ok)
        status = self._route_state(route.name)
        status["probeAt"], status["probeOk"] = now, ok
        return ok

    def _route_available(self, route: Route, now: float) -> bool:
        if not route.enabled:
            return False
        status = self._route_state(route.name)
        if status.get("dead"):
            return False
        limited_at = status.get("limitedAt")
        if limited_at is not None:
            until = status.get("until")
            ready = float(until) if until is not None else float(limited_at) + self.config.recover_seconds
            if now < ready:
                return False
            if route.probe and not self.probe(route, now):
                return False
            status.pop("limitedAt", None)
            status.pop("until", None)
            self._action("route-recovered", detail=route.name)
            self._save_state()
            return True
        return self.probe(route, now) is not False

    def pick_route(self, reason: str, now: float, current: str | None = None) -> Route | None:
        """The route to launch on: ``rotation``/``start`` take the best available (so a recovered higher route
        is returned to); ``death`` tries the current route first; ``limit`` skips the one that just limited."""
        ordered = list(self.config.effective_routes())
        if reason == "death" and current:
            ordered.sort(key=lambda route: route.name != current)
        for route in ordered:
            if self._route_available(route, now):
                return route
        return None

    def mark_limited(self, route_name: str, now: float, until: float | None, *, dead: bool = False) -> None:
        status = self._route_state(route_name)
        status["limitedAt"] = now
        if dead:
            status["dead"] = True
            status.setdefault("deadAt", now)
        if until is not None and not status.get("dead"):
            status["until"] = until
        else:
            status.pop("until", None)
        self._save_state()

    def _launch_command(self, route: Route) -> str:
        command = route.command.strip()
        autonomy = bool(read_autonomy(self.runtime).get("enabled"))
        if autonomy and route.args_unattended:
            command += " " + route.args_unattended
        return compose_command(command, route.keys, self.config.keys_file_raw, agent=route.agent)

    # ------------------------------------------------------------ discovery
    def _resolve_producer(self, inventory: list[dict], now: float) -> tuple[str, dict | None]:
        """``found`` / ``absent`` / ``ambiguous`` for the bound Producer pane."""
        binding = self.binding
        if binding and binding.get("handle"):
            for row in inventory:
                if str(row.get("handle")) != binding["handle"]:
                    continue
                incarnation = binding.get("incarnationId")
                if incarnation and row.get("incarnationId") and row["incarnationId"] != incarnation:
                    break  # same handle, new process: not the seat we launched
                if not row.get("connected"):
                    break
                if not incarnation and row.get("incarnationId"):
                    binding["incarnationId"] = row["incarnationId"]  # learn it once
                    self._save_state()
                return "found", row
            return "absent", None
        # Never bound (first run, or state lost): adopt a single, unambiguous, project-owned titled pane.
        want = self.config.producer_title.casefold()
        retired = set(self.state["retired"])
        candidates = [
            row for row in inventory
            if row.get("connected") and want in str(row.get("title", "")).casefold()
            and str(row.get("handle")) not in retired and self._is_agent(row) and not self._ignored(row)
        ]
        if len(candidates) > 1:
            return "ambiguous", None
        if not candidates:
            return "absent", None
        row = candidates[0]
        routes = self.config.effective_routes()
        self.state["binding"] = {
            "handle": str(row.get("handle")),
            "incarnationId": row.get("incarnationId") or "",
            "title": str(row.get("title", "")),
            "route": routes[0].name if routes else "",
            "startedAt": now,
            "generation": 1,
            "bootstrapped": True,
            "bootstrapAttempts": 0,
            "adopted": True,
        }
        self._save_state()
        self._action("adopt", handle=str(row.get("handle")), detail="single titled pane in this project")
        return "found", row

    def _launch_ledger(self, limit: int = 400) -> dict[str, dict]:
        r"""handle -> {seat, task, title} from worker.py's launch ledger."""
        path = self.runtime / "worker-launches.jsonl"
        try:
            lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
        except OSError:
            return {}
        ledger: dict[str, dict] = {}
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or not row.get("handle") or not row.get("ok"):
                continue
            ledger[str(row["handle"])] = {
                "seat": str(row.get("route") or ""), "task": str(row.get("task") or ""),
                "title": str(row.get("title") or ""), "at": str(row.get("at") or ""),
            }
        return ledger

    # ------------------------------------------------------------ roster flex (slice B)
    def _flex_counts(self, now: float | None = None) -> dict[str, int]:
        flex = self.config.roster_flex
        if not flex.enabled:
            return {}
        when = self.clock() if now is None else now
        try:
            entry = self.state.get("poolState")
            pools = None
            note = ""
            if not isinstance(entry, dict) or not isinstance(entry.get("pools"), dict):
                note = "flex failed open: no pool state yet"
            elif when - float(entry.get("at") or 0.0) > flex.stale_seconds:
                note = f"flex failed open: pool state stale ({int(when - float(entry.get('at') or 0.0))}s old)"
            else:
                pools = entry["pools"]
            counts, reasons = effective_roster(self.config.roster, pools, flex) if not note else ({}, {"*": note})
            if "*" in reasons:
                if "no pool state yet" not in reasons["*"]:
                    self._incident("roster-flex", reasons["*"], now=when, key="roster-flex", every=1800.0)
                counts = {}
            signature = json.dumps([counts, reasons], sort_keys=True)
            if signature != getattr(self, "_flex_signature", None):
                self._flex_signature = signature
                self._action("roster-flex", detail=("; ".join(
                    f"{name} {counts.get(name, '-')} ({text})" for name, text in sorted(reasons.items())) or "no change")[:200])
            return counts
        except Exception as exc:  # noqa: BLE001 - fail open: the written count is always a safe answer
            try:
                self._incident("roster-flex", f"flex failed open: {type(exc).__name__}: {exc}"[:200], now=when,
                               key="roster-flex", every=1800.0)
            except Exception:  # noqa: BLE001
                pass
            return {}

    def _probe_reset_pool(self, usage_route: str) -> str:
        """Run the read-only usage probe; only an explicit usable row means live."""
        proc = subprocess.run(  # noqa: S603 - this project's read-only usage.py
            [sys.executable, str(self.project / "tools" / "usage.py"), "--json"],
            cwd=str(self.project), capture_output=True, text=True, timeout=180, check=False)
        if proc.returncode != 0:
            return "unknown"
        payload = json.loads(proc.stdout)
        rows = payload.get("routes") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return "unknown"
        for row in rows:
            if not isinstance(row, dict) or str(row.get("route") or "") != usage_route:
                continue
            state = row.get("state")
            if state == "ok":
                return "alive"
            if state in ("limited", "expired", "error", "unavailable"):
                return "dead"
            return "unknown"
        return "unknown"

    def _roster_reset_step(self, now: float) -> None:
        r"""at reset + 5 min probe first, then restore the owner's per-pool counts once."""
        entries = self.state["rosterResets"]
        for policy in self.config.pool_resets:
            key = pool_reset_key(policy)
            previous = entries.get(key)
            same_reset = isinstance(previous, dict) and previous.get("resetAt") == policy.reset_at
            if same_reset and previous.get("status") == "restored":
                continue
            if now < policy.reset_at + RESET_RESTORE_DELAY_SECONDS:
                continue
            if same_reset and now - float(previous.get("probeAt") or 0.0) < RESET_PROBE_INTERVAL_SECONDS:
                continue
            try:
                live = self._probe_reset_pool(policy.usage_route)
            except Exception as exc:  # noqa: BLE001 - a probe must never break roster maintenance
                live = "unknown"
                self._incident("roster-reset-probe", f"{policy.name}: {type(exc).__name__}: {exc}"[:200],
                               now=now, key=key, every=1800.0)
            entries[key] = {"key": key, "name": policy.name, "status": "waiting", "at": now,
                            "resetAt": policy.reset_at, "probe": live, "probeAt": now}
            if live != "alive":
                self._incident("roster-reset-waiting", f"{policy.name}: probe {live}; counts unchanged",
                               now=now, key=key, every=1800.0)
                self._save_state()
                continue
            try:
                path = Path(self.project) / "producer.toml"
                text = path.read_text(encoding="utf-8")
                _write_toml_checked(path, restore_roster_counts(text, policy.counts))
                counts = {seat.name: seat.count for seat in self.config.roster}
                counts.update(policy.counts)
                for seat in self.config.roster:
                    seat.count = counts[seat.name]
            except (OSError, KeyError, ValueError) as exc:
                entries[key]["status"] = "waiting"
                self._incident("roster-reset-write", f"{policy.name}: {exc}", now=now,
                               key=key, every=1800.0)
                self._save_state()
                continue
            entries[key]["status"] = "restored"
            self._save_state()
            line = (f"{_iso(now)} {policy.name}: restored " +
                    ", ".join(f"{seat}={count}" for seat, count in sorted(policy.counts.items())) +
                    " after live usage.py probe\n")
            with (Path(self.runtime) / "owner-resets.log").open("a", encoding="utf-8") as stream:
                stream.write(line)
            self._action("roster-reset", detail=line.strip())

    def _flex_refresh(self, now: float) -> None:
        """Keep ``state.poolState`` fresh: harvest a finished ``tools/usage.py --json`` run, start the next one."""
        flex = self.config.roster_flex
        if not flex.enabled:
            return
        try:
            maint = self.state["maintAt"]
            tmp = self.runtime / POOL_USAGE_TMP
            pid = maint.get("poolPid")
            if pid:
                if self._proc_alive(pid) and now - float(maint.get("poolSpawn") or 0.0) < 900.0:
                    return
                maint["poolPid"] = None
                rows = _read_json(tmp).get("routes")
                if isinstance(rows, list):
                    self.state["poolState"] = {"at": now, "pools": pool_state_from_usage(rows, flex.claude_burn_pct)}
                else:
                    self._incident("roster-flex", "flex failed open: tools/usage.py gave no readable rows", now=now,
                                   key="roster-flex-probe", every=1800.0)
                self._save_state()
            if maint.get("poolSpawn") is not None and now - float(maint["poolSpawn"]) < flex.refresh_seconds:
                return
            maint["poolSpawn"] = now
            self.runtime.mkdir(parents=True, exist_ok=True)
            with tmp.open("wb") as stream:
                proc = subprocess.Popen(  # noqa: S603 - argv is this project's own usage.py
                    [sys.executable, str(self.project / "tools" / "usage.py"), "--json"], cwd=str(self.project),
                    stdout=stream, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                    start_new_session=(os.name != "nt"))
            maint["poolPid"] = proc.pid
            self._save_state()
        except Exception as exc:  # noqa: BLE001 - the pool probe must never break the tick
            self._incident("roster-flex", f"flex probe failed: {type(exc).__name__}: {exc}"[:200], now=now,
                           key="roster-flex-probe", every=1800.0)

    def _seat_status(self, others: list[dict]) -> list[tuple[Seat, int]]:
        ledger = self._launch_ledger()
        for rec in self.state["queue"].values():
            if rec.get("status") == "launched" and rec.get("handle"):
                ledger.setdefault(rec["handle"], rec)
        live = {str(row.get("handle")): row for row in others}
        status: list[tuple[Seat, int]] = []
        flex_counts = self._flex_counts()
        for seat in self.config.roster:
            effective = flex_counts.get(seat.name, seat.count)
            if effective != seat.count:
                seat = replace(seat, count=effective)
            prefix = seat.title_prefix.casefold()
            handles = {handle for handle, row in live.items() if handle not in ledger
                       and re.match(re.escape(prefix) + r"(?:$|[\s·|:#-])",
                                    str(row.get("title", "")).casefold())}
            handles |= {handle for handle, rec in ledger.items() if handle in live and rec.get("seat") == seat.name}
            reserved = sum(1 for rec in self.state["queue"].values()
                           if rec.get("status") == "launching" and rec.get("seat") == seat.name)
            status.append((seat, len(handles) + reserved))
        return status

    def _seat_awake(self, seat: Seat, now: float) -> bool:
        entry = self.state["seatSleep"].get(seat.name)
        if not entry:
            return True
        if now >= float(entry.get("until") or 0.0):
            self.state["seatSleep"].pop(seat.name, None)
            self._save_state()
            self._action("seat-awake", detail=f"{seat.name} (limit reset)")
            return True
        return False

    def _short_seats(self, seat_status: list[tuple[Seat, int]], now: float | None = None) -> list[tuple[Seat, int]]:
        when = self.clock() if now is None else now
        return [(seat, live) for seat, live in seat_status if live < seat.count and self._seat_awake(seat, when)]

    def _surplus_seats(self, seat_status: list[tuple[Seat, int]]) -> list[tuple[Seat, int]]:
        return [(seat, live) for seat, live in seat_status if live > seat.count]

    def _note_change(self, handle: str, screen: str, now: float) -> bool:
        """Return whether the (spinner-normalised) screen changed since last seen; update the change clock."""
        digest = _screen_digest(screen)
        previous = self.screens.get(handle)
        if previous == digest:
            self.changed_at.setdefault(handle, now)
            return False
        self.screens[handle] = digest
        self.changed_at[handle] = now
        return True

    def _pool_hold(self, others: list[dict], now: float | None = None) -> bool:
        r"""True when a seat sleeps on a pool limit and every live Worker tab either sleeps on it or is busy."""
        if not self.state.get("seatSleep"):
            return False
        sleeping = {h for h, e in self.state.get("sleeping", {}).items() if e.get("kind") == "worker"}
        handles = {str(o.get("handle")) for o in others}
        if not handles:
            return False
        awake = handles - sleeping
        if awake and now is None:
            return False
        return all(_is_busy(self._read_screen(h)) or not self._is_idle(h, now, self.config.worker_idle_seconds)
                   for h in awake)

    def _can_nudge(self, handle: str, now: float, window: float) -> bool:
        if hooks.owner_wrote_recently(self.runtime, handle, now):
            return False  # the owner is in this conversation: machine text waits
        last = self.nudged_at.get(handle)
        return last is None or now - last >= window

    def _is_idle(self, handle: str, now: float, window: float) -> bool:
        return handle in self.changed_at and now - self.changed_at[handle] >= window

    # ------------------------------------------------------------ handover proof
    def handover_proof(self, since: float) -> tuple[bool, str]:
        """Has HANDOVER been rewritten since ``since`` AND committed (and the checkpoint refreshed)?"""
        try:
            mtime = self.handover_path.stat().st_mtime
        except OSError:
            return False, "HANDOVER.md not found"
        if mtime < since:
            return False, "HANDOVER not rewritten since the request"
        if self.config.require_checkpoint:
            try:
                if self.checkpoint_path.stat().st_mtime < since:
                    return False, "checkpoint not refreshed since the request"
            except OSError:
                return False, "checkpoint missing"
        relative = self.handover_path.relative_to(self.project).as_posix()
        code, out, err = self.git_runner(self.project, ["rev-parse", "--is-inside-work-tree"])
        if code != 0 or out.strip() != "true":
            if "not a git repository" in (err or "").lower():
                return True, "no git repository; HANDOVER mtime only"
            return False, f"git unavailable: {(err or out).strip()[:80]}"
        code, out, err = self.git_runner(self.project, ["status", "--porcelain", "--", relative])
        if code != 0:
            return False, f"git status failed: {err.strip()[:80]}"
        if out.strip():
            return False, "HANDOVER has uncommitted changes"
        return True, "HANDOVER committed"

    # ------------------------------------------------------------ launch + bootstrap
    def _brief_path(self) -> Path:
        """The project's brief page, named for the owner's language (`paths.PAGE_NAMES`), never a hard-coded name."""
        language = "ru"
        try:
            import tomllib
            data = tomllib.loads((self.project / "producer.toml").read_text(encoding="utf-8"))
            language = str((data.get("project") or {}).get("owner_language") or "ru").strip().lower()
        except (OSError, ValueError):
            pass
        preferred = "en" if language.startswith("en") else "ru"
        names = [paths.PAGE_NAMES[preferred]["brief"]]
        names += [table["brief"] for table in paths.PAGE_NAMES.values() if table["brief"] not in names]
        candidates = [self.project / "work" / name for name in names]
        return next((c for c in candidates if c.exists()), candidates[0])

    def brief_is_empty(self) -> bool:
        r"""Resolves the page by the owner's language and tests the status line alone, so a filled brief
        that keeps the phrase somewhere else does not keep re-triggering the kickoff note."""
        try:
            text = self._brief_path().read_text(encoding="utf-8")
        except OSError:
            return True
        if not text.strip():
            return True
        status = ""
        for line in text.splitlines():
            stripped = line.lstrip("_*# ").strip().casefold()
            if stripped.startswith(("статус", "status")):
                status = stripped
                break
        return "не заполнен" in status or "not filled" in status

    def _bootstrap_text(self, binding: dict) -> str:
        prompt = self.config.bootstrap_prompt.strip()
        note = str(binding.get("note") or "").strip()
        if self.brief_is_empty():
            note = (KICKOFF_NOTE + " " + note).strip()
        return (prompt + (" " + note if note else "")).strip()

    def _reason_note(self, reason: str, route: Route, proof: tuple[bool, str] | None) -> str:
        parts = {
            "limit": "Previous seat hit its limit; resume from HANDOVER.",
            "death": "Previous seat died; resume from HANDOVER.",
            "rotation": "Previous seat rotated at its age limit; HANDOVER is committed; resume from it.",
            "wake": "Previous seat hit its limit and the limit has reset; resume from HANDOVER.",
            "recover": "Previous seat was asleep on a limit; this route is available again; resume from HANDOVER.",
            "start": "",
        }.get(reason, "")
        if reason in ("death", "limit", "wake", "recover") and proof is not None and not proof[0]:
            parts += " No fresh committed HANDOVER was found; reconcile from the Run and git log."
        if route.name:
            parts += f" You are running on route {route.name}."
        return parts.strip()

    def _launch(self, route: Route, reason: str, now: float, old: dict | None = None,
                need_proof_since: float | None = None) -> str | None:
        temp = self.temp_reading()
        if temp.ok is False and temp.full and reason in ("rotation", "rotation-recovery"):
            # A rotation can wait: the old Producer is alive. A Producer that is gone is still launched over a full
            # volume, because nobody else can free the space; Worker tabs stop at `_maintenance_step`.
            # The probe is memoised, so this is the tick's single write.
            self._action("launch-blocked-temp", detail=f"route={route.name} reason={reason}: {temp.error}")
            return None
        previous = self.binding or {}
        proof = None
        if reason in ("death", "limit", "wake", "recover"):
            since = previous.get("startedAt") if previous.get("startedAt") is not None else 0.0
            proof = self.handover_proof(float(since))
        ensure_agent_tmp_dir()
        command = self._launch_command(route)
        if os.name == "nt":
            problem = windows_shell_problem(command, route.keys, route.shell_windows)
            if problem:
                self._action("launch-refused-shell", detail=f"route={route.name} reason={reason}: {problem}")
                return None
        args = [
            "terminal", "create", "--worktree", f"path:{self.project_posix}",
            "--title", route.title or self.config.producer_title,
            "--command", command,
        ]
        if os.name == "nt" and route.shell_windows:
            args += ["--shell", route.shell_windows]
        self._save_state(required=True)
        payload = self.orca(*args, allow_error=True)
        handle = _first_handle(_unwrap(payload)) or _first_handle(payload)
        if not handle:
            self._defer_launch(now)
            self._action("launch-failed", detail=f"route={route.name} orca returned no handle")
            return None
        if previous.get("handle") and previous["handle"] != handle:
            retired = self.state["retired"]
            if str(previous["handle"]) not in retired:
                retired.append(str(previous["handle"]))
            del retired[:-RETIRED_KEEP]
        self.state["binding"] = {
            "handle": handle,
            "incarnationId": _find_key(_unwrap(payload), "incarnationId") or "",
            "title": route.title or self.config.producer_title,
            "route": route.name,
            "startedAt": now,
            "generation": int(previous.get("generation") or 0) + 1,
            "bootstrapped": False,
            "bootstrapAttempts": 0,
            "reason": reason,
            "note": self._reason_note(reason, route, proof),
            "run": paths.resolve_run(),
        }
        if reason == "rotation-recovery":
            self.binding["note"] += (
                f" Stalled rotation: you are the sole successor of {previous['handle']}. "
                "Its tab was retained for unsaved state. Read the last committed HANDOVER with git show "
                "HEAD:work/agents/state/HANDOVER.md, reconcile pending edits, checkpoint, Run tasks and mailbox, "
                "then take ownership and continue automatically."
            )
        if reason in ("rotation", "rotation-recovery") and self.binding["run"]:
            self.binding["note"] += f" Resume existing Run {self.binding['run']}."
        self.state["rotation"] = None
        self.state["absentTicks"] = 0
        if old is not None:
            self.state["pendingClose"].append({
                "handle": str(old.get("handle")),
                "needProof": need_proof_since is not None,
                "since": need_proof_since,
            })
        self._save_state(required=True)
        self.screens.pop(handle, None)
        self.changed_at.pop(handle, None)
        self._action("launch", handle=handle, detail=f"route={route.name} reason={reason}")
        if not self._ensure_bootstrapped(now):
            self._defer_launch(now)
        return handle

    def _defer_launch(self, now: float) -> None:
        failures = int(self.state.get("launchFailures", 0)) + 1
        self.state["launchFailures"] = failures
        self.state["launchRetryAt"] = now + min(60.0 * 2 ** min(failures - 1, 4), 900.0)
        self._save_state()

    def _bootstrap_exhausted(self) -> bool:
        binding = self.binding or {}
        return int(binding.get("bootstrapAttempts", 0)) >= self.config.bootstrap_max_attempts

    def _infer_bootstrapped(self, inventory: list[dict], handle: str, now: float) -> bool:
        binding = self.binding
        if not binding or binding.get("bootstrapped"):
            return bool(binding)
        evidence = ""
        if _is_busy(self._read_screen(handle, fresh=True)):
            evidence = "busy TUI"
        else:
            started = binding.get("startedAt")
            since = float(now if started is None else started)
            evidence = self._seat_record_evidence(handle, since) or self._seat_commit_evidence(handle, since)
        if not evidence:
            return False
        binding["bootstrapped"] = True
        binding["bootstrapInferred"] = evidence
        self.state.update(launchFailures=0, launchRetryAt=0.0)
        self._save_state()
        self._action("bootstrap-inferred", handle=handle,
                     detail=f"{evidence}; brief receipt never seen after attempt {binding.get('bootstrapAttempts', 0)}")
        return True

    def _seat_record_evidence(self, handle: str, since: float) -> str:
        """A `producer.py checkpoint` / `bind-run` record written by THIS handle at or after ``since`` (ISO seconds)."""
        checkpoint = _read_json(self.checkpoint_path)
        at = _epoch(checkpoint.get("createdAt"))
        if str(checkpoint.get("handle") or "") == handle and at >= int(since):
            return f"checkpoint by this seat at {_iso(at)}"
        supervisor = _read_json(self.runtime / paths.SUPERVISOR.name)
        at = _epoch(supervisor.get("boundAt"))
        if str(supervisor.get("activeHandle") or "") == handle and at >= int(since):
            return f"bind-run by this seat at {_iso(at)}"
        return ""

    def _seat_commit_evidence(self, handle: str, since: float) -> str:
        """A commit after ``since`` whose `Orca-Terminal:` trailer names THIS handle (a bare commit is anyone's)."""
        code, out, _err = self.git_runner(self.project, [
            "log", "-50", "--format=%ct%x09%(trailers:key=Orca-Terminal,valueonly,separator=%x2C)", "HEAD"])
        if code != 0:
            return ""
        for line in out.splitlines():
            stamp, _tab, trailers = line.partition("\t")
            if not stamp.strip().isdigit() or float(stamp) <= since:
                continue
            if handle in {value.strip() for value in trailers.split(",")}:
                return f"commit by this seat at {_iso(float(stamp))}"
        return ""

    def _ensure_bootstrapped(self, now: float) -> bool:
        """Type the bootstrap brief and wait for a receipt on a FRESH screen. A send is not a launch."""
        binding = self.binding
        if not binding or binding.get("bootstrapped"):
            return True
        handle = str(binding["handle"])
        prompt = self._bootstrap_text(binding)
        if not prompt:
            binding["bootstrapped"] = True
            self.state.update(launchFailures=0, launchRetryAt=0.0)
            self._save_state()
            return True
        if int(binding.get("bootstrapAttempts", 0)) >= self.config.bootstrap_max_attempts:
            self._incident("bootstrap-failed", f"{handle}: brief not confirmed after "
                           f"{self.config.bootstrap_max_attempts} attempts; maintenance continues (queue launches, "
                           "reaping, mailbox and idle nudges run on the bound seat)",
                           now=now, key=f"bootstrap:{handle}", every=1800.0)
            return False
        binding["bootstrapAttempts"] = int(binding.get("bootstrapAttempts", 0)) + 1
        if not self.wait_agent_ready(handle, BOOTSTRAP_WAIT_MS / 1000.0):
            self._save_state()
            self._action("bootstrap-unverified", handle=handle, detail="agent TUI did not reach a verified idle prompt")
            return False
        self._remote_control_launch(handle, now)
        if not self.agent_input_available(handle, self._view(handle, fresh=True)[0]):
            self._save_state()
            self._action("bootstrap-unverified", handle=handle, detail="agent TUI unavailable before sending the brief")
            return False
        snippet = _alnum(prompt)[:30]
        deadline = self.config.bootstrap_receipt_seconds
        waited = 0.0
        pressed_enter = False
        if not self._type(handle, prompt):
            screen, draft = self._view(handle)
            held = draft + composer_text(screen)
            if int(binding["bootstrapAttempts"]) < 2 or not (_has_pasted(held) or snippet in _alnum(held)):
                binding["bootstrapAttempts"] = int(binding["bootstrapAttempts"]) - 1  # not a try: the owner is typing here
                self._save_state()
                self._incident("bootstrap-draft", f"{handle}: the brief waits, somebody's text stands in the composer",
                               now=now, key=f"bootstrap-draft:{handle}", every=1800.0)
                return False
            # An earlier paste of this very brief never left the composer: submit it, do not paste a second copy.
            self.orca("terminal", "send", "--terminal", handle, "--enter", timeout=60)
            self._view_cache.pop(handle, None)
            pressed_enter = True
        while True:
            text, draft = self._view(handle, fresh=True)
            if not self.agent_input_available(handle, text):
                break
            pasted = _has_pasted(text) or bool(draft.strip())
            seen = snippet and snippet in _alnum(text)
            if not pasted and (seen or _is_busy(text)):
                binding["bootstrapped"] = True
                self.state.update(launchFailures=0, launchRetryAt=0.0)
                self._save_state()
                self._action("bootstrap-verified", handle=handle, detail=f"attempt {binding['bootstrapAttempts']}")
                return True
            if pasted and not pressed_enter:
                # The paste is still in the composer: submit it once, then keep watching.
                self.orca("terminal", "send", "--terminal", handle, "--enter", timeout=60)
                self._view_cache.pop(handle, None)
                pressed_enter = True
            if waited >= deadline:
                break
            self.sleep(3.0)
            waited += 3.0
        self._save_state()
        self._action("bootstrap-unverified", handle=handle, detail=f"attempt {binding['bootstrapAttempts']}")
        return False

    def _process_pending_close(self, inventory: list[dict], now: float) -> None:
        """Close an old seat only once its successor is bootstrapped and (if required) HANDOVER is committed."""
        binding = self.binding
        if not self.state["pendingClose"]:
            return
        live = {str(row.get("handle")): row for row in inventory}
        remaining = []
        for item in self.state["pendingClose"]:
            handle = str(item.get("handle"))
            if handle not in live:
                stamp = hooks.turn_stamp_file(self.runtime, handle)
                if stamp:
                    stamp.unlink(missing_ok=True)  # the turn stamp goes with the tab
                continue  # gone: confirmed
            if not binding or not binding.get("bootstrapped"):
                remaining.append(item)
                continue
            if item.get("closeSentAt") and now - float(item["closeSentAt"]) < 120.0:
                remaining.append(item)
                continue
            if item.get("needProof"):
                ok, why = self.handover_proof(float(item.get("since") or 0.0))
                if not ok:
                    self._incident("close-deferred", f"{handle} left open: {why}", now=now, key=f"close:{handle}", every=1800.0)
                    remaining.append(item)
                    continue
            if item.get("needProof") and not self._composer_free(handle):
                remaining.append(item)
                continue
            screen = self._read_screen(handle, fresh=True)
            if _background_work(screen):
                first = float(item.setdefault("bgDeferredSince", now))
                cap = SHELL_CLOSE_CAP if _only_shells(screen) else BACKGROUND_CLOSE_CAP
                if now - first < cap:
                    self._incident("close-deferred-background",
                                   f"{handle} left open: the old seat still runs background agents/shells (closing kills them)",
                                   now=now, key=f"closebg:{handle}", every=1800.0)
                    remaining.append(item)
                    continue
                self._incident("close-background-cap", f"{handle} closed with background work still running after "
                               f"{int(cap // 60)} min", now=now, key=f"closebgcap:{handle}")
            if hooks.turn_open(self.runtime, handle, now):  # last, right before the close: the owner may have just written
                first = float(item.setdefault("turnDeferredSince", now))
                if now - first < TURN_CLOSE_CAP:
                    self._incident("close-deferred-turn", f"{handle} left open: the old seat is still answering",
                                   now=now, key=f"closeturn:{handle}", every=1800.0)
                    remaining.append(item)
                    continue
                self._incident("close-turn-cap", f"{handle} closed with its turn still open after "
                               f"{int(TURN_CLOSE_CAP // 60)} min", now=now, key=f"closeturncap:{handle}")
            else:
                item.pop("turnDeferredSince", None)
            if self._close(handle):
                item["closeSentAt"] = now
                self._action("rotate-close", handle=handle, detail="successor is up")
            else:
                self._incident("close-failed", f"could not close {handle}", now=now, key=f"closefail:{handle}")
            remaining.append(item)
        self.state["pendingClose"] = remaining
        self._save_state()

    # ------------------------------------------------------------ dialogs
    def _fix_dialogs(self, inventory: list[dict], producer_handle: str | None, now: float) -> None:
        """Fix the CURRENT provider dialog on agent panes; bounded retries with backoff, never on a shell."""
        retired = set(self.state["retired"])
        for row in inventory:
            if not row.get("connected") or not self._is_agent(row) or self._ignored(row):
                continue
            handle = str(row.get("handle"))
            if not handle or handle in retired:
                continue
            text, draft = self._view(handle)
            tail = _tail(text, 14)
            lost = CONNECTION_LOST_RE.search(_tail(text, 8))
            switch = None if lost else MODEL_SWITCH_RE.search(tail)
            state = self.dialog.setdefault(handle, {"attempts": 0, "at": None})
            if not lost and not switch:
                state["attempts"], state["at"] = 0, None
                continue
            attempts = int(state["attempts"])
            if attempts >= 6:
                self._incident("dialog-persistent", f"{handle}: dialog still showing after {attempts} fixes",
                               now=now, key=f"dialog:{handle}", every=1800.0)
                continue
            delay = min(60.0 * 2 ** attempts, 900.0)
            if state["at"] is not None and now - float(state["at"]) < delay:
                continue
            if draft.strip():
                continue  # somebody is typing; do not collide with them
            if lost:
                if not self._type(handle, "continue"):
                    continue
                self._action("dialog-continue", handle=handle, detail=f"connection lost (try {attempts + 1})")
            else:
                identity = str(row.get("agentIdentity") or "").casefold()
                if identity and identity != "codex":
                    continue  # the model-switch fix is Codex's; never inject a digit elsewhere
                options = dict(OPTION_RE.findall(tail))
                choice = self.config.model_switch_choice if self.config.model_switch_choice in options else None
                if choice is None:
                    keep = [digit for digit, label in options.items() if MODEL_KEEP_RE.search(label)]
                    choice = keep[0] if keep else None
                if choice is None:
                    self._incident("dialog-unrecognised", f"{handle}: model dialog without a recognisable keep option",
                                   now=now, key=f"dialogu:{handle}")
                    continue
                if not self._type(handle, choice, menu=True):
                    continue
                self._action("dialog-model-switch", handle=handle, detail=f"chose option {choice}")
            state["attempts"], state["at"] = attempts + 1, now

    # ------------------------------------------------------------ limits and the wake-up alarm
    def _limit_patterns(self, route: Route | None) -> list[re.Pattern]:
        return (route.limit_regexes() if route else []) + [re.compile(p, re.I) for p in GENERIC_LIMIT_PATTERNS]

    def _all_limit_patterns(self) -> list[re.Pattern]:
        compiled = [pattern for route in self.config.effective_routes() for pattern in route.limit_regexes()]
        return compiled + [re.compile(p, re.I) for p in GENERIC_LIMIT_PATTERNS]

    @staticmethod
    def _limit_text(screen: str, patterns: list[re.Pattern]) -> str:
        tail = _tail(screen, 12)
        if not any(pattern.search(tail) for pattern in patterns):
            return ""
        left = [float(m.group(1)) for m in _PERCENT_LEFT_RE.finditer(tail)]
        if left and max(left) > 0:
            return ""
        return tail

    def _sleep_seat(self, handle: str, kind: str, text: str, route: str, now: float) -> dict:
        """Mark a seat sleeping until the parsed reset time + wake delay (or a fixed retry when unparsable)."""
        reset = parse_reset_time(text, now, self.config.timezone_name)
        parsed = reset is not None
        wake_at = (reset + self.config.wake_delay_seconds) if parsed else now + self.config.sleep_retry_seconds
        entry = {
            "kind": kind, "route": route, "since": now, "wakeAt": wake_at,
            "wakeAtIso": _iso(wake_at), "parsed": parsed,
        }
        self.state["sleeping"][handle] = entry
        self._save_state()
        self._action(
            "sleep", handle=handle,
            detail=f"{kind} limit; wake {_iso(wake_at)}" + ("" if parsed else " (reset time unreadable; retry interval)"),
        )
        return entry

    def _wake_due(self, handle: str, now: float) -> bool:
        entry = self.state["sleeping"].get(handle)
        return bool(entry) and now >= float(entry["wakeAt"])

    def _wake(self, handle: str, kind: str, now: float) -> bool:
        """Type the wake line into a sleeping seat once its composer is free; returns whether it was sent."""
        if not self._composer_free(handle):
            return False
        if kind == "lead":
            lane = self._lead_lane_of(handle)
            text = LEAD_WAKE_TEXT.format(lane=lane) if lane else WORKER_WAKE_TEXT
        else:
            text = WAKE_TEXT if kind == "producer" else WORKER_WAKE_TEXT
        if not self._type(handle, text):
            return False
        self.state["sleeping"].pop(handle, None)
        self.limit_hits.pop(handle, None)
        self.dialog.pop(handle, None)
        self.state.setdefault("wokeAt", {})[handle] = now
        self._save_state()
        self._action("wake", handle=handle, detail=kind)
        return True

    def _recently_woken(self, handle: str, now: float) -> bool:
        woke = self.state.get("wokeAt", {}).get(handle)
        return woke is not None and now - float(woke) < self.config.wake_grace_seconds

    def _check_workers_for_limits(self, others: list[dict], now: float) -> None:
        """Sleep Workers that show a limit message; wake sleeping ones that are due."""
        patterns = self._all_limit_patterns()
        live = {str(row.get("handle")) for row in others}
        for handle in [h for h, e in self.state["sleeping"].items() if e.get("kind") in ("worker", "lead") and h not in live]:
            self.state["sleeping"].pop(handle, None)  # tab gone; the Producer owns relaunching Workers
        for row in others:
            handle = str(row.get("handle"))
            tab_kind = "lead" if self._lead_lane_of(handle) else "worker"
            sleeping = self.state["sleeping"].get(handle)
            if sleeping:
                if self._wake_due(handle, now):
                    self._wake(handle, tab_kind, now)
                continue
            if self._recently_woken(handle, now):
                continue
            screen = self._read_screen(handle)
            if _is_busy(screen):
                self.limit_hits.pop(handle, None)
                continue
            text = self._limit_text(screen, patterns)
            if not text:
                self.limit_hits.pop(handle, None)
                continue
            self.limit_hits[handle] = self.limit_hits.get(handle, 0) + 1
            if self.limit_hits[handle] >= self.config.limit_confirm_ticks:
                entry = self._sleep_seat(handle, tab_kind, text, "", now)
                seat_name = (self._launch_ledger().get(handle) or {}).get("seat") or ""
                if seat_name and entry.get("parsed"):
                    # The seat behind this tab is dead until the reset: stop counting it (and stop refilling it).
                    self.state["seatSleep"][seat_name] = {
                        "until": float(entry["wakeAt"]), "why": _tail(text, 2)[:160], "handle": handle,
                    }
                    self._save_state()

    def _check_producer_limit(self, row: dict, now: float) -> str:
        """Returns ``handled`` when the seat is limited/sleeping (the tick must not nudge or rotate it)."""
        handle = str(row.get("handle"))
        binding = self.binding or {}
        route = self._route(binding.get("route"))
        route_name = str(binding.get("route") or "")
        if (route_name and self._route_state(route_name).get("dead")) or handle in self.state["retired"]:
            self._replace_dead_producer(row, now)
            return "handled"
        sleeping = self.state["sleeping"].get(handle)
        if sleeping:
            if self._wake_due(handle, now):
                if self._wake(handle, "producer", now):
                    if route:
                        status = self._route_state(route.name)
                        status.pop("limitedAt", None)
                        status.pop("until", None)
                        self._save_state()
                return "handled" if handle in self.state["sleeping"] else "woke"
            self._recover_producer(row, sleeping, now)
            return "handled"
        if self._recently_woken(handle, now):
            return "clear"
        screen = self._read_screen(handle)
        text = self._limit_text(screen, self._limit_patterns(route))
        reset = parse_reset_time(text, now, self.config.timezone_name)
        permanent = bool(text and reset is None and NO_RESET_RE.search(text))
        if permanent:
            # Re-read before overriding busy/confirmation heuristics: a cached failure must not kill a live route.
            screen = self._read_screen(handle, fresh=True)
            text = self._limit_text(screen, self._limit_patterns(route))
            reset = parse_reset_time(text, now, self.config.timezone_name)
            permanent = bool(text and reset is None and NO_RESET_RE.search(text))
        if permanent and route is not None and route.probe:
            # A Producer screen can legitimately QUOTE a limit message: HANDOVER text, an audit report,
            # a chat answer, a probe transcript. The screen alone is not proof that THIS route died, so
            # ask the route itself before retiring it. Only a failing probe confirms permanent death.
            code = self.probe_runner(route.probe, self._keys_env(), route.probe_timeout)
            self._probe_cache[route.name] = (now, code == 0)
            status = self._route_state(route.name)
            status["probeAt"], status["probeOk"] = now, code == 0
            if code == 0:
                self.limit_hits.pop(handle, None)
                self._action("limit-quote-ignored", handle=handle,
                             detail=f"route={route_name} probe alive; matched text was quoted content")
                self._save_state()
                return "clear"
        if permanent:
            if route_name:
                self.mark_limited(route_name, now, None, dead=True)
            self._action("route-dead", handle=handle, detail=f"route={route_name or '?'} explicit no-reset limit")
            self._replace_dead_producer(row, now)
            return "handled"
        if not text or _is_busy(screen):
            self.limit_hits.pop(handle, None)
            self.quote_ignores.pop(handle, None)
            return "clear"
        self.limit_hits[handle] = self.limit_hits.get(handle, 0) + 1
        if self.limit_hits[handle] < self.config.limit_confirm_ticks:
            return "handled"
        reset = parse_reset_time(text, now, self.config.timezone_name)
        ignore_quote = reset is None and route is not None and route.probe and self.probe(route, now)
        if ignore_quote:
            # ``claude --version`` exits 0 whatever the quota: a Producer that REALLY hit a limit with no readable
            # reset would stay "quoted" forever. The same text, idle, N ticks in a row is not a quote.
            # Identity = the matching lines only: the Guardian's own idle nudge lands in the same 12-line tail.
            patterns = self._limit_patterns(route)
            key = "\n".join(line.strip() for line in text.splitlines() if any(p.search(line) for p in patterns))
            last_key, seen = self.quote_ignores.get(handle, ("", 0))
            seen = seen + 1 if last_key == key else 1
            self.quote_ignores[handle] = (key, seen)
            if seen >= QUOTE_IGNORE_LIMIT_TICKS:
                self.quote_ignores.pop(handle, None)
                self._action("limit-quote-persisted", handle=handle,
                             detail=f"route={route.name} same limit text idle for {seen} ticks; limited, reset unknown")
                ignore_quote = False
        if ignore_quote:
            # reset=unknown: the screen may only QUOTE a limit message (HANDOVER text, an audit, a probe
            # transcript). Ask the route itself (cached probe, so a 5 s tick does not spawn it every time);
            # alive -> stay. Keep one hit short of the confirmation so the next tick re-checks cheaply.
            self.limit_hits[handle] = max(0, self.config.limit_confirm_ticks - 1)
            self._action("limit-quote-ignored", handle=handle,
                         detail=f"route={route.name} probe alive; reset unreadable; matched text taken as quoted content")
            self._save_state()
            return "clear"
        wake_at = (reset + self.config.wake_delay_seconds) if reset is not None else None
        if route:
            self.mark_limited(route.name, now, wake_at)
        self._action("limit", handle=handle, detail=f"route={route.name if route else '?'} reset={_iso(reset) if reset else 'unknown'}")
        successor = self.pick_route("limit", now, binding.get("route"))
        if successor is not None and (route is None or successor.name != route.name):
            self._launch(successor, "limit", now, old=row, need_proof_since=float(binding.get("startedAt") or 0.0))
            return "handled"
        # No other route: the alarm IS the fallback — sleep this seat and wake it at reset (never give up the night).
        self._sleep_seat(handle, "producer", text, route.name if route else "", now)
        return "handled"

    def _recover_producer(self, row: dict, sleeping: dict, now: float) -> bool:
        r"""The wake alarm only knows the reset of the route the seat sleeps on (here: the Codex week). While it
        sleeps nobody asked ``pick_route`` whether a higher-priority route came back; a limit mark WITHOUT an
        ``until`` (``reset=unknown``) is re-probed by ``_route_available`` after ``recover_minutes`` — that code
        already existed, it only needed someone to ask. Asked at most once per ``REFILL_SECONDS`` (the probe is
        cached on top of that). Nothing is typed into the sleeping seat: a successor is launched and the old tab
        is closed through ``pendingClose`` once the HANDOVER is committed."""
        maint = self.state["maintAt"]
        if now - float(maint.get("recover") or 0.0) < REFILL_SECONDS:
            return False
        maint["recover"] = now
        self._save_state()
        if now < float(self.state.get("launchRetryAt") or 0.0):
            return False
        binding = self.binding or {}
        current = str(sleeping.get("route") or binding.get("route") or "")
        successor = self.pick_route("recover", now, current or None)
        if successor is None or successor.name == current:
            return False
        handle = str(row.get("handle"))
        if self._launch(successor, "recover", now, old=row,
                        need_proof_since=float(binding.get("startedAt") or 0.0)) is None:
            return False
        self.state["sleeping"].pop(handle, None)
        self.limit_hits.pop(handle, None)
        self._save_state()
        self._action("producer-recover", handle=handle,
                     detail=f"route {current or '?'} -> {successor.name}; the sleeping seat is replaced")
        return True

    def _replace_dead_producer(self, row: dict, now: float) -> None:
        """Launch a live successor without asking a dead seat for HANDOVER or scheduling its tab for closure."""
        handle = str(row.get("handle"))
        self.state["sleeping"].pop(handle, None)
        self.state["rotation"] = None
        if handle not in self.state["retired"]:
            self.state["retired"].append(handle)
            del self.state["retired"][:-RETIRED_KEEP]
        self._save_state()
        if now < float(self.state.get("launchRetryAt") or 0):
            return
        successor = self.pick_route("limit", now, (self.binding or {}).get("route"))
        if successor is None:
            self._incident("no-live-route", "Producer route is permanently dead; enable or add a live route", now=now)
            return
        self._launch(successor, "limit", now)

    # ------------------------------------------------------------ nudges
    def _nudge_text(self, seat_status: list[tuple[Seat, int]], idle_workers: list[tuple[str, int]],
                    sleeping: list[str] | None = None, verdict: LoadVerdict | None = None) -> str:
        if self._codex_producer(self.producer_handle):
            return ("GUARDIAN: check python tools/mailbox_cursor.py and python tools/guardian.py status and queue. "
                    "Verify returns, refill short seats from TODO with reserve, respect sleeping seats and machine limits.")
        roster_line = ", ".join(f"{seat.name} {live}/{seat.count}" for seat, live in seat_status if seat.count) or "none"
        base = (
            "GUARDIAN: autonomy ON and you look idle. Check the mailbox, the roster "
            f"({roster_line}), the TODO top block; dispatch or accept now."
        )
        extras: list[str] = []
        busy = verdict is not None and verdict.busy
        short = [] if busy else self._short_seats(seat_status)  # a busy machine launches nothing, so it is not "short"
        if busy:
            extras.append(verdict.text())
        if short:
            named = ", ".join(f"{seat.name} {live}/{seat.count}" for seat, live in short)
            empty = [seat.name for seat, _live in short if not self._queue_pending(seat.name)]
            detail = f"Roster short: {named} — the Guardian fills it from WORKER_QUEUE."
            if empty:
                detail += f" Queue EMPTY for: {', '.join(empty)} — append a line now (biggest task first for Codex)."
            extras.append(detail)
        sleeping_seats = [name for name in self.state["seatSleep"] if name]
        if sleeping_seats:
            extras.append("Seats dead on a pool limit (do not launch or type into them): "
                          + ", ".join(f"{name} until {_iso(float(self.state['seatSleep'][name]['until']))}"
                                      for name in sleeping_seats) + ".")
        surplus = self._surplus_seats(seat_status)
        if surplus:
            named = ", ".join(f"{seat.name} {live}/{seat.count}" for seat, live in surplus)
            extras.append(f"Roster surplus: {named}.")
        if idle_workers:
            named = ", ".join(f"{handle} {minutes}m" for handle, minutes in idle_workers)
            extras.append(f"Worker idle: {named} — wake or close it.")
        if sleeping:
            extras.append(f"Sleeping on a limit (the Guardian wakes them at reset): {', '.join(sleeping)}.")
        for lane, (tabs, rows) in sorted(self.lead_absent.items()):
            extras.append(f"Lead {lane} absent: {tabs} lane tabs live, {rows} deliveries are yours now — "
                          f"queue a continuation batch or `guardian.py leads off --lane {lane}`.")
        for lane, episode in sorted(self.lead_dry.items()):
            if episode.get("reported"):
                minutes = int((self.clock() - float(episode["since"])) // 60)
                extras.append(f"Lead {lane} dry {minutes} min — close its batch; parked: {self._parked_text(lane)} "
                              "(LEADS §12.2).")
        return base + (" " + " ".join(extras) if extras else "")

    def _proc_alive(self, pid: object) -> bool:
        try:
            return _pid_alive(int(pid))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return False

    def _report_stale_browsers(self, now: float) -> None:
        maint = self.state["maintAt"]
        if maint.get("browsers") is not None and now - float(maint["browsers"]) < BROWSER_SCAN_SECONDS:
            return
        maint["browsers"] = now
        self._save_state()
        stale = stale_headless_browsers(headless_browser_rows(now=now), now)
        if not stale:
            return
        oldest = max(now - float(row.get("started") or now) for row in stale) / 3600.0
        pids = ",".join(str(row.get("pid")) for row in stale[:8])
        self._incident("headless-browsers",
                       f"{len(stale)} headless browser(s) older than 2 h, oldest {oldest:.1f} h (pid {pids}): "
                       "a test harness did not kill its process group; the Guardian only reports",
                       now=now, key="headless", every=1800.0)

    def _spawn(self, argv: list[str], tag: str, now: float, line: str = "") -> bool:
        """Run a Worker chore detached, so a 3-minute launch/reap proof never blocks the tick.

        ``line`` = the queue line this launch serves: its output gets its OWN log (so a gate refusal is attributable
        to the line that hit it) and its Popen is kept for the exit check in ``_launch_refusal``.
        """
        log_path = self.runtime / (f"launch-{_safe_name(line)}.log" if line else LAUNCH_LOG)
        try:
            self.runtime.mkdir(parents=True, exist_ok=True)
            stream = log_path.open("wb" if line else "ab")  # per-line log is fresh: no stale REFUSED from an old try
        except OSError:
            return False
        try:
            proc = subprocess.Popen(  # noqa: S603 - argv is built from this file's own constants and the project path
                argv, cwd=str(self.project), stdout=stream, stderr=subprocess.STDOUT,
                start_new_session=(os.name != "nt"), stdin=subprocess.DEVNULL,
            )
        except OSError as exc:
            stream.close()
            self._incident("maintenance-spawn-failed", f"{tag}: {exc}"[:200], now=now, key=f"spawn:{tag}", every=1800.0)
            return False
        stream.close()
        self.state["maintAt"][f"{tag}Pid"] = proc.pid
        if line:
            self._launch_procs[line] = proc
            record = self.state["queue"].get(line)
            if isinstance(record, dict):
                record.update(log=log_path.name, pid=proc.pid)
        self._save_state()
        return True

    def _queue_items(self) -> list[dict]:
        """The Producer-owned launch queue: one JSON object per line, append-only.

        {"id": "...", "seat": "sol", "title": "...", "brief": "work/agents/briefs/...md", "product": "js/x.js"}
        A line with a blank ``id`` or ``seat`` is ignored, never fatal: the Guardian reads a file the Producer edits.
        """
        try:
            lines = worker_queue_path(self.project).read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        items: list[dict] = []
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and str(row.get("id") or "").strip() and str(row.get("seat") or "").strip():
                items.append(row)
        return items

    def _queue_producer(self, run: str, now: float) -> str:
        """The Run owns task-create authority even before the new Producer is adopted locally."""
        local = str(self.producer_handle or "")
        try:
            payload = self.orca("orchestration", "run-show", "--id", run, "--json", "--full", allow_error=True)
            row = _unwrap(payload).get("run")
            coordinator = str(row.get("coordinator_handle") or "") if isinstance(row, dict) else ""
        except Exception:  # noqa: BLE001 - unavailable Run metadata retains today's launch fallback
            coordinator = ""
        if coordinator and coordinator != local:
            self._incident("producer-handle-drift", f"{run}: {local or '(unbound)'} -> {coordinator}", now=now,
                           key=f"producer-handle-drift:{run}:{local}:{coordinator}", every=float("inf"))
        return coordinator or local

    def _task_create(self, run: str, producer: str, title: str, spec: str) -> tuple[str, str]:
        r"""(task id, Orca's refusal code) for ONE ``task-create``; the id is empty when Orca refused."""
        try:
            payload = self.orca("orchestration", "task-create", "--run", run,
                                "--from", producer,
                                "--task-title", title, "--spec", spec, "--json")
        except (orca_cli.OrcaCliError, OSError) as exc:
            return "", _orca_error_code(exc)
        return _task_id(payload), ""

    def _selfbind_task_create(self, run: str, producer: str, title: str, spec: str) -> tuple[str, str]:
        r"""Rebind ``run`` to this seat's Producer handle and retry ``task-create`` ONCE, in the same tick."""
        handle = producer or str(self.producer_handle or "")
        if not handle:
            return "", "consumer_fenced"
        try:
            self.orca("orchestration", "run-use", "--id", run, "--from", handle)
        except (orca_cli.OrcaCliError, OSError) as exc:
            return "", f"run-use --from {handle} failed: {exc}"
        return self._task_create(run, handle, title, spec)

    def _tasks_in_flight(self, run: str) -> dict[str, str]:
        r"""title -> task id for every task that is not settled yet."""
        out: dict[str, str] = {}
        for key, task in self._in_flight_rows(run):
            out[key] = out.get(key) or task
        return out

    def _in_flight_rows(self, run: str) -> list[tuple[str, str]]:
        """(title key, task id) for every unsettled task of the Run, in Orca's order — duplicates of a key kept, so
        a queue line can find ITS OWN task even when another task shares the 77-char title key."""
        payload = self.orca("orchestration", "task-list", "--run", run, "--json")
        rows = _unwrap(payload).get("tasks")
        if not isinstance(rows, list):
            raise orca_cli.OrcaCliError("Orca task-list is unverifiable; cannot check for existing queue tasks")
        out: list[tuple[str, str]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("status") or "") not in ("ready", "pending", "dispatched"):
                continue
            title = str(row.get("task_title") or row.get("title") or "").strip()
            task = str(row.get("id") or "")
            if title and task:
                out.append((task_title_key(title), task))   # Orca cuts at 80 chars; the queue title is cut the same way
        return out

    def _queue_pending(self, seat_name: str) -> list[dict]:
        done = self.state["queue"]
        items = self._queue_items()
        titles = {str(row["id"]): str(row.get("title") or row["id"]) for row in items}
        live_keys = {lane_key(str(rec.get("title") or titles.get(line_id, "")))
                     for line_id, rec in done.items() if rec.get("status") in ("launching", "launched")}
        live_keys.discard("")
        return [item for item in items
                if str(item.get("seat")) == seat_name and (done.get(str(item["id"])) or {}).get("status") not in
                ("launching", "launched", "closed", "failed") and not _queue_block_reason(item, items, done, self.project)
                and lane_key(str(item.get("title") or item["id"])) not in live_keys]

    def _lead_live(self, lead: "Lead", others: list[dict]) -> bool:
        """The lead's tab is open: a live handle whose launch-ledger seat is the lead seat."""
        live = {str(row.get("handle")) for row in others}
        return any(handle in live and rec.get("seat") == lead.seat for handle, rec in self._launch_ledger().items())

    def _queue_pick(self, seat: "Seat", others: list[dict], now: float) -> tuple[dict | None, str]:
        pending = self._queue_pending(seat.name)
        leads = {lead.name: lead for lead in getattr(self.config, "leads", []) or [] if lead.enabled}
        if not pending:
            return None, ""
        if any(lead.seat == seat.name for lead in self.config.leads) and self._lead_pool_wait(seat, pending, others):
            return None, ""
        batches = lead_batch.ownership(self.runtime)
        assigned = {key: task for task, batch in batches.items() for key in batch["rows"]}
        lead_seats = {lead.seat: lead for lead in self.config.leads}
        live = {str(row.get("handle")) for row in others}
        counts: dict[str, int] = {}
        for key, rec in self.state["queue"].items():
            if rec.get("seat") != seat.name or rec.get("status") not in ("launching", "launched"):
                continue
            if rec.get("status") == "launched" and str(rec.get("handle") or "") not in live:
                continue
            owner = str(rec.get("lead") or rec.get("batch") or assigned.get(key, ""))
            counts[owner] = counts.get(owner, 0) + 1
        log_rows = None
        best: tuple[int, float, int] | None = None
        pick: tuple[dict | None, str] = (None, "")
        for index, item in enumerate(pending):
            lane = str(item.get("lead") or "")
            lead = leads.get(lane)
            if seat.name in lead_seats and not (lead_seats[seat.name].enabled and leads_on(self.runtime, lead_seats[seat.name].name)):
                continue  # a lead-seat row does not launch while its lane is OFF
            if lead is not None and seat.name == lead.seat:
                lead = None  # A lead starts as a Producer delivery, not its own worker.
            if lead is not None and leads_on(self.runtime, lane):
                if not self._lead_live(lead, others) or counts.get(lane, 0) >= int(lead.share.get(seat.name, 0)):
                    continue
                if log_rows is None:
                    log_rows = _lead.read_rows(self.runtime / "mailbox" / "actionable.jsonl")
                if len(_lead.unread(log_rows, lane, _lead.read_cursor(self.runtime, lane))) >= lead.max_unaccepted:
                    continue
            else:
                lane = ""
            owner = lane or item.get("batch") or assigned.get(item["id"], "")
            served = self.state["maintAt"].get("ownerGrants", {}).get(seat.name, {})
            rank = (counts.get(owner, 0), float(served.get(owner, 0)), index)
            if best is None or rank < best:
                best, pick = rank, (item, lane)
        return pick

    def _lead_tabs_live(self, others: list[dict]) -> int:
        r"""live lead tabs on every configured lead seat (ledger handles + launched records + launch reservations)."""
        seats = {lead.seat for lead in getattr(self.config, "leads", None) or []}
        if not seats:
            return 0
        live = {str(row.get("handle")) for row in others}
        handles = {handle for handle, rec in self._launch_ledger().items() if handle in live and rec.get("seat") in seats}
        records = [rec for rec in self.state["queue"].values() if rec.get("seat") in seats]
        handles |= {str(rec.get("handle")) for rec in records
                    if rec.get("status") == "launched" and str(rec.get("handle") or "") in live}
        launching = sum(1 for rec in records if rec.get("status") == "launching"
                        and str(rec.get("handle") or "") not in handles)
        return len(handles) + launching

    def _lead_pool_wait(self, seat: "Seat", pending: list[dict], others: list[dict]) -> bool:
        waits = self.state.setdefault("queueWait", {})
        pool = getattr(self.config, "lead_pool", None)
        if pool is None:
            pool = default_lead_pool(self.config.roster, self.config.leads)
        live = self._lead_tabs_live(others)
        ids = [str(item["id"]) for item in pending]
        if live < pool:
            stale = [line for line in ids if str(waits.get(line, "")).startswith("lead pool full")]
            for line in stale:
                waits.pop(line, None)
            if stale:
                self._save_state()
            return False
        reason = f"lead pool full ({live} live)"
        if any(waits.get(line) != reason for line in ids):
            waits.update({line: reason for line in ids})
            self._save_state()
            self._action("lead-pool-full", detail=f"{seat.name}: {len(ids)} row(s) wait, {live}/{pool} lead tabs live")
        return True

    def _lead_lane_of(self, handle: str) -> str:
        leads = getattr(self.config, "leads", None)
        if not leads or not handle:
            return ""
        return caller_lead(handle, self._launch_ledger(), self.config)

    def _lead_tab(self, lead: "Lead", others: list[dict]) -> tuple[str, float] | None:
        """(handle, launch epoch) of the live tab of ``lead``, or None."""
        live = {str(row.get("handle")) for row in others}
        for handle, rec in self._launch_ledger().items():
            if handle not in live or rec.get("seat") != lead.seat:
                continue
            started = 0.0
            for queue_rec in self.state["queue"].values():
                if str(queue_rec.get("handle") or "") == handle and queue_rec.get("at"):
                    started = max(started, _epoch(queue_rec["at"]))
            return handle, started or self.clock()
        return None

    def _lane_live_tabs(self, lane: str, others: list[dict]) -> int:
        live = {str(row.get("handle")) for row in others}
        return sum(1 for rec in self.state["queue"].values()
                   if str(rec.get("lead") or "") == lane and rec.get("status") == "launched"
                   and str(rec.get("handle") or "") in live)

    def _lane_pending(self, lead: "Lead") -> int:
        return sum(1 for item in self._queue_items() if item.get("lead") == lead.name
                   and (self.state["queue"].get(item["id"]) or {}).get("status")
                   not in ("launched", "closed", "failed"))

    def _lead_say(self, handle: str, lane: str, text: str, kind: str, now: float) -> bool:
        if not self._type_checked(handle, f"GUARDIAN LEAD {lane}: {text}"):
            return False
        self.lead_nudged[f"{lane}:{kind}"] = now
        self._action(f"lead-{kind}", handle=handle, detail=lane)
        return True

    def _lead_off_line(self, lead, others: list[dict], now: float) -> None:
        lane = lead.name
        told = self.state.setdefault("leadsOffTold", {})
        tab = self._lead_tab(lead, others)
        if tab is None or told.get(lane) == tab[0]:
            return
        handle = tab[0]
        if handle in self.state["sleeping"]:
            return
        screen = self._read_screen(handle)
        if _is_busy(screen) or not self._composer_free(handle):
            return
        if not self._lead_say(handle, lane, (
                "LEADS OFF: stop queueing, rewrite your state page, commit your batch report, send `worker_done` now."),
                "off", now):
            return
        told[lane] = handle
        self._save_state()

    def _structured_leads(self, batches: dict) -> dict:
        run = paths.resolve_run()
        if not run or not batches:
            return {}
        args = ["orchestration", "worker-list", "--run", run, "--terminal-state", "active", "--full"]
        by_task = {batch.get("lead_task", task): task for task, batch in batches.items()}
        result = {}
        cursors = set()
        while True:
            page = _unwrap(self.orca(*args))
            if not isinstance(page.get("workers"), list):
                raise orca_cli.OrcaCliError("structured lead inventory unavailable")
            for worker in page["workers"]:
                task = worker.get("taskId")
                if task in by_task and str(worker.get("agentTerminalHandle", "")).startswith("structworker_"):
                    result[by_task[task]] = worker
            cursor = (page.get("page") or {}).get("nextCursor")
            if not cursor:
                return result
            if cursor in cursors:
                raise orca_cli.OrcaCliError("structured lead inventory repeated a cursor")
            cursors.add(cursor)
            args = args[:7] + ["--cursor", cursor]

    def _batch_deliveries(self, now: float) -> None:
        batches = lead_batch.ownership(self.runtime)
        if not batches:
            return
        batches = lead_batch.ownership(self.runtime, self._queue_items())
        active = self._structured_leads(batches)
        notices = self.state.setdefault("batchNotices", {})
        for task, batch in batches.items():
            outstanding = [key for key, review in batch["rows"].items() if review.get("decision") != "accepted"]
            if not outstanding:
                continue
            worker = active.get(task)
            if not worker:
                self._incident("batch-lead-absent", f"{task}: {len(outstanding)} outstanding; inspect lead_batch.py status",
                               now=now, key="absent:" + task, every=3600)
                continue
            for key in outstanding:
                rec = self.state["queue"].get(key) or {}
                if rec.get("status") not in ("closed", "failed"):
                    continue
                stamp = [worker.get("dispatchId"), rec.get("task"), rec["status"]]
                if not stamp[0] or notices.get(key) == stamp:
                    continue
                self.orca("orchestration", "send", "--to", "dispatch:" + stamp[0], "--subject", "Helper needs review",
                          "--body", f"{key} ({rec.get('task')}) is {rec['status']}. Verify the product and record "
                          "acceptance, queue rework, or escalate the missing delivery.")
                notices[key] = stamp
                self._save_state(required=True)

    def _lead_step(self, others: list[dict], now: float) -> None:
        """One pass over the configured leads: delivery wake, idle nudge, rotation, absent lead. Silent by default."""
        self._step(self._batch_deliveries, now)
        leads = [lead for lead in getattr(self.config, "leads", None) or [] if lead.enabled]
        if not leads:
            return
        rows = None
        known = self.state.setdefault("leads", {})
        for lead in leads:
            lane = lead.name
            if not leads_on(self.runtime, lane):
                self.lead_absent.pop(lane, None)
                self.lead_dry.pop(lane, None)
                self._lead_off_line(lead, others, now)
                continue
            self.state.get("leadsOffTold", {}).pop(lane, None)
            if rows is None:
                rows = _lead.read_rows(self.runtime / "mailbox" / "actionable.jsonl")
            unread = _lead.unread(rows, lane, _lead.read_cursor(self.runtime, lane))
            tab = self._lead_tab(lead, others)
            live_now = tab is not None
            if bool((known.get(lane) or {}).get("live")) != live_now:
                known[lane] = {"live": live_now}
                self._save_state()
            tabs = self._lane_live_tabs(lane, others)
            if tab is None or unread or tabs or (self.lead_dry.get(lane) or {}).get("handle") != tab[0]:
                self.lead_dry.pop(lane, None)
            if tab is None:
                if tabs or unread:
                    if lane not in self.lead_absent:
                        self._incident("lead-absent", f"lead {lane}: tab gone, {tabs} lane tabs live, {len(unread)} unread",
                                       now=now, key=f"lead-absent:{lane}", every=1e12)
                    self.lead_absent[lane] = (tabs, len(unread))
                else:
                    self.lead_absent.pop(lane, None)
                continue
            self.lead_absent.pop(lane, None)
            handle, started = tab
            if handle in self.state["sleeping"]:
                self.lead_dry.pop(lane, None)  # a lead asleep on a limit is waiting, not dry
                continue
            screen = self._read_screen(handle)
            self._note_change(handle, screen, now)
            if _is_busy(screen) or not self._composer_free(handle):
                continue
            last_nudge = self.lead_nudged.get(f"{lane}:delivery")
            rot = self.lead_rotate.setdefault(handle, {"asks": 0, "last": 0.0, "reported": False})
            if now - started >= float(lead.batch_max_hours) * 3600.0:
                if rot["asks"] < LEAD_ROTATE_MAX_ASKS:
                    if rot["asks"] == 0 or now - rot["last"] >= LEAD_ROTATE_ASK_SECONDS:
                        rot["asks"] += 1
                        rot["last"] = now
                        self._lead_say(handle, lane, (
                            "ROTATE NOW: accept what is in your inbox, rewrite "
                            f"work/agents/state/leads/{lane}.md, commit the batch report, send worker_done."),
                            "rotate", now)
                        continue
                elif not rot["reported"] and now - rot["last"] >= LEAD_ROTATE_ASK_SECONDS:
                    rot["reported"] = True
                    self._incident("lead-rotate-ignored", f"lead {lane} ignored {rot['asks']} rotation asks", now=now,
                                   key=f"lead-rotate:{handle}", every=1e12)
                    continue
            if unread:
                if last_nudge is None or now - last_nudge >= LEAD_NUDGE_SECONDS:
                    self._lead_say(handle, lane, (
                        f"{len(unread)} deliveries waiting — run `python3 tools/lead.py inbox`, accept each, "
                        "`lead.py ack <line>`, queue the next rows."), "delivery", now)
                continue
            if tabs or self._lane_pending(lead):
                self.lead_dry.pop(lane, None)
                continue
            self._lead_dry_check(lane, handle, now)
            last_idle = self.lead_nudged.get(f"{lane}:idle")
            if self._is_idle(handle, now, LEAD_IDLE_SECONDS) and (last_idle is None or now - last_idle >= LEAD_IDLE_SECONDS):
                self._lead_say(handle, lane, (
                    "nothing is running in your lane — queue the next rows, or close the batch: report, state page, "
                    "worker_done."), "idle", now)
                self.lead_dry.setdefault(lane, {"since": now, "handle": handle, "reported": False})

    def _lead_dry_check(self, lane: str, handle: str, now: float) -> None:
        episode = self.lead_dry.get(lane)
        if not episode or episode.get("reported") or episode.get("handle") != handle:
            return
        if now - float(episode["since"]) < LEAD_SWITCH_IDLE_SECONDS or not self._is_idle(handle, now, LEAD_IDLE_SECONDS):
            return
        episode["reported"] = True
        minutes = int((now - float(episode["since"])) // 60)
        self._incident("lead-lane-dry", f"lead {lane}: dry {minutes} min; parked: {self._parked_text(lane)}",
                       now=now, key=f"lead-lane-dry:{lane}:{episode['since']}", every=1e12)

    def _parked_lead_rows(self) -> dict[str, int]:
        r"""lane -> pending rows on its lead seat (they launch when a pool place frees)."""
        parked: dict[str, int] = {}
        for lead in getattr(self.config, "leads", None) or []:
            count = len(self._queue_pending(lead.seat))
            if count:
                parked[lead.name] = parked.get(lead.name, 0) + count
        return parked

    def _parked_text(self, lane: str) -> str:
        parked = {name: count for name, count in self._parked_lead_rows().items() if name != lane}
        return ", ".join(f"{name} {count} lead rows" for name, count in sorted(parked.items())) or "none"

    def _launch_failures(self, limit: int = 400) -> dict[str, dict]:
        r"""task -> the FAILED ledger row — the mirror of ``_launch_ledger``, which keeps only ok rows."""
        path = self.runtime / "worker-launches.jsonl"
        try:
            lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
        except OSError:
            return {}
        failures: dict[str, dict] = {}
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("ok") or not row.get("task"):
                continue
            failures[str(row["task"])] = row
        return failures

    def _queue_product(self, line_id: str) -> str:
        for item in self._queue_items():
            if str(item.get("id")) == str(line_id):
                return str(item.get("product") or "").strip()
        return ""

    def _product_commit_time(self, product: str) -> float:
        """When the last commit touching ``product`` was made (epoch); 0.0 when there is none or git fails."""
        if not product:
            return 0.0
        try:
            code, out, _err = self.git_runner(self.project, ["log", "-1", "--format=%ct", "--", product])
        except Exception:  # noqa: BLE001 - a broken git must never stop the queue
            return 0.0
        text = (out or "").strip().splitlines()
        stamp = text[0].strip() if text else ""
        return float(stamp) if code == 0 and stamp.isdigit() else 0.0

    def _first_launch_moved_on(self, line_id: str, failure: dict) -> tuple[bool, str]:
        task = str(failure.get("task") or "")
        if task and task in self._delivered_success_ids():
            return True, f"task {task} sent worker_done (succeeded)"
        product = self._queue_product(line_id)
        stamp = self._product_commit_time(product)
        started = _epoch(failure.get("at"))
        if stamp and stamp > started:
            return True, (f"product {product} was committed at {_iso(stamp)}, after the launch at {_iso(started)}")
        return False, ""

    def _reconcile_queue(self, others: list[dict], now: float) -> None:
        """Guardian-launched lines: pick the handle up from the ledger and mark a line done when its tab is gone."""
        ledger = self._launch_ledger()
        failures = self._launch_failures()
        live = {str(row.get("handle")) for row in others}
        changed = False
        for line_id, rec in self.state["queue"].items():
            status = rec.get("status")
            task = str(rec.get("task") or "")
            refused = ""
            if not rec.get("handle") and status in ("launching", "pending", "failed"):
                refused = (self._launch_refusal(line_id, rec) if status == "launching"
                           else str(rec.get("lastFailure") or ""))
                existing = LIVE_WORKER_REFUSAL_RE.fullmatch(refused)
                if existing and existing[1] == task and existing[2] in live:
                    rec.update(status="launched", handle=existing[2], at=_iso(now))
                    rec.pop("lastFailure", None)
                    self._action("queue-adopt-live", handle=existing[2], detail=f"{line_id} task={task}")
                    changed = True
            if not rec.get("handle") and status in ("launching", "pending") and task in failures:
                failure = failures[task] or {}
                first = str(failure.get("handle") or "")
                dispatched = bool(failure.get("dispatched") or failure.get("dispatch"))
                if dispatched and first and first in live:
                    # (a) that tab is still open, and it received this row's brief: it IS this row's Worker.
                    # Adopt it — a second tab would be a second Worker on one row — and close with the tab.
                    # The adoption is tried FIRST: it needs no reading of the mailbox or of git.
                    rec.update(status="launched", handle=first, at=_iso(now))
                    self._action("launch-adopted-alive", detail=f"{rec.get('seat')} {line_id}: {first}")
                    changed = True
                    continue
                moved, why = self._first_launch_moved_on(line_id, failure)
                if moved:
                    # (b) the first Worker finished the work anyway: its own delivered worker_done, or a commit of
                    # the row's product after the launch. Close the row with that reason; never repeat the work.
                    rec.update(status="closed", closedAt=_iso(now), lastFailure=why, at=_iso(now))
                    self._action("launch-closed-by-first", detail=f"{rec.get('seat')} {line_id}: {why}"[:300])
                    changed = True
                    continue
            if rec.get("status") == "launching" and not rec.get("handle"):
                started = _epoch(rec.get("at"))
                match = next((h for h, row in ledger.items() if task and row.get("task") == task
                              and _epoch(row.get("at")) >= started - 5), "")
                if match:
                    rec.update(status="launched", handle=match, at=_iso(now))
                    changed = True
                elif refused:
                    live_tab = LAUNCH_LIVE_TAB_RE.search(refused)
                    if LAUNCH_PRODUCT_KEY_RE.match(refused):
                        rec.update(status="failed", lastFailure=refused, at=_iso(now))
                        self._action("launch-refused", detail=f"{rec.get('seat')} {line_id}: {refused}")
                        self._incident("seat-product-key", f"{rec.get('seat')} {line_id}: {refused}", now=now,
                                       key=f"qproductkey:{line_id}", every=3600.0)
                    elif LAUNCH_LOAD_REFUSED_RE.match(refused):
                        rec.update(status="pending", lastFailure=refused, at=_iso(now))
                        self._action("launch-refused", detail=f"{rec.get('seat')} {line_id}: {refused}")
                    elif LAUNCH_TASK_DONE_RE.search(refused):
                        # Same freeze: the task this line launches is already settled, so the line's work is done.
                        rec.update(status="closed", closedAt=_iso(now), lastFailure=refused, at=_iso(now))
                        self._action("launch-already-done", detail=f"{rec.get('seat')} {line_id}")
                    elif live_tab:
                        rec.update(status="launched", handle=live_tab.group(1), lastFailure=refused, at=_iso(now))
                        self._action("launch-adopted", detail=f"{rec.get('seat')} {line_id}: {live_tab.group(1)}")
                    else:
                        attempts = int(rec.get("attempts") or 0) + 1
                        exhausted = attempts >= QUEUE_LAUNCH_TRIES
                        rec.update(status="failed" if exhausted else "pending", attempts=attempts,
                                   lastFailure=refused, at=_iso(now))
                        self._action("launch-refused", detail=f"{rec.get('seat')} {line_id}: {refused} "
                                                              f"(attempt {attempts})")
                        if exhausted:
                            self._incident("queue-launch-failed",
                                           f"{rec.get('seat')} {line_id}: {refused}", now=now,
                                           key=f"qlaunch:{line_id}", every=3600.0)
                    changed = True
                elif task in failures:
                    attempts = int(rec.get("attempts") or 0) + 1
                    exhausted = attempts >= QUEUE_LAUNCH_TRIES
                    rec.update(status="failed" if exhausted else "pending", attempts=attempts,
                               lastFailure=str((failures[task] or {}).get("reason")
                                               or "launch reported FAILED")[:300], at=_iso(now))
                    if exhausted:
                        self._incident("queue-launch-failed",
                                       f"{rec.get('seat')} {line_id}: {(failures[task] or {}).get('reason')}",
                                       now=now, key=f"qlaunch:{line_id}", every=3600.0)
                    changed = True
                elif now - _epoch(rec.get("at")) >= STALE_LAUNCH_SECONDS:
                    attempts = int(rec.get("attempts") or 0) + 1
                    exhausted = attempts >= QUEUE_STALE_TRIES
                    rec.update(status="failed" if exhausted else "pending", attempts=attempts,
                               lastFailure="launch never reported a handle (stale)", at=_iso(now))
                    self._action("queue-stale-launch", detail=f"{rec.get('seat')} {line_id} -> "
                                 f"{rec.get('status')} (attempt {attempts})")
                    changed = True
            if rec.get("status") in ("launching", "launched") and rec.get("handle") and rec["handle"] not in live:
                rec.update(status="closed", closedAt=_iso(now))
                changed = True
        for line_id in list(self._launch_procs):  # a settled line's exited launcher is not kept for ever
            rec = self.state["queue"].get(line_id) or {}
            if rec.get("status") != "launching" and self._launch_procs[line_id].poll() is not None:
                self._launch_procs.pop(line_id, None)
        if changed:
            self._save_state()

    def _launch_refusal(self, line_id: str, rec: dict) -> str:
        proc = self._launch_procs.get(line_id)
        if proc is not None and proc.poll() is None:
            return ""  # still launching: nothing to say yet
        if proc is not None:
            self._launch_procs.pop(line_id, None)
        name = str(rec.get("log") or "")
        if not name:
            return ""
        try:
            text = (self.runtime / name).read_bytes()[-4096:].decode("utf-8", "replace")
        except OSError:
            return ""
        found = LAUNCH_REFUSED_RE.search(text)
        if not found:
            return ""
        reason = found.group(1).split("—")[0].strip()
        cpu = re.search(r"CPU\s+([\d.]+)\s*%", reason)
        if cpu:
            return f"refused: cpu {cpu.group(1)} %"
        return f"refused: {reason}"[:200]

    def _launch_gate(self, live_workers: int, launch: bool = True) -> LoadVerdict:
        r"""The machine gate read FRESH, right before a launch decision (never the tick's cached reading)."""
        self._verdict = self._machine = None
        verdict = self.load_verdict(live_workers)
        if launch and (self.runtime / LAUNCH_HOLD_FILE).exists():
            reason = "owner launch hold (.runtime/launch_hold)"
            if reason not in verdict.block:
                verdict.block.append(reason)
        return verdict

    def _refusal_text(self, verdict: LoadVerdict) -> str:
        machine, limits = self._machine, self.config.limits
        cpu = machine.cpu_percent if machine else None
        if cpu is not None and limits.max_load and cpu > limits.max_load:
            return f"refused: cpu {cpu:g} %"
        free = machine.free_ram_gb if machine else None
        if free is not None and limits.min_free_ram_gb and free < limits.min_free_ram_gb:
            return f"refused: free ram {free:g} GB"
        return "refused: " + ("; ".join(verdict.block) or "machine busy")

    def _name_refused_rows(self, seats: list["Seat"], others: list[dict],
                           verdict: "LoadVerdict", now: float) -> bool:
        reason = self._refusal_text(verdict).split(": ", 1)[-1]
        waits = self.state.setdefault("queueWait", {})
        named: list[str] = []
        for seat in seats:
            try:
                item, _lane = self._queue_pick(seat, others, now)
            except Exception:  # noqa: BLE001 - naming a row must never break the refill pass
                item = None
            if not item:
                continue
            line = str(item.get("id"))
            if str(waits.get(line) or "").startswith(REFUSAL_WAIT):
                continue  # keep the first refusal time: that is what the operator waits from
            waits[line] = f"{REFUSAL_WAIT}{_iso(now)}: {reason}"
            named.append(f"{seat.name} {line}")
        if named:
            # ONE line per refused pass, naming the rows (the refusal of a single pass may hold several seats).
            self._action("launch-refused", detail=f"refused: {reason} — waiting: {', '.join(named)}"[:300])
        return bool(named)

    def _clear_refusal_waits(self, short) -> bool:
        """Drop refusal reasons once a pass reads an open gate; a row still waiting then shows its OWN reason."""
        waits = self.state.get("queueWait") or {}
        if not waits:
            return False
        changed = False
        for seat_name in short:
            for row in self._queue_pending(seat_name):
                line = str(row.get("id"))
                if str(waits.get(line) or "").startswith(REFUSAL_WAIT):
                    waits.pop(line, None)
                    changed = True
        return changed

    def _refuse_log(self, verdict: LoadVerdict, now: float) -> None:
        last = float(self.state["maintAt"].get("refusedAt") or 0.0)
        if last and now - last < REFUSAL_LOG_SECONDS:
            return
        self.state["maintAt"]["refusedAt"] = now
        self._action("launch-refused", detail=self._refusal_text(verdict))

    def _maintenance_step(self, others: list[dict], now: float) -> None:
        """Hold the roster at all times: close what is settled, fill what is short.

        The Producer still owns WHAT the work is — it appends lines to WORKER_QUEUE. The Guardian owns the
        mechanics: it reaps finished tabs, launches the next queued line into every short seat (roster order =
        priority, so the Codex seats are never idle while the queue has work for them) and never types into a seat
        that showed a limit.
        """
        self._seat_status_pass = None
        self._step(self._roster_reset_step, now)
        self._step(self._flex_refresh, now)
        self._step(self._report_stale_browsers, now)
        self._step(self._reconcile_queue, others, now)
        self._step(self._git_index_lock_step, now)
        self._step(self._reap_step, others, now)
        self._step(self._refill_step, others, now)

    def _launch_paste_nudge(self, others: list[dict], now: float) -> None:
        """Submit a young launch once when an OpenCode paste is visibly stuck across two looks."""
        ledger = self._launch_ledger()
        handles = {str(row.get("handle")): row for row in others}
        lead_seats = {lead.seat for lead in self.config.leads}
        path = self.runtime / "launch-enter-observations.json"
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                state = {}
        except (OSError, ValueError):
            state = {}
        observations = state.setdefault("seen", {})
        sent = set(state.setdefault("sent", []))
        mailbox_senders = set()
        try:
            for line in (self.runtime / "mailbox" / "actionable.jsonl").read_text(encoding="utf-8").splitlines():
                try:
                    mailbox_senders.add(str((json.loads(line).get("message") or {}).get("from") or ""))   # the log keeps the sender in `message`
                except (ValueError, AttributeError):
                    continue
        except OSError:
            pass
        for handle, row in handles.items():
            rec = ledger.get(handle) or {}
            seat = str(rec.get("seat") or "")
            launched_at = _epoch(rec.get("at"))
            roster_seats = {item.name for item in self.config.roster}
            title = str(row.get("title") or "").casefold()
            if (not launched_at or now - launched_at < 0 or now - launched_at >= 3600
                    or seat not in roster_seats or seat in lead_seats
                    or self.config.producer_title.casefold() in title
                    or handle == str((self.binding or {}).get("handle") or "")
                    or self._ignored(row) or handle in sent or handle in mailbox_senders):
                observations.pop(handle, None)
                continue
            screen, draft = self._view(handle, fresh=True)
            lines = _tail(screen, 12).splitlines()
            marker_re = re.compile(r"\[Pasted\s+~?\d+\s+(?:lines?|chars?)\]", re.IGNORECASE)
            markers = marker_re.findall(draft) + marker_re.findall("\n".join(lines))
            clean_draft = marker_re.sub("", draft).strip()
            marker_lines = [marker_re.sub("", line).strip(" ┃│╹╻") for line in lines if marker_re.search(line)]
            marker_positions = [index for index, line in enumerate(lines) if marker_re.search(line)]
            adjacent_composer_text = any(
                lines[index].lstrip().startswith("┃") and lines[index].strip(" ┃│╹╻")
                for pos in marker_positions for index in range(pos + 1, min(len(lines), pos + 3))
            )
            if not markers or clean_draft or any(value for value in marker_lines) or adjacent_composer_text:
                observations.pop(handle, None)
                continue
            first = observations.get(handle)
            if first is None:
                observations[handle] = now
                continue
            if now - float(first) < 180.0:
                continue
            # Persist the one-shot fence before touching the tab; a failed CLI call is not retried blindly.
            sent.add(handle)
            state["sent"] = sorted(sent)
            _write_json(path, state)
            try:
                self.orca("terminal", "send", "--terminal", handle, "--enter", timeout=60)
            except Exception as exc:  # noqa: BLE001 - record the attempt and let other seats proceed
                self._action("launch-enter-failed", handle=handle, detail=f"one-shot recovery: {type(exc).__name__}: {exc}"[:180])
                continue
            self._action("launch-enter", handle=handle, detail="young launch paste marker persisted across two looks; one Enter")
        state["seen"] = observations
        state["sent"] = sorted(sent)
        _write_json(path, state)



    def _git_index_lock_step(self, now: float) -> None:
        r"""clear a dead commit's ``.git/index.lock`` (one stat per tick when there is none)."""
        result = reap_stale_index_lock(Path(self.project), now)
        if not result:
            return
        if result["status"] == "reaped":
            detail = f"{result['path']} age {result['ageSeconds']:.0f}s size {result['sizeBytes']} B, no git process alive"
            self._action("git-index-lock-reaped", detail=detail)
            try:
                with (self.runtime / "git-lock-reaps.jsonl").open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps({"at": _iso(now), **result}, ensure_ascii=False) + "\n")
            except OSError:
                pass
        elif result.get("ageSeconds", 0) >= GIT_INDEX_LOCK_STALE_SECONDS:
            # an old lock that was kept (git alive / unreadable): say so, at most every 10 minutes
            self._incident("git-index-lock-kept", f"{result['path']} age {result['ageSeconds']:.0f}s: {result['reason']}",
                           now=now, key="git-index-lock-kept", every=600.0)

    def _reap_step(self, others: list[dict], now: float) -> None:
        maint = self.state["maintAt"]
        if now - float(maint.get("scratchExports") or 0.0) >= SCRATCH_EXPORT_SECONDS:
            maint["scratchExports"] = now
            self._step(self._notice_scratch_exports, now)
        if now - float(maint.get("childWtReap") or 0.0) >= CHILD_WT_REAP_SECONDS:
            self._reap_child_worktrees(now)
            maint["childWtReap"] = now
            self._save_state()
        if now - float(maint.get("orcaWorktrees") or 0.0) >= ORCA_WT_PRUNE_SECONDS:
            self._prune_orca_worktrees(now)
            maint["orcaWorktrees"] = now
            self._save_state()
        if now - float(maint.get("mergedBranches") or 0.0) >= MERGED_BRANCH_SECONDS:
            self._prune_merged_branches(now)
            maint["mergedBranches"] = now
            self._save_state()
        if now - float(maint.get("strayWorktrees") or 0.0) >= ORCA_WT_PRUNE_SECONDS:
            self._prune_stray_worktrees(now)
            maint["strayWorktrees"] = now
            self._save_state()
        if now - float(maint.get("laneShells") or 0.0) >= REAP_SECONDS:
            maint["laneShells"] = now
            self._close_lane_shells(now)
        if now - float(maint.get("ghostSeats") or 0.0) >= REAP_SECONDS \
                and bool(read_autonomy(self.runtime).get("enabled")):
            maint["ghostSeats"] = now
            self._step(self._close_ghost_seats, getattr(self, "_last_inventory", None), now)
        if now - float(maint.get("reap") or 0.0) >= REAP_SECONDS and not self._proc_alive(maint.get("reapPid")):
            if self._spawn([sys.executable, str(self.project / "tools" / "worker.py"), "reap", "--apply", "--idle"], "reap", now):
                maint["reap"] = now
                self._action("auto-reap", detail="worker.py reap --apply --idle")

    def _close_lane_shells(self, now: float) -> list[str]:
        r"""Only a tab whose worktree lies directly under CHILD_WT_ROOT, with no agent, whose title and last screen line
        are the same bare prompt on two sweeps at least a minute apart, with the same incarnation. Anything
        unreadable, typed or running is kept."""
        try:
            rows = _terminals(self.orca("terminal", "list", "--limit", "500"))
        except Exception:  # noqa: BLE001 - unverifiable: close nothing
            rows = None
        if rows is None:
            return []
        before = getattr(self, "_lane_shell_seen", {})
        seen: dict[str, tuple[str, float]] = {}
        closed: list[str] = []
        for row in rows:
            handle, inc = str(row.get("handle") or ""), str(row.get("incarnationId") or "")
            if not (handle and inc and row.get("connected")) or row.get("agentIdentity"):
                continue
            if Path(str(row.get("worktreePath") or "/")).parent != Path(CHILD_WT_ROOT):
                continue
            if not _shell_title(str(row.get("title") or "")):
                continue
            try:
                text, draft = self._view(handle, fresh=True)
            except Exception:  # noqa: BLE001
                continue
            if draft or not _confirmed_shell_prompt(str(row.get("title") or ""), text):
                continue
            old = before.get(handle)
            first = old[1] if old and old[0] == inc else now
            seen[handle] = (inc, first)
            if now - first >= 60.0 and self._close(handle):
                del seen[handle]
                closed.append(handle)
                self._action("lane-shell-closed", handle=handle, detail=str(row.get("worktreePath")))
        self._lane_shell_seen = seen
        return closed

    def _reap_child_worktrees(self, now: float) -> list[str]:
        """Name fully accepted, clean Orca child worktrees with no process in them. Removal is the lane pass's
        (``_prune_orca_worktrees``), with its holds."""
        try:
            payload = self.orca("worktree", "list")
        except Exception as exc:  # noqa: BLE001
            self._action("child-worktree-reap-skip", detail=f"worktree list unverifiable: {type(exc).__name__}")
            return []
        rows = _unwrap(payload).get("worktrees")
        if not isinstance(rows, list):
            self._action("child-worktree-reap-skip", detail="worktree list has no worktrees array")
            return []
        queue = self._queue_items()
        saved = self.state.get("queue", {})
        completed = self._completed_task_ids()
        delivered = self._delivered_success_ids()
        reaped: list[str] = []
        root = Path(CHILD_WT_ROOT)
        for row in rows:
            if not isinstance(row, dict):
                continue
            path = Path(str(row.get("path") or ""))
            if path.parent != root or not re.fullmatch(r".+", path.name):
                continue
            match = _child_worktree_queue_match(path.name, queue)
            if not match:
                continue
            rec = saved.get(match.get("id"), {})
            task = str(rec.get("task") or "")
            if rec.get("status") != "closed" or not task or task not in completed or task not in delivered:
                continue
            if _process_cwd_inside(path):
                continue
            code, status, _err = self.git_runner(path, ["status", "--porcelain"])
            if code != 0 or status.strip():
                continue
            code, head, _err = self.git_runner(path, ["rev-parse", "HEAD"])
            if code != 0 or not head.strip():
                continue
            code, refs, _err = self.git_runner(path, ["for-each-ref", "--format=%(refname)", "--contains", head.strip(), "refs/remotes/origin"])
            if code != 0 or not any(ref.startswith("refs/remotes/origin/") and ref != "refs/remotes/origin/HEAD"
                                    for ref in refs.splitlines()):
                continue
            self._incident("legacy-worktree-kept", f"{path} queue={match['id']} task={task}",
                           now=now, key=f"legacy-worktree:{path}", every=3600.0)
        return reaped

    def _notice_scratch_exports(self, now: float) -> None:
        if not (Path(self.project) / "tools/clean_copy.py").is_file():
            return  # the notice names this tool; a project without it (a fixture) must not report the host's /tmp
        binding = self.binding or {}
        sender = str(binding.get("handle") or "")
        for path, handle in scratch_allocator.unmarked_exports():
            scope = f"unmarked-export:{path}:{handle}"
            detail = f"{path} is an unmarked project export. Use python3 tools/clean_copy.py make for the next copy."
            if now - self.incident_at.get(scope, float("-inf")) >= 3600:
                self._incident("unmarked-worker-export", f"{detail} Worker {handle or 'unknown'}.",
                               now=now, key=scope, every=3600.0)
            if handle and sender and handle != sender:
                mailed = scope + ":mail"
                if now - self.incident_at.get(mailed, float("-inf")) < 3600:
                    continue
                try:
                    self.orca("orchestration", "send", "--from", sender, "--to", handle, "--type", "status",
                              "--subject", "Unmarked project export", "--body", detail)
                except Exception as exc:  # noqa: BLE001 - attempt attribution for the remaining exports
                    self._incident("scratch-export-mail-failed", f"{handle}: {type(exc).__name__}",
                                   now=now, key=mailed + ":failure")
                else:
                    self.incident_at[mailed] = now

    def _prune_stray_worktrees(self, now: float) -> list[str]:
        try:
            done = disk_guard.stray_worktrees_pass(disk_guard.CACHE_ROOT, self.project, self.runtime, self.config.disk,
                                                   apply=True, now=now, state_queue=self.state.get("queue"),
                                                   orca=self.orca)
        except Exception as exc:  # noqa: BLE001 - a broken prune must never stop the Guardian
            self._action("stray-worktree-prune-skip", detail=f"{type(exc).__name__}: {exc}"[:160])
            return []
        gone = [r for r in done.get("rows") or [] if r.get("removed")]
        for row in gone:
            self._action("stray-worktree-pruned", detail=f"{row['path']} {row.get('sizeMb', 0)} MB "
                         f"{row.get('reason') or ''}".rstrip())
        for text in done.get("incidents") or []:
            self._incident("stray-worktree-kept", text, now=now, key=f"stray:{text[:60]}", every=6 * 3600.0)
        return [r["path"] for r in gone]

    def _prune_merged_branches(self, now: float) -> list[str]:
        r"""Only branches whose tip is already in the local main branch, not checked out, 2 h untouched; origin twins
        only when the main branch of origin holds their tip. Over the worktree cap is an incident (6 h), never a removal."""
        try:
            done = disk_guard.merged_branches_pass(self.project, self.runtime, now=now, apply=True, remote=True)
        except Exception as exc:  # noqa: BLE001 - a broken pass must never stop the Guardian
            self._action("merged-branch-prune-skip", detail=f"{type(exc).__name__}: {exc}"[:160])
            return []
        if done.get("error"):
            self._action("merged-branch-prune-skip", detail=str(done["error"])[:160])
            return []
        if done.get("deleted"):
            self._action("merged-branches-deleted", detail=f"{len(done['deleted'])} local, "
                         f"{len(done.get('remoteDeleted') or [])} origin: {', '.join(done['deleted'][:5])}"[:200])
        if int(done.get("worktrees") or 0) > int(done.get("cap") or disk_guard.WORKTREE_CAP):
            self._incident("worktree-cap", f"{done['worktrees']} worktrees > cap {done['cap']}",
                           now=now, key="worktree-cap", every=6 * 3600.0)
        return list(done.get("deleted") or [])

    def _prune_orca_worktrees(self, now: float) -> list[str]:
        r"""Live changes stay the Producer's: this only removes a worktree that is clean, pushed, 2 h idle, named
        by no live queue row or lane script, and has no agent terminal. A dirty/unpushed one is kept and
        listed in `guardian.py status`. Any unreadable Orca answer skips the pass."""
        try:
            done = disk_guard.orca_worktrees_pass(
                self.project, self.runtime, root=Path(CHILD_WT_ROOT), now=now, apply=True,
                orca=self.orca, state_queue=self.state.get("queue"), cfg=self.config.disk,
                cache_root=disk_guard.CACHE_ROOT)
        except Exception as exc:  # noqa: BLE001 - a broken prune must never stop the Guardian
            self._action("orca-worktree-prune-skip", detail=f"{type(exc).__name__}: {exc}"[:160])
            return []
        if done.get("error"):
            self._action("orca-worktree-prune-skip", detail=str(done["error"])[:160])
            return []
        for row in done.get("rows") or []:
            if row.get("removed"):
                self._action("orca-worktree-pruned", detail=f"{row['path']} {row.get('sizeMb', 0)} MB "
                             f"{row.get('reason') or ''}".rstrip())
            elif str(row.get("verdict") or "").startswith(("orca worktree rm failed", "orca worktree rm left")):
                self._action("orca-worktree-prune-failed", detail=f"{row['path']} {row.get('verdict')}")
            if row.get("held"):
                text = f"{row['path']}: settled lane kept: {row.get('verdict')}"
                self._incident("orca-worktree-held", text, now=now, key=f"orca-held:{text[:160]}", every=6 * 3600.0)
        return list(done.get("removed") or [])

    def _completed_task_ids(self) -> set[str]:
        run = paths.resolve_run()
        if not run:
            return set()
        try:
            payload = self.orca("orchestration", "task-list", "--run", run, "--full")
        except Exception:
            return set()
        tasks = _unwrap(payload).get("tasks")
        if not isinstance(tasks, list):
            return set()
        return {str(task.get("id")) for task in tasks if isinstance(task, dict)
                and str(task.get("status") or "").casefold() == "completed"}

    def _delivered_success_ids(self) -> set[str]:
        try:
            mailbox = Path(os.environ["PRODUCER_MAILBOX_DIR"]) if os.environ.get("PRODUCER_MAILBOX_DIR") \
                else self.project / ".runtime" / "mailbox"
            rows = _lead.read_rows(mailbox / "actionable.jsonl")
        except Exception:
            return set()
        found = set()
        for row in rows:
            if row.get("type") != "worker_done":
                continue
            payload = _lead._payload(row.get("message"))
            task = str(payload.get("taskId") or "")
            if task and payload.get("outcome") == "succeeded":
                found.add(task)
        return found

    def _refill_step(self, others: list[dict], now: float) -> None:
        maint = self.state["maintAt"]
        if now - float(maint.get("refill") or 0.0) < REFILL_SECONDS:
            return
        seat_status = self._seat_status(others)
        short = {seat.name for seat, _live in self._short_seats(seat_status, now)}
        if not short:
            return
        # Tabs take time to appear in inventory. The saved queue already owns those slots.
        starting = [rec for rec in self.state["queue"].values() if rec.get("status") == "launching"]
        occupied = len(others) + len(starting) + len(self._structured_leads(lead_batch.ownership(self.runtime)))
        verdict = self._launch_gate(occupied)
        light = self.config.limits.cpu_light_seats
        light_open = verdict.cpu_only and any(name in light for name in short)
        if verdict.busy and not light_open:
            maint["refill"] = now
            self._name_refused_rows([seat for seat, _live in self._short_seats(seat_status, now)],
                                    others, verdict, now)
            self._save_state()
            self._refuse_log(verdict, now)
            return
        run = paths.resolve_run()
        if not run:
            self._incident("queue-no-run", "roster short but no Orca Run is bound; the queue cannot be launched",
                           now=now, key="queue-run", every=1800.0)
            return
        maint["refill"] = now
        self._clear_refusal_waits(short)      # an open gate: the reason goes, the row shows its own state again
        self._save_state(required=True)
        producer = self._queue_producer(run, now)
        in_flight_rows = self._in_flight_rows(run)
        in_flight: dict[str, str] = {}
        for key, live_task in in_flight_rows:
            in_flight[key] = in_flight.get(key) or live_task
        live_ids = {live_task for _key, live_task in in_flight_rows}
        launched_this_pass = False
        roster = self.config.roster
        if maint.get("nextSeat"):
            offset = next((i for i, s in enumerate(roster) if s.name == maint["nextSeat"]), 0)
            roster = roster[offset:] + roster[:offset]
        for index, seat in enumerate(roster):
            if seat.name not in short:
                continue
            item, lane = self._queue_pick(seat, others, now)
            if item is None:
                continue
            if launched_this_pass:
                verdict = self._launch_gate(occupied)
            if verdict.busy_for(seat.name, light):
                if verdict.cpu_only:
                    self._name_refused_rows([seat], others, verdict, now)
                    continue
                if launched_this_pass:
                    maint["nextSeat"] = seat.name
                    self._name_refused_rows([seat], others, verdict, now)
                    self._save_state(required=True)
                    self._refuse_log(verdict, now)
                    return
            brief = str(item.get("brief") or "").strip()
            spec = (f"Execute the brief in {brief} exactly as written; do not widen the task. "
                    f"That path is your own task and nobody else's: never look your task up in "
                    f"work/agents/registers/WORKER_QUEUE.jsonl, in a .runtime/briefs listing or in an Orca task "
                    f"list — the rows there are other workers' lanes. "
                    f"Your product: {item.get('product') or 'the files the brief names'}. "
                    f"Prove the work (test/log), send worker_done with the numbers, and stop.") if brief \
                else str(item.get("spec") or "Execute the task title exactly; prove the work and stop.")
            spec += ("\n\nNo-prompt rule: never `rm` a path built from a shell variable (`rm -f $R/*.png`); use a literal "
                     "absolute path or \"${R:?}\"/*.png. Allocate worker copies with `python3 tools/clean_copy.py make <name>` "
                     "and worktrees with `python3 tools/clean_copy.py worktree <name>`.")
            practice = _practice_prompt(self.project, item, seat.name, lane)
            if practice:
                spec += "\n\n" + practice
            title = str(item.get("title") or item["id"])
            task = _adoptable_task(str(item["id"]), title, self.state["queue"], in_flight, live_ids)
            adopted = bool(task)  # an adopted task keeps the spec it was created with: the tab must be TYPED its brief
            code = ""
            if not task:
                task, code = self._task_create(run, producer, title, spec)
                if not task and code == "consumer_fenced":
                    task, code = self._selfbind_task_create(run, producer, title, spec)
                    if task:
                        self._action("queue-selfbind",
                                     detail=f"{seat.name} {item['id']}: rebound the Run, launched")
            if not task:
                self._incident("queue-task-create-failed",
                               f"{seat.name} {item['id']}: task-create returned no task id"
                               + (f" ({code})" if code else ""),
                               now=now, key=f"qtask:{item['id']}", every=1800.0)
                continue
            line = str(item["id"])
            self.state.setdefault("queueWait", {}).pop(line, None)
            queue = self.state["queue"]
            previous = queue.get(line)
            queue[line] = {"attempts": (previous or {}).get("attempts", 0), "status": "launching", "task": task, "seat": seat.name, "at": _iso(now),
                           "title": str(item.get("title") or ""), "zone": _queue_zones(item), "lead": lane, "batch": item.get("batch", "")}
            try:
                self._save_state(required=True)
            except OSError:
                if previous is None:
                    queue.pop(line)
                else:
                    queue[line] = previous
                raise
            argv = [sys.executable, str(self.project / "tools" / "worker.py"), "launch", "--task", task,
                    "--route", seat.name, "--title", f"{seat.title_prefix} · {str(item.get('title') or item['id'])}"[:60]]
            if adopted and not brief:
                try:
                    brief = self._adopted_spec_file(line, title, spec)
                except OSError:
                    brief = ""       # still --adopted: the typed brief-less line beats an injected stale spec
            if brief:
                argv += ["--brief", brief]
            if adopted:
                argv += ["--adopted"]
            argv += ["--wait", str(int(LAUNCH_WAIT_SECONDS))]
            product = str(item.get("product") or "").strip()
            if product:
                argv += ["--product", product]
            occupied += 1
            launched_this_pass = True
            if self._spawn(argv, "launch", now, line=line):
                owners = lead_batch.ownership(self.runtime)
                owner = lane or item.get("batch") or next((key for key, batch in owners.items() if line in batch["rows"]), "")
                maint.setdefault("ownerGrants", {}).setdefault(seat.name, {})[owner] = now
                maint["nextSeat"] = roster[(index + 1) % len(roster)].name
                self._save_state()
                self._action("auto-launch", detail=f"{seat.name} {item['id']} task={task}")

    def _adopted_spec_file(self, line: str, title: str, spec: str) -> str:
        """Write a brief-less adopted row's OWN spec to ``.runtime/adopted_specs/<line>.md``; the repo-relative path."""
        folder = self.runtime / "adopted_specs"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / ((re.sub(r"[^A-Za-z0-9._-]+", "_", line).strip("._") or "line") + ".md")
        path.write_text(f"# {title}\n\nQueue line {line} (an adopted Orca task: its Task block is NOT your "
                        f"task; this file is).\n\n{spec}\n", encoding="utf-8")
        try:
            return str(path.resolve().relative_to(self.project.resolve()))
        except ValueError:
            return str(path)

    def _capacity_jobs(self) -> list[dict]:
        jobs = []
        for path in (self.runtime / "capacity").glob("*.json"):
            record = _read_json(path)
            if self._proc_alive(record.get("pid")):
                jobs.append(record)
        return jobs

    def _idle_workers(self, others: list[dict], now: float) -> list[tuple[str, int]]:
        idle: list[tuple[str, int]] = []
        capacity = {job.get("handle") for job in self._capacity_jobs()}
        for row in others:
            handle = str(row.get("handle"))
            if not handle or handle in self.state["sleeping"]:
                continue
            if handle in capacity or self._lead_lane_of(handle):
                continue
            screen = self._read_screen(handle)
            changed = self._note_change(handle, screen, now)
            if changed or _is_busy(screen) or _is_finished(screen):
                continue
            if self._is_idle(handle, now, self.config.worker_idle_seconds):
                idle.append((handle, int((now - self.changed_at[handle]) / 60.0)))
        return idle

    # ------------------------------------------------------------ rotation
    def _ask_rotate(self, handle: str) -> bool:
        r"""Deliver ROTATE NOW; a refused/untouchable TUI is recorded, never fatal to the rotation state."""
        try:
            return self._type_checked(handle, ROTATE_TEXT)
        except Exception as exc:  # noqa: BLE001 - the ask is durable; delivery is retried or the deadline recovers
            self._action("rotate-ask-failed", handle=handle, detail=f"{type(exc).__name__}: {exc}"[:160])
            return False

    def rotation_due_at(self, started: float) -> float:
        r"""When the seat's rotation falls due."""
        period = self.config.seat_max_seconds
        if not self.config.rotate_on_clock or period <= 0:
            return started + period
        offset = time.localtime(started).tm_gmtoff
        earliest = started + period / 2.0
        return math.ceil((earliest + offset) / period) * period - offset

    def rotation_due(self, started: float, now: float) -> bool:
        return now >= self.rotation_due_at(started)

    def _rotation_step(self, row: dict, screen: str, now: float) -> bool:
        """Two-phase succession. Returns True when this tick's seat handling is finished."""
        binding = self.binding or {}
        handle = str(row.get("handle"))
        rotation = self.state.get("rotation")
        started = float(binding.get("startedAt") or now)
        busy = _is_busy(screen)
        if binding.get("reason") in ("rotation", "rotation-recovery") and not binding.get("bootstrapped") \
                and not self._bootstrap_exhausted():
            return False
        if not rotation:
            if not self.rotation_due(started, now):
                return False
            if busy and now - self.rotation_due_at(started) < 900.0:
                return False  # let the turn finish; ask at the first quiet moment (or after 15 min regardless)
            free = self._composer_free(handle)
            self.state["rotation"] = {"phase": "asked", "askedAt": now, "asks": int(free),
                                      "lastAskAt": now, "handle": handle}
            self._save_state()
            if free:
                self._ask_rotate(handle)
            self._action("rotate-now" if free else "rotate-draft-preserved", handle=handle,
                         detail=f"seat age {int(now - started)}s")
            return True
        try:
            asked_at = float(rotation["askedAt"]) if rotation.get("phase") != "done" else None
        except (KeyError, TypeError, ValueError):
            asked_at = None
        if rotation.get("handle") != handle or asked_at is None:
            self.state["rotation"] = None
            self._save_state()
            return False
        ok, why = self.handover_proof(asked_at)
        if not ok:
            rotation.pop("okAt", None)
        elif busy:
            if "okAt" not in rotation:
                rotation["okAt"] = now
                self._save_state()
            first_ok = float(rotation["okAt"])
            if now - first_ok >= self.config.rotate_busy_grace_minutes * 60.0:
                busy = False
                self._action("rotate-busy-override", handle=handle,
                             detail=f"HANDOVER committed {int(now - first_ok)}s ago, seat still busy: successor launched")
        expired = now - asked_at >= self.config.rotate_ask_minutes * 60 * self.config.rotate_max_asks
        recovery = expired and not ok
        if (ok and not busy) or recovery:
            if now < self.state["launchRetryAt"]:
                return True
            route = self.pick_route("rotation", now, binding.get("route"))
            if route is None:
                self._incident("no-live-route", "rotation due but no route is available", now=now)
                return True
            if recovery:
                # Retire the predecessor from supervision, without scheduling its tab for closure.
                self._action("rotation-recovery", handle=handle, detail=why)
                self._launch(route, "rotation-recovery", now)
            else:
                # Only rotate a proven handover. Never stall succession on a failed archive.
                import handover_rotate
                try:
                    detail = handover_rotate.auto_rotate(self.project)
                    if detail:
                        self._action("handover-rotated", handle=handle, detail=detail)
                except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                    self._incident("handover-rotate-failed", str(exc), now=now)
                self._launch(route, "rotation", now, old=row, need_proof_since=asked_at)
            return True
        if now - float(rotation.get("lastAskAt") or asked_at) >= self.config.rotate_ask_minutes * 60.0:
            if int(rotation.get("asks", 1)) < self.config.rotate_max_asks:
                if self._composer_free(handle):
                    rotation["asks"] = int(rotation.get("asks", 1)) + 1
                    rotation["lastAskAt"] = now
                    self._save_state()
                    self._ask_rotate(handle)
                    self._action("rotate-now", handle=handle, detail=f"ask {rotation['asks']}: {why}")
            else:
                self._incident("rotation-stalled", f"{handle} has not committed HANDOVER ({why}); it stays open "
                               "— nothing is closed without a committed HANDOVER", now=now, every=1800.0)
        return True

    # ------------------------------------------------------------ one tick
    # ------------------------------------------------------------ machine limits
    def temp_reading(self) -> TempProbe:
        """This tick's one real write into ``tempfile.gettempdir()``; memoised, and it never raises.

        ``tick`` clears the memo at the start of every tick, so the probe runs at most once per tick. A probe
        that itself explodes is an unmeasurable reading (``ok=None``), never a crashed tick.
        """
        if self._temp is None:
            try:
                probe = self.temp_probe()
            except Exception as exc:  # noqa: BLE001 - a broken probe must not stop the Guardian
                probe = TempProbe(ok=None, error=f"{type(exc).__name__}: {exc}"[:120])
            if not isinstance(probe, TempProbe):
                probe = TempProbe(ok=None, error="temp probe returned no reading")
            self._temp = probe
        return self._temp

    def _temp_step(self, now: float) -> None:
        """One incident per temp-full episode, an all-clear when writes work again, never a crash."""
        temp = self.temp_reading()
        if temp.ok is False and temp.full:
            if not self._temp_episode:
                self._temp_episode = True
                self._incident(
                    "temp-unwritable",
                    f"{temp_reason(temp)} — free space in the temp volume or raise this user's quota; "
                    "no Worker tab or rotation is launched until a write succeeds", now=now, key="temp", every=0.0)
            return
        if temp.ok is True:
            if self._temp_episode:
                self._temp_episode = False
                self.incident_at.pop("temp", None)
                self._action("temp-recovered", detail=f"temp write works again in {temp.directory}")
            return
        # Unmeasurable or a non-quota OSError: reported (rate-limited), never a brake and never a crash.
        self._incident("temp-probe-failed", f"temp write probe failed: {temp.error or 'no reading'}",
                       now=now, key="temp-probe", every=3600.0)

    def _disk_step(self, now: float) -> None:
        r"""free GB every tick; below the prune line remove settled worktrees/clean copies; below the stop line launch nothing (load_verdict adds the reason); below warn tell the Producer once an hour."""
        cfg = self.config.disk
        try:
            result = disk_guard.guard_tick(disk_guard.CACHE_ROOT, self.project, self.runtime, cfg,
                                           state_queue=self.state.get("queue"), now=now, orca=self.orca,
                                           lane_root=CHILD_WT_ROOT)
        except Exception as exc:  # noqa: BLE001 - a broken guard must never stop the Guardian
            self._disk = {"free": None, "block": "", "error": f"{type(exc).__name__}: {exc}"[:120]}
            self._incident("disk-guard-failed", self._disk["error"], now=now, key="disk-guard", every=3600.0,
                           owner="disk")
            return
        result.pop("plan", None)
        self._disk = result
        for row in result["removed"]:
            self._action("disk-prune", detail=f"{row['path']} {row['sizeMb']} MB {row['reason']}"
                         + ("" if row.get("removed") else " (NOT removed)"))
        for row in result.get("owner") or []:
            if row.get("removed"):
                self._action("disk-owner-remove", detail=f"{row['path']} {row.get('sizeMb', 0)} MB {row.get('reason')}"
                             + (f"; backup ref {row['backupRef']}" if row.get("backupRef") else "")
                             + (f"; dirt {row['backup']}" if row.get("backup") else ""))
        for text in result.get("incidents") or []:
            self._incident("disk-owner-keep", text, now=now, key="disk-owner:" + text[:80], every=3600.0,
                           owner="disk")
        if result.get("laneWarn"):
            self._incident("disk-lane-low", result["laneWarn"], now=now, key="disk-lane", every=3600.0,
                           owner="disk")
        self.state["disk"] = {"free": result["free"], "at": _iso(now), "block": result["block"],
                              "laneFree": result.get("laneFree")}
        if result["block"]:
            self._incident("disk-stop-launch", f"{result['block']} - no new worker is launched; remove settled "
                           "worktrees/clean copies by hand (python tools/disk_guard.py --dry-run)", now=now,
                           key="disk-stop", every=1800.0, owner="disk")
        elif result["warn"]:
            self._incident("disk-low", f"free disk {result['free']:g} GB < {cfg.warn_below_gb:g} GB: prune "
                           "worktrees/clean copies (python tools/disk_guard.py --dry-run)", now=now,
                           key="disk-warn", every=3600.0, owner="disk")

    def _tmp_sweep_step(self, now: float) -> None:
        r"""once per 30 min remove idle, unreferenced leftovers of /tmp (RAM); flag scripts living there."""
        if not self.tmp_sweep_dir:
            return
        result = tmp_sweep.sweep_tick(self.runtime, now, Path(self.tmp_sweep_dir))
        for row in result["removed"]:
            self._action("tmp-sweep", detail=f"{row['path']} {row['mb']} MB" + ("" if row["removed"] else " (NOT removed)"))
        for risk in result["risks"]:
            self._incident("tmp-script-risk", f"pid {risk['pid']} runs its script from /tmp: {risk['script']} "
                           "(a sweep never deletes it; move it out of RAM)", now=now,
                           key="tmp-script:" + risk["script"], every=3600.0)

    def tmp_usage_reading(self) -> TmpUsage:
        """This tick's /tmp pressure reading; memoised, and it never raises (``ok=None`` = unmeasurable)."""
        if self._tmp_usage is None:
            try:
                usage = self.tmp_usage_probe()
            except Exception as exc:  # noqa: BLE001 - a broken reader must not stop the Guardian
                usage = TmpUsage(ok=None, error=f"{type(exc).__name__}: {exc}"[:120])
            if not isinstance(usage, TmpUsage):
                usage = TmpUsage(ok=None, error="tmp usage probe returned no reading")
            self._tmp_usage = usage
        return self._tmp_usage

    def _tmp_step(self, now: float) -> None:
        """One ``tmp-high`` incident per high episode, an all-clear below 60 %, never a brake, never a delete.

        This is an EARLY WARNING, not the brake: the hard stop stays ``temp-unwritable`` (a failed write).
        ``/tmp`` climbing past 70 % of the lower of its tmpfs size and this user's quota is worth telling
        the Producer while Bash still works, together with the five biggest entries so it can act.
        """
        usage = self.tmp_usage_reading()
        if usage.ok is not True:
            self._incident("tmp-unmeasured", f"/tmp usage unreadable: {usage.error or 'no reading'}",
                           now=now, key="tmp-unmeasured", every=3600.0)
            return
        if usage.pct >= TMP_HIGH_PCT:
            if not self._tmp_high_episode:
                self._tmp_high_episode = True
                self._incident("tmp-high", tmp_high_reason(usage), now=now, key="tmp-high", every=0.0)
            return
        if usage.pct < TMP_RECOVER_PCT and self._tmp_high_episode:
            self._tmp_high_episode = False
            self.incident_at.pop("tmp-high", None)
            self._action("tmp-high-recovered",
                         detail=f"/tmp back to {usage.pct:.1f} % of {_human_bytes(usage.limit)} "
                                f"(below {TMP_RECOVER_PCT:g} %)")

    def load_verdict(self, live_workers: int) -> LoadVerdict:
        """The limits against this tick's reading (read once per tick, and only when a RAM/CPU limit is set).

        The temp-volume probe is read on every tick, independently of ``[limits]``: a full temp volume is
        not a load limit, it is a hard failure that nothing else in the machine check would ever see.
        """
        if self._verdict is None:
            limits = self.config.limits
            if limits.measured and self._machine is None:
                self._machine = self.machine()
            self._verdict = assess_load(limits, self._machine, live_workers, self.temp_reading())
            reason = (self._disk or {}).get("block") or ""
            if reason:
                self._verdict.block.append(reason)
            if self._verdict.notes:
                self._incident("machine-unmeasured", "; ".join(self._verdict.notes),
                               now=self.clock(), key="machine", every=3600.0)
        return self._verdict

    # ------------------------------------------------------------ Remote Control (opt-in)
    def _is_claude_tab(self, row: dict, text: str) -> bool:
        identity = str(row.get("agentIdentity") or "").casefold()
        return identity == "claude" if identity else claude_composer(text)

    def _rc_role(self, row: dict) -> str | None:
        """Which owner tab this is: the bound Producer, or a title on [remote_control] titles; else None."""
        handle = str(row.get("handle"))
        if handle and handle == self.producer_handle:
            return "producer"
        title = str(row.get("title") or "").casefold().strip()
        for word in self.config.remote_control.titles:
            word = word.casefold().strip()
            rest = title[len(word):] if word and title.startswith(word) else None
            if rest is not None and (rest == "" or rest[0] in " #" or rest[0].isdigit()):
                return word
        return None

    def _rc_record(self, row: dict, role: str, state: str, now: float) -> dict:
        record = {"incarnation": str(row.get("incarnationId") or ""), "role": role, "state": state,
                  "title": str(row.get("title") or ""), "at": now}
        self.state["remoteControl"][str(row.get("handle"))] = record
        self._save_state()
        return record

    def _rc_api_route(self, handle: str) -> bool:
        """The bound Producer runs on a key/proxy route: Remote Control needs the owner's claude.ai login."""
        binding = self.binding or {}
        route = self._route(binding.get("route")) if str(binding.get("handle")) == handle else None
        return bool(route and route.keys)

    def _rc_type(self, handle: str, row: dict, role: str, now: float) -> None:
        if not self._type(handle, RC_COMMAND):
            return  # not typed, not recorded: the next free prompt gets it
        self._rc_record(row, role, "typed", now)
        self._action("remote-control-typed", handle=handle, detail=f"role={role}")


    def _remote_control_launch(self, handle: str, now: float) -> None:
        """Right after a Producer tab is ready and BEFORE the brief: a busy Producer is never at a free prompt later."""
        cfg = self.config.remote_control
        if not cfg.enabled or str(handle) in self.state["remoteControl"]:
            return
        row = next((r for r in (self._inventory() or []) if str(r.get("handle")) == handle), None)
        if row is None:
            return
        text, draft = self._view(handle, fresh=True)
        if not self._is_claude_tab(row, text):
            return
        if self._rc_api_route(handle):
            self._rc_record(row, "producer", "skipped-api-route", now)
            return
        if draft.strip() or _is_busy(text) or not claude_composer(text) or rc_is_on(text) or rc_is_masked(text):
            return  # the per-tick step catches it at the next free prompt
        self._rc_type(handle, row, "producer", now)
        waited = 0.0
        while waited < cfg.settle_seconds:
            self.sleep(2.0)
            waited += 2.0
            if rc_is_on(self._view(handle, fresh=True)[0]):
                self.state["remoteControl"][handle]["state"] = "on"
                self._save_state()
                break

    def _remote_control_step(self, inventory: list[dict], now: float) -> None:
        """Type /remote-control ONCE per opted-in Claude Code tab, then only watch.

        Never retypes: on a connected pane a second /remote-control opens the Disconnect menu over the owner's chat.
        A tab that never shows /rc is reported (actionable), not retried.
        """
        cfg = self.config.remote_control
        if not cfg.enabled:
            return
        records = self.state["remoteControl"]
        retired = set(self.state["retired"])
        for row in inventory:
            handle = str(row.get("handle"))
            if not row.get("connected") or not handle or handle in retired:
                continue
            role = self._rc_role(row)
            if role is None:
                continue
            record = records.get(handle)
            incarnation = str(row.get("incarnationId") or "")
            if record and record.get("incarnation") == incarnation:
                if record.get("state") == "typed":
                    text, _draft = self._view(handle)
                    if rc_is_on(text):
                        record["state"] = "on"
                        self._save_state()
                        self._action("remote-control-on", handle=handle, detail=f"role={role}")
                    elif now - float(record.get("at") or now) >= cfg.verify_seconds:
                        record["state"] = "unverified"
                        self._save_state()
                        self._incident(
                            "remote-control-unverified",
                            f"{handle} ({row.get('title')}): '{RC_COMMAND}' was typed but '{RC_STATUS_MARK}' never showed "
                            f"in the status bar - open the tab and type {RC_COMMAND} yourself (the Guardian does not retype it)",
                            now=now, key=f"rc:{handle}", every=3600.0)
                continue
            text, draft = self._view(handle)
            if not self._is_claude_tab(row, text):
                continue
            if self._rc_api_route(handle):
                self._rc_record(row, role, "skipped-api-route", now)
                continue
            if rc_is_on(text):
                self._rc_record(row, role, "on", now)
                continue
            if rc_is_masked(text) or _is_busy(text) or draft.strip() or not claude_composer(text):
                continue  # unknown or not a free prompt: look again next tick
            self._rc_type(handle, row, role, now)

    def tick(self, now: float | None = None) -> list[dict]:
        """One supervise iteration. Returns the actions taken this tick."""
        now = self.clock() if now is None else float(now)
        before = len(self.actions)
        self._tick_failed = False
        self._maintenance_ran = False
        self._last_inventory = None
        self._repair_state(now)
        self._view_cache = {}
        self._verdict = self._machine = None
        self._temp = None
        self._disk = None
        self._tmp_usage = None
        self._step(self._temp_step, now)
        self._step(self._disk_step, now)
        self._step(self._tmp_step, now)
        self._step(self._tmp_sweep_step, now)
        self._step(self._order_step, now)
        self._step(self._maybe_reload, now)
        autonomy = bool(read_autonomy(self.runtime).get("enabled"))

        inventory = self._inventory()
        if inventory is None:
            self._inventory_state = "unverifiable"
            self._incident("inventory-unreadable", getattr(self, "_inventory_error", "terminal list failed")
                           + " — no tab is touched until it reads again", now=now, every=900.0)
            self._write_heartbeat(autonomy, now)
            return self.actions[before:]
        self._inventory_state = "observed"
        self._last_inventory = inventory
        self._prune(inventory)
        self._step(self._remote_control_step, inventory, now)

        if not autonomy:
            self._tick_autonomy_off(inventory, now)
            self._write_heartbeat(False, now)
            return self.actions[before:]

        status, row = self._resolve_producer(inventory, now)
        if status == "ambiguous":
            self._incident("ambiguous-producer", "several titled panes in this project; none adopted", now=now)
            self._write_heartbeat(True, now)
            return self.actions[before:]

        # An agent that left its pane (shell survives, agent process gone) is a dead Producer too.
        if status == "found" and row is not None:
            route = self._route((self.binding or {}).get("route"))
            started = float((self.binding or {}).get("startedAt") or now)
            if route and route.agent and now - started >= self.config.startup_grace_seconds:
                if "agentIdentity" in row:
                    agent_gone = str(row.get("agentIdentity") or "").casefold() != route.agent
                else:
                    # Some Orca versions omit agentIdentity after exit. Match the shell's
                    # running title and its actual prompt so TUI text alone cannot trigger failover.
                    title = str(row.get("title") or "")
                    agent_gone = _confirmed_shell_prompt(title, self._read_screen(str(row["handle"])))
            else:
                agent_gone = False
            if agent_gone:
                self.state["absentTicks"] = int(self.state["absentTicks"]) + 1
                if self.state["absentTicks"] < self.config.absent_confirm_ticks:
                    self._save_state()
                    self._write_heartbeat(True, now)
                    return self.actions[before:]
                self._action("producer-agent-gone", handle=str(row.get("handle")),
                             detail=f"pane alive, agent {row.get('agentIdentity') or 'none'} != {route.agent}")
                if "agentIdentity" not in row:
                    row = None  # preserve the shell and any owner input after a screen-based recovery
                status = "absent-agent-gone"

        if status in ("absent", "absent-agent-gone"):
            self._handle_absent(inventory, row, status, now)
            self._write_heartbeat(True, now)
            return self.actions[before:]

        assert row is not None
        self.state["absentTicks"] = 0
        handle = str(row.get("handle"))
        others = self._others(inventory, handle)

        if not (self.binding or {}).get("bootstrapped") \
                and not self._step(self._infer_bootstrapped, inventory, handle, now) \
                and not self._step(self._ensure_bootstrapped, now) \
                and not self._bootstrap_exhausted():
            self._step(self._maintain_while_seat_limited, others, now)  # worker side only: never types here
            self._write_heartbeat(True, now)
            return self.actions[before:]
        self._step(self._process_pending_close, inventory, now)

        if self._check_producer_limit(row, now) == "handled":
            self._maintain_while_seat_limited(others, now)
            self._write_heartbeat(True, now)
            return self.actions[before:]

        self._step(self._fix_dialogs, inventory, handle, now)
        self._step(self._check_workers_for_limits, others, now)
        self._step(self._launch_paste_nudge, others, now)
        self._step(self._lead_step, others, now)
        self._maintenance_ran = True
        self._maintenance_step(others, now)

        screen = self._read_screen(handle)
        if self._step(self._release_queue, handle, screen, now):
            screen = self._read_screen(handle, fresh=True)
        if self._step(self._rotation_step, row, screen, now):
            self._write_heartbeat(True, now)
            return self.actions[before:]

        # Idle Producer, roster drift, idle Workers -> one nudge naming everything, at a safe prompt only.
        busy = _is_busy(screen)
        changed = self._note_change(handle, screen, now)
        idle_for = now - self.changed_at.get(handle, now)
        busy_stuck = busy and not changed and idle_for >= self.config.busy_stuck_seconds
        producer_idle = (not busy) and not changed and self._is_idle(handle, now, self.config.idle_nudge_seconds)
        seat_status = self._seat_status(others)
        verdict = self.load_verdict(len(others))
        short = [] if verdict.busy else self._short_seats(seat_status)
        idle_workers = self._idle_workers(others, now)
        sleeping_workers = [h for h, e in self.state["sleeping"].items() if e.get("kind") == "worker"]

        self._step(self._mailbox_nudge, handle, idle_for, now)
        if producer_idle:
            self._step(self._promise_nudge, handle, now)
            self._step(self._order_nudge, handle, now)
        want_nudge = producer_idle or busy_stuck or short or idle_workers or verdict.pressure
        nudge_window = self.config.idle_nudge_seconds
        if producer_idle and not (busy_stuck or short or idle_workers or verdict.pressure) \
                and self._pool_hold(others, now):
            nudge_window = max(nudge_window, POOL_HOLD_NUDGE_SECONDS)
            producer_idle = self._is_idle(handle, now, nudge_window)
            want_nudge = producer_idle
        if want_nudge and (not busy or busy_stuck) and self._composer_free(handle) \
                and self._can_nudge(handle, now, nudge_window):
            sent = self._type_checked(handle, self._nudge_text(seat_status, idle_workers, sleeping_workers, verdict))
            self.nudged_at[handle] = now
            if not sent:
                self._write_heartbeat(True, now)
                return self.actions[before:]
            detail = []
            if producer_idle:
                detail.append("idle")
            if busy_stuck:
                detail.append("busy-stuck")
            if short:
                detail.append("roster-short")
            if idle_workers:
                detail.append("worker-idle")
            if verdict.pressure:
                detail.append("machine-busy")
            self._action("nudge", handle=handle, detail="+".join(detail))

        self._write_heartbeat(True, now)
        return self.actions[before:]

    def _maintain_while_seat_limited(self, others: list[dict], now: float) -> None:
        """Worker-side upkeep while the Producer seat sleeps or is mid-switch: worker limits, flex refresh, queue
        reconcile, reap, refill. Nothing here types into, rotates or nudges the Producer tab."""
        self._step(self._check_workers_for_limits, others, now)
        self._maintenance_ran = True
        self._maintenance_step(others, now)

    def _tick_autonomy_off(self, inventory: list[dict], now: float) -> None:
        """Autonomy OFF: only the first-run job — open ONE Producer tab if this project has none.

        No nudges, roster reminders, alarm, rotation or dialog fixes (those are the night behaviours).
        A Producer that was bound and later vanished is NOT relaunched: with autonomy off the owner may
        have closed it on purpose.
        """
        status, row = self._resolve_producer(inventory, now)
        if status == "ambiguous":
            self._incident("ambiguous-producer", "several titled panes in this project; none adopted", now=now)
            return
        if status == "found":
            if not (self.binding or {}).get("bootstrapped"):
                self._ensure_bootstrapped(now)
            return
        if self.binding:
            self._incident("producer-gone", "the Producer tab is gone and autonomy is OFF; not relaunching "
                           "(autonomy on = relaunch)", now=now, every=3600.0)
            return
        if now < float(self.state.get("launchRetryAt") or 0.0):
            return
        route = self.pick_route("start", now)
        if route is None:
            self._incident("no-live-route", "no Producer is open and no route is available", now=now, every=900.0)
            return
        self._launch(route, "start", now)


    def _handle_absent(self, inventory: list[dict], row: dict | None, status: str, now: float) -> None:
        binding = self.binding
        if binding and status == "absent":
            self.state["absentTicks"] = int(self.state["absentTicks"]) + 1
            if self.state["absentTicks"] < self.config.absent_confirm_ticks:
                self._save_state()
                return  # one missing read is not death
        if now < float(self.state.get("launchRetryAt") or 0.0):
            return
        rotation = self.state.get("rotation")
        reason = "rotation" if rotation else ("death" if binding else "start")
        route = self.pick_route("death" if binding else "start", now, (binding or {}).get("route"))
        if route is None:
            self.state["sleeping"].pop(str((binding or {}).get("handle")), None)
            self._incident("no-live-route", "Producer is gone and no route is available (all limited, probe-failed "
                           "or disabled); waiting for one to recover", now=now, every=900.0)
            return
        # The old pane (if any) was a dead seat or a shell: it needs no HANDOVER proof to be closed.
        self._launch(route, reason if reason != "rotation" else "death", now,
                     old=row if status == "absent-agent-gone" else None)
        if binding and binding.get("handle"):
            self.state["sleeping"].pop(str(binding["handle"]), None)
            self._save_state()


# ---------------------------------------------------------------- instance lock
class InstanceLock:
    """An OS-level exclusive lock on a file, held for the life of the process (survives PID reuse)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.handle = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stream = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            stream.close()
            return False
        self.handle = stream
        return True

    def release(self) -> None:
        stream, self.handle = self.handle, None
        if stream is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        stream.close()

    @classmethod
    def held(cls, path: Path) -> bool:
        probe = cls(path)
        if probe.acquire():
            probe.release()
            return False
        return True


def _pid_info(runtime: Path) -> dict:
    path = runtime / "guardian.pid"
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return {}
    if raw.isdigit():
        return {"pid": int(raw)}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------- supervise / daemon
def _sleep_slices(guardian: Guardian, interval: float, stop_path: Path) -> bool:
    """Sleep ``interval`` in 1 s slices; returns True when a stop was requested."""
    remaining = max(MIN_INTERVAL, interval)
    while remaining > 0:
        if stop_path.exists():
            return True
        step = min(1.0, remaining)
        time.sleep(step)
        remaining -= step
    return stop_path.exists()


def _supervise_loop(guardian: Guardian, interval: float, once: bool) -> int:
    stop_path = guardian.runtime / "guardian.stop"
    guardian._action("supervise-start", detail=f"interval={interval}s once={once}")
    try:
        while True:
            try:
                guardian.tick()
                if not getattr(guardian, "_tick_failed", False):
                    guardian.consecutive_errors, guardian.last_error = 0, ""
            except Exception as exc:  # noqa: BLE001 - one bad tick must never kill the watchdog
                guardian._record_tick_error(exc, guardian.clock())
                inventory = getattr(guardian, "_last_inventory", None)
                if inventory is not None and not getattr(guardian, "_maintenance_ran", False) \
                        and read_autonomy(guardian.runtime).get("enabled"):
                    guardian._step(guardian._maintenance_step,
                                   guardian._others(inventory, guardian.producer_handle), guardian.clock())
                try:
                    guardian._write_heartbeat(True, guardian.clock())
                except OSError:
                    pass
            if once:
                break
            if _sleep_slices(guardian, interval, stop_path):
                guardian._action("supervise-stop", detail="stop requested")
                break
    except KeyboardInterrupt:
        pass
    return 0


def command_supervise(args: argparse.Namespace) -> int:
    config = load_config()
    token = getattr(args, "token", "") or secrets.token_hex(8)
    guardian = Guardian(config, config_loader=lambda: load_config(strict=True), token=token,
                         tmp_sweep_dir=TMP_WATCH_DIR)
    lock = InstanceLock(guardian.runtime / "guardian.lock")
    if not args.once:
        if not lock.acquire():
            print("another guardian instance holds the lock; exiting", file=sys.stderr)
            return 3
        guardian.runtime.mkdir(parents=True, exist_ok=True)
        _write_json(guardian.pid_path, {"pid": os.getpid(), "token": token, "startedAt": _iso(time.time())})
        try:
            (guardian.runtime / "guardian.stop").unlink()
        except FileNotFoundError:
            pass
        if hasattr(signal, "SIGHUP"):
            signal.signal(signal.SIGHUP, signal.SIG_IGN)  # a closing shell must not take the night with it
        guardian._write_heartbeat(bool(read_autonomy(guardian.runtime).get("enabled")), time.time())
    interval = max(MIN_INTERVAL, args.interval if args.interval else config.interval_seconds)
    try:
        return _supervise_loop(guardian, interval, args.once)
    finally:
        if not args.once:
            info = _pid_info(guardian.runtime)
            if info.get("token") == token:
                try:
                    guardian.pid_path.unlink()
                except FileNotFoundError:
                    pass
            lock.release()


def command_start(args: argparse.Namespace) -> int:
    runtime = runtime_dir()
    lock_path = runtime / "guardian.lock"
    if InstanceLock.held(lock_path):
        print(f"guardian already running: pid {_pid_info(runtime).get('pid', '?')}")
        return 0
    token = secrets.token_hex(8)
    script = Path(__file__).resolve()
    argv = [sys.executable, str(script), "supervise", "--token", token]
    if args.interval:
        argv += ["--interval", str(args.interval)]
    kwargs: dict = {
        "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        argv[0] = str(pythonw) if pythonw.is_file() else sys.executable
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        try:  # leave the launching tool's job object when it allows breakaway; otherwise settle for detached
            process = subprocess.Popen(argv, creationflags=flags | 0x01000000, **kwargs)
        except OSError:
            process = subprocess.Popen(argv, creationflags=flags, **kwargs)
    else:
        process = subprocess.Popen(argv, start_new_session=True, **kwargs)
    deadline = time.time() + 20.0
    while time.time() < deadline:
        beat = _read_json(runtime / "guardian.json")
        if beat.get("token") == token:
            print(f"guardian started: pid {process.pid}")
            return 0
        if process.poll() is not None:
            break
        time.sleep(0.5)
    if InstanceLock.held(lock_path):
        print(f"guardian already running: pid {_pid_info(runtime).get('pid', '?')}")
        return 0
    print("guardian failed to start (no readiness handshake); see .runtime/guardian.log", file=sys.stderr)
    return 1


def command_stop(args: argparse.Namespace) -> int:
    runtime = runtime_dir()
    lock_path = runtime / "guardian.lock"
    if not InstanceLock.held(lock_path):
        print("guardian not running")
        try:
            (runtime / "guardian.pid").unlink()
        except FileNotFoundError:
            pass
        return 0
    info = _pid_info(runtime)
    pid = info.get("pid")
    (runtime / "guardian.stop").write_text("stop", encoding="utf-8")
    for _ in range(30):  # graceful: the loop checks the flag every second
        if not InstanceLock.held(lock_path):
            print(f"guardian stopped: pid {pid}")
            return 0
        time.sleep(0.5)
    beat = _read_json(runtime / "guardian.json")
    if not pid or (info.get("token") and beat.get("token") != info.get("token")):
        print("guardian did not stop and its pid file does not match the running instance; not killing anything",
              file=sys.stderr)
        return 1
    try:
        if os.name == "nt":
            done = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30)
            if done.returncode != 0:
                print(f"taskkill failed (rc {done.returncode}) for pid {pid}", file=sys.stderr)
                return 1
        else:
            safe_kill.kill(int(pid), signal.SIGTERM)
    except OSError as exc:
        print(f"could not stop pid {pid}: {exc}", file=sys.stderr)
        return 1
    for _ in range(20):
        if not InstanceLock.held(lock_path):
            print(f"guardian stopped: pid {pid}")
            return 0
        time.sleep(0.5)
    print(f"guardian pid {pid} is still running after the stop attempt", file=sys.stderr)
    return 1


def flex_status_lines(config: GuardianConfig, saved: dict, now: float | None = None) -> list[str]:
    """``status`` lines for the roster flex: nothing while it is disabled; never raises."""
    flex = config.roster_flex
    if not flex.enabled:
        return []
    try:
        when = time.time() if now is None else now
        entry = saved.get("poolState") if isinstance(saved.get("poolState"), dict) else None
        pools = None
        note = "no pool state yet"
        if entry and isinstance(entry.get("pools"), dict):
            age = when - float(entry.get("at") or 0.0)
            if age <= flex.stale_seconds:
                pools = entry["pools"]
            else:
                note = f"pool state stale ({int(age)}s old)"
        if pools is None:
            return [f"roster flex: ON, failed open ({note}) — written counts in force"]
        counts, reasons = effective_roster(config.roster, pools, flex)
        if "*" in reasons:
            return [f"roster flex: ON, {reasons['*']} — written counts in force"]
        lines = [f"roster flex: ON (pool state {int(when - float(entry.get('at') or 0.0))}s old)"]
        lines += [f"  {name} {counts.get(name, '?')} ({text})" for name, text in sorted(reasons.items())]
        return lines
    except Exception as exc:  # noqa: BLE001
        return [f"roster flex: ON, failed open ({type(exc).__name__}) — written counts in force"]


def queue_wait_lines(saved: dict, items: list[dict]) -> list[str]:
    r"""`status` lines for rows held by a recorded reason — the admission refusals and the lead-pool holds."""
    waits = (saved.get("queueWait") or {}) if isinstance(saved, dict) else {}
    queue = (saved.get("queue") or {}) if isinstance(saved, dict) else {}
    lines = []
    for row in items:
        line = str(row.get("id") or "")
        wait = waits.get(line)
        rec = queue.get(line) or {}
        if wait and rec.get("status") not in ("launching", "launched", "closed", "failed"):
            lines.append(f"  row {line} {row.get('seat')} waits: {wait}")
    return lines






STATUS_STALE_INTERVAL_FACTOR = 10
STATUS_STALE_FLOOR_SECONDS = 600.0  # ... and never below ten minutes, whatever the interval is


def status_stale_after(interval: float) -> float:
    r"""The floor keeps that same honest number when the interval is small (``MIN_INTERVAL`` is 5 s, where x 10 would
    be 50 s and every slow tick would shout): a tick's cost does not shrink with the interval. A Guardian that is
    truly hung stays loud — flagged at 600 s, and 50 % past the yardstick at 900 s."""
    return max(STATUS_STALE_FLOOR_SECONDS, float(interval) * STATUS_STALE_INTERVAL_FACTOR)


def status_stale_why(interval: float) -> str:
    """The yardstick's provenance for the status line: the factor when it wins, the floor when that wins."""
    after = status_stale_after(interval)
    by_factor = float(interval) * STATUS_STALE_INTERVAL_FACTOR
    if after > by_factor:
        return f"{STATUS_STALE_INTERVAL_FACTOR} x interval {interval:.0f} s is only {by_factor:.0f} s, so the floor holds"
    return f"{STATUS_STALE_INTERVAL_FACTOR} x interval {interval:.0f} s"


def command_status(args: argparse.Namespace) -> int:
    import worker

    runtime = runtime_dir()
    state = read_autonomy(runtime)
    held = InstanceLock.held(runtime / "guardian.lock")
    info = _pid_info(runtime)
    heartbeat = _read_json(runtime / "guardian.json")
    config = load_config()
    guardian = Guardian(config, runtime=runtime)
    saved = guardian.state
    stale = False
    age = interval = yardstick = None
    if held and heartbeat.get("lastTickEpoch"):
        interval = float(heartbeat.get("intervalSeconds") or config.interval_seconds)
        yardstick = status_stale_after(interval)
        age = time.time() - float(heartbeat["lastTickEpoch"])
        stale = age > yardstick
    label = "running" if held and not stale else ("STALE — alive but not ticking (hung?)" if held else "stopped")
    print(f"Guardian: {label}" + (f" pid {info.get('pid')}" if held and info.get("pid") else ""))
    if heartbeat.get("lastTick"):
        line = f"last tick: {heartbeat.get('lastTick')}"
        if age is not None:
            line += f" (age {age:.0f} s"
            if stale:
                line += f", {age - yardstick:.0f} s past the {yardstick:.0f} s yardstick ({status_stale_why(interval)})"
            else:
                line += f", stale after {yardstick:.0f} s ({status_stale_why(interval)})"
                if age > interval:
                    line += "; may be a tick in flight, and one tick alone may take minutes"
            line += ")"
        print(line)
    if stale:
        print(f"  alive pid {info.get('pid') or '?'}, no tick for {age:.0f} s — if it is truly hung: "
              "python tools/guardian.py stop && python tools/guardian.py start")
    if heartbeat.get("degraded"):
        print(f"DEGRADED: {heartbeat.get('consecutiveErrors')} tick error(s) in a row — {heartbeat.get('lastError')}")
    if heartbeat.get("inventory") == "unverifiable":
        print("terminal list: UNVERIFIABLE — no tab is being touched")
    print(worker.finished_tabs_line(runtime))
    line = "autonomy: " + ("ON" if state.get("enabled") else "OFF")
    if state.get("enabled") and state.get("since"):
        line += f" since {state['since']}"
    print(line)
    try:
        print(disk_guard.state_line(disk_guard.CACHE_ROOT, runtime, config.disk))
        print(disk_guard.copies_line(disk_guard.CACHE_ROOT, runtime, config.disk))
        print(disk_guard.orca_worktrees_line(runtime))
        lane_free, lane_warn = disk_guard.lane_drive(config.disk, CHILD_WT_ROOT)
        if lane_warn or lane_free is not None:
            print(lane_warn or f"orca lane drive: {lane_free:g} GB free (warn <{config.disk.lane_warn_below_gb:g})")
        print(disk_guard.branch_hygiene_line(runtime))
    except OSError:
        pass
    print(tmp_sweep.status_line(runtime))
    if state.get("objective"):
        print(f"objective: {state['objective']}")
    binding = saved.get("binding") if isinstance(saved.get("binding"), dict) else {}
    if binding.get("handle"):
        print(f"producer: {binding.get('handle')} route {binding.get('route')} gen {binding.get('generation')}"
              + ("" if binding.get("bootstrapped") else " (bootstrap NOT confirmed)"))
    machine = heartbeat.get("machine")
    if isinstance(machine, dict):
        ram, cpu = machine.get("freeRamGb"), machine.get("cpuPercent")
        detail = (f"free RAM {'unknown' if ram is None else ram} GB, "
                  f"CPU {'unknown' if cpu is None else cpu}%")
        if machine.get("swapUsedGb") is not None:
            detail += f", swap used {machine['swapUsedGb']} GB"
        if machine.get("memoryFullStall10sPercent") is not None:
            detail += f", full memory stall (10s) {machine['memoryFullStall10sPercent']}%"
        temp_writable = machine.get("tempWritable")
        if temp_writable is False:
            detail += f", temp UNWRITABLE ({machine.get('tempError') or 'write failed'})"
        elif temp_writable is True:
            detail += ", temp writable"
        print("machine: " + ("BUSY - " + "; ".join(machine.get("reasons") or []) if machine.get("busy") else "ok")
              + f" ({detail})")
    remote = saved.get("remoteControl") if isinstance(saved.get("remoteControl"), dict) else {}
    for handle, entry in remote.items():
        print(f"remote control: {handle} {entry.get('title') or ''} - {entry.get('state')}")
    sleeping = saved.get("sleeping") if isinstance(saved.get("sleeping"), dict) else {}
    for handle, entry in sleeping.items():
        print(f"sleeping: {handle} ({entry.get('kind')}) wakes {entry.get('wakeAtIso')}"
              + ("" if entry.get("parsed") else " [reset unreadable: retry interval]"))
    dead_seats = saved.get("seatSleep") if isinstance(saved.get("seatSleep"), dict) else {}
    for name, entry in dead_seats.items():
        print(f"seat dead on a pool limit: {name} until {_iso(float(entry.get('until') or 0))} — not counted, not refilled")
    for lead in config.leads:
        print(f"lead {lead.name}: seat {lead.seat}, {'on' if lead.enabled else 'off'}, share {lead.share}, "
              f"zones {lead.zones}, max_unaccepted {lead.max_unaccepted}, batch_max_hours {lead.batch_max_hours}")
    items = guardian._queue_items()
    if config.leads:
        print(lead_pool_status_line(config, saved, items))
    for job in guardian._capacity_jobs():
        print(f"heavy {job.get('handle')}: {job.get('status')} {job.get('command')} {job.get('reason', '')}")
    batches = lead_batch.ownership(runtime, items)
    by_id = {row["id"]: row for row in items}
    for line in lead_batch.status_lines(batches, by_id, saved, machine or {}):
        print(line)
    for lead in config.leads:
        lane_rows = [r for r in items if r.get("lead") == lead.name and
                     (saved["queue"].get(r["id"]) or {}).get("status") not in ("closed", "failed")]
        reviews = _lead.unread(_lead.read_rows(runtime / "mailbox" / "actionable.jsonl"),
                               lead.name, _lead.read_cursor(runtime, lead.name))
        print(f"  {lead.name} backlog: {len(lane_rows)} rows, {len(reviews)} pending reviews")
        for row in lane_rows:
            rec = saved["queue"].get(row["id"]) or {}
            print(f"    {row['id']} {row['seat']} {rec.get('status', 'pending')} "
                  f"{rec.get('task', '-')} {_queue_block_reason(row, items, saved['queue']) or rec.get('lastFailure', '')}")
    for line in queue_wait_lines(saved, items):
        print(line)
    for line in flex_status_lines(config, saved):
        print(line)
    for name in list(guardian.state["routes"]):
        entry = guardian._route_state(name)
        if entry.get("dead"):
            print(f"route dead: {name} since {_iso(float(entry.get('deadAt') or 0))} — manual route --enable required")
    for problem in config.problems:
        print(f"config: {problem}")
    incidents = incident_rows(saved)
    if incidents:
        print("incidents:")
        for row in incident_rows(saved, 3):
            print(f"  {row.get('at', '?')} {row.get('kind', '?')} {row.get('detail', '')}")
    actions = heartbeat.get("actions")
    if isinstance(actions, list) and actions:
        print("recent actions:")
        for row in actions[-5:]:
            print(f"  {row.get('at', '?')} {row.get('kind', '?')} {row.get('handle') or '-'} {row.get('detail', '')}")
    return 0


def command_autonomy(args: argparse.Namespace) -> int:
    runtime = runtime_dir()
    path = runtime / "autonomy.json"
    if args.mode == "status":
        state = read_autonomy(runtime)
        line = "autonomy " + ("ON" if state.get("enabled") else "OFF")
        if state.get("enabled"):
            if state.get("since"):
                line += f" since {state['since']}"
            if state.get("by"):
                line += f" by {state['by']}"
            if state.get("objective"):
                line += f" — {state['objective']}"
        print(line)
        return 0
    state = _read_json(path)
    if args.mode == "on":
        state = {
            "enabled": True,
            "since": _iso(time.time()),
            "by": args.by or _whoami(),
            "objective": args.objective or str(state.get("objective") or ""),
        }
        _write_json(path, state)
        print(f"autonomy ON since {state['since']} (objective: {state['objective'] or '—'})")
        return 0
    state["enabled"] = False
    state.setdefault("since", _iso(time.time()))
    state.setdefault("by", args.by or _whoami())
    state.setdefault("objective", args.objective or "")
    _write_json(path, state)
    print("autonomy OFF")
    return 0


def command_leads(args: argparse.Namespace) -> int:
    runtime = runtime_dir()
    path = runtime / "leads.json"
    lane = str(getattr(args, "lane", "") or "")
    if args.action == "status":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            broken = not isinstance(data, dict)
        except FileNotFoundError:
            data, broken = {}, False
        except (OSError, ValueError):
            data, broken = {}, True
        if broken:
            print("leads OFF (leads.json unreadable: fail closed)")
            return 0
        lanes = data.get("lanes") if isinstance(data.get("lanes"), dict) else {}
        print("leads " + ("ON" if data.get("enabled") is not False else "OFF"))
        for name in sorted(lanes):
            print(f"  lane {name}: {'ON' if lanes[name] is not False else 'OFF'}")
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    lanes = data.get("lanes") if isinstance(data.get("lanes"), dict) else {}
    on = args.action == "on"
    if lane:
        lanes[lane] = on
    else:
        data["enabled"] = on
        if on:
            lanes = {}
    data["lanes"] = lanes
    data.setdefault("enabled", True)
    data["since"] = _iso(time.time())
    _write_json(path, data)
    print(f"leads {'ON' if on else 'OFF'}" + (f" (lane {lane})" if lane else ""))
    return 0


# ---------------------------------------------------------------- routes CLI + producer.toml editing
ROUTE_HEADER = "[[producer_routes]]"
_TABLE_RE = re.compile(r"^\s*\[")


def _blocks(lines: list[str], header: str) -> list[tuple[int, int]]:
    """Line spans [start, end) of each ``header`` block; trailing blank/comment lines stay outside the span."""
    spans: list[tuple[int, int]] = []
    index = 0
    while index < len(lines):
        if lines[index].strip() == header:
            end = index + 1
            while end < len(lines) and not _TABLE_RE.match(lines[end]):
                end += 1
            while end > index + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
                end -= 1
            spans.append((index, end))
            index = end
        else:
            index += 1
    return spans


def _block_name(block: list[str]) -> str:
    for line in block:
        match = re.match(r'^\s*name\s*=\s*"([^"]*)"', line)
        if match:
            return match.group(1)
    return ""


def _write_toml_checked(path: Path, text: str) -> None:
    if tomllib is not None:
        tomllib.loads(text)  # never write a file that does not parse
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def reorder_routes(text: str, primary: str) -> str:
    """Move the named ``[[producer_routes]]`` block to the front; the other blocks keep their order."""
    lines = text.splitlines()
    spans = _blocks(lines, ROUTE_HEADER)
    blocks = [lines[start:end] for start, end in spans]
    names = [_block_name(block) for block in blocks]
    if primary not in names:
        raise KeyError(f"no route named {primary!r}; routes: {', '.join(names) or 'none'}")
    order = [names.index(primary)] + [i for i in range(len(blocks)) if i != names.index(primary)]
    out: list[str] = []
    cursor = 0
    for slot, (start, end) in enumerate(spans):
        out.extend(lines[cursor:start])
        out.extend(blocks[order[slot]])
        cursor = end
    out.extend(lines[cursor:])
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def set_route_enabled(text: str, name: str, enabled: bool) -> str:
    lines = text.splitlines()
    for start, end in _blocks(lines, ROUTE_HEADER):
        if _block_name(lines[start:end]) != name:
            continue
        flag = f"enabled = {'true' if enabled else 'false'}"
        for index in range(start, end):
            if re.match(r"^\s*enabled\s*=", lines[index]):
                lines[index] = flag
                break
        else:
            lines.insert(start + 1, flag)
        return "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    raise KeyError(f"no route named {name!r}")


def command_route(args: argparse.Namespace) -> int:
    path = paths.PROJECT / "producer.toml"
    try:
        text = path.read_text(encoding="utf-8")
        if args.primary:
            new = reorder_routes(text, args.primary)
            message = f"route {args.primary} is now primary"
        elif args.disable:
            new = set_route_enabled(text, args.disable, False)
            message = f"route {args.disable} disabled"
        elif args.enable:
            new = set_route_enabled(text, args.enable, True)
            message = f"route {args.enable} enabled"
        else:
            print("give --primary NAME, --disable NAME or --enable NAME", file=sys.stderr)
            return 2
        _write_toml_checked(path, new)
        if args.enable:
            enable_path = runtime_dir() / ROUTE_ENABLE_FILE
            requests = _read_json(enable_path)
            requests[args.enable] = time.time()
            _write_json(enable_path, requests)
    except KeyError as exc:
        print(str(exc.args[0]), file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"producer.toml not changed: {exc}", file=sys.stderr)
        return 1
    print(message + " (a running Guardian reloads it; the live seat switches at the next rotation, limit or death)")
    return 0


def command_routes(args: argparse.Namespace) -> int:
    config = load_config()
    runtime = runtime_dir()
    saved = _read_json(runtime / STATE_FILE)
    current = (saved.get("binding") or {}).get("route") if isinstance(saved.get("binding"), dict) else None
    guardian = Guardian(config, runtime=runtime)
    now = time.time()
    routes = list(config.routes) or config.effective_routes()
    statuses = {route.name: guardian._route_state(route.name) for route in routes}
    results: dict[str, bool | None] = {}
    if not args.no_probe:
        keys = guardian._keys_env()
        with ThreadPoolExecutor(max_workers=max(1, len(routes))) as pool:
            futures = {
                route.name: pool.submit(default_probe_runner, route.probe, keys, route.probe_timeout)
                for route in routes if route.probe and route.enabled and not statuses[route.name].get("dead")
            }
            results = {name: future.result() == 0 for name, future in futures.items()}
    for index, route in enumerate(routes, start=1):
        status = statuses[route.name]
        flags = []
        if route.name == current:
            flags.append("CURRENT")
        if not route.enabled:
            flags.append("disabled")
        if status.get("dead"):
            flags.append("dead (manual enable required)")
        elif status.get("limitedAt") is not None:
            until = status.get("until")
            flags.append("limited" + (f" until {_iso(float(until))}" if until else f" since {_iso(float(status['limitedAt']))}"))
        if args.no_probe:
            probe = "not probed"
        elif not route.probe:
            probe = "no probe"
        elif not route.enabled or status.get("dead"):
            probe = "skipped"
        else:
            probe = "alive" if results.get(route.name) else "PROBE FAILED"
        print(f"{index}. {route.name:<22} {route.agent or '-':<9} probe: {probe:<13} {' '.join(flags)}")
        print(f"     {route.command[:110]}")
    if not routes:
        print("no routes configured")
    elif not args.no_probe:
        print("probe: alive = the route's own probe command exited 0 - liveness only (usually "
              "`<cli> --version`), never a model call, login, credit or quota")
    for problem in config.problems:
        print(f"config: {problem}")
    del now
    return 0


SERVICE_HINT = """\
`guardian.py start` is idempotent (an OS lock keeps a single instance), so a periodic `start` is a restart-on-crash:

Windows (Task Scheduler, every 5 minutes, current user):
  schtasks /Create /SC MINUTE /MO 5 /TN "producer-guardian-{tag}" /TR "\\"{python}\\" \\"{script}\\" start" /F
  remove: schtasks /Delete /TN "producer-guardian-{tag}" /F

Linux (systemd user timer):
  ~/.config/systemd/user/producer-guardian-{tag}.service
    [Service] Type=oneshot ; KillMode=process ; ExecStart={python} {script} start
    (KillMode=process is required: without it systemd kills the detached Guardian with the oneshot's cgroup the moment
    `start` returns, which looks like an endless start/die loop with nothing launched)
  ~/.config/systemd/user/producer-guardian-{tag}.timer
    [Timer] OnBootSec=1min ; OnUnitActiveSec=5min ; [Install] WantedBy=timers.target
  systemctl --user enable --now producer-guardian-{tag}.timer
"""


def command_service(args: argparse.Namespace) -> int:
    tag = hashlib.sha1(str(paths.PROJECT).encode("utf-8")).hexdigest()[:8]
    print(SERVICE_HINT.format(tag=tag, python=sys.executable, script=Path(__file__).resolve()))
    return 0


# ---------------------------------------------------------------- presets
PRESET_SINGLE_CLAUDE = '''\
# Preset «single-claude» — ONE Claude subscription, every seat on the same account (same 5-hour window).
# The Guardian cannot add quota: keep the roster small and let the wake-up alarm carry the night.
[[producer_routes]]
name = "claude-sonnet"
title = "Producer Claude Sonnet"
agent = "claude"
command = "claude --model claude-sonnet-5-5 --effort medium"
args_unattended = "--dangerously-skip-permissions"
limit_patterns = ["usage limit", "\\\\d-hour limit", "weekly limit", "rate limit", "out of credits", "\\\\b429\\\\b"]
probe = "claude --version"

[[roster]]
name = "sonnet"
title_prefix = "Sonnet"
count = 1
command = "claude --model claude-sonnet-5-5 --effort medium"

[[roster]]
name = "haiku"
title_prefix = "Haiku"
count = 1
command = "claude --model claude-haiku-4-5-20251001"
'''


def apply_preset(text: str, preset: str) -> str:
    """Replace every ``[[producer_routes]]`` and ``[[roster]]`` block with the preset's."""
    lines = text.splitlines()
    spans = _blocks(lines, ROUTE_HEADER) + _blocks(lines, "[[roster]]")
    drop = {i for start, end in spans for i in range(start, end)}
    kept = [line for i, line in enumerate(lines) if i not in drop]
    while kept and not kept[-1].strip():
        kept.pop()
    return "\n".join(kept) + "\n\n" + preset


def command_preset(args: argparse.Namespace) -> int:
    # One name everywhere: `solo-claude` (setup.py's name) is the same preset as the legacy `single-claude`.
    if args.name not in ("single-claude", "solo-claude"):
        print(f"unknown preset {args.name!r}; available: solo-claude", file=sys.stderr)
        return 1
    if not args.apply:
        print(PRESET_SINGLE_CLAUDE)
        print("# (printed only; add --apply to replace the [[producer_routes]] and [[roster]] blocks in producer.toml)")
        return 0
    path = paths.PROJECT / "producer.toml"
    try:
        _write_toml_checked(path, apply_preset(path.read_text(encoding="utf-8"), PRESET_SINGLE_CLAUDE))
    except (OSError, ValueError) as exc:
        print(f"producer.toml not changed: {exc}", file=sys.stderr)
        return 1
    print("preset solo-claude applied to producer.toml")
    return 0


def command_queue(args: argparse.Namespace) -> int:
    """Inspect or append to WORKER_QUEUE — the Guardian launches these lines into short seats by itself."""
    if args.add:
        with state_io.locked(runtime_dir() / "queue-add"):
            return _command_queue(args)
    return _command_queue(args)


def _command_queue(args: argparse.Namespace) -> int:
    project = paths.PROJECT
    queue_path = worker_queue_path(project)
    config = load_config()
    state = Guardian(config, runtime=runtime_dir(), project=project).state
    launched = state["queue"]

    if args.add:
        seat_names = {seat.name for seat in config.roster}
        if args.seat not in seat_names:
            print(f"unknown seat {args.seat!r}; seats: {', '.join(sorted(seat_names)) or 'none'}", file=sys.stderr)
            return 2
        taken: set[str] = set()
        try:
            for raw in queue_path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("id"):
                    taken.add(str(row["id"]))
        except OSError:
            pass
        wanted = args.id or f"{time.strftime('%Y%m%d-%H%M%S')}-{args.seat}"
        if args.id and wanted in taken:
            # The Guardian keys its launch state by id: a repeated id would be read as the SAME line (already launched).
            print(f"queue id {wanted!r} already exists; pick another id", file=sys.stderr)
            return 2
        unique, n = wanted, 1
        while unique in taken:  # several lines added in one second for one seat used to share an id (12 Nov 2026)
            n += 1
            unique = f"{wanted}-{n}"
        line = {
            "id": unique,
            "seat": args.seat,
            "title": args.title or args.id or "queued task",
            "brief": args.brief or "",
            "product": args.product or "",
        }
        handle = os.environ.get("ORCA_TERMINAL_HANDLE", "")
        caller = caller_lead(handle, Guardian(config, runtime=runtime_dir(), project=project)._launch_ledger(), config)
        lane = getattr(args, "lead", "") or caller
        if lane:
            line["lead"] = lane
        if getattr(args, "batch", ""):
            if lane or args.batch not in lead_batch.ownership(runtime_dir()):
                print("queue --add refused: --batch needs an existing ad hoc batch and an ordinary seat row",
                      file=sys.stderr)
                return 2
            line["batch"] = args.batch
        if getattr(args, "practice_role", ""):
            line["practice_role"] = args.practice_role
        if getattr(args, "after", ""):
            line["after"] = args.after
        if getattr(args, "zone", None):
            line["zone"] = _queue_zones({"zone": args.zone})
        existing = []
        try:
            for raw in queue_path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("id"):
                    existing.append(row)
        except OSError:
            pass
        problem = queue_add_problem(line, existing, launched, config, caller_lead=caller)
        if problem:
            print(f"queue --add refused: {problem}", file=sys.stderr)
            return 2
        warning = queue_duplicate_warning(line, existing, launched, [seat.name for seat in config.roster])
        if warning:
            if getattr(args, "strict", False):
                print(f"queue --add refused: {warning}", file=sys.stderr)
                return 1
            print(warning, file=sys.stderr)
        queue_path.parent.mkdir(parents=True, exist_ok=True)
        with queue_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(line, ensure_ascii=False) + "\n")
        print(f"queued {line['id']} for {line['seat']}: {line['title']}")
        return 0

    try:
        lines = queue_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    rows = []
    for raw in lines:
        raw = raw.strip()
        if not raw or raw.startswith("#"):
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            print(f"BROKEN line (not JSON): {raw[:120]}")
            continue
        if isinstance(row, dict) and row.get("id"):
            rows.append(row)
    consumed = {item_id for item_id, rec in launched.items() if rec.get("status") in ("launching", "launched", "closed", "failed")}
    pending = [row for row in rows if str(row.get("id")) not in consumed]
    tombstones = [row for row in pending if str(row.get("seat") or "") == "retired"]
    waiting = [row for row in pending if str(row.get("seat") or "") != "retired"]
    print(f"queue: {queue_path} — {len(waiting)} pending, {len(tombstones)} tombstones, {len(consumed)} launched/closed")
    for row in pending:
        reason = _queue_block_reason(row, rows, launched)
        print(f"  pending  {row.get('id')}  {row.get('seat')}  " + (f"[{row['lead']}] " if row.get("lead") else "")
              + f"{row.get('title', '')}"
              + (f" — {reason}" if reason else ""))
    for item_id, rec in launched.items():
        print(f"  {rec.get('status', '?'):8} {item_id}  {rec.get('seat', '?')}  task={rec.get('task', '?')}"
              f"  handle={rec.get('handle') or '-'}")
    seats = state.get("seatSleep") if isinstance(state.get("seatSleep"), dict) else {}
    for name, entry in seats.items():
        print(f"seat dead on a limit: {name} until {_iso(float(entry.get('until') or 0))}")
    return 0


# ---------------------------------------------------------------- CLI
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Small generic Producer Guardian (stdlib only).")
    sub = parser.add_subparsers(dest="command")

    autonomy = sub.add_parser("autonomy", help="turn the autonomy flag on/off or show it")
    autonomy.add_argument("mode", choices=["on", "off", "status"])
    autonomy.add_argument("--objective", default="", help="what the Producer should work on")
    autonomy.add_argument("--by", default="", help="who turned it on (default: the OS user)")
    autonomy.set_defaults(handler=command_autonomy)

    leads = sub.add_parser("leads", help="lead-seat kill switch: on / off / status, optionally for one lane")
    leads.add_argument("action", choices=["on", "off", "status"])
    leads.add_argument("--lane", default="", help="only this lane (default: all leads)")
    leads.set_defaults(handler=command_leads)

    supervise = sub.add_parser("supervise", help="run the watchdog loop (foreground)")
    supervise.add_argument("--once", action="store_true", help="run one tick then exit")
    supervise.add_argument("--interval", type=float, default=None, help="override the interval")
    supervise.add_argument("--token", default="", help=argparse.SUPPRESS)
    supervise.set_defaults(handler=command_supervise)

    start = sub.add_parser("start", help="launch supervise detached; single instance, readiness handshake")
    start.add_argument("--interval", type=float, default=None)
    start.set_defaults(handler=command_start)

    sub.add_parser("stop", help="stop the detached Guardian (graceful, then verified kill)").set_defaults(
        handler=command_stop)
    sub.add_parser("status", help="running/stale, route, sleeping seats, incidents, last actions").set_defaults(
        handler=command_status)

    routes = sub.add_parser("routes", help="list Producer routes and probe each one")
    routes.add_argument("--no-probe", action="store_true", help="do not run the probes")
    routes.set_defaults(handler=command_routes)

    route = sub.add_parser("route", help="reorder or switch a Producer route in producer.toml")
    route.add_argument("--primary", default="", help="move this route to the front")
    route.add_argument("--disable", default="", help="set enabled = false on this route")
    route.add_argument("--enable", default="", help="set enabled = true on this route")
    route.set_defaults(handler=command_route)

    preset = sub.add_parser("preset", help="print or apply a route+roster preset (solo-claude)")
    preset.add_argument("name")
    preset.add_argument("--apply", action="store_true", help="write it into producer.toml")
    preset.set_defaults(handler=command_preset)

    sub.add_parser("service", help="print how to make the Guardian restart after a crash/reboot").set_defaults(
        handler=command_service)

    queue = sub.add_parser("queue", help="inspect WORKER_QUEUE (the Guardian launches it into short seats)")
    queue.add_argument("--add", action="store_true", help="append a line")
    queue.add_argument("--id", default="")
    queue.add_argument("--seat", default="")
    queue.add_argument("--title", default="")
    queue.add_argument("--brief", default="", help="repo-relative brief the Worker must execute")
    queue.add_argument("--product", default="", help="repo-relative product (proof of work)")
    queue.add_argument("--after", default="", help="wait until this queue id is closed")
    queue.add_argument("--lead", default="", help="lane (a [[leads]] name) this row belongs to")
    queue.add_argument("--batch", help="lead task owning an ordinary Producer-queue row")
    queue.add_argument("--practice-role", choices=PRACTICE_ROLES, help="worker practices for this task (defaults to the active lane)")
    queue.add_argument("--zone", action="append", default=[], help="exclusive path (repeat for multiple paths)")
    queue.add_argument("--strict", action="store_true",
                       help="refuse (exit 1) a row whose zone, product or brief stem overlaps a pending row of the "
                            "same seat family instead of only warning")
    queue.set_defaults(handler=command_queue)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 2
    return handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
