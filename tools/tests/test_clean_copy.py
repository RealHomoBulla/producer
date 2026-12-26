"""tools/clean_copy.py: make / refresh / rm a slim clean copy, the RAM refusal, and the reap sweep of old copies.

Every test builds a tiny git repo of its own (a referenced report, an unreferenced screenshot, a fake root
node_modules with the @workspace links) — the real repo and the real ~/.cache are never touched.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

import pytest

import clean_copy
import disk_guard

from _gitenv import clean_git_env


def _git(repo: Path, *args: str) -> str:
    env = clean_git_env(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True, env=env).stdout.strip()


def _write(repo: Path, rel: str, text: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "main"
    r.mkdir()
    _git(r, "init", "-q", "-b", "master")
    _write(r, "packages/core/src/index.ts", "export const v = 1\n")
    _write(r, "packages/web/src/main.ts", "import '@workspace/core'\n")
    _write(r, "packages/web/src/today/index.tsx", "export const a = 0\n")
    _write(r, "tests/reads_report_test.py", "open('work/agents/reports/content/ledger.jsonl')\n")
    _write(r, "work/agents/reports/content/ledger.jsonl", "{}\n")
    _write(r, "work/agents/reports/ui/big_shot.png", "PNG" * 1000)
    _write(r, "work/agents/reports/2026_X.md", "a report nobody names (a test may build its path at run time)\n")
    _write(r, "work/agents/reports/ui/named_shot.png", "PNG")
    _write(r, "tests/reads_shot_test.py", "open('work/agents/reports/ui/named_shot.png')\n")
    _write(r, "README.md", "readme\n")
    _write(r, ".gitignore", "node_modules/\ndata/state/\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "one")
    # untracked install state the copy must link, never copy and never write into
    (r / "node_modules" / "left-pad").mkdir(parents=True)
    (r / "node_modules" / ".bin").mkdir()
    (r / "node_modules" / "@workspace").mkdir()
    os.symlink("../../packages/core", r / "node_modules" / "@workspace" / "core")
    os.symlink("../../packages/web", r / "node_modules" / "@workspace" / "web")
    (r / "packages" / "web" / "node_modules").mkdir()
    (r / "packages" / "core" / "node_modules").mkdir()
    (r / "data" / "state" / "profile_backups").mkdir(parents=True)
    return r


def _make(repo: Path, dest: Path, **kw):
    return clean_copy.make(str(dest), rev=kw.pop("rev", "HEAD"), main=str(repo), allow_ram=True, **kw)


def test_make_is_slim_keeps_referenced_reports_and_links_install(repo, tmp_path):
    dest = tmp_path / "copy"
    info = _make(repo, dest)
    assert (dest / "README.md").read_text() == "readme\n"
    assert (dest / "work/agents/reports/content/ledger.jsonl").exists(), "a report a test reads must be in the copy"
    assert not (dest / "work/agents/reports/ui/big_shot.png").exists(), "screenshots stay out by default"
    assert (dest / "work/agents/reports/ui/named_shot.png").exists(), "a screenshot a test names is in"
    assert (dest / "work/agents/reports/2026_X.md").exists(), "report TEXT is always in (paths built at run time)"
    assert info["reports"] == ["work/agents/reports/ui/named_shot.png"]
    # node_modules: per-entry links into the main repo, @workspace pointing at the COPY's own packages
    nm = dest / "node_modules"
    assert nm.is_dir() and not nm.is_symlink()
    assert os.path.realpath(nm / "left-pad") == os.path.realpath(repo / "node_modules" / "left-pad")
    assert (nm / ".bin").is_symlink()
    assert os.path.realpath(nm / "@workspace" / "core") == os.path.realpath(dest / "packages" / "core")
    assert os.path.realpath(nm / "@workspace" / "web") == os.path.realpath(dest / "packages" / "web")
    for rel in ("packages/web/node_modules", "packages/core/node_modules"):
        assert (dest / rel).is_dir() and not (dest / rel).is_symlink(), rel
    assert not os.path.lexists(dest / "data/state/profile_backups"), "live user data is never linked"
    # the main repo's own links are untouched
    assert os.readlink(repo / "node_modules" / "@workspace" / "core") == "../../packages/core"
    marker = json.loads((dest / clean_copy.MARKER).read_text())
    assert marker["rev"] == _git(repo, "rev-parse", "HEAD") and marker["with_reports"] is False


def _leads_into(copy: Path, target: Path) -> list[str]:
    """Every link in the copy that resolves into ``target``."""
    base = os.path.realpath(target)
    found = []
    for folder, dirs, files in os.walk(copy):
        for name in dirs + files:
            path = os.path.join(folder, name)
            real = os.path.realpath(path)
            if os.path.islink(path) and (real == base or real.startswith(base + os.sep)):
                found.append(os.path.relpath(path, copy))
    return found


def _linked_worktree(repo: Path, dest: Path, monkeypatch) -> None:
    _git(repo, "worktree", "add", "-q", "--detach", str(dest))
    monkeypatch.setenv("FULL_CHECKOUT", "1")
    monkeypatch.setattr(clean_copy, "_record_owner", lambda *_args: "")
    monkeypatch.setattr(clean_copy, "_start_worktree_share", lambda *_args: "no share")






def test_neither_make_nor_link_ever_links_live_user_data(repo, tmp_path, monkeypatch):
    """data/state (LIVE_STATE) holds live user data: no copy and no worktree may reach it through a link."""
    (repo / "data/state/profile_backups/someone").mkdir()
    (repo / "data/state/profile_backups/someone/latest.json").write_text("{}")
    made, linked = tmp_path / "made", tmp_path / "linked"
    _make(repo, made)
    _linked_worktree(repo, linked, monkeypatch)
    clean_copy.link_worktree(str(linked), main=str(repo))
    for copy in (made, linked):
        assert _leads_into(copy, repo / "data" / "state") == [], copy
    assert not any(rel == clean_copy.LIVE_STATE or rel.startswith(clean_copy.LIVE_STATE + "/")
                   for rel in clean_copy.LINKS)


def test_link_drops_an_old_state_link_but_never_follows_a_served_one(repo, tmp_path, monkeypatch):
    rel = "data/state/profile_backups"
    monkeypatch.setattr(clean_copy, "OLD_STATE_LINKS", (rel,))  # what a project lists after it stops linking it
    real = tmp_path / "other_disk" / "backups"
    real.mkdir(parents=True)
    (real / "keep.json").write_text("{}")
    old = tmp_path / "old"
    _linked_worktree(repo, old, monkeypatch)
    (old / "data/state").mkdir(parents=True)
    os.symlink(repo / rel, old / rel)
    out = clean_copy.link_worktree(str(old), main=str(repo))
    assert not os.path.lexists(old / rel), out
    assert (repo / rel).is_dir()
    # a served copy: data/state itself is a link into the work tree, whose own backups are a link to another disk
    (repo / rel).rmdir()
    os.symlink(real, repo / rel)
    served = tmp_path / "served"
    (served / "data").mkdir(parents=True)
    os.symlink(repo / "data/state", served / "data/state")
    clean_copy._link_extra(str(repo), str(served))
    assert os.path.islink(served / "data/state")
    assert os.readlink(repo / rel) == str(real), "the work tree's own link survives"
    assert (real / "keep.json").exists()


def test_rm_never_follows_a_link_into_live_user_data(repo, tmp_path):
    keep = repo / "data/state/profile_backups/keep.json"
    keep.write_text("{}")
    dest = tmp_path / "copy"
    _make(repo, dest)
    (dest / "data").mkdir(exist_ok=True)
    os.symlink(repo / "data/state", dest / "data/state")  # a hand-made link the tool did not create
    clean_copy.remove(str(dest), main=str(repo))
    assert not dest.exists() and keep.read_text() == "{}"
    assert (repo / "node_modules" / "left-pad").is_dir()


def test_a_copy_owns_its_project_links(repo, tmp_path):
    web = repo / "packages/web/node_modules"
    (web / "web-only").mkdir()
    (web / ".vite").mkdir()
    (web / "@workspace").mkdir()
    os.symlink("../../../packages/core", web / "@workspace" / "core")
    os.symlink(web, web / "node_modules")                              # and a hand `ln -s` into the folder itself
    dest = tmp_path / "own"
    _make(repo, dest)
    mine = dest / "packages/web/node_modules"
    assert os.path.realpath(mine / "web-only") == os.path.realpath(web / "web-only")
    assert sorted(os.listdir(mine)) == ["web-only"], "no @workspace, no tool cache, no self link"
    assert os.path.realpath(dest / "node_modules/@workspace/core") == os.path.realpath(dest / "packages/core")


@pytest.mark.parametrize("shape", ["whole-link", "scope-link"])
def test_link_repairs_a_checkout_whose_links_lead_into_the_main_tree(repo, tmp_path, monkeypatch, shape):
    r"""a worktree shared the main root node_modules, and one `npm install` there moved the main links."""
    dest = tmp_path / "lane"
    _linked_worktree(repo, dest, monkeypatch)
    if shape == "whole-link":
        os.symlink(repo / "node_modules", dest / "node_modules")
        os.symlink(repo / "packages/web/node_modules", dest / "packages/web/node_modules")
    else:
        (dest / "node_modules").mkdir()
        os.symlink(repo / "node_modules" / "@workspace", dest / "node_modules" / "@workspace")
    before = os.readlink(repo / "node_modules/@workspace/core")
    out = clean_copy.link_worktree(str(dest), main=str(repo))
    assert out.startswith("repaired"), out
    for rel in ("node_modules", "node_modules/@workspace", "packages/web/node_modules"):
        assert not os.path.islink(dest / rel), rel
    assert os.path.realpath(dest / "node_modules/@workspace/core") == os.path.realpath(dest / "packages/core")
    # what an install in the checkout does now stays in the checkout
    os.unlink(dest / "node_modules/@workspace/core")
    os.symlink(dest / "packages/core", dest / "node_modules/@workspace/core")
    assert os.readlink(repo / "node_modules/@workspace/core") == before
    assert os.path.realpath(repo / "node_modules/@workspace/web") == os.path.realpath(repo / "packages/web")
    assert clean_copy.link_worktree(str(dest), main=str(repo)).startswith("kept existing"), "idempotent"


def test_make_with_reports_takes_everything(repo, tmp_path):
    dest = tmp_path / "full"
    _make(repo, dest, with_reports=True)
    assert (dest / "work/agents/reports/ui/big_shot.png").exists()
    assert (dest / "work/agents/reports/2026_X.md").exists()


def test_make_refuses_an_existing_nonempty_dest(repo, tmp_path):
    dest = tmp_path / "busy"
    dest.mkdir()
    (dest / "x").write_text("keep me")
    with pytest.raises(clean_copy.Refused):
        _make(repo, dest)
    assert (dest / "x").read_text() == "keep me"


@pytest.mark.parametrize("path", ["/tmp/demo_copy", "/dev/shm/demo_copy", "/tmp"])
def test_ram_dest_is_refused_without_allow_ram(path):
    assert clean_copy.ram_backed(path)
    with pytest.raises(clean_copy.Refused, match="RAM"):
        clean_copy.check_dest(path, allow_ram=False)
    clean_copy.check_dest(path, allow_ram=True)  # explicit opt-in passes


def test_disk_dest_is_not_ram(tmp_path):
    home_dest = str(Path(clean_copy.__file__).resolve().parent / "x")
    assert clean_copy.check_dest(home_dest, allow_ram=False) == os.path.abspath(home_dest)


def test_bare_name_resolves_under_the_allocator_root():
    from scratch_allocator import ALLOCATION_ROOT, SUITE
    assert clean_copy.resolve_dest("lane7") == str(SUITE / ALLOCATION_ROOT / "lane7")
    assert clean_copy.resolve_dest("/abs/x") == "/abs/x"


def test_refresh_reextracts_only_the_diff(repo, tmp_path):
    dest = tmp_path / "copy"
    _make(repo, dest)
    readme_inode = (dest / "README.md").stat().st_ino
    (dest / "packages/web/dist").mkdir(parents=True)  # build output survives a refresh
    _write(repo, "packages/core/src/index.ts", "export const v = 2\n")
    _write(repo, "packages/core/src/new.ts", "new\n")
    _write(repo, "work/agents/reports/ui/another.png", "PNG")
    _write(repo, "tests/second_test.py", "open('work/agents/reports/ui/big_shot.png')\n")  # newly referenced shot
    _git(repo, "rm", "-q", "packages/web/src/main.ts")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "two")
    info = clean_copy.refresh(str(dest), rev="HEAD", main=str(repo))
    assert (dest / "packages/core/src/index.ts").read_text() == "export const v = 2\n"
    assert (dest / "packages/core/src/new.ts").exists()
    assert not (dest / "packages/web/src/main.ts").exists()
    assert not (dest / "work/agents/reports/ui/another.png").exists(), "refresh keeps the slim rule"
    assert (dest / "work/agents/reports/ui/big_shot.png").exists(), "a screenshot newly named by a test is added"
    assert (dest / "README.md").stat().st_ino == readme_inode, "unchanged files are not rewritten"
    assert (dest / "packages/web/dist").is_dir()
    assert info["changed"] <= 6
    assert json.loads((dest / clean_copy.MARKER).read_text())["rev"] == _git(repo, "rev-parse", "HEAD")


def test_refresh_restores_a_source_file_that_drifted_in_the_copy(repo, tmp_path):
    dest = tmp_path / "copy"
    _make(repo, dest)
    (dest / "packages/web/src/main.ts").write_text("MUTANT\n")
    _write(repo, "README.md", "changed\n")
    _commit(repo, "two")
    info = clean_copy.refresh(str(dest), rev="HEAD", main=str(repo))
    assert (dest / "packages/web/src/main.ts").read_text().strip() == _git(repo, "show", "HEAD:packages/web/src/main.ts").strip()
    assert info["restored"] == ["packages/web/src/main.ts"]


def _commit(repo: Path, msg: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)


def test_refresh_keeps_a_modified_file_when_the_diff_has_a_non_ascii_path(repo, tmp_path):
    dest = tmp_path / "copy"
    _make(repo, dest)
    _write(repo, "work/ДАЙДЖЕСТ.md", "старое\n")
    _write(repo, "packages/web/src/today/index.tsx", "export const a = 1\n")
    _commit(repo, "two")
    _write(repo, "work/ДАЙДЖЕСТ.md", "новое\n")
    _write(repo, "packages/web/src/today/index.tsx", "export const a = 2\n")
    _commit(repo, "three")
    info = clean_copy.refresh(str(dest), rev="HEAD", main=str(repo))
    assert (dest / "work/ДАЙДЖЕСТ.md").read_text() == "новое\n"
    assert (dest / "packages/web/src/today/index.tsx").read_text() == "export const a = 2\n", (
        "a merely-modified file must survive a refresh whose diff also names a non-ASCII path")
    assert (dest / "packages/web/src/today").is_dir()
    assert info["changed"] == 2 and info["extracted"] == 2


def test_refresh_unlinks_a_non_ascii_path_that_is_gone(repo, tmp_path):
    """The removal side of the same quoting bug: the quoted row unlinked nothing, so the copy kept the file."""
    _write(repo, "work/СЕГОДНЯ.md", "уйдёт\n")
    _commit(repo, "two")
    dest = tmp_path / "copy"
    _make(repo, dest)
    assert (dest / "work/СЕГОДНЯ.md").exists()
    os.unlink(repo / "work/СЕГОДНЯ.md")
    _commit(repo, "three")
    info = clean_copy.refresh(str(dest), rev="HEAD", main=str(repo))
    assert not (dest / "work/СЕГОДНЯ.md").exists(), "a deleted non-ASCII path must leave the copy"
    assert info["removed"] == 1


def test_a_failed_extraction_leaves_every_file_in_the_copy(repo, tmp_path, monkeypatch):
    """Refresh must never delete a path it is about to re-extract before the extract works."""
    dest = tmp_path / "copy"
    _make(repo, dest)
    old_rev = json.loads((dest / clean_copy.MARKER).read_text())["rev"]
    before = (dest / "packages/web/src/today/index.tsx").read_text()
    _write(repo, "packages/web/src/today/index.tsx", "export const a = 2\n")
    _commit(repo, "two")

    def boom(*_a, **_kw):
        raise clean_copy.Refused("simulated archive failure")

    monkeypatch.setattr(clean_copy, "_extract", boom)
    with pytest.raises(clean_copy.Refused, match="simulated"):
        clean_copy.refresh(str(dest), rev="HEAD", main=str(repo))
    assert (dest / "packages/web/src/today/index.tsx").read_text() == before, (
        "a failed extract must leave the old content in place, not delete the file")
    assert json.loads((dest / clean_copy.MARKER).read_text())["rev"] == old_rev, "the marker stays at the old rev"


def test_refresh_and_rm_refuse_a_dir_that_is_not_a_clean_copy(repo, tmp_path):
    other = tmp_path / "not_a_copy"
    other.mkdir()
    (other / "precious").write_text("x")
    with pytest.raises(clean_copy.Refused):
        clean_copy.refresh(str(other), rev="HEAD", main=str(repo))
    with pytest.raises(clean_copy.Refused):
        clean_copy.remove(str(other), main=str(repo))
    assert (other / "precious").exists()
    with pytest.raises(clean_copy.Refused):
        clean_copy.remove(str(repo), main=str(repo))




def test_cli_make_prints_size_and_time(repo, tmp_path, capsys):
    dest = tmp_path / "cli"
    assert clean_copy.main(["make", str(dest), "--main-repo", str(repo), "--allow-ram"]) == 0
    out = capsys.readouterr().out
    assert "MiB" in out and " s" in out and str(dest) in out
    assert clean_copy.main(["make", "/dev/shm/demo_never", "--main-repo", str(repo)]) == 2
    assert not os.path.exists("/dev/shm/demo_never")


# ------------------------------------------------------------------ reap sweep (machine_clean)
def _aged_copy(root: Path, name: str, hours: float, marker: bool = True) -> Path:
    d = root / name
    (d / "sub").mkdir(parents=True)
    if marker:
        (d / clean_copy.MARKER).write_text("{}")
    t = time.time() - hours * 3600
    for p in (d / "sub", *( [d / clean_copy.MARKER] if marker else []), d):
        os.utime(p, (t, t))
    return d








def _mutant(tmp_path: Path, old: str, new: str):
    """Load a copy of the real tool with one line changed: the mutation must turn a case red."""
    src = (Path(__file__).resolve().parents[1] / "clean_copy.py").read_text(encoding="utf-8")
    assert old in src, f"mutation anchor not found: {old!r}"
    path = tmp_path / "clean_copy_mutant.py"
    path.write_text(src.replace(old, new), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("clean_copy_mutant", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_mutant_with_the_quoted_name_status_parse_goes_red(repo, tmp_path):
    """M1: the pre-fix parse (`splitlines` + tab, no `-z`) ⇒ C-quoted names ⇒ the non-ASCII case is red."""
    _write(repo, "work/ДАЙДЖЕСТ.md", "старое\n")
    _write(repo, "packages/web/src/today/index.tsx", "export const a = 1\n")
    _commit(repo, "two")
    dest = tmp_path / "copy"
    _make(repo, dest)
    _write(repo, "work/ДАЙДЖЕСТ.md", "новое\n")
    _write(repo, "packages/web/src/today/index.tsx", "export const a = 2\n")
    _commit(repo, "three")
    mutant = _mutant(tmp_path,
                     '    raw = _git(main, "diff", "--name-status", "--no-renames", "-z", old, new, binary=True)\n'
                     '    parts = raw.split(b"\\0")\n'
                     "    rows = []\n"
                     "    for i in range(0, len(parts) - 1, 2):\n"
                     "        if parts[i]:\n"
                     "            rows.append((os.fsdecode(parts[i]), os.fsdecode(parts[i + 1])))\n"
                     "    return rows\n",
                     '    raw = _git(main, "diff", "--name-status", "--no-renames", old, new)\n'
                     '    return [tuple(ln.split("\\t", 1)) for ln in raw.splitlines() if ln]\n')
    with pytest.raises(mutant.Refused, match="git archive"):
        mutant.refresh(str(dest), rev="HEAD", main=str(repo))
    assert (dest / "packages/web/src/today/index.tsx").read_text() == "export const a = 1\n", (
        "the blind mutant cannot apply the diff ⇒ the non-ASCII case is red")
    assert (dest / "work/ДАЙДЖЕСТ.md").read_text() == "старое\n"


def test_mutant_that_unlinks_changed_paths_before_extract_goes_red(repo, tmp_path, monkeypatch):
    """M2: unlink every changed path before extracting again ⇒ the failed-extract case is red."""
    dest = tmp_path / "copy"
    _make(repo, dest)
    _write(repo, "packages/web/src/today/index.tsx", "export const a = 2\n")
    _commit(repo, "two")
    mutant = _mutant(tmp_path, 'drop = [p for st, p in rows if st.startswith("D")]',
                     'drop = [p for st, p in rows]')

    def boom(*_a, **_kw):
        raise mutant.Refused("simulated archive failure")

    monkeypatch.setattr(mutant, "_extract", boom)
    with pytest.raises(mutant.Refused, match="simulated"):
        mutant.refresh(str(dest), rev="HEAD", main=str(repo))
    assert not (dest / "packages/web/src/today/index.tsx").exists(), "the mutant deletes before it extracts ⇒ case red"


def _can_reflink(where: Path) -> bool:
    import fcntl
    probe = subprocess.run(["stat", "-f", "-c", "%t", str(where)], capture_output=True, text=True)
    if probe.stdout.strip() != "9123683e":
        return False
    a, b = where / "_rl_a", where / "_rl_b"
    a.write_bytes(b"x" * 8192)
    try:
        with open(a, "rb") as fs, open(b, "wb") as fd:
            fcntl.ioctl(fd.fileno(), clean_copy.FICLONE, fs.fileno())
        return True
    except OSError:
        return False


@pytest.fixture()
def media_repo(repo: Path) -> Path:
    _write(repo, "media/a.mp3", "AAA" * 24000)
    _write(repo, "media/sub/b.mp3", "BBB" * 24000)
    _write(repo, "media/catalog.json", "{}\n")
    os.chmod(repo / "media" / "catalog.json", 0o755)
    _git(repo, "add", "--", "media")
    _git(repo, "update-index", "--chmod=+x", "media/catalog.json")
    _git(repo, "commit", "-q", "-m", "media")
    return repo


def _spy_extract(monkeypatch):
    calls: list[list[str]] = []
    real = clean_copy._extract
    monkeypatch.setattr(clean_copy, "_extract", lambda main, sha, dest, spec: (calls.append(list(spec)), real(main, sha, dest, spec))[1])
    return calls


def test_media_link_ok_only_for_the_same_clean_tree(media_repo):
    r = media_repo
    sha = _git(r, "rev-parse", "HEAD")
    assert clean_copy.media_link_ok(str(r), sha) == (True, "")
    first = _git(r, "rev-parse", "HEAD~1")  # the commit before media/ existed
    ok, why = clean_copy.media_link_ok(str(r), first)
    assert not ok and "no media" in why
    _write(r, "media/a.mp3", "edited in the work tree")
    ok, why = clean_copy.media_link_ok(str(r), sha)
    assert not ok and "local changes" in why
    _git(r, "checkout", "--", "media/a.mp3")
    _write(r, "media/new_untracked.mp3", "u")
    ok, why = clean_copy.media_link_ok(str(r), sha)
    assert not ok and "local changes" in why, "an untracked file in media/ also blocks the link"
    os.unlink(r / "media" / "new_untracked.mp3")
    _write(r, "media/a.mp3", "changed and committed")
    _git(r, "commit", "-q", "-am", "media 2")
    ok, why = clean_copy.media_link_ok(str(r), sha)  # an OLDER rev: its media tree is not the main HEAD's
    assert not ok and "differs" in why


def test_cli_make_reflinks_media_and_never_links_through_the_main_repo(media_repo, tmp_path, monkeypatch, capsys):
    if not _can_reflink(tmp_path):
        pytest.skip("this filesystem cannot reflink")
    calls = _spy_extract(monkeypatch)
    dest = tmp_path / "copy"
    assert clean_copy.main(["make", str(dest), "--main-repo", str(media_repo), "--allow-ram"]) == 0
    assert "reflinked" in capsys.readouterr().out
    assert any(":(exclude)media" in spec for spec in calls), "media/ is left out of the git archive"
    assert not any(spec == ["media"] for spec in calls), "and not extracted a second time"
    assert (dest / "media").is_dir() and not (dest / "media").is_symlink()
    for rel in ("media/a.mp3", "media/sub/b.mp3", "media/catalog.json"):
        assert (dest / rel).read_bytes() == (media_repo / rel).read_bytes() and not (dest / rel).is_symlink()
        assert os.stat(dest / rel).st_ino != os.stat(media_repo / rel).st_ino, "a reflink, not a hardlink"
    assert os.access(dest / "media/catalog.json", os.X_OK) and not os.access(dest / "media/a.mp3", os.X_OK)
    marker = json.loads((dest / clean_copy.MARKER).read_text())
    assert marker["media"] == "reflink" and "media_why" not in marker
    before = (media_repo / "media/a.mp3").read_bytes()
    with open(dest / "media/a.mp3", "ab") as fh:  # a lane that edits a clip in place ...
        fh.write(b"EDIT")
    assert (media_repo / "media/a.mp3").read_bytes() == before, "... never reaches the main repo (copy-on-write)"
    assert _git(media_repo, "status", "--short", "--", "media") == ""




def test_dirty_or_different_media_falls_back_to_the_committed_bytes(media_repo, tmp_path):
    _write(media_repo, "media/a.mp3", "work tree edit that git does not have")
    dest = tmp_path / "copy"
    info = _make(media_repo, dest, copy_media=False)
    assert info["media"] == "copy" and "local changes" in info["media_why"]
    assert (dest / "media/a.mp3").read_bytes() == b"AAA" * 24000, "the committed blob, never the dirty work tree file"
    assert not (dest / "media").is_symlink()


def test_a_filesystem_without_reflink_falls_back_to_a_complete_copy(media_repo, tmp_path, monkeypatch):
    import errno
    import fcntl

    def no_clone(*_a, **_kw):
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")

    monkeypatch.setattr(fcntl, "ioctl", no_clone)
    dest = tmp_path / "copy"
    info = _make(media_repo, dest, copy_media=False)
    assert info["media"] == "copy" and "cannot reflink" in info["media_why"]
    for rel in ("media/a.mp3", "media/sub/b.mp3", "media/catalog.json"):
        assert (dest / rel).read_bytes() == (media_repo / rel).read_bytes()
    assert sorted(p.name for p in (dest / "media").iterdir()) == ["a.mp3", "catalog.json", "sub"]


def test_refresh_to_a_rev_with_other_media_updates_it_from_git(media_repo, tmp_path):
    if not _can_reflink(tmp_path):
        pytest.skip("this filesystem cannot reflink")
    dest = tmp_path / "copy"
    assert _make(media_repo, dest, copy_media=False)["media"] == "reflink"
    _write(media_repo, "media/a.mp3", "NEW" * 100)
    _git(media_repo, "commit", "-q", "-am", "media 2")
    clean_copy.refresh(str(dest), rev="HEAD", main=str(media_repo))
    assert (dest / "media/a.mp3").read_bytes() == b"NEW" * 100, "the changed clip comes from git"
    assert (dest / "media/sub/b.mp3").read_bytes() == b"BBB" * 24000, "the untouched clip stays"
    marker = json.loads((dest / clean_copy.MARKER).read_text())
    assert marker["media"] == "reflink" and marker["media_refreshed_from_git"] == 1
    assert not (dest / "media").is_symlink()
    assert clean_copy.remove(str(dest), main=str(media_repo)) > 0
    assert (media_repo / "media/a.mp3").read_bytes() == b"NEW" * 100 and (media_repo / "media/sub/b.mp3").exists()


def test_mutant_without_the_tree_id_check_links_a_different_media_tree(media_repo, tmp_path):
    """M3: drop `want != head` ⇒ an OLDER rev's copy is filled from the newer work tree ⇒ the check is red."""
    sha1 = _git(media_repo, "rev-parse", "HEAD")
    _write(media_repo, "media/a.mp3", "second version")
    _git(media_repo, "commit", "-q", "-am", "media 2")
    assert clean_copy.media_link_ok(str(media_repo), sha1)[0] is False
    mutant = _mutant(tmp_path, "if want != head:", "if False:")
    assert mutant.media_link_ok(str(media_repo), sha1)[0] is True, "the mutant would link the wrong media: case red"


