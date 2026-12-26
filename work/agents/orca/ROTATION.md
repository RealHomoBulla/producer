# Rotation, handover and closing Worker tabs

Read at about 90 % context, after any compaction, before a handover and before closing a Worker tab.

- **About 90 % context → rotate yourself:** stop new work, finish every write-back, sweep the chat into
  `tools/unanswered.py` and `tools/producer_selfcheck.py`, rewrite HANDOVER `# NOW`, checkpoint, hand over. After any
  compaction re-read HANDOVER, the Run and the mailbox before acting; a summary is not evidence.
- **Before writing `# NOW`:** `python tools/handover_rotate.py --apply` moves older blocks to `work/archive/<YYYY-MM>/`, byte for byte.
  The Guardian does this itself at a rotation when the committed file is above 30 KB; without a Guardian run it with `--auto`.
- **Handover** = `# NOW` (Run, live Workers → products, pending deliveries + cursor, next action) + checkpoint + commit. The
  Guardian or the owner starts the successor with «Read work/agents/orca/START_PROMPT.md and resume».
- **Background jobs of the outgoing seat die with its tab:** name each with its product path in HANDOVER; stop your own
  waiters by their saved PIDs; prefer a queue row for anything longer than the seat's remaining time.
- **Closing Workers:** only settled ones (accepted, report committed), never your own tab or the Blitz tab, always
  `orca terminal close --terminal <h> --tab`. Check a tab for the owner's answers before closing.
