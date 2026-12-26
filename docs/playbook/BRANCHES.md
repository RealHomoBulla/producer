# Branches and work copies

**One task = one branch = one work copy, from a named base.** The figures are one team's, December 2026.

## What piled up

After five months there were 2,595 local branches. A first pass by commit names called 571 of them "work nobody has joined".
We then read 1,583 branches one by one: only 10 really held something a user was missing. The rest was already in under another
commit, replaced, or only a report. So both are true: **nearly everything can go, and you cannot tell from a list which ten must
not.** The work copies beside them took 107 GB in 70 folders.

Git's own answer is half an answer. `git branch --no-merged` calls a branch open when it was joined by squash or by
cherry-pick, because the commits have other names. That is why the state stands in a register.

## The path of a branch

1. **From a named base.** `python tools/clean_copy.py worktree <NAME> --rev <BASE> --branch <BRANCH>`. The brief names the
   base; the report repeats it. Without a base nobody can say later what the branch changed.
2. **Small steps, each committed by exact path.** A new file: `git add -- <file>`, then
   `git commit --only -m "…" -- <paths>`. A task that runs into a limit commits what it has at once.
3. **Finished: one row.** `python tools/join_inputs.py add <branch> --note "who reads it"` writes the tip into
   `work/agents/registers/JOIN.md`. The Producer does this when it reads the delivery, before it acknowledges it. A branch that is
   joined the same day needs no row.
4. **A reader of another model family** reads the diff against the brief ([template](../../work/agents/orca/templates/BRIEF_XREAD.md)).
   What it finds goes back to the branch. A tip that moved after it was read is read again; the check names it.
5. **Join.** One person or one seat joins, one branch after another, never two at once. Order: first what others stand on (a shared
   format, a moved file), then small and separate, last the wide ones. After each join run the tests of the files it touched; after
   the last one the whole suite once.
6. **Close.** `python tools/join_inputs.py set <branch> IN`, or `REPLACED` / `NOT` with the reason.
7. **Away.** See below.

`python tools/join_inputs.py check` prints a line for each branch with commits of its own that stands in no row, for a row that has
waited two days, and for a tip that moved after its reading. The daily check asks it too.

## What a join costs

Of 338 joins we tried, 77 stopped at a conflict and 71 at a red test. The time went into tests: 33 minutes in the middle case when the
whole suite ran for each branch, 13 when only the related files did. So:

- **Join within a day.** Conflicts grow with age.
- **Two live tasks never own the same file.** Zones in the brief are cheaper than conflicts.
- **After the join look at the thing itself.** One of our changes was joined, and a later rebuild from an old base took it out
  again without a conflict.

## When a branch goes

- **Joined by a real merge:** by itself. The Guardian deletes a branch whose tip is on `main` (or `master`), that no work copy has
  open and that has not moved for two hours. Its name and commit stand in `.runtime/disk_guard.jsonl`, so
  `git branch <name> <commit>` brings it back.
- **Joined in another way, replaced or refused:** `python tools/join_inputs.py retire <branch> --apply`. It writes a bundle,
  restores the bundle into an empty repository, compares the tips and only then deletes the branch. Without a final word in the
  register it refuses.
- **A work copy** goes when its task is settled and nothing in it is unsaved. A copy with an uncommitted edit stays, and is named.

Bundles are small: 1,147 branches took 137 MB. We restored them into an empty repository and all 1,147 tips were equal. **A
backup you have not restored is a hope**: make the restore part of the command, not a job for later.

## What never to do in a tree that others use

| never | because |
|---|---|
| `git add -A`, `git add .` | takes the half-written files of every neighbour |
| `git commit` without `--only` and paths | takes what another tab has staged |
| `git stash` | hides everybody's work, not only yours |
| `git restore`, `git checkout -- <file>`, `git reset --hard` | throws away edits that are in no commit |
| `git switch` in the shared folder | changes the files under every running tab |
| `git commit --amend`, rebase, force push | rewrites a commit another tab already stands on |
| push a branch before its whole history was read | an early commit goes with it: one of ours named a key that a later commit had removed |

To look at another state take a copy. To undo a change make a new commit that takes it back.

## If you work alone with one assistant

You need the first two steps, the table above and a branch only for what may fail. The register earns its keep from
about three branches that wait at the same time.