def test_mutant_without_the_status_check_links_dirty_media(media_repo, tmp_path):
    """M4: drop the `git status -- media` test ⇒ a dirty work tree file would be linked ⇒ red."""
    sha = _git(media_repo, "rev-parse", "HEAD")
    _write(media_repo, "media/a.mp3", "dirty")
    mutant = _mutant(tmp_path, 'if _git(main, "status", "--short", "--", MEDIA_DIR).strip():', "if False:")
    assert clean_copy.media_link_ok(str(media_repo), sha)[0] is False
    assert mutant.media_link_ok(str(media_repo), sha)[0] is True


def test_mutant_that_keeps_media_in_the_git_archive_goes_red(media_repo, tmp_path, monkeypatch):
    """M5: no `:(exclude)media` ⇒ git still copies media/ (the point of the change is lost) ⇒ red."""
    mutant = _mutant(tmp_path, 'skip = [f":(exclude){MEDIA_DIR}"] if link else []', "skip = []")
    calls: list[list[str]] = []
    real = mutant._extract
    monkeypatch.setattr(mutant, "_extract", lambda main, sha, dest, spec: (calls.append(list(spec)), real(main, sha, dest, spec))[1])
    mutant.make(str(tmp_path / "copy"), main=str(media_repo), allow_ram=True, copy_media=False)
    assert not any(":(exclude)media" in s for s in calls), "the mutant extracts media/ from git: the exclude check is red"


