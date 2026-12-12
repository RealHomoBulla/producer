"""A Run's coordinator is authoritative for queued task creation."""
import guardian
from test_guardian import workdir
from test_guardian_autonomy_queue import queue_fixture, write_rows


def drift_fixture(workdir, monkeypatch, *, failures=0):
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    g.state["binding"] = {"handle": "term_old"}
    calls = []
    def orca(*args, **kw):
        calls.append(args)
        if args[:2] == ("orchestration", "run-show"):
            if "--full" in args:
                return {"result": {"run": {"id": "fixture-run", "coordinator_handle": "term_new"}}}
            return {"result": {"runId": "fixture-run", "objective": "fixture"}}
        if args[:2] == ("orchestration", "task-list"):
            return {"result": {"tasks": []}}
        if args[:2] == ("orchestration", "task-create"):
            title = args[args.index("--task-title") + 1]
            tasks.append(title)
            if len(tasks) <= failures:
                return {"ok": False, "error": "temporary failure"}
            return {"result": {"task": {"id": "task-fixture"}}}
        return {"result": {}}
    g.orca = orca
    write_rows(g, [{"id": "one", "seat": "sol", "title": "one"}])
    return g, tasks, calls


def test_run_coordinator_wins_and_drift_is_one_incident(workdir, monkeypatch):
    g, tasks, calls = drift_fixture(workdir, monkeypatch)
    g._maintenance_step([], 100)
    create = next(c for c in calls if c[:2] == ("orchestration", "task-create"))
    assert create[create.index("--from") + 1] == "term_new"
    assert g.producer_handle == "term_old"  # adoption remains a separate lifecycle
    g.state["queue"].clear()
    g._maintenance_step([], 200)
    incidents = [r for r in g.state["incidents"] if r["kind"] == "producer-handle-drift"]
    assert len(incidents) == 1 and "term_old" in incidents[0]["detail"] and "term_new" in incidents[0]["detail"]


def test_failed_line_retries_next_pass_despite_incident_rate_limit(workdir, monkeypatch):
    g, tasks, calls = drift_fixture(workdir, monkeypatch, failures=1)
    g._maintenance_step([], 100)
    assert "one" not in g.state["queue"]
    g._maintenance_step([], 161)
    assert tasks == ["one", "one"]
    creates = [c for c in calls if c[:2] == ("orchestration", "task-create")]
    assert all(c[c.index("--from") + 1] == "term_new" for c in creates)
    assert g.state["queue"]["one"]["status"] == "launching"
