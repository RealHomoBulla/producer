# Status digest marks («связь»)

The owner's keyword «связь» (Russian, "check-in"; change it in `OWNER_SHORTHANDS.md`) asks: what happened since we last
talked about status? Newest mark last; the next Producer reads this file, not the chat.

Procedure:
1. If `producer.toml` `[status] progress_command` is set, run it and include its progress block, with the change since the last mark.
2. Print a timestamp mark (local time and UTC).
3. From the second mark on, give 10-30 one-sentence bullets of what was done since the previous mark.
4. Append the mark as the newest line here.

Line format: `- <YYYY-MM-DD HH:MM local> (<UTC>) — <one line: the state at this mark>`

## Marks