def test_mutant_that_flips_the_function_default_changes_the_served_copy(media_repo, tmp_path):
    """M6: `copy_media` default False ⇒ the served copy / release_walk would silently get reflinked media ⇒ red."""
    mutant = _mutant(tmp_path, "         copy_media: bool = True, reap_settled: bool = False, paths:",
                     "         copy_media: bool = False, reap_settled: bool = False, paths:")
    if _can_reflink(tmp_path):
        assert mutant.make(str(tmp_path / "m"), main=str(media_repo), allow_ram=True)["media"] == "reflink", "mutant differs from the API default"
    assert clean_copy.make(str(tmp_path / "real"), main=str(media_repo), allow_ram=True)["media"] == "copy"


@pytest.fixture()
def share_tree(repo: Path, tmp_path: Path):
    rels = ("media/large.mp3", "fixtures/large.json", "media/changed.bin", "data/dirty.bin", "media/small.bin")
    _write(repo, ".gitignore", "node_modules\ndata/state/\n")
    for i, rel in enumerate(rels):
        size = 65535 if rel.endswith("small.bin") else 65536
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes((i,)) + os.urandom(size - 1))
    _git(repo, "add", "--", ".gitignore", *rels)
    _git(repo, "commit", "-qm", "large tracked files")
    rev = _git(repo, "rev-parse", "HEAD")
    dest = tmp_path / "wt"
    _git(repo, "worktree", "add", "--detach", str(dest), rev)
    with (repo / rels[2]).open("r+b") as f:
        f.write(b"x")
    _git(repo, "commit", "-qm", "different file in main", "--", rels[2])
    return repo, dest, rev, rels


