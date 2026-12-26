# Running many assistants: twenty-two mistakes

Each cost somebody hours. The sign is what you see; the guard is what works now. Where a tool of this repository carries the guard
it is named. Traps of the shell, of Windows and of Git itself: [MACHINE_TRAPS](../../work/agents/orca/MACHINE_TRAPS.md).

## Silence and false life

| # | the sign | the cause | the guard |
|---|---|---|---|
| 1 | A tab looks busy, or says nothing for an hour | The connection broke in the middle of an answer; the turn ended and nobody was told. Silence looks exactly like work | Watch the product file, not the tab. The Guardian compares screens over time and wakes a tab whose screen stands still |
| 2 | "Dispatched", but nothing happens | The task text is still in the input line, or a dialog covers it | A launch counts only when the screen is busy or the product changed: `tools/worker.py launch` proves it or says `LAUNCH FAILED` |
| 3 | Two Workers do one task | A slow machine showed no life for a minute; the launcher tried again | Look whether the first tab lives before a second try; one name for each queue row, a running name does not start again |
| 4 | Everything is "in progress", nobody works | 22 helper tasks had piled up whose tabs were long gone | Compare the task list with the live tabs; settle a task the turn its delivery is read |
| 5 | A dead tab is booked as finished | "No tab" was read as "done" | Finished means a product and a commit, never an absence |
| 6 | A run in the background goes on and is paid twice | Only the process that waited for it was killed, then the run was started again | Look for the process and its log before a second start |

## The shared tree

| # | the sign | the cause | the guard |
|---|---|---|---|
| 7 | Your files are in somebody else's commit | One index for all: a plain commit takes whatever another tab has staged | Always `git commit --only -m "…" -- <paths>` |
| 8 | A commit holds lines its author never wrote | `--only` takes the whole file, with the edits of a neighbour in it | `git diff --numstat -- <path>` first; more lines than yours: split or wait |
| 9 | 280 files of running lanes are gone | One `git stash` "for a moment" in the shared tree | Never stash, restore or switch there. Look at an older state in a copy: `tools/clean_copy.py` |
| 10 | The queue file has 4 rows instead of 9,260 | A script opened it for writing before it had read it; the loss stood uncommitted for 15 hours | Read into a variable, write a new file, rename it. Commit registers often |
| 11 | A test copy changes live data | `cp -a` copied a symbolic link that led to the live folder: seven minutes of writes | Allocate copies with the tool; look for links that lead out before the first run |
| 12 | A clean-up removes a stranger's folder | A path was built from a variable, or "old" was judged by name | Literal paths only. Judge by owner, open files and age together; `tools/disk_guard.py` keeps in doubt |

## The machine

| # | the sign | the cause | the guard |
|---|---|---|---|
| 13 | The disk is full and every tool fails at once | 51 work copies of 2.8 GB each, 138 GB, most of settled tasks | One copy a task, returned with it. Clean-up below a free-space line. Folder sums lie: 131.7 GB of copies gave back 77, the rest was shared blocks |
| 14 | The computer freezes and tabs die | Copies in `/tmp`, which is memory; whole test suites side by side | Copies on the disk; heavy runs through one line, two at a time: `tools/worker.py heavy` |
| 15 | After a reboot a push hangs without a word | The keyring was locked and asked in a window nobody saw | Unlock before an unattended night; `GIT_TERMINAL_PROMPT=0` for tools |

## Keys, menus and meters

| # | the sign | the cause | the guard |
|---|---|---|---|
| 16 | Tabs stand still for 25 minutes; something was chosen | The program had opened a menu ("new version", "buy more"); text for a Worker was typed into it | Read the screen before each key. Type only into an empty input line that is known as one |
| 17 | The owner's half-written line is sent with machine text in it | The nudge did not look whether somebody was typing | Never type into a line that holds text; wait ten minutes after an owner message |
| 18 | "Limit reached", yet the account still answers; or the other way round | The meter is late, or counts another window | Only the answer or the error of the model decides. A quota line quoted in a text is not a limit: judge the status line only |
| 19 | An unattended tab waits for a click | A command with a variable path, backticks or `$()` asks for permission | Files for long text (`--body-file`), literal paths, a script instead of a loop in the shell |

## Deliveries

| # | the sign | the cause | the guard |
|---|---|---|---|
| 20 | Good work that nobody used | About 50 finished branches said "ready"; no release brief named them, and four releases went without them | The register of finished branches: [BRANCHES](BRANCHES.md). A delivery is acknowledged only after it is routed |
| 21 | Proof that proves nothing | Twelve screenshots were two pictures under twelve names; a chain step that had changed nothing was closed as a success | Re-run one check yourself, and one the Worker did not name. Compare the files, not the sentences |
| 22 | "Read by another family" was not | The seat's name said one family, the model behind it was the writer's own: ten commits | Read the model from the running tab, not from the name of the seat |

## What they have in common

1. **Absence is not proof.** No output, no tab, no error, no change: each was once read as "fine".
2. **A word is not a state.** "Dispatched", "done", "idle", "100 %" are claims; the file, the commit and the process are the state.
3. **A shared thing needs one owner at a time**: the tree, the index, a register, the processor, the owner's input line.
4. **A clean-up must be able to say no.** In doubt it keeps, says why, and leaves a way back.
5. **Restart is not repair.** After a crash find out what is still running before you start anything.

## Start small

One Producer and two Workers make the same mistakes at a price you can pay. Add a seat when a queue of ready, separate tasks is
waiting AND somebody has time to accept the results: a delivery nobody reads is worse than an empty seat.
