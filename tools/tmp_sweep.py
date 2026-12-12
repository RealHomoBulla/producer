#!/usr/bin/env python3
r"""python3 tools/tmp_sweep.py             # dry-run (default): list what would go, remove nothing
python3 tools/tmp_sweep.py --apply     # remove now

The Guardian calls ``sweep_tick`` once per 30 min. A top-level entry of /tmp is removed only when ALL hold:
* owned by this user, not a symlink-escape (a symlink is unlinked, never followed);
* last modification (newest file inside, capped scan) older than 60 min -- ``orca-paste-*`` (owner screenshots): 24 h;
* no live process references it: cwd, root, an open fd, a mapped file, or a path inside its cmdline;
* not protected by name: ``.mount_orca*``, ``claude-*``, ``systemd-*``, ``tmux-*``, ``ssh-*``, ``.X*``, ``*.lock``
(a lock is kept while a process holds it; an unheld lock is still kept -- a lock file is cheap and its owner may
be about to come back), and nothing listed in the keep-file ``.runtime/tmp_keep.txt`` (one path or glob per line).
Every removal is logged to ``.runtime/tmp_sweep.jsonl`` (path, MB). A running process whose SCRIPT lives in /tmp
(``python /tmp/x.py``) is only flagged as a risk line, never deleted."""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import shutil
import sys
import time
from pathlib import Path

from scratch_allocator import contains_tree

MIN_AGE_S = 60 * 60
PASTE_AGE_S = 24 * 60 * 60
EVERY_S = 30 * 60
PROTECTED = (".mount_orca*", "claude-*", "systemd-*", "tmux-*", "ssh-*", ".X*", "*.lock")
SCRIPT_EXT = (".py", ".sh", ".js", ".mjs", ".ts", ".rb", ".pl")
SCAN_CAP = 20000


def _runtime(project: Path | None) -> Path:
    base = Path(project) if project else Path(__file__).resolve().parents[1]
    return base / ".runtime"


def _real(path: str) -> str:
    return os.path.realpath(path)


def live_refs(tmp: Path, proc: str = "/proc") -> tuple[set[str], list[dict]]:
    """Paths under ``tmp`` that live processes reference, plus processes whose script lives there."""
    root = str(tmp).rstrip("/") + "/"
    refs: set[str] = set()
    scripts: list[dict] = []

    def add(value: str) -> None:
        if value.endswith(" (deleted)"):
            value = value[:-10]
        if value.startswith(root) or value == root.rstrip("/"):
            first = value[len(root):].split("/", 1)[0] if value != root.rstrip("/") else ""
            if first:
                refs.add(first)

    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return refs, scripts
    me = str(os.getpid())
    for pid in pids:
        base = f"{proc}/{pid}"
        try:
            for link in ("cwd", "root"):
                try:
                    add(os.readlink(f"{base}/{link}"))
                except OSError:
                    pass
            try:
                for fd in os.listdir(f"{base}/fd"):
                    try:
                        add(os.readlink(f"{base}/fd/{fd}"))
                    except OSError:
                        pass
            except OSError:
                pass
            try:
                with open(f"{base}/maps", "rb") as fh:
                    for line in fh:
                        idx = line.find(b"/")
                        if idx >= 0 and line[idx:].startswith(root.encode()):
                            add(line[idx:].decode("utf-8", "replace").strip())
            except OSError:
                pass
            try:
                raw = Path(f"{base}/cmdline").read_bytes()
            except OSError:
                raw = b""
            args = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
            for i, arg in enumerate(args):
                hit = False
                for piece in arg.replace("=", " ").replace(":", " ").split():
                    if root in piece:
                        add(piece[piece.index(root):])
                        hit = True
                top = arg[len(root):].split("/", 1)[0] if arg.startswith(root) else ""
                if (hit and pid != me and i > 0 and top and arg.endswith(SCRIPT_EXT)
                        and not any(fnmatch.fnmatch(top, pat) for pat in PROTECTED)):
                    scripts.append({"pid": int(pid), "script": arg, "cmd": " ".join(args)[:160]})
        except OSError:
            continue  # a vanished pid
    return refs, scripts


def _newest(path: Path) -> float:
    try:
        newest = path.lstat().st_mtime
    except OSError:
        return time.time()
    if path.is_symlink() or not path.is_dir():
        return newest
    seen = 0
    for dirpath, dirs, files in os.walk(path, followlinks=False):
        for name in dirs + files:
            seen += 1
            if seen > SCAN_CAP:
                return time.time()  # too big to prove idle cheaply -> treat as fresh
            try:
                newest = max(newest, os.lstat(os.path.join(dirpath, name)).st_mtime)
            except OSError:
                pass
    return newest


def _size_mb(path: Path) -> float:
    total = 0
    try:
        if path.is_symlink() or not path.is_dir():
            return round(path.lstat().st_size / 1048576, 1)
        for dirpath, _dirs, files in os.walk(path, followlinks=False):
            for name in files:
                try:
                    total += os.lstat(os.path.join(dirpath, name)).st_size
                except OSError:
                    pass
    except OSError:
        pass
    return round(total / 1048576, 1)