def _exclusive(path: Path) -> int:
    output = subprocess.check_output(["btrfs", "filesystem", "du", "-s", "--raw", str(path)], text=True)
    return int(output.splitlines()[1].split()[1])


def _can_measure_sharing(where: Path) -> bool:
    return bool(shutil.which("btrfs")) and _can_reflink(where)


def test_link_returns_before_a_slow_share(share_tree, monkeypatch, capsys):
    main, dest, _rev, _rels = share_tree
    monkeypatch.setenv("FULL_CHECKOUT", "1")

    def slow_share(*args, **kwargs):
        time.sleep(2)
        return "shared"

    monkeypatch.setattr(clean_copy, "_share_existing", slow_share)
    monkeypatch.setattr(clean_copy, "_record_owner", lambda *_args: "")
    monkeypatch.setattr(clean_copy, "_btrfs_fsid", lambda _path: b"same filesystem")
    launches = []
    monkeypatch.setattr(subprocess, "Popen", _observe_share_launches(launches, fake=True))
    started = time.monotonic()
    assert clean_copy.main(["link", str(dest), "--main-repo", str(main)]) == 0
    assert time.monotonic() - started < 1, "link waited for the slow share"
    assert "node_modules links" in capsys.readouterr().out
    assert len(launches) == 1


