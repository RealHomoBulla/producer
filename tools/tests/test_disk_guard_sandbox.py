"""An uninspectable process of a bwrap sandbox holds only what its mounts reach.

A Flatpak Chrome zygote is non-dumpable: cwd "/" and cmdline read, fd/ does not. `busy_paths(strict=True)` answered
«held» for every root while one was alive, so the allocator released nothing on the whole machine.

A fixture /proc (tables written by hand, roots in tmp_path); no real process is read.
"""
import errno
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import disk_guard  # noqa: E402
import scratch_allocator as scratch  # noqa: E402
from test_scratch_allocator import layout, make_tree, seed_owner  # noqa: E402,F401  (layout is a fixture)

CHILD, MONITOR = 321, 300


class FakeProc:
    """Host table: "/" is device 0:1, tmp_path is the subtree /var of device 0:37 (the btrfs bind shape)."""

    def __init__(self, tmp_path, monkeypatch):
        self.base = tmp_path
        self.proc = tmp_path / "proc"
        self.denied: set[Path] = set()
        self.host = [(1, "0:1", "/", "/"), (2, "0:37", "/var", str(tmp_path))]
        self.table("self", self.host)
        iterdir, read_text = Path.iterdir, Path.read_text

        def deny(real):
            def call(target, *args, **kwargs):
                if target in self.denied:
                    raise PermissionError(errno.EACCES, "fixture denial", str(target))
                return real(target, *args, **kwargs)
            return call

        monkeypatch.setattr(Path, "iterdir", deny(iterdir))
        monkeypatch.setattr(Path, "read_text", deny(read_text))

    def table(self, pid, rows):
        folder = self.proc / str(pid)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "mountinfo").write_text("".join(
            f"{ident} 0 {device} {root} {point.replace(' ', chr(92) + '040')} rw - btrfs x rw\n"
            for ident, device, root, point in rows))

    def process(self, pid, argv0, *, parent, mounts, unreadable=False, cwd="/"):
        folder = self.proc / str(pid)
        (folder / "fd").mkdir(parents=True)
        (folder / "cmdline").write_bytes(os.fsencode(argv0) + b"\0--args\x0078\0")
        (folder / "status").write_text(f"PPid:\t{parent}\n")
        (folder / "cwd").symlink_to(cwd)
        self.table(pid, mounts)
        if unreadable:
            self.denied.add(folder / "fd")

    def sandbox(self, *binds, argv0="/usr/bin/bwrap", cwd="/"):
        """A bwrap monitor on the host and its uninspectable child; a bind is a path under tmp_path."""
        self.process(MONITOR, argv0, parent=1, mounts=self.host)
        rows = [(100, "0:102", "/newroot", "/")]
        rows += [(101 + n, "0:37", "/var/" + bind, f"/inside/{n}") for n, bind in enumerate(binds)]
        self.process(CHILD, "/app/extra/chrome", parent=MONITOR, mounts=rows, unreadable=True, cwd=cwd)

    def held(self, *names):
        roots = [self.base / name for name in names]
        for root in roots:
            root.mkdir(parents=True, exist_ok=True)
        found = disk_guard.busy_paths(roots, str(self.proc), strict=True)
        return {str(Path(key).relative_to(self.base)): pid for key, pid in found.items()}


@pytest.fixture
def fake(tmp_path, monkeypatch):
    return FakeProc(tmp_path, monkeypatch)


def test_a_root_outside_the_binds_is_free_and_one_inside_is_held(fake):
    fake.sandbox("bound")
    assert fake.held("free", "bound", "bound/tree", "bounded") == {"bound": CHILD, "bound/tree": CHILD}


def test_a_root_that_contains_a_bind_is_held(fake):
    fake.sandbox("copy/sub/dir")
    assert fake.held("copy", "other") == {"copy": CHILD}


def test_the_same_path_on_another_device_is_not_reached(fake):
    fake.sandbox()
    fake.table(CHILD, [(100, "0:99", "/var/copy", "/inside")])
    assert fake.held("copy") == {}


def test_a_bind_of_the_whole_host_holds_everything(fake):
    fake.sandbox()
    fake.table(CHILD, [(100, "0:37", "/", "/newroot")])
    assert fake.held("copy") == {"copy": CHILD}


def test_a_host_mount_below_the_root_counts(fake):
    fake.sandbox()
    fake.host.append((3, "0:64", "/", str(fake.base / "copy" / "disk")))
    fake.table("self", fake.host)
    fake.table(MONITOR, fake.host)
    fake.table(CHILD, [(100, "0:64", "/inner", "/inside")])
    assert fake.held("copy", "other") == {"copy": CHILD}


