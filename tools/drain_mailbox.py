r"""Keep the Run mailbox from piling up unread.

A current host is weaker: the default `check` already marks messages handled before they reach
us, so consumption PRECEDES the append and no ack exists to be replayed. A crash between that
consumption and the fsynced append could lose a message from this log, so the gap is closed
automatically: on start-up and after an error exit of a pass, `recover_from_inbox` reads
`orca orchestration inbox --json --full` (it has no `--run` flag; rows carry `run_id`), keeps
the actionable rows addressed to THIS Run (`to_handle == "run:<run>"`), and appends the ones
whose id the log lacks through `append_actionable` -- same row shape, `delivery: null`, the
whole inbox row under `message`, same id de-duplication. A broken inbox is logged and never
stops the drain loop. The old log-before-ack ordering holds only where a real `deliveryId` is
still issued.

Because of the ack on older hosts, `check --peek` shows NOTHING actionable: the Producer reads
the jsonl, BY CURSOR. Every row this drainer writes carries `line` = its physical 1-based line
number in the file (monotonic; append-only, never rotated) and `at` = ISO date-time UTC.

The log, error log and lock live in THIS project's `.runtime/mailbox/` (producer_mailbox.py), so
two projects on one machine each run their own drainer.

Linux:   `setsid nohup python3 tools/drain_mailbox.py [seconds] [--run RUN] &`
Windows (`python`, not `python3`; `pythonw` below = no window): `powershell -NoProfile -Command "Start-Process -WindowStyle Hidden -FilePath pythonw
-ArgumentList 'tools/drain_mailbox.py','604800'"` -- pythonw = no window.

The run id comes from `--run`, else the Run bound by `producer.py bind-run` (one resolver,
`paths.resolve_run()`), re-read every pass. There is deliberately NO hard-coded fallback: an unbound run
is logged and retried, never guessed. Errors go to the error log."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

import paths
import producer_mailbox
import orca_cli

PROJECT = paths.PROJECT
LOG = str(producer_mailbox.mailbox_file(producer_mailbox.ACTIONABLE_NAME))
ERR = str(producer_mailbox.mailbox_file(producer_mailbox.ERR_NAME))
LOCK = str(producer_mailbox.mailbox_file(producer_mailbox.LOCK_NAME))

WINDOWS = os.name == "nt"
if WINDOWS:
    import msvcrt
    # Windows byte locks are MANDATORY: a lock on real data would make a reader fail. The lock sits
    # on one byte far past any real end of file, which Windows allows and no reader touches.
    _LOCK_OFFSET = 0x7FFFFFF0
    _TEXT_KW = {"encoding": "utf-8", "errors": "replace", "creationflags": subprocess.CREATE_NO_WINDOW}
    _BYTES_KW = {"creationflags": subprocess.CREATE_NO_WINDOW}
else:
    import fcntl
    _TEXT_KW, _BYTES_KW = {}, {}


def _lock(handle, blocking=True):
    """Exclusive lock on `handle`: flock on POSIX, msvcrt on Windows."""
    if not WINDOWS:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return
    fd = handle.fileno()
    here = os.lseek(fd, 0, os.SEEK_CUR)
    os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
    try:
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if not blocking:
                    raise
                time.sleep(0.05)
    finally:
        os.lseek(fd, here, os.SEEK_SET)


def _unlock(handle):
    if not WINDOWS:
        fcntl.flock(handle, fcntl.LOCK_UN)
        return
    fd = handle.fileno()
    here = os.lseek(fd, 0, os.SEEK_CUR)
    os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
    try:
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.lseek(fd, here, os.SEEK_SET)


def _orca():
    """The resolved Orca IDE CLI (never a bare `orca`, which may be the GNOME screen reader)."""
    return orca_cli.resolve_cli()


def is_actionable(message):
    """Heartbeats never; `status` only with 🔴 in the subject; every other type always."""
    kind = message.get("type")
    if kind == "heartbeat":
        return False
    return kind != "status" or "🔴" in (message.get("subject") or "")


def _known_ids(data):
    """Message ids already in the log text (a row that does not parse is ignored)."""
    ids = set()
    for text in data.split("\n"):
        if '"id"' not in text:
            continue
        try:
            row = json.loads(text)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("id"):
            ids.add(row["id"])
    return ids


def append_actionable(path, delivery, messages, *, now=None, run=None, tagger=None):
    r"""Append rows with a monotonic physical `line` number; returns the rows written."""
    stamp = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    rows = []
    with open(path, "a+", encoding="utf-8") as handle:
        _lock(handle)
        try:
            handle.seek(0)
            data = handle.read()
            line = data.count("\n")
            seen = _known_ids(data)
            if data and not data.endswith("\n"):
                handle.write("\n")  # never glue a row onto a torn last line
                line += 1
            for message in messages:
                if message.get("id") in seen:
                    continue
                line += 1
                row = {"line": line, "at": stamp, "run": run, "delivery": delivery,
                       "id": message.get("id"), "type": message.get("type"),
                       "subject": message.get("subject") or "", "body": message.get("body") or "",
                       "message": message}
                if tagger is not None:
                    try:
                        row["lead"] = str(tagger(message) or "")
                    except Exception:  # noqa: BLE001 -- an untaggable delivery is the Producer's
                        row["lead"] = ""
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                rows.append(row)
                seen.add(message.get("id"))
            handle.flush()
            os.fsync(handle.fileno())
        finally:
            _unlock(handle)
    return rows


DISK_GUARD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "disk_guard.py")


def spawn_disk_pass(rows, popen=subprocess.Popen):
    r"""one background owner pass per handle that just delivered a worker_done; never waits, never raises."""
    handles = []
    for row in rows or []:
        message = row.get("message") if isinstance(row.get("message"), dict) else {}
        handle = str(message.get("from") or message.get("from_handle") or "")
        if row.get("type") == "worker_done" and handle.startswith("term_") and handle not in handles:
            handles.append(handle)
    for handle in handles:
        try:
            popen([sys.executable, DISK_GUARD, "--owner-pass", "--apply", "--handle", handle],
                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  cwd=PROJECT, start_new_session=True)
        except Exception as exc:  # noqa: BLE001 - best effort: the Guardian tick runs the same pass anyway
            try:
                log(ERR, f"disk owner pass for {handle} not started: {type(exc).__name__}: {str(exc)[:160]}")
            except Exception:  # noqa: BLE001
                pass


import re

PROVIDER_ERROR = re.compile(r"raw_status_code'?\"?:\s*5\d\d|Error code 5\d\d|cf-error|Response validation failed|"
                            r"Cloudflare|id=\"cf-[a-z-]+\"|Bad Gateway|Service Unavailable", re.I)
WORKER_HANDLE = re.compile(r"\b(term_[0-9a-f][0-9a-f-]{7,})")
RETRY_STATE = os.path.join(os.path.dirname(LOG), "auto_retry.json")
RETRY_MAX = 3            # per worker terminal ...
RETRY_WINDOW = 2 * 3600  # ... per two hours; past the cap the row says so and the Producer decides
RETRY_TEXT = "/retry provider error (5xx / Cloudflare); continue the brief from where you stopped."


def provider_error_handle(message):
    if message.get("type") != "escalation":
        return ""
    body = str(message.get("body") or "")
    if "on an error" not in str(message.get("subject") or "") or "/retry" not in body:
        return ""
    if not PROVIDER_ERROR.search(body):
        return ""
    found = WORKER_HANDLE.search(body)
    return found.group(1) if found else ""


def auto_retry(messages, *, runner=subprocess.run, now=None, state_path=None, log_fn=None):
    r"""type `/retry` into a worker that died on a provider 5xx, at most RETRY_MAX per RETRY_WINDOW per terminal."""
    now = time.time() if now is None else now
    path = state_path or RETRY_STATE
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    changed = False
    for message in messages:
        handle = ""
        try:
            handle = provider_error_handle(message)
        except Exception:  # noqa: BLE001
            handle = ""
        if not handle:
            out.append(message)
            continue
        recent = [t for t in state.get(handle, []) if isinstance(t, (int, float)) and now - t < RETRY_WINDOW]
        if len(recent) >= RETRY_MAX:
            note = f" [auto-retry CAP {RETRY_MAX}/{int(RETRY_WINDOW // 3600)}h reached: move the row to another seat]"
        else:
            try:
                done = runner([_orca(), "terminal", "send", "--terminal", handle, "--text", RETRY_TEXT, "--enter"],
                              capture_output=True, text=True, timeout=30, **_TEXT_KW)
                ok = not getattr(done, "returncode", 0)
            except Exception as exc:  # noqa: BLE001
                ok = False
                if log_fn:
                    try:
                        log_fn(ERR, f"auto-retry to {handle} failed: {type(exc).__name__}: {str(exc)[:160]}")
                    except Exception:  # noqa: BLE001
                        pass
            if ok:
                recent.append(now)
                note = f" [auto-retry {len(recent)}/{RETRY_MAX} sent — ack only]"
            else:
                note = " [auto-retry send FAILED — retry by hand]"
        state[handle] = recent
        changed = True
        copy = dict(message)
        copy["subject"] = str(message.get("subject") or "") + note
        out.append(copy)
    if changed:
        try:
            state = {h: ts for h, ts in state.items() if ts}
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            os.replace(tmp, path)
        except OSError:
            pass
    return out


def _state_tagger():
    try:
        import lead
        return lead.queue_tagger(paths.RUNTIME)
    except Exception:  # noqa: BLE001
        return None


INBOX_LIMIT = 2000


def inbox_cmd():
    """`orca orchestration inbox` with its REAL flags -- there is no `--run` flag to invent."""
    return [_orca(), "orchestration", "inbox", "--json", "--full", "--limit", str(INBOX_LIMIT)]


def is_recoverable(row, run):
    """An inbox row this drainer owns: actionable, for THIS Run, addressed to the Run itself.

    Rows addressed to a worker's `dispatch:` or to another terminal belong to that recipient,
    not to the Producer's log; another Run's rows belong to another project binding.
    """
    return (isinstance(row, dict) and bool(row.get("id"))
            and row.get("run_id") == run and row.get("to_handle") == "run:" + run
            and is_actionable(row))


def recover_from_inbox(run, runner=subprocess.run, log_fn=None):
    """Append messages `inbox` still has but the log lacks; never raises.

    `inbox` reads regardless of ack state, so this is the replay for a current host, where the
    default check consumed the message before the append. `append_actionable` gives the same
    row shape and id de-duplication, so a second reconcile writes nothing twice.
    """
    log_fn = log_fn or log  # `log` is defined below; resolve it at call time
    try:
        done = runner(inbox_cmd(), capture_output=True, text=True, timeout=90, **_TEXT_KW)
        if getattr(done, "returncode", 0):
            log_fn(ERR, f"inbox recovery on {run} failed: exit {getattr(done, 'returncode', '?')}: "
                        f"{(getattr(done, 'stderr', '') or '')[:200]}")
            return 0
        payload = json.loads(done.stdout)
        if not payload.get("ok", True) or "result" not in payload:
            code = (payload.get("error") or {}).get("code", "no result")
            log_fn(ERR, f"inbox recovery on {run}: orca error {code}")
            return 0
        rows = [row for row in ((payload.get("result") or {}).get("messages") or [])
                if is_recoverable(row, run)]
        written = append_actionable(LOG, None, rows, run=run, tagger=_state_tagger())
        spawn_disk_pass(written)
        if written:
            log_fn(ERR, f"inbox recovery on {run}: appended {len(written)} missing message(s)")
        return len(written)
    except Exception as exc:  # noqa: BLE001 -- a broken inbox must never stop the drain loop
        log_fn(ERR, f"inbox recovery on {run} failed: {type(exc).__name__}: {str(exc)[:200]}")
        return 0


def current_run(explicit=None):
    """The Run to drain: `--run`, else the Run this project is bound to (`paths.resolve_run`).

    Never a hard-coded fallback. Returns "" when unbound, which the caller skips.
    """
    return paths.resolve_run(explicit)


def log(path, text):
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(datetime.now(timezone.utc).isoformat(timespec="seconds") + " " + text + "\n")


def coordinator_handle(run, runner=subprocess.run):
    """The Run's CURRENT coordinator terminal handle (`run-show`), or None. Read only on a fence."""
    try:
        out = runner([_orca(), "orchestration", "run-show", "--id", run, "--json"],
                     capture_output=True, text=True, timeout=60, **_TEXT_KW).stdout
        handle = ((json.loads(out).get("result") or {}).get("run") or {}).get("coordinator_handle")
    except Exception:  # noqa: BLE001
        return None
    return handle if isinstance(handle, str) and handle.startswith("term_") else None