def _observe_share_launches(launches, *, fake=False):
    popen = subprocess.Popen

    def observe(command, *args, **kwargs):
        if command[0] != "ionice":
            return popen(command, *args, **kwargs)
        child = None if fake else popen(command, *args, **kwargs)
        launches.append(child)
        return child

    return observe


def _link_with_share_now(tool, main, dest, monkeypatch):
    # Keep the byte and extent checks deterministic. The separate process test exercises dispatch and locking.
    def share_now(source, target):
        return tool._share_existing(source, tool._rev(target, "HEAD"), target)

    with monkeypatch.context() as m:
        m.setattr(tool, "_start_worktree_share", share_now)
        assert tool.main(["link", str(dest), "--main-repo", str(main)]) == 0


def _wait_for_file(path: Path) -> None:
    deadline = time.monotonic() + 15
    while not path.exists():
        assert time.monotonic() < deadline, f"background worker did not create {path.name}"
        time.sleep(0.05)


def test_link_detaches_an_idle_worker_and_skips_a_removed_worktree(share_tree, tmp_path, monkeypatch, capsys):
    main, dest, rev, (audio, *_rest) = share_tree
    if not _can_measure_sharing(tmp_path) or not shutil.which("ionice"):
        pytest.skip("requires btrfs sharing and ionice")
    other = tmp_path / "other"
    _git(main, "worktree", "add", "--detach", str(other), rev)
    monkeypatch.setenv("FULL_CHECKOUT", "1")
    monkeypatch.setattr(clean_copy, "_record_owner", lambda *_args: "")
    driver = tmp_path / "observed_share.py"
    driver.write_text(f"""
import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path
sys.path.insert(0, {str(Path(clean_copy.__file__).parent)!r})
import clean_copy
root = Path({str(tmp_path)!r})
clean_copy.SHARE_LOCK = str(root / "share.lock")
share = clean_copy._share_existing
flock = fcntl.flock
def observed_flock(fd, operation):
    try:
        return flock(fd, operation)
    except BlockingIOError:
        (root / (Path(sys.argv[4]).name + ".waiting")).touch()
        raise
fcntl.flock = observed_flock
def observed(main, sha, dest, **kwargs):
    identity = [str(os.getpid()), str(os.getsid(0)), str(os.getpriority(os.PRIO_PROCESS, 0))]
    identity.append(subprocess.check_output(["ionice", "-p", str(os.getpid())], text=True).strip())
    receipt = root / (Path(dest).name + ".entered")
    pending = receipt.with_suffix(".pending")
    pending.write_text(" ".join(identity))
    pending.rename(receipt)
    deadline = time.monotonic() + 20
    while not (root / "release").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    return share(main, sha, dest, **kwargs)
clean_copy._share_existing = observed
sys.exit(clean_copy.main())
""", encoding="utf-8")
    monkeypatch.setattr(clean_copy, "__file__", str(driver))
    children = []
    monkeypatch.setattr(subprocess, "Popen", _observe_share_launches(children))
    try:
        started = time.monotonic()
        assert clean_copy.main(["link", str(dest), "--main-repo", str(main)]) == 0
        assert time.monotonic() - started < 10
        assert "sharing scheduled in background" in capsys.readouterr().out
        _wait_for_file(tmp_path / "wt.entered")
        pid = str(children[0].pid)
        assert (tmp_path / "wt.entered").read_text().split() == [pid, pid, "19", "idle"]

        assert clean_copy.main(["link", str(other), "--main-repo", str(main)]) == 0
        _wait_for_file(tmp_path / "other.waiting")
        assert children[1].poll() is None
        assert not (tmp_path / "other.entered").exists()
        _git(main, "worktree", "remove", str(other))
        assert children[1].wait(timeout=10) == 0
        assert not (tmp_path / "other.entered").exists()
        assert children[0].poll() is None

        (tmp_path / "release").touch()
        assert children[0].wait(timeout=15) == 0
        assert _exclusive(dest / audio) == 0
    finally:
        (tmp_path / "release").touch()
        for child in children:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=10)


