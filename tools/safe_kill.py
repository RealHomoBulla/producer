# -*- coding: utf-8 -*-
r"""Ownership is checked on Linux through /proc (the parent chain, the start time). Where /proc is missing a group is
ours only through a Popen that is not reaped yet (its pid cannot be reused). Windows has no process groups: killpg
refuses; kill() keeps os.kill's TerminateProcess meaning with the same pid rules."""
import errno
import os
import signal
import subprocess
import sys

__all__ = ["KillRefused", "kill", "killpg", "claim", "signal_self", "kill_cmdline"]

_PROC = "/proc"


class KillRefused(ProcessLookupError):
    """The target is not one this process may signal; nothing was sent. errno = ESRCH, like a target that is gone."""

    def __init__(self, msg):
        super().__init__(errno.ESRCH, msg)


def _is_pid(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _own_ids():
    """(pid, pgid, sid) of this process; pgid/sid are None where the OS has no such call."""
    pgid = sid = None
    try:
        pgid = os.getpgrp()
    except (AttributeError, OSError):
        pass
    try:
        sid = os.getsid(0)
    except (AttributeError, OSError):
        pass
    return os.getpid(), pgid, sid


def _refuse(what, why, sig):
    msg = "safe_kill: REFUSED %s (%s)" % (what, why)
    if sig != 0:
        f = sys._getframe(2)
        try:
            sys.stderr.write("%s at %s:%d\n" % (msg, f.f_code.co_filename, f.f_lineno))
            sys.stderr.flush()
        except (OSError, ValueError):
            pass
    raise KillRefused(msg)


def _stat(pid):
    """(ppid, pgrp, starttime) from /proc/<pid>/stat, or None (no such pid, or no /proc)."""
    try:
        with open("%s/%d/stat" % (_PROC, pid), "rb") as fh:
            data = fh.read().decode("ascii", "replace")
    except (OSError, ValueError):
        return None
    try:
        rest = data.rsplit(")", 1)[1].split()      # comm may hold spaces and ')': cut after the LAST ')'
        return int(rest[1]), int(rest[2]), int(rest[19])
    except (IndexError, ValueError):
        return None


def _descends_from_us(pid):
    """True when pid's parent chain reaches this process (pid itself excluded: it is never us here)."""
    me = os.getpid()
    seen = set()
    cur = pid
    for _ in range(64):
        st = _stat(cur)
        if st is None:
            return False
        ppid = st[0]
        if ppid == me:
            return True
        if ppid <= 1 or ppid in seen:
            return False
        seen.add(ppid)
        cur = ppid
    return False


def kill(pid, sig):
    """os.kill(pid, sig) for ONE process that is not us, our group or our session leader, pid > 1."""
    if not _is_pid(sig):
        sig = int(sig)
    if not _is_pid(pid):
        _refuse("kill(%r, %d)" % (pid, sig), "not an int pid", sig)
    if sig == 0:
        if pid <= 0:
            _refuse("kill(%d, 0)" % pid, "pid <= 0 probes a group, not a process", sig)
        return os.kill(pid, 0)
    if pid <= 1:
        _refuse("kill(%d, %d)" % (pid, sig), "pid <= 1: -1 = every process of the user, 0 = our group, 1 = init", sig)
    me, my_pgid, my_sid = _own_ids()
    if pid == me:
        _refuse("kill(%d, %d)" % (pid, sig), "this process (use signal_self)", sig)
    if pid in (my_pgid, my_sid):
        _refuse("kill(%d, %d)" % (pid, sig), "the leader of our own process group / session", sig)
    return os.kill(pid, sig)


def claim(target):
    """A token proving `target` (a pid, or the subprocess.Popen we started) is ours NOW, for a later
    killpg(pid, sig, owner=token) from this or another process."""
    proc = target if isinstance(target, subprocess.Popen) else None
    pid = proc.pid if proc is not None else target
    if not _is_pid(pid) or pid <= 1:
        raise KillRefused("safe_kill: claim(%r): not a pid > 1" % (pid,))
    st = _stat(pid)
    if st is None:
        if proc is not None and os.path.isdir(_PROC):
            return "%d:0" % pid      # our child already exited: start 0 never matches a live process later
        raise KillRefused("safe_kill: claim(%d): no /proc entry" % pid)
    if proc is not None:
        if st[0] != os.getpid():
            raise KillRefused("safe_kill: claim(%d): no longer our child" % pid)
    elif not _descends_from_us(pid):
        raise KillRefused("safe_kill: claim(%d): not our descendant" % pid)
    return "%d:%d" % (pid, st[2])


def _owned_group(pgid, owner):
    """'' when the group is provably ours, else the reason it is not."""
    leader = _stat(pgid)
    if owner is None:
        if leader is None:
            return "its leader %d is gone and no owner proves the group" % pgid
        if leader[1] != pgid:
            return "process %d does not lead group %d" % (pgid, pgid)
        if not _descends_from_us(pgid):
            return "its leader %d is not our descendant" % pgid
        return ""
    if isinstance(owner, str):
        try:
            tpid, tstart = (int(x) for x in owner.split(":"))
        except ValueError:
            return "bad owner token %r" % owner
        if tpid != pgid:
            return "owner token is for %d" % tpid
        if leader is None:
            return ""    # leader gone: the token proves the number was ours, survivors keep it reserved
        return "" if leader[2] == tstart else "pid %d is another process now (start time differs)" % pgid
    if not isinstance(owner, subprocess.Popen):      # a duck-typed double is no proof (its pid is any number)
        return "owner %r is neither a Popen we started nor a claim() token" % (owner,)
    opid = owner.pid
    if opid != pgid:
        return "owner pid %r is not the group %d" % (opid, pgid)
    if leader is None:
        if os.path.isdir(_PROC):
            return ""    # our child is gone; while any member lives the number stays reserved for OUR group
        return "" if getattr(owner, "returncode", 0) is None else "no /proc and the owner was reaped"
    if leader[0] != os.getpid():
        return "pid %d is no longer our child (reaped and reused)" % pgid
    return ""


def killpg(pgid, sig, owner=None):
    """os.killpg(pgid, sig) for a group THIS process started; see the module doc."""
    if not _is_pid(sig):
        sig = int(sig)
    what = "killpg(%r, %d)" % (pgid, sig)
    if not _is_pid(pgid):
        _refuse(what, "not an int pgid", sig)
    if pgid <= 1:
        _refuse(what, "pgid <= 1", sig)
    if not hasattr(os, "killpg"):
        _refuse(what, "no process groups on this OS", sig)
    me, my_pgid, my_sid = _own_ids()
    if pgid in (me, my_pgid, my_sid):
        _refuse(what, "our own process group / session", sig)
    why = _owned_group(pgid, owner)
    if why:
        _refuse(what, "not a group we started: " + why, sig)
    return os.killpg(pgid, sig)


def signal_self(sig):
    """Signal this very process (os.kill(getpid(), sig)): the delivery wakes a main thread blocked in a syscall."""
    return os.kill(os.getpid(), sig)


def kill_cmdline(needle, sig=signal.SIGTERM):
    """`pkill -f needle` for a throw-away ABSOLUTE path this run created (>= 12 chars). Returns the pids signalled."""
    if not isinstance(needle, str) or len(needle) < 12 or not os.path.isabs(needle):
        raise KillRefused("safe_kill: kill_cmdline(%r): needs this run's own absolute path, >= 12 chars" % (needle,))
    if not os.path.isdir(_PROC):
        return []
    want = needle.encode()
    me, my_pgid, my_sid = _own_ids()
    hit = []
    for name in os.listdir(_PROC):
        if not name.isdigit():
            continue
        pid = int(name)
        if pid <= 1 or pid in (me, my_pgid, my_sid):
            continue
        try:
            with open("%s/%d/cmdline" % (_PROC, pid), "rb") as fh:
                if want not in fh.read():
                    continue
            kill(pid, sig)
            hit.append(pid)
        except OSError:
            pass
    return hit