def read_keep(keep_file: Path) -> list[str]:
    try:
        lines = keep_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]


def _kept(entry: Path, keep: list[str]) -> bool:
    text = str(entry)
    return any(fnmatch.fnmatch(text, k) or text == k.rstrip("/") or fnmatch.fnmatch(entry.name, k) for k in keep)


def plan(tmp: Path, keep_file: Path, now: float | None = None, proc: str = "/proc") -> dict:
    now = time.time() if now is None else now
    refs, scripts = live_refs(tmp, proc)
    keep = read_keep(keep_file)
    uid = os.getuid()
    remove, kept = [], []
    try:
        entries = sorted(tmp.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        name = entry.name
        why = ""
        try:
            st = entry.lstat()
        except OSError:
            continue
        if st.st_uid != uid:
            why = "not ours"
        elif any(fnmatch.fnmatch(name, pat) for pat in PROTECTED):
            why = "protected name"
        elif _kept(entry, keep):
            why = "keep-file"
        elif name in refs:
            why = "live process references it"
        elif contains_tree(entry):
            why = "worker tree: allocator settlement required"
        else:
            need = PASTE_AGE_S if name.startswith("orca-paste-") else MIN_AGE_S
            age = now - _newest(entry)
            if age < need:
                why = f"young ({int(age // 60)} min < {int(need // 60)} min)"
        if why:
            kept.append({"path": str(entry), "why": why})
        else:
            remove.append({"path": str(entry), "mb": _size_mb(entry)})
    return {"remove": remove, "kept": kept, "risks": scripts}


def apply_plan(result: dict, log: Path, now: float | None = None, proc: str = "/proc") -> list[dict]:
    """Delete the planned entries. The plan may be stale: each entry is re-checked against live /proc references
    right before it goes (a process can start using it after plan()); a referenced entry is kept and logged."""
    now = time.time() if now is None else now
    done = []
    for row in result["remove"]:
        path = Path(row["path"])
        rec = {"at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)), "path": row["path"],
               "mb": row["mb"], "removed": False}
        refs, _scripts = live_refs(path.parent, proc)
        if contains_tree(path):
            rec["why"] = "worker tree: allocator settlement required"
        elif path.name in refs:
            rec["why"] = "live process references it (re-checked before removal)"
        else:
            try:
                if path.is_symlink() or not path.is_dir():
                    path.unlink()
                else:
                    shutil.rmtree(path)
                rec["removed"] = True
            except OSError:
                pass
        done.append(rec)
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
        except OSError:
            pass
    return done


def today_summary(log: Path, now: float | None = None) -> tuple[int, float]:
    day = time.strftime("%Y-%m-%d", time.localtime(time.time() if now is None else now))
    n, mb = 0, 0.0
    try:
        for line in log.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("removed") and str(rec.get("at", "")).startswith(day):
                n += 1
                mb += float(rec.get("mb") or 0)
    except OSError:
        pass
    return n, mb


def status_line(runtime: Path, now: float | None = None) -> str:
    n, mb = today_summary(runtime / "tmp_sweep.jsonl", now)
    return f"tmp: {n} removed today, {mb:.0f} MB"


def sweep_tick(runtime: Path, now: float | None = None, tmp: Path = Path("/tmp"), proc: str = "/proc") -> dict:
    """Guardian hook: at most once per EVERY_S; a stamp file in .runtime holds the last run."""
    now = time.time() if now is None else now
    stamp = runtime / "tmp_sweep.stamp"
    try:
        if now - float(stamp.read_text().strip()) < EVERY_S:
            return {"ran": False, "removed": [], "risks": []}
    except (OSError, ValueError):
        pass
    try:
        runtime.mkdir(parents=True, exist_ok=True)
        stamp.write_text(str(now))
    except OSError:
        pass
    result = plan(tmp, runtime / "tmp_keep.txt", now, proc)
    done = apply_plan(result, runtime / "tmp_sweep.jsonl", now, proc)
    return {"ran": True, "removed": done, "risks": result["risks"]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="sweep finished-lane leftovers from /tmp (dry-run by default)")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--tmp", default="/tmp")
    ap.add_argument("--runtime", default="")
    args = ap.parse_args(argv)
    runtime = Path(args.runtime) if args.runtime else _runtime(None)
    result = plan(Path(args.tmp), runtime / "tmp_keep.txt")
    total = sum(r["mb"] for r in result["remove"])
    for r in result["remove"]:
        print(f"{'REMOVE' if args.apply else 'would remove'} {r['path']} {r['mb']} MB")
    for r in result["risks"]:
        print(f"RISK: pid {r['pid']} runs a script in /tmp ({r['script']}) - not deleted")
    if args.apply:
        done = apply_plan(result, runtime / "tmp_sweep.jsonl")
        print(f"removed {sum(1 for d in done if d['removed'])} of {len(done)}, {total:.0f} MB")
    else:
        print(f"dry-run: {len(result['remove'])} entries, {total:.0f} MB would go; kept {len(result['kept'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