def test_share_preserves_in_place_edit_after_opening_the_target(share_tree, monkeypatch, tmp_path):
    main, dest, rev, (audio, lesson, *_rest) = share_tree
    if not _can_measure_sharing(tmp_path):
        pytest.skip("requires btrfs sharing")
    audio_path = dest / audio
    original = audio_path.read_bytes()
    inode = audio_path.stat().st_ino
    fs = dest.stat()
    monkeypatch.setattr(clean_copy, "SHARE_LOCK", str(tmp_path / "share.lock"))
    dedupe = clean_copy._dedupe
    edited = False

    def write_during_share(snapshot, target, size):
        nonlocal edited
        if os.fstat(target).st_ino == inode:
            with audio_path.open("r+b", buffering=0) as editor:
                editor.write(b"y")
            edited = True
        return dedupe(snapshot, target, size)

    monkeypatch.setattr(clean_copy, "_dedupe", write_during_share)
    clean_copy._share_worktree(str(main), rev, str(dest), (fs.st_dev, fs.st_ino))
    assert edited
    assert audio_path.stat().st_ino == inode
    assert audio_path.read_bytes() == b"y" + original[1:]
    assert (main / audio).read_bytes() == original
    assert _exclusive(dest / lesson) == 0


def test_share_stops_scanning_after_active_worktree_is_removed(share_tree, monkeypatch, tmp_path):
    main, dest, rev, _rels = share_tree
    if not _can_reflink(tmp_path):
        pytest.skip("requires btrfs sharing")
    fs = dest.stat()
    monkeypatch.setattr(clean_copy, "SHARE_LOCK", str(tmp_path / "share.lock"))
    open_regular = clean_copy._open_regular
    dedupe = clean_copy._dedupe
    opened = []

    def observe_open(path, flags, size):
        opened.append(path)
        return open_regular(path, flags, size)

    def remove_after_first_share(snapshot, target, size):
        assert dedupe(snapshot, target, size)
        _git(main, "worktree", "remove", str(dest))
        return True

    monkeypatch.setattr(clean_copy, "_open_regular", observe_open)
    monkeypatch.setattr(clean_copy, "_dedupe", remove_after_first_share)
    clean_copy._share_worktree(str(main), rev, str(dest), (fs.st_dev, fs.st_ino))
    assert not dest.exists()
    assert len(opened) == 2  # one source and one destination


def test_link_shares_large_revision_files_and_keeps_writes_isolated(share_tree, monkeypatch, capsys):
    main, dest, _rev, (audio, lesson, changed, dirty, small) = share_tree
    if not _can_measure_sharing(main.parent):
        pytest.skip("requires btrfs reflinks and btrfs-progs")
    monkeypatch.setenv("FULL_CHECKOUT", "1")
    subprocess.run(["sync", "-f", str(dest)], check=True)
    assert _exclusive(dest / audio) > 0
    before = {rel: (dest / rel).read_bytes() for rel in (audio, lesson, changed, dirty, small)}
    _link_with_share_now(clean_copy, main, dest, monkeypatch)
    assert "shared 3" in capsys.readouterr().out
    assert _git(dest, "status", "--porcelain") == ""
    for rel in before:
        assert (dest / rel).read_bytes() == before[rel]
        assert not os.path.samefile(main / rel, dest / rel)
        assert not (dest / rel).is_symlink()
    assert all(_exclusive(dest / rel) == 0 for rel in (audio, lesson, dirty))
    assert all(_exclusive(dest / rel) > 0 for rel in (changed, small))
    with (dest / audio).open("r+b") as f:
        f.write(b"y")
    with (main / lesson).open("r+b") as f:
        f.write(b"z")
    assert (main / audio).read_bytes() == before[audio]
    assert (dest / lesson).read_bytes() == before[lesson]


