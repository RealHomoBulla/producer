"""A quoted busy marker inside a prose bullet must read idle.

A finished screen whose bullet line reads ``* The marker (esc to interrupt) is quoted`` once read busy, because a
capitalised phrase plus a bare ``(`` matches the Codex ``Working (`` form. Real footers keep their pad: Codex paints
elapsed digits after ``(``, Claude and Vibe paint ``…`` before the group. All screens here are synthetic.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import guardian  # noqa: E402

QUOTED_ESC_BULLET = "* The marker (esc to interrupt) is quoted"

FINISHED_QUOTING_SCREEN = (
    "● Done. Summary of what I did and found:\n"
    "  * The marker (esc to interrupt) is quoted\n"
    "❯ \n"
)


def test_quoted_esc_bullet_screen_is_idle() -> None:
    assert guardian.screen_is_idle(FINISHED_QUOTING_SCREEN), (
        "a finished screen quoting «(esc to interrupt)» on a prose bullet must read idle"
    )


def test_quoted_esc_bullet_matches_neither_busy_nor_working() -> None:
    assert not guardian.BUSY_RE.search(QUOTED_ESC_BULLET), "BUSY_RE must not match the quoted bullet"
    assert not guardian.WORKING_RE.search(QUOTED_ESC_BULLET), "WORKING_RE must not match the quoted bullet"


def test_quoted_ctrlc_bullet_is_idle() -> None:
    assert guardian.screen_is_idle("* The marker (Esc/Ctrl+C to interrupt) is quoted"), (
        "a quoted Esc/Ctrl+C mention after a bare «(» must read idle"
    )


def test_quoted_token_counter_bullet_is_idle() -> None:
    assert guardian.screen_is_idle("* The counter (· ↓ 1.2k tokens) is quoted"), (
        "a quoted token counter after a bare «(» must read idle"
    )


def test_claude_ellipsis_footer_stays_busy() -> None:
    assert not guardian.screen_is_idle("✻ Herding… (2m 12s · esc to interrupt)"), (
        "a Claude ellipsis footer with elapsed time must stay busy"
    )


def test_claude_ellipsis_footer_opening_with_marker_stays_busy() -> None:
    assert not guardian.screen_is_idle("✻ Reticulating… (esc to interrupt · ↓ 1.2k tokens · 12s)"), (
        "a Claude ellipsis footer opening with the marker must stay busy"
    )


def test_codex_digit_footer_stays_busy() -> None:
    assert not guardian.screen_is_idle("• Working (5s • Esc to interrupt)"), (
        "a Codex footer with elapsed digits after «(» must stay busy"
    )
    assert not guardian.screen_is_idle("• Working (2m 52s • esc to interrupt) · 2 background terminals running"), (
        "a Codex footer with a longer elapsed pad must stay busy"
    )


def test_vibe_ctrlc_footer_stays_busy() -> None:
    screen = "⢤ Generating… (9m15s Esc/Ctrl+C to interrupt)                     Ctrl+X to navigate · ≡ 1/7"
    assert not guardian.screen_is_idle(screen), "a Vibe Esc/Ctrl+C footer must stay busy"


def test_row_start_working_footer_stays_busy() -> None:
    assert not guardian.screen_is_idle("working (esc to interrupt)"), (
        "the lowercase row-start footer shape must stay busy"
    )


def test_bare_marker_row_stays_busy() -> None:
    assert not guardian.screen_is_idle("some preamble\n  esc to interrupt"), (
        "a bare marker at the row start must stay busy"
    )


# ------------------------------------------------------------------ Claude Code 2.1.354
# 26 of 26 working Claude tabs read «not busy»: the spinner row carries time and tokens, «esc to interrupt» moved to the
# footer under the composer. The fixtures are captured screens with every text and name replaced by filler.
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "guardian_screens"
WORKING = (FIXTURES / "claude_2_1_354_working.txt").read_text(encoding="utf-8")
PANEL = (FIXTURES / "claude_2_1_354_working_panel.txt").read_text(encoding="utf-8")
FINISHED = (FIXTURES / "claude_2_1_354_finished.txt").read_text(encoding="utf-8")
SPINNER = "✽ Herding… (1h 53m 57s · ↓ 44.6k tokens · thinking with high effort)"
FOOTER = "  ⏵⏵ bypass permissions on · 1 shell · esc to interrupt · ↓ to manage"


def finished_with(*reply: str) -> str:
    """The finished screen with `reply` as the last rows of the answer, right above the «✻ Brewed for» row."""
    head, mark, rest = FINISHED.rpartition("✻ Brewed for")
    assert mark
    return head + "\n".join(reply) + "\n" + mark + rest


def test_a_working_claude_2_1_354_screen_is_busy() -> None:
    assert guardian._is_busy(WORKING)
    assert guardian._is_busy(PANEL), "a row of running workflows under the footer must not hide it"
    assert not guardian.screen_is_idle(WORKING)


def test_each_of_the_two_signs_is_enough() -> None:
    assert SPINNER in WORKING and FOOTER in WORKING
    assert guardian._is_busy(WORKING.replace(" · esc to interrupt", "")), "the spinner row alone"
    assert guardian._is_busy(WORKING.replace(SPINNER + "\n", "")), "the footer alone"


def test_the_spinner_row_is_read_in_every_form_the_cli_paints() -> None:
    bare = WORKING.replace(" · esc to interrupt", "")
    for row in ("· Burrowing… (44s · ↓ 988 tokens)", "✢ Fiddle-faddling… (14m 53s · ↓ 18.8k tokens)", "* Sautéing… (3s)",
                "✻ Checking the second page… (2m 1s · ↑ 1.2k tokens)", SPINNER + "\n  ⎿  Tip: a hint of the CLI",
                SPINNER + "\n  ⎿  ☐ a step of the plan\n     ☐ another step\n" + "     ☐ one more\n" * 9):
        assert guardian._is_busy(bare.replace(SPINNER, row)), row


def test_a_finished_claude_screen_is_idle() -> None:
    assert not guardian._is_busy(FINISHED)
    assert guardian.screen_is_idle(FINISHED)


def test_quoted_rows_inside_a_reply_do_not_read_as_busy() -> None:
    for reply in (["  " + SPINNER], ["● " + SPINNER], ["  " + SPINNER, FOOTER], [FOOTER], ["● The footer says:", "", FOOTER],
                  ["  ❯", FOOTER]):
        assert not guardian._is_busy(finished_with(*reply)), reply
    own = FINISHED.replace("✻ Brewed for 20s · done 1:16 AM · 1 message hidden (/focus to show)\n", "")
    assert not guardian._is_busy(own.replace("  text 37", "  " + SPINNER)), "no closing row: the reply is still indented"
    assert not guardian._is_busy(FINISHED.replace("❯ text 25", "❯ " + SPINNER)), "the owner's own message quotes it"


def test_a_busy_claude_tab_gets_enter_never_the_codex_tab_key(tmp_path) -> None:
    from test_guardian import _flag, harness, make_config

    g, fake, _clock = harness(tmp_path, make_config())
    handle = fake.add("Producer", screen=WORKING)
    fake.swallow_enter = True                         # the text stays in the composer after the first Enter
    assert g._type_checked(handle, "GUARDIAN: a line that got stuck") is True
    texts = [_flag(call, "--text") for call in fake.calls if call[:2] == ["terminal", "send"] and "--text" in call]
    assert texts == ["GUARDIAN: a line that got stuck"], "Tab queues a line in Codex; in Claude Code it submits nothing"
