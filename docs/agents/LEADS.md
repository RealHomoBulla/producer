# Producer and leads

One Producer owns priorities, shared machine capacity, integration and release. A lead is an optional co-producer for one
lane: a roster seat that queues, accepts and reports the work of its lane. Both submit to the same Guardian queue.

## Laws
- **The Guardian is the only launcher.** A lead never runs `worker-start`, `dispatch` or `tools/worker.py launch`.
- **One queue, one launcher, one key per outcome:** a queue row whose title name (before the first «:») is already pending or
  launched is refused.
- **Zones** of a lane never include registers, `producer.toml` or `tools/`.

## Configuration
In `producer.toml`: a `[[roster]]` row `lead-<lane>` and a `[[leads]]` row:
`name`, `seat`, `zones` (required), `share = { "<seat>" = <max live lane tabs> }`, `max_unaccepted`, `batch_max_hours`, `enabled`.
A share is carved out of the seat's count; it adds no tabs. A lead seat is in no share: only the Producer queues lead rows.

## Flow
1. The Producer queues one batch row on the lead seat (brief with objectives, acceptance, time box, row budget).
2. The lead queues lane rows with `--lead <lane>` and `--zone`, then ends its turn.
3. The Guardian launches them while the lead tab is live, the lane is under its share and under `max_unaccepted`.
4. Deliveries are tagged with the lane; the lead reads them with `python tools/lead.py --lane <lane> inbox` and `ack`.
   Questions and escalations are not tagged: the Producer answers them.
5. The lead sends one delivery per batch: the batch report plus its state page. The Producer spot-checks one accepted row in
   three (at least two), applies Registration and Register cells in one commit.

## What the Guardian does for a lead
Wakes it when deliveries wait; nudges it when nothing runs and nothing is queued; sleeps and wakes it around a limit; asks it
to rotate after `batch_max_hours`; reports an absent lead, whose unread deliveries then return to the Producer.
`python tools/guardian.py leads off` turns lanes off: tagged rows become ordinary Producer rows, nothing queued is lost.

Roles and their acceptance: [LEAD_ROLES](LEAD_ROLES.md). Start pages: [work/agents/orca/roles](../../work/agents/orca/roles/ROLE_DISPATCH.md).