def test_make_shares_matching_large_files_from_an_older_revision(share_tree, tmp_path, capsys):
    main, worktree, rev, (audio, lesson, changed, _dirty, small) = share_tree
    if not _can_measure_sharing(tmp_path):
        pytest.skip("requires btrfs reflinks and btrfs-progs")
    dest = tmp_path / "copy"
    assert clean_copy.main(["make", str(dest), "--main-repo", str(main), "--rev", rev, "--allow-ram"]) == 0
    assert "shared" in capsys.readouterr().out
    subprocess.run(["sync", "-f", str(dest)], check=True)
    for rel in (audio, lesson, changed, small):
        assert (dest / rel).read_bytes() == (worktree / rel).read_bytes()
        assert not os.path.samefile(main / rel, dest / rel)
    assert all(_exclusive(dest / rel) == 0 for rel in (audio, lesson))
    assert all(_exclusive(dest / rel) > 0 for rel in (changed, small))


def test_mutant_that_raises_the_64_kib_cutoff_misses_an_eligible_file(share_tree, tmp_path):
    main, dest, revision, (audio, _lesson, _changed, _dirty, small) = share_tree
    if not _can_measure_sharing(tmp_path):
        pytest.skip("requires btrfs reflinks and btrfs-progs")
    subprocess.run(["sync", "-f", str(dest)], check=True)
    assert _exclusive(dest / audio) > 0
    mutant = _mutant(tmp_path, "SHARE_MIN_BYTES = 64 * 1024", "SHARE_MIN_BYTES = 128 * 1024")
    mutant._share_existing(str(main), revision, str(dest))
    assert _exclusive(dest / audio) > 0
    clean_copy._share_existing(str(main), revision, str(dest))
    assert _exclusive(dest / audio) == 0
    assert _exclusive(dest / small) > 0


def _link_with_dedupe_failure(tool, share_tree, monkeypatch, capsys):
    import errno
    import fcntl

    main, dest, _rev, (audio, *_rest) = share_tree
    monkeypatch.setenv("FULL_CHECKOUT", "1")
    original = (dest / audio).read_bytes()
    with monkeypatch.context() as m:
        real = fcntl.ioctl
        dedupe_calls = 0

        def unavailable(fd, op, arg):
            nonlocal dedupe_calls
            if op == tool.FIDEDUPERANGE:
                dedupe_calls += 1
                if dedupe_calls > 1:
                    raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real(fd, op, arg)

        m.setattr(fcntl, "ioctl", unavailable)
        _link_with_share_now(tool, main, dest, monkeypatch)
    out = capsys.readouterr().out
    assert len(out.splitlines()) == 1 and "kept existing bytes" in out
    assert (dest / audio).read_bytes() == original
    assert _git(dest, "status", "--porcelain") == ""


def test_link_leaves_existing_bytes_on_share_failure_and_can_retry(share_tree, monkeypatch, capsys):
    _link_with_dedupe_failure(clean_copy, share_tree, monkeypatch, capsys)
    main, dest, _rev, (audio, *_rest) = share_tree
    if _can_measure_sharing(main.parent):
        _link_with_share_now(clean_copy, main, dest, monkeypatch)
        assert "shared 3" in capsys.readouterr().out
        assert _exclusive(dest / audio) == 0


def _link_with_matching_edits(tool, share_tree, monkeypatch, capsys):
    main, dest, _rev, (_audio, _lesson, _changed, dirty, _small) = share_tree
    for root in (main, dest):
        _git(root, "update-index", "--assume-unchanged", "--", dirty)
        with (root / dirty).open("r+b") as f:
            f.write(b"x")  # both checkouts match each other and Git status hides both edits
    monkeypatch.setenv("FULL_CHECKOUT", "1")
    subprocess.run(["sync", "-f", str(dest)], check=True)
    assert _git(dest, "status", "--porcelain") == ""
    _link_with_share_now(tool, main, dest, monkeypatch)
    capsys.readouterr()
    assert (main / dirty).read_bytes() == (dest / dirty).read_bytes()
    assert _exclusive(dest / dirty) > 0, "matching working bytes are not the requested Git blob"


def test_link_requires_git_blob_even_when_both_working_files_match(share_tree, monkeypatch, capsys):
    if not _can_measure_sharing(share_tree[0].parent):
        pytest.skip("requires btrfs reflinks and btrfs-progs")
    _link_with_matching_edits(clean_copy, share_tree, monkeypatch, capsys)


def test_link_does_not_share_a_matching_prefix_of_a_changed_file(share_tree, monkeypatch):
    main, dest, _rev, (audio, *_rest) = share_tree
    if not _can_measure_sharing(main.parent):
        pytest.skip("requires btrfs reflinks and btrfs-progs")
    monkeypatch.setenv("FULL_CHECKOUT", "1")
    monkeypatch.setattr(clean_copy, "DEDUPE_CHUNK_BYTES", 32768)
    with (dest / audio).open("r+b") as f:
        f.seek(-1, os.SEEK_END)
        final = f.read(1)
        f.seek(-1, os.SEEK_END)
        f.write(bytes((final[0] ^ 1,)))
        os.fsync(f.fileno())
    before = _exclusive(dest / audio)
    assert before > 0
    _link_with_share_now(clean_copy, main, dest, monkeypatch)
    assert _exclusive(dest / audio) == before


def test_mutant_without_blob_check_shares_matching_edits(share_tree, tmp_path, monkeypatch, capsys):
    if not _can_measure_sharing(tmp_path):
        pytest.skip("requires btrfs reflinks and btrfs-progs")
    mutant = _mutant(tmp_path, "return digest.hexdigest().encode() == oid", "return True")
    with pytest.raises(AssertionError, match="matching working bytes are not the requested Git blob"):
        _link_with_matching_edits(mutant, share_tree, monkeypatch, capsys)


def test_mutant_that_makes_dedupe_failure_fatal_breaks_link(share_tree, tmp_path, monkeypatch, capsys):
    if not _can_reflink(tmp_path):
        pytest.skip("this filesystem cannot reflink")
    mutant = _mutant(tmp_path, "except OSError:\n                    failed += 1",
                     "except OSError as exc:\n                    raise RuntimeError('sharing required') from exc")
    with pytest.raises(RuntimeError, match="sharing required"):
        _link_with_dedupe_failure(mutant, share_tree, monkeypatch, capsys)


