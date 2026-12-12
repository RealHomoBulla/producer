# Lead roles — which directions can have a lead

| lane | owns | the Producer keeps |
|---|---|---|
| testing | regression, journeys, coverage gaps, flaky tests | fixes' priority, release |
| design | screen rows, captures, variant choices | the owner's pick, merging, deploy |
| engineering | the dependent build chain, migrations, parity | owner-gated points, integration |
| content | units through the gate order | publishing, live data |
| operations | integrate, cross-read, gate, release report | deployment and live data |

Switch a lane on when it has several dependent rows waiting every batch; otherwise queue the rows directly.

## Rules common to every role
- Cheapest seat that returns right; a cheap seat's green is always re-run; a blocking review comes from another model family.
- Never invent rows to keep a seat busy.
- Zones never include `tools/`, `producer.toml`, registers or the test registry.
- Everything a lead may not do is in [LEAD_COMMON](../../work/agents/orca/roles/LEAD_COMMON.md) §5.

Known failure modes: a tab lost mid-batch (the state page carries the handover); a reader of the writer's family; a rule change
outside the zone (propose on a branch); data «normalised» to pass a check.
