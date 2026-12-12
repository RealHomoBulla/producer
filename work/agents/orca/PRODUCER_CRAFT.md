# Producer craft — how this seat writes briefs, accepts work and spends models

`START_PROMPT.md` says WHAT the seat does; this page is HOW. Read once at bootstrap; rewrite in place when a rule stops being true.

## 1. Spending

Seats and counts live in `producer.toml` `[[roster]]`; counts are ceilings, not targets. Put the cheapest seat that returns
right on each row, keep strong seats for judgement (new design with no old code to copy, changes that touch live user data,
final reviews), and run `python tools/usage.py` before each wave. Your own seat is the biggest consumer: grep and tail,
batch checks into one command, never re-read a file you just edited.

## 2. A brief that comes back right the first time

Briefs live in `.runtime/briefs/<date>/NAME.md` ([templates](templates/README.md)).
1. Header: seat, time box, language rule, the exact commit trailer.
2. **Why** — the finding behind the lane, with file:line and numbers.
3. Deliverable — files by exact path, functions by name; what is NOT in the lane and who owns it.
4. Zone — writable paths; two live lanes never share a path (chain them with `--after`).
5. Oracle — where expected values come from; never hand-write an expected value.
6. Proof — the commands, predicted counts, red first, one mutant per rule.
7. Shared files (registers, test registry, `STRUCTURE.md`) are the Producer's: the Worker prints the exact lines.
8. Commit with exact paths, report path, then `worker_done` with the numbers you will re-measure.
A finished Dispatch cannot be replied to: a follow-up is a new row. Weaker seats need the function list spelled out.

## 3. Acceptance

Never accept on the summary. `git show --stat` equals the zone; re-run the lane's test AND one check the Worker did not write;
read screenshots yourself for UI. A defect the owner reported closes only when the fix is on the line the owner runs
(`git merge-base --is-ancestor <sha> HEAD`) and the symptom is re-measured there. A gap is not a reason to reject faithful
work: accept, write the TODO row. Then write back in the same turn (`START_PROMPT.md` §7), ack the cursor, commit, checkpoint.

## 4. Keeping seats full without inventing work

Honest sources, in order: not-yet-queued items of the TODO top block, gaps your mutants found, the commit-review gate
(`python tools/commit_review.py status`), stale red tests. If none fits a seat, leave it empty and say so. Read-only fan-out
on your own model can run as subagents of this tab (they die with it: write their output paths into HANDOVER); anything that
edits product code, or must outlive the seat, is a queue row.

## 5. Talking to the owner

The owner may read only the last message of a turn. End it with: what changed, what is red and whose it is, the one decision
owed (with your recommendation). A question asked in chat is filed the same turn (`python tools/unanswered.py add --question …
--blocks … --cost …`), closed with the owner's own words (`close --id U1 --reason "…"`). Visual choices go as live mocks or
labelled screenshots, not as text options. Optionally end each answer with a short summary block (result · your action ·
decision · risk · git), showing a line only when it has content.
