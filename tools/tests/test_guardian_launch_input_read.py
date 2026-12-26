"""A working tab is not an unavailable one.

`agent_input_available` once answered False for a tab that was alive, because its only proof was an EMPTY composer: a
tab in mid-turn whose box holds a draft, a paste or a queue read as "agent TUI unavailable after dispatch", and the
same queue row was launched a second time. The screens below are drawn by hand after the real programs. Every check
gives the reader a connected pane with NO `agentIdentity`, so the answer can only come from the screen.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import guardian  # noqa: E402
import worker  # noqa: E402
from test_guardian import harness, make_config  # noqa: E402
from test_worker import RUN, make  # noqa: E402

RULE = "\u2500" * 100
SCREENS = {
    "vibe idle": ("  Mistral Vibe v3\n  Type /help for more information\n" + RULE + " auto approve\n>\n" + RULE
                  + "\n/project" + " " * 60 + "ctx 12.1k/256k\n"),
    "vibe working": ("  Mistral Vibe v3\n\u25a0 Running 1 command\n\u2838\u2804 Running command\u2026 (7m33s Esc/Ctrl+C to interrupt)\n"
                     + RULE + " auto approve\n>\n" + RULE + "\n/project" + " " * 60 + "ctx 67.2k/256k\n"),
    "vibe draft": ("  Mistral Vibe v3\n\u25a0 Running 1 command\n\u2880\u28e0 Running command\u2026 (7m30s Esc/Ctrl+C to interrupt)\n"
                   + RULE + " auto approve\n> a draft in the box\n" + RULE + "\n/project" + " " * 60 + "ctx 67.2k/256k\n"),
    "claude draft": ("\u25cf Running a command\n\u00b7 Elucidating\u2026 (24s \u00b7 \u2193 1.6k tokens)\n" + RULE + "\n\u276f a draft\n"
                     + RULE + "\n  \u23f5\u23f5 bypass permissions on (shift+tab to cycle)\n"),
    "codex queue": ("\u2022 Working (2m 52s \u2022 esc to interrupt)\n\n\u2022 Queued follow-up inputs\n  \u21b3 a follow-up\n"
                    "    shift+\u2190 edit last queued message\n\n\u203a Ask Codex to do anything\n\n  \u2190 for agents \u00b7 ? for shortcuts\n"),
    "codex idle": "\u2022 Done.\n\n\u203a Ask Codex to do anything\n\n  \u2190 for agents \u00b7 ? for shortcuts\n",
    "opencode paste": ("  \u2503\n  \u2503  [Pasted ~72 lines]\n  \u2503\n  \u2503  Build auto \u00b7 a model\n"
                       "  shift+tab agents  ctrl+p commands\n"),
}


def screen(name: str) -> str:
    return SCREENS[name]


def pane(tmp_path, text: str, title: str = "worker"):
    """A connected, writable pane with NO agentIdentity: the reader may only read the screen."""
    g, fake, _clock = harness(tmp_path, make_config())
    handle = fake.add(title, screen=text, agent=None)
    return g, handle


def available(tmp_path, text: str, title: str = "worker") -> bool:
    g, handle = pane(tmp_path, text, title)
    return g.agent_input_available(handle, text)


# ---------------------------------------------------------------- working tabs must read as alive
def test_the_vibe_draft_is_the_shape_the_empty_box_rule_misses():
    text = screen("vibe draft")
    assert not guardian.screen_is_idle(text) and not guardian.vibe_composer(text) and guardian.vibe_box(text)


@pytest.mark.parametrize("name", sorted(SCREENS))
def test_a_live_agent_tab_is_available(tmp_path, name):
    assert available(tmp_path, screen(name))


# ---------------------------------------------------------------- non-regression: dead stays dead
def test_a_shell_prompt_stays_unavailable(tmp_path):
    text = ("user@host:~/project$\n"
            "user@host:~/project$ git log --oneline -3\n"
            "a1b2c3d a commit subject\n"
            "user@host:~/project$\n")
    assert not available(tmp_path, text, title="user@host:~/project")


def test_a_shell_tab_that_prints_a_busy_word_stays_unavailable(tmp_path):
    """A build in a plain shell says «Working…» too: the reader must still ask for agent chrome."""
    text = ("user@host:~/project$ make all\n"
            "Working… (12s esc to interrupt)\n"
            "  cc -O2 -o demo src/main.c\n"
            "user@host:~/project$\n")
    assert not available(tmp_path, text, title="user@host:~/project")


def test_a_finished_tab_quoting_the_markers_stays_unavailable(tmp_path):
    """A finished Vibe answer that only QUOTES the markers, with no composer on the screen."""
    text = ("  I committed the lane and sent worker_done.\n"
            "  The Esc/Ctrl+C to interrupt hint was quoted from the docs, nothing is running.\n"
            "  No composer is drawn while this answer is the whole screen.\n")
    assert not available(tmp_path, text)


def test_a_gt_box_without_vibe_chrome_stays_unavailable(tmp_path):
    text = "auto approve\n> someone else's prompt\nctx █▋ 67.2k/256k\n"
    assert not available(tmp_path, text)


def test_a_codex_prompt_row_without_codex_chrome_stays_unavailable(tmp_path):
    text = "make -j4\n› not a codex prompt\n  cc -O2 -o demo src/main.c\n"
    assert not available(tmp_path, text, title="user@host:~/project")


def test_a_box_drawn_by_a_build_without_opencode_chrome_stays_unavailable(tmp_path):
    # No trailing shell prompt on purpose: the shell rule must not be what answers this screen — the
    # missing OpenCode footer must be.
    text = ("$ make\n"
            "  ┃ assembling steps\n"
            "  ┃ linking demo\n")
    assert not available(tmp_path, text, title="user@host:~/project")


def test_a_finished_vibe_screen_without_a_composer_stays_unavailable(tmp_path):
    """Documented boundary: the reader needs the composer chrome or a live agent mark, not a banner."""
    text = ("  ⡠⣒⠄  ⡔⢄⠔⡄   Mistral Vibe v3.1.5\n"
            " ⢸⠸⣀⡔⢉⠱⣃⡢⣂⡣   DeepSeek V4.1 Flash (Mistral Hosted)[high] · Free\n"
            "  ⠉⠒⠣⠤⠵⠤⠬⠮⠆   Type /help for more information\n")
    assert not available(tmp_path, text)


# ---------------------------------------------------------------- the launch path itself
def _launch_on_real_screens(monkeypatch):
    """`worker.launch` on a fresh Vibe tab: idle composer first, then the working screen.

    The tab carries NO `agentIdentity` — Orca reports none for a Vibe seat — so every answer of the
    reader comes from the screen.
    """
    bench, fake, _clock, _git = make(Path(__import__("tempfile").mkdtemp()))
    fake.dispatch_mode = ""   # the tab's screen is set only by the screens below, never by the fake
    idle = screen("vibe idle")
    working = screen("vibe draft")
    original = type(fake).__call__

    def call(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if args[:2] == ("terminal", "create"):
            handle = result["result"]["terminal"]["handle"]
            next(row for row in self.terminals if row["handle"] == handle).pop("agentIdentity", None)
            self.screens[handle] = idle
        elif args[:2] == ("terminal", "send") and "--enter" in args:
            # Enter submits the brief: the tab now looks like one in the middle of its turn,
            # with a second draft already sitting in its box.
            self.screens[args[args.index("--terminal") + 1]] = working
        return result

    monkeypatch.setattr(type(fake), "__call__", call)
    fake.task("task_launch_input_read")
    return worker.launch(bench, "task_launch_input_read", "sonnet", run=RUN)


def test_the_ledger_reason_is_not_the_answer_for_a_working_vibe_tab(monkeypatch):
    """End to end: this launch used to return EXIT_FAILED and «agent TUI unavailable after dispatch»."""
    code, result = _launch_on_real_screens(monkeypatch)
    assert result["reason"] != "agent TUI unavailable after dispatch", result
    assert code == 0 and result["ok"], result
    assert result["signal"] in {"busy", "screen"}, result
