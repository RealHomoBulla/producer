# First run — accounts and kickoff, read once in a project's life

A new machine or «подключи мои аккаунты» / "connect my accounts" → §1. An empty brief (`work/БРИФ.md` or `BRIEF.md`) → §2.
Everything else a Producer does is in [START_PROMPT](START_PROMPT.md).

## 1. Accounts

`python tools/setup.py` asks the permission mode once (a = no prompts, recommended; b = auto-edits plus a command list) and
merges it into the settings files; never ask twice (`.claude/settings.local.json` or `[setup]` in `producer.toml` answers it).
The repository carries **no credentials**. Setup creates the keys file (`[paths] keys_file`, outside git) with variable NAMES
only. The owner logs in to each CLI himself and pastes key values into that file; never ask for a key in chat, never print
one. Then probe every route (`ROUTING.md` §Probes and availability), write the live ones into `producer.toml` `[[roster]]`,
and tell the owner in at most five lines what works. `python tools/producer.py doctor` must show no FAIL.

## 2. Kickoff

1. Ask the brief's sections **one question at a time**, in the owner's language: what it is and for whom, goal, audience,
   must-haves in priority order, look and feel, constraints, definition of done, materials. Offer a default the owner can
   accept with one word; mark your own choices as assumptions.
2. Write the brief as you go, the one-paragraph summary into `AGENTS.md`, open points into `OPEN.md`.
3. Turn it into a first plan: `work/ROADMAP.md` stages, `work/systems/` pages, 5-15 `TODO.md` rows (smallest shippable first).
4. Show the plan in at most five lines, ask the one decision that unlocks the most, start the first Run.