def check_cmd(run, terminal, *extra):
    """`orca orchestration check` for this Run; `--terminal` only once a fence made us name the caller."""
    cmd = [_orca(), "orchestration", "check", "--run", run]
    if terminal:
        cmd += ["--terminal", terminal]
    return cmd + list(extra)


def on_fenced(state, run, runner=subprocess.run, log_fn=log):
    """`consumer_fenced` = our terminal is no longer the Run's coordinator. Re-bind, never exit."""
    handle = coordinator_handle(run, runner)
    if handle and handle != state.get("terminal"):
        log_fn(ERR, f'fenced on {run}: rebound {state.get("terminal") or "env"} -> {handle}')
        state["terminal"] = handle
        return 2
    log_fn(ERR, f'fenced on {run}: no newer coordinator ({handle}); retry in 30 s')
    return 30


def single_instance(path=None):
    """Take this project's one-drainer lock; returns the open handle (keep it referenced) or None."""
    handle = open(path or LOCK, "a+")
    try:
        _lock(handle, blocking=False)
    except OSError:
        handle.close()
        return None
    return handle


def drain_pass(run, state, runner=subprocess.run, log_fn=log):
    """One claim -> log -> ack pass. Returns seconds to sleep."""
    out = runner(check_cmd(run, state.get("terminal"), "--wait", "--timeout-ms", "60000", "--json"),
                 capture_output=True, text=True, timeout=90, **_TEXT_KW).stdout
    if '"waiter_exists"' in out:
        out = runner(check_cmd(run, state.get("terminal"), "--json"),
                     capture_output=True, text=True, timeout=60, **_TEXT_KW).stdout
    payload = json.loads(out)
    if not payload.get("ok", True) or "result" not in payload:
        code = (payload.get("error") or {}).get("code", "no result")
        log_fn(ERR, f"orca error on {run}: {code}")
        state["error"] = True  # main reconciles against `inbox` after an error exit
        return on_fenced(state, run, runner, log_fn) if code in (
            "consumer_fenced", "stable_pane_required") else 2
    result = payload["result"]
    delivery = result.get("deliveryId")
    # A current host may consume messages in the default check and hand us a result WITHOUT a
    # deliveryId; that batch is already handled, so log it and never invent an id to ack.
    act = [m for m in (result.get("messages") or []) if is_actionable(m)]
    if act:
        act = auto_retry(act, runner=runner, log_fn=log_fn)
        spawn_disk_pass(append_actionable(LOG, delivery, act, run=run, tagger=_state_tagger()))
    if delivery:
        done = runner(check_cmd(run, state.get("terminal"), "--ack", delivery, "--peek", "--json"),
                      capture_output=True, text=True, timeout=60, **_TEXT_KW)
        if getattr(done, "returncode", 0):
            # Not acked: Orca will replay the Delivery; the id dedupe keeps the log clean.
            log_fn(ERR, f"ack of {delivery} on {run} failed: "
                        f"{(getattr(done, 'stderr', '') or '')[:200]}")
            state["error"] = True  # main reconciles against `inbox` after an error exit
            return 5
    state["error"] = False
    return 2


