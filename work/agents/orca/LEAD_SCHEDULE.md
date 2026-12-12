# Lead schedule — when each lead runs and what it starts from

The contract; `python tools/lead_cadence.py --once` enforces it (the Guardian runs it on every tick).

1. Every batch starts from `work/ROADMAP.md` and the TODO top block rows in its zones.
2. The lead keeps «Next, in order» in its state page; the next batch starts there.
3. A batch ends with ONE report and a merge order; the Producer checks and lands.
4. Owner words beat the schedule.

| lead | when | must deliver |
|---|---|---|
| testing | daily | regression check of what landed, coverage gaps as TODO rows, flaky tests |
| design / content | when the previous batch is accepted | built work with its checks, open choices for the owner |
| operations | daily | registers matching reality, roadmap and systems pages refreshed |
| engineering | by stage | the planned chain, health checks |

A batch that finds nothing to do says so in one line and ends.
