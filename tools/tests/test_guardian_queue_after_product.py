import os
import subprocess
from pathlib import Path

import guardian


def test_after_product_missing_holds_dependant(tmp_path: Path):
    items = [{"id": "w", "product": "reports/w.md"}, {"id": "c", "after": "w"}]
    state = {"w": {"status": "closed"}}
    reason = guardian._queue_block_reason(items[1], items, state, tmp_path)
    assert reason == "waiting on w: its product reports/w.md is missing"
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "w.md").write_text("done", encoding="utf-8")
    assert guardian._queue_block_reason(items[1], items, state, tmp_path) == ""


def test_without_root_keeps_old_behaviour(tmp_path: Path):
    items = [{"id": "w", "product": "reports/w.md"}, {"id": "c", "after": "w"}]
    assert guardian._queue_block_reason(items[1], items, {"w": {"status": "closed"}}) == ""
    assert guardian._queue_block_reason(items[1], items, {"w": {"status": "launched"}}) == "waiting on w"


def test_predecessor_without_product_is_not_held(tmp_path: Path):
    items = [{"id": "w"}, {"id": "c", "after": "w"}]
    assert guardian._queue_block_reason(items[1], items, {"w": {"status": "closed"}}, tmp_path) == ""


def test_product_committed_on_a_worker_branch_releases_the_dependant(tmp_path: Path):
    """the accounts chain waited all night for a report that stood on its worker's own branch."""
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       check=True, capture_output=True, env=env)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    git("init", "-q", "-b", "master")
    git("commit", "-q", "--allow-empty", "-m", "base")
    git("checkout", "-q", "-b", "lane")
    (tmp_path / "w.md").write_text("done", encoding="utf-8")
    items = [{"id": "w", "product": "w.md"}, {"id": "c", "after": "w"}]
    state = {"w": {"status": "closed"}}
    (tmp_path / "w.md").rename(tmp_path / "draft.md")      # written, never committed as the product
    assert guardian._queue_block_reason(items[1], items, state, tmp_path).endswith("w.md is missing")
    (tmp_path / "draft.md").rename(tmp_path / "w.md")
    git("add", "w.md")
    git("commit", "-q", "-m", "product")
    git("checkout", "-q", "master")
    assert not (tmp_path / "w.md").exists()
    assert guardian._queue_block_reason(items[1], items, state, tmp_path).endswith("w.md is missing")  # trusted 300 s
    guardian._BRANCH_PRODUCTS.clear()
    assert guardian._queue_block_reason(items[1], items, state, tmp_path) == ""
    assert guardian._queue_block_reason(items[1], items, {"w": {"status": "launched"}}, tmp_path) == "waiting on w"