def test_a_bind_of_a_deleted_folder_still_covers_its_subtree(fake):
    fake.sandbox("bound//deleted")
    assert fake.held("bound/tree") == {"bound/tree": CHILD}


def test_a_chrooted_child_is_judged_by_the_sandbox_above_it(fake):
    fake.sandbox()
    inner = 310
    fake.process(inner, "/app/extra/chrome", parent=MONITOR, mounts=[(100, "0:37", "/var/bound", "/x")])
    (fake.proc / str(CHILD) / "status").write_text(f"PPid:\t{inner}\n")
    fake.table(CHILD, [])
    assert fake.held("bound", "free") == {"bound": CHILD}


def test_without_a_bwrap_ancestor_everything_is_held(fake):
    fake.sandbox("bound", argv0="/usr/bin/python3")
    assert fake.held("free", "bound") == {"free": CHILD, "bound": CHILD}


def test_an_orphan_of_the_sandbox_holds_everything(fake):
    fake.sandbox("bound")
    (fake.proc / str(CHILD) / "status").write_text("PPid:\t1\n")
    assert fake.held("free") == {"free": CHILD}


def test_a_bwrap_child_in_the_host_mount_namespace_holds_everything(fake):
    fake.sandbox()
    fake.table(CHILD, fake.host[:1])  # the host's own "/" mount id; the device of the roots is not listed
    assert fake.held("free") == {"free": CHILD}


def test_a_chrooted_child_with_no_sandbox_table_anywhere_holds_everything(fake):
    fake.sandbox()
    fake.table(CHILD, [])
    assert fake.held("free") == {"free": CHILD}


@pytest.mark.parametrize("who", [CHILD, MONITOR, "self"])
def test_an_unreadable_mount_table_holds_everything(fake, who):
    fake.sandbox("bound")
    fake.denied.add(fake.proc / str(who) / "mountinfo")
    assert fake.held("free") == {"free": CHILD}


def test_a_readable_working_directory_still_holds(fake):
    (fake.base / "stood-in").mkdir()
    fake.sandbox("bound", cwd=fake.base / "stood-in")
    assert fake.held("stood-in", "free") == {"stood-in": CHILD}


def test_a_second_unknown_process_still_holds_everything(fake):
    fake.sandbox("bound")
    fake.process(400, "/opt/unknown", parent=1, mounts=fake.host, unreadable=True)
    assert fake.held("free") == {"free": 400}


def test_the_allocator_releases_a_settled_copy_beside_a_sandbox(layout, fake):
    path = make_tree(layout.managed / "settled")
    seed_owner(path, 2147483647)
    fake.sandbox("bound")
    assert scratch.removal_hold(layout, path, {"task_fixture"}, proc=str(fake.proc)) == ""
    aged = make_tree(layout.suite / "clean" / "aged")
    (aged / ".clean_copy.json").write_text("{}")
    assert scratch.aged_hold(layout, aged, proc=str(fake.proc)) == ""
    fake.table(CHILD, [(100, "0:37", "/", "/newroot")])
    assert "unverifiable process" in scratch.removal_hold(layout, path, {"task_fixture"}, proc=str(fake.proc))


def zombie(fake, pid=400, *, threads=("Z",)):
    """A defunct Flatpak child, fd/ denied, empty cmdline, no mount table."""
    folder = fake.proc / str(pid)
    (folder / "fd").mkdir(parents=True)
    (folder / "cmdline").write_bytes(b"")
    (folder / "status").write_text("PPid:\t1\n")
    for offset, state in enumerate(threads):
        task = folder / "task" / str(pid + offset)
        task.mkdir(parents=True)
        (task / "stat").write_text(f"{pid + offset} (zypak) sandbox) {state} 1 1\n")
    fake.denied.add(folder / "fd")


def test_a_zombie_holds_nothing(fake):
    zombie(fake)
    assert fake.held("free") == {}


def test_the_allocator_releases_a_settled_copy_beside_a_zombie(layout, fake):
    path = make_tree(layout.managed / "settled")
    seed_owner(path, 2147483647)
    zombie(fake)
    assert scratch.removal_hold(layout, path, {"task_fixture"}, proc=str(fake.proc)) == ""


@pytest.mark.parametrize("threads", [("Z", "S"), ("Z", "D"), ("S",), ()])
def test_a_process_with_a_live_or_unknown_thread_still_holds(fake, threads):
    zombie(fake, threads=threads)
    assert fake.held("free") == {"free": 400}


def test_an_unreadable_live_process_standing_inside_still_holds(fake):
    (fake.base / "inside").mkdir()
    fake.process(400, "/opt/unknown", parent=1, mounts=fake.host, unreadable=True, cwd=fake.base / "inside")
    assert fake.held("inside") == {"inside": 400}
