#!/usr/bin/env python3
r"""No other module keeps these patterns; tools that need them import this one."""
from __future__ import annotations

import os
import re

LIST_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker_copy_ignore.txt")
_REPORT_RE = re.compile(r"^/(work/agents/reports/)\*\*/\*\.(\w+)$")
_cache: dict = {}


def patterns(path: str = LIST_FILE) -> list[str]:
    with open(path, encoding="utf-8") as f:
        return [ln.strip() for ln in f if ln.strip() and not ln.lstrip().startswith("#")]


def _regex(pat: str) -> tuple[re.Pattern, bool]:
    """(compiled regex over a posix relative path, dir_only)."""
    dir_only = pat.endswith("/")
    body = pat.rstrip("/")
    anchored = body.startswith("/") or "/" in body
    body = body.lstrip("/")
    out, i = "", 0
    while i < len(body):
        c = body[i]
        if body.startswith("**/", i):
            out += "(?:.*/)?"; i += 3
        elif body.startswith("**", i):
            out += ".*"; i += 2
        elif c == "*":
            out += "[^/]*"; i += 1
        elif c == "?":
            out += "[^/]"; i += 1
        else:
            out += re.escape(c); i += 1
    return re.compile(("^" if anchored else "^(?:.*/)?") + out + "$"), dir_only


def _compiled(path: str = LIST_FILE):
    key = (path, os.path.getmtime(path))
    if key not in _cache:
        _cache.clear()
        _cache[key] = [_regex(p) for p in patterns(path)]
    return _cache[key]


def is_ignored(rel: str, is_dir: bool = False, path: str = LIST_FILE) -> bool:
    rel = rel.replace(os.sep, "/")
    while rel.startswith("./"):
        rel = rel[2:]
    parts = rel.strip("/").split("/")
    rules = _compiled(path)
    for n in range(1, len(parts) + 1):
        sub, last = "/".join(parts[:n]), n == len(parts)
        for rx, dir_only in rules:
            if dir_only and last and not is_dir:
                continue
            if rx.match(sub):
                return True
    return False


def rsync_excludes() -> list[str]:
    return patterns()


def rsync_args() -> list[str]:
    return ["--exclude-from", LIST_FILE]


def tar_args(prefix: str = "") -> list[str]:
    """GNU tar default is --no-anchored + wildcards-match-slash: `dir/` becomes `dir`, anchored ones get the prefix."""
    out = []
    for p in patterns():
        body = p.rstrip("/")
        if body.startswith("/") or "/" in body:
            body = (prefix.rstrip("/") + "/" if prefix else "") + body.lstrip("/").replace("**/", "")
        out.append("--exclude=" + body)
    return out


def report_media_exts() -> tuple[str, ...]:
    return tuple(m.group(2) for p in patterns() if (m := _REPORT_RE.match(p)))


def report_media_prefix() -> str:
    for p in patterns():
        if (m := _REPORT_RE.match(p)):
            return m.group(1)
    return ""
