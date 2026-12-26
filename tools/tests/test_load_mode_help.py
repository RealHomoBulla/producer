"""`--help` prints the usage and touches nothing: no config read, no write."""
import pytest

import load_mode


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help_needs_no_project(tmp_path, flag, capsys):
    assert load_mode.main(["load_mode.py", flag], root=tmp_path) == 0
    assert "status" in capsys.readouterr().out and not (tmp_path / ".runtime").exists()
