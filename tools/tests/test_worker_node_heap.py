"""A heavy run gets an 8 GB Node heap even in a worker's tab, whose NODE_OPTIONS already holds the gate's --require."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import worker  # noqa: E402

GATE = '--require "/x/heavy_gate.cjs"'


@pytest.mark.parametrize('given, wanted', [
    ('', '--max-old-space-size=8192'),
    (GATE, GATE + ' --max-old-space-size=8192'),
    ('--max-old-space-size=4096', '--max-old-space-size=4096'),
    (GATE + ' --max_old_space_size=2048', GATE + ' --max_old_space_size=2048'),
])
def test_the_heap_is_added_and_never_replaced(given, wanted):
    assert worker.with_node_heap(given) == wanted


class _Guardian:
    def __init__(self, runtime, verdicts):
        self.runtime, self.verdicts, self.asked = runtime, verdicts, 0

    def _launch_gate(self, *_a, **_k):
        self.asked += 1
        return self.verdicts


def test_heavy_hands_the_heap_on_beside_the_gate(monkeypatch, tmp_path):
    monkeypatch.setenv('NODE_OPTIONS', GATE)
    seen = []
    bench = type('B', (), {'guardian': _Guardian(tmp_path, worker.guardian.LoadVerdict()), 'heavy_dir': tmp_path / 'heavy',
                           'own_handle': 'term_x'})()
    monkeypatch.setattr(worker, '_at_the_turn', lambda *a, **k: seen.append(worker.os.environ['NODE_OPTIONS']) or 0)
    assert worker.heavy(bench, ['true'], wait=False) == 0
    assert seen == [GATE + ' --max-old-space-size=8192']


CPU = 'CPU 99 % > 90 %'


@pytest.mark.parametrize('first, block, runs', [
    ('1', [CPU], True), ('', [CPU], False), ('1', [CPU, 'RAM 1 GB < 3 GB'], False), ('', [], True),
])
def test_only_a_first_in_line_run_passes_the_cpu_brake(monkeypatch, tmp_path, first, block, runs):
    verdict = worker.guardian.LoadVerdict(block=block, cpu_reason=CPU if CPU in block else '')
    bench = type('B', (), {'guardian': _Guardian(tmp_path, verdict), 'heavy_dir': tmp_path / 'heavy', 'own_handle': 'term_x'})()
    monkeypatch.setenv('PRODUCER_HEAVY_PRIORITY', first)
    monkeypatch.setattr(worker, '_at_the_turn', lambda *a, **k: 0)
    if runs:
        assert worker.heavy(bench, ['true'], wait=False) == 0
    else:
        with pytest.raises(worker.Refused):
            worker.heavy(bench, ['true'], wait=False)
