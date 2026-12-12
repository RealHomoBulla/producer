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
