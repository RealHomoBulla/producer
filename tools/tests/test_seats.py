"""The seat table is read from producer.toml: open seats with their models, closed ones only with --all."""
import seats

CONFIG = """
[limits]
max_workers = 3
[[producer_routes]]
name = "main"
command = "claude --model opus --effort medium"
[[roster]]
name = "builder"
count = 2
command = "codex -m gpt-x -c model_reasoning_effort=high"
[[roster]]
name = "closed-one"
count = 0
command = "some-cli"
"""


def test_open_and_closed_seats(tmp_path, capsys):
    path = tmp_path / "producer.toml"
    path.write_text(CONFIG, encoding="utf-8")
    assert seats.main(["--config", str(path)]) == 0
    out = capsys.readouterr().out
    assert "main (opus medium)" in out and "builder" in out and "gpt-x high" in out and "closed-one" not in out
    assert "max_workers = 3" in out
    assert seats.main(["--config", str(path), "--all"]) == 0
    assert "closed-one" in capsys.readouterr().out
    assert seats.main(["--config", str(tmp_path / "none.toml")]) == 2