def main(argv, runner=subprocess.run):
    parser = argparse.ArgumentParser(description=f"Drain the Run mailbox into {LOG}.")
    parser.add_argument("seconds", nargs="?", type=float, default=7 * 86400)
    parser.add_argument("--run", default=None, help="Run id; default: the Run bound by producer.py bind-run")
    args = parser.parse_args(argv)
    producer_mailbox.ensure_mailbox_dir()
    lock = single_instance()
    if lock is None:
        log(ERR, "another drainer holds the lock; this one exits")
        return
    explicit = args.run
    end = time.time() + args.seconds
    state = {}
    reconciled_run = None
    while time.time() < end:
        run = current_run(explicit)
        if not run:
            log(ERR, "no Run bound (run `python tools/producer.py bind-run <run_id>` or pass --run)")
            time.sleep(30)
            continue
        if run != reconciled_run:  # start-up reconcile: close the consume-before-append gap
            recover_from_inbox(run, runner=runner)
            reconciled_run = run
        try:
            pause = drain_pass(run, state, runner)
        except Exception as exc:  # noqa: BLE001 -- a drainer that dies lets Orca type into the chat
            state.pop("error", None)
            log(ERR, type(exc).__name__ + ": " + str(exc)[:200])
            recover_from_inbox(run, runner=runner)  # every error exit gets a replay attempt
            pause = 15
        else:
            if state.pop("error", False):
                recover_from_inbox(run, runner=runner)
        time.sleep(pause)


if __name__ == "__main__":
    main(sys.argv[1:])