def test_link_and_make_fall_back_on_another_filesystem(share_tree, monkeypatch, capsys):
    main, fixture_wt, rev, rels = share_tree
    shm = Path("/dev/shm")
    if not shm.is_dir() or shm.stat().st_dev == main.stat().st_dev:
        pytest.skip("a second filesystem is required")
    monkeypatch.setenv("FULL_CHECKOUT", "1")
    launches = []
    monkeypatch.setattr(subprocess, "Popen", _observe_share_launches(launches, fake=True))
    with tempfile.TemporaryDirectory(dir=shm) as temp:
        worktree, copy = Path(temp) / "wt", Path(temp) / "copy"
        _git(main, "worktree", "add", "--detach", str(worktree), rev)
        assert clean_copy.main(["link", str(worktree), "--main-repo", str(main)]) == 0
        assert _git(worktree, "status", "--porcelain") == ""
        assert clean_copy.main(["make", str(copy), "--main-repo", str(main), "--rev", rev, "--allow-ram"]) == 0
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 2 and all("sharing unavailable" in line for line in lines)
        assert not launches
        for dst in (worktree, copy):
            for rel in rels:
                assert (dst / rel).read_bytes() == (fixture_wt / rel).read_bytes()


# -------------------------------------------------
def test_a_destination_inside_a_git_work_tree_is_refused_before_anything_is_written(repo, monkeypatch):
    """`suite-row-copy/rows-<rev>` is a NAME WITH A SEPARATOR, so `resolve_dest` left it
    relative to the caller's cwd — inside the shared checkout: a whole copy's worth of untracked paths in `git status`."""
    monkeypatch.chdir(repo)
    with pytest.raises(clean_copy.Refused, match="git work tree"):
        clean_copy.resolve_dest("suite-row-copy/rows-abc")
    assert not (repo / "suite-row-copy").exists(), "the refusal comes before the first mkdir"
    with pytest.raises(clean_copy.Refused, match="git work tree"):
        clean_copy.resolve_dest(str(repo / "rows" / "abc"))
    with pytest.raises(clean_copy.Refused, match="git work tree"):
        _make(repo, repo / "copy")
    assert not (repo / "copy").exists()


def test_a_bare_name_still_reaches_the_allocator_root_and_a_path_outside_a_tree_still_passes(repo, tmp_path,
                                                                                            monkeypatch):
    from scratch_allocator import ALLOCATION_ROOT, SUITE
    monkeypatch.chdir(repo)
    assert clean_copy.resolve_dest("lane7") == str(SUITE / ALLOCATION_ROOT / "lane7")
    outside = tmp_path / "elsewhere" / "lane"
    assert clean_copy.resolve_dest(str(outside)) == str(outside)
    assert clean_copy.resolve_dest("../elsewhere/lane") == "../elsewhere/lane", "a relative path out of the tree"


def test_a_stray_copy_already_inside_a_tree_is_still_reachable(repo):
    """The refusal is against WRITING a new copy into a work tree; a stray copy a lane already made there must stay
    reachable by `rm`/`release`, which resolve their target through the same funnel (marker = it is a copy)."""
    stray = repo / "suite-row-copy" / "rows-x"
    stray.mkdir(parents=True)
    (stray / clean_copy.MARKER).write_text(json.dumps({"main": str(repo), "rev": _git(repo, "rev-parse", "HEAD")}))
    assert clean_copy.resolve_dest(str(stray)) == str(stray)


@pytest.fixture()
def alloc(repo, tmp_path, monkeypatch):
    """A copy budget of its own: `release` runs against `allocator.managed`, never the real suite."""
    import scratch_allocator
    temp = tmp_path / "system-tmp"
    temp.mkdir()
    allocator = scratch_allocator.Allocator(repo, tmp_path / "suite", (temp,), 2 ** 26)
    (repo / ".runtime").mkdir(exist_ok=True)
    monkeypatch.setattr(clean_copy, "_allocator", lambda main: allocator)
    monkeypatch.setattr(clean_copy, "_worker_identity", lambda _a: ("local_1", ""))
    monkeypatch.setattr(disk_guard, "_pushed", lambda *_: True)
    return allocator


def _idle(path: Path, seconds: float = None) -> None:
    """`make` writes the marker last: its mtime is when the copy stopped being written."""
    idle = getattr(clean_copy, "RELEASE_IDLE_SECONDS", 3600)   # 3600 is the fix's own line: red at HEAD is the refusal
    seconds = idle + 60 if seconds is None else seconds
    old = time.time() - seconds
    os.utime(path / clean_copy.MARKER, (old, old))


def _marker_only_copy(repo: Path, allocator) -> Path:
    """What `make(dest, worker=False)` leaves under the managed root: the tool's own marker, no allocation record,
    no `.git` — the two copies that `release` answered «no verified allocation»."""
    path = allocator.managed / "rows-abc1234"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.mkdir()
    for rel in _git(repo, "ls-files").splitlines():
        (path / rel).parent.mkdir(parents=True, exist_ok=True)
        (path / rel).write_bytes((repo / rel).read_bytes())
    (path / clean_copy.MARKER).write_text(json.dumps({"main": str(repo), "rev": _git(repo, "rev-parse", "HEAD")}))
    _idle(path)
    return path


def test_release_accepts_a_marker_only_copy_under_the_allocator_root(alloc, repo):
    path = _marker_only_copy(repo, alloc)
    row = clean_copy.release(str(path), main=str(repo), apply=False)
    assert row["would"], row
    assert row["task"] == "local_1" and path.is_dir()
    assert not (path / ".runtime" / "worker-allocation.json").exists(), "a dry run writes nothing, not even a record"


def test_release_removes_that_copy_when_applied(alloc, repo):
    path = _marker_only_copy(repo, alloc)
    row = clean_copy.release(str(path), main=str(repo), apply=True)
    assert row["removed"], row
    assert not path.exists()


def test_release_refuses_a_marker_copy_written_a_moment_ago(alloc, repo):
    """No allocation record means no process to ask, so the one hour of quiet stands for the missing owner."""
    path = _marker_only_copy(repo, alloc)
    _idle(path, seconds=5)
    with pytest.raises(clean_copy.Refused, match="idle"):
        clean_copy.release(str(path), main=str(repo), apply=False)
    assert path.is_dir()


def test_release_still_refuses_a_plain_folder_and_a_nested_copy(alloc, repo, tmp_path):
    plain = alloc.managed / "plain"
    plain.mkdir(parents=True)
    with pytest.raises(clean_copy.Refused, match="no verified allocation"):
        clean_copy.release(str(plain), main=str(repo), apply=False)
    deep = alloc.managed / "made" / "deeper"
    deep.mkdir(parents=True)
    (deep / clean_copy.MARKER).write_text(json.dumps({"main": str(repo), "rev": _git(repo, "rev-parse", "HEAD")}))
    _idle(deep)
    with pytest.raises(clean_copy.Refused, match="no verified allocation"):
        clean_copy.release(str(deep), main=str(repo), apply=False)
    stranger = alloc.managed / "stranger"
    stranger.mkdir(parents=True)
    (stranger / clean_copy.MARKER).write_text(json.dumps({"main": str(tmp_path / "no-such-project"), "rev": "0" * 40}))
    _idle(stranger)
    with pytest.raises(clean_copy.Refused, match="no verified allocation"):
        clean_copy.release(str(stranger), main=str(repo), apply=False)
    for path in (plain, deep, stranger):
        assert path.is_dir()
