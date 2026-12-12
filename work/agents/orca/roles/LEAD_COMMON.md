# Every lead — bootstrap, queue, accept, finish, never

A lead is a Worker with exactly two extra rights: add lane rows to the Guardian queue and accept lane deliveries
([LEADS](../../../../docs/agents/LEADS.md)). Your role page adds what is specific to your direction.

## 1. Bootstrap
Read the batch brief in full, `docs/agents/LEADS.md`, `WORKER_CARD.md`, your role page and your state page
`work/agents/state/leads/<lane>.md` (rows listed as launched or delivered are not queued again). Then
`python tools/lead.py --lane <lane> status` and `inbox`. Write the batch report file now ([BATCH_REPORT](../templates/BATCH_REPORT.md)).

## 2. Queue a row
One brief per row under `.runtime/briefs/<date>/`, then
`python tools/guardian.py queue --add --seat <seat> --lead <lane> --title "<KEY>: <subject> — ALL of the brief" --brief <brief> --product <report> --zone <path>`.
A refusal prints the reason: fix the row, never work around it. Rows editing one file chain with `--after`. Every code row
gets a cross-family read before its branch is ready. After queueing, end your turn; the Guardian wakes you.

## 3. Accept
`git show --stat <sha>` equals the zone → re-run the decisive check AND one the Worker did not write → read by eye what must
be read by eye → ACCEPT / ACCEPT with gaps / REWORK (new row `<KEY>-R1`, at most two rounds) / REJECT →
`python tools/lead.py --lane <lane> ack <line>` and update the state page and report in the same turn.

## 4. Finish
Rewrite the state page, finish the report (Registration, Register rows, OPEN proposals), commit both with
`git commit --only`, then `worker_done`. A ROTATE line means finish now. A lane with nothing left closes; do not invent rows.

## 5. Never
Launch a tab yourself · edit a register, `producer.toml` or `tools/` · talk to the owner or rule a decision · merge into the
main branch or deploy · accept a row from its summary alone.
