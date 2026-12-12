import day_batch

ROWS = [{'id': 'DB-1-01-A', 'seat': 'deepseek', 'brief': 'b/a.md', 'product': 'p/a.md'},
        {'id': 'DB-1-02-B', 'seat': 'sonnet', 'brief': 'b/b.md', 'product': 'p/b.md'}]


def test_release_takes_build_seats_only(monkeypatch):
    monkeypatch.setattr(day_batch, "BUILD_SEATS", ("deepseek", "spare"))
    result = day_batch.plan_release(ROWS, set(), {"deepseek": 1}) if hasattr(day_batch, "plan_release") else None
    assert day_batch.is_build_seat("deepseek") and not day_batch.is_build_seat("sonnet")
    assert day_batch.first_live_seat({"deepseek": 0, "spare": 2}) == "spare"
    assert day_batch.first_live_seat({"deepseek": 0}) == ""


def test_plan_release_refuses_other_seats_and_reseats_a_switched_off_one(monkeypatch):
    monkeypatch.setattr(day_batch, "BUILD_SEATS", ("deepseek", "spare"))
    take, refused = day_batch.plan_release(ROWS, set(), {"deepseek": 0, "spare": 1})
    assert [r["seat"] for r in take] == ["spare"] and len(refused) == 1
