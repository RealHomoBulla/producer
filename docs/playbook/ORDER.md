# Order in a repository that assistants write

Assistants write faster than anybody reads. Without rules a repository fills with true text that nobody finds, and the next
assistant pays to find it out again. The figures are one team's: one private project, five months, many assistants at once,
measured in December 2026.

## 1. One home for a fact

**What happened.** Each finished task left a dated report. After five months there were more than 19,000. To answer three
everyday questions an assistant read 88,000 to 190,000 tokens of reports, and two reports could contradict each other.
**What it cost.** Reading about 500 reports into pages took 1½ to 2½ working hours and up to a million tokens. And there were 19,000.
**What stops it now.** A page per area says what is true today; a report is only evidence. From pages the same questions
cost 3,000 to 5,000 tokens, 18 to 63 times fewer.

- A fact lives on ONE page in `work/agents/knowledge/`; every other place links to it.
- `work/agents/knowledge/INDEX.md` has one line for each page: which question does it answer?
- A page is rewritten in place. No `_v2`, no "update of the 14th" at the bottom.
- Each fact carries its proof (command or path) and the day. About one sentence in eight was false when we checked our own
  freshly written pages against the code (181 of 1,363), so a second reader checks a page before others build on it.

## 2. A report is worth it only from a certain size

**What happened.** Every task had to write a report first. Most said what the commit already said.
**What it cost.** A register row, a file and a reader for each. In 2,224 reports of one area we counted 13,010 different
headings: nobody could skim them, and no tool could check them.
**What stops it now.** Two rules:

- **A small task writes no report.** Its commit message and the three sentences of `worker_done` are enough. Write one only
  for what does not fit there: a measurement others will compare with, a way that was tried and thrown away, a review, or a
  decision somebody must take. As a rule of thumb: more than ten lines of facts.
- **Every report has one form**: [reports/README](../../work/agents/reports/README.md). Before the form 95 % of our reports
  had proof, but only 28 % began with the result, half did not say what was not tested, and 4 % named a failed try. The
  failed tries are what the next assistant repeats. `python tools/report_form_check.py` names each missing line.

## 3. The life of a report

written → its facts carried into the page of the area → linked from that page → after 30 days out of the tree → kept by Git.

**What happened.** Moving old reports into an `archive/` folder changed nothing: search still found them, and every work
copy still carried them. **What it cost.** 13,000 files, 152 MB in every copy of the repository.
**What stops it now.** They leave the tree, not the history:

- The Worker who learned something writes it on the page and names the report there. The page names a report by its path in
  backticks, not by a link: `python tools/report_read.py <path>` prints it wherever it lies now, so the page never goes stale.
- `python tools/report_life.py` says how many may leave and `leave --apply` removes them, 200 a commit. It keeps every
  report that no page and no register row has placed, that is young, changed, or still named by something open.
- Never let a script do the reading. Ours, which copied "the important lines" out of reports, lost the point of 17 reports
  in 40, and the better version of 7 in 40.

**A second repository for the old** is worth it when old files weigh on every copy, not before. Pictures did it for us: 65 % of
the packed history was screenshots. Set `[order] reports_repo` in `producer.toml`; then a report leaves only when the
second repository holds the same bytes. A project of a few months does not need one.

## 4. Caps, because a register only grows

**What happened.** The handbook that every assistant reads whole had grown to 76 KB, about 20,000 tokens, paid by every seat
at every start. The work queue was so long that 12 of its 746 open rows were already done under another name.
**What stops it now.** A size each file may not pass, in `producer.toml` `[order]`: a knowledge page 300 lines, a report 120
lines, the handbook 32 KB (we came down to 16), a register 64 KB, a picture or log beside a report 400 KB. A cap is an alarm,
not a wall: move the closed rows out with `python tools/register_archive.py todo`, split the page, or raise the cap with a
reason.

## 5. A closed row carries its proof

**What happened.** We checked 103 rows marked done that named no proof: 46 had to be opened again. Of 178 lines in the delivery
notes of finished tasks, 131 still named open work that had never become a row.
**What stops it now.** A row is closed with a commit that is on the main branch, not with a sentence. What a delivery leaves open
becomes a row before the delivery is acknowledged.

## 6. The check that runs by itself

`python tools/order_check.py` prints one line for each thing that is out of order and nothing when all is well:

| line | what it found | what to do |
|---|---|---|
| `dead` | a page names a tool, a page, a link or a heading that is not there (paths of your product code are not checked) | repair the name |
| `unplaced` | a report older than two days that no page names and no register row has routed | carry its facts to the page |
| `orphan` | a page no other page leads to | one line in INDEX, or delete it |
| `heavy` | a page, report, attachment or the handbook over its cap | split it, shrink it |
| `register` | a register over its cap | move the closed rows out |
| `branch` | a finished branch nobody has joined | [BRANCHES](BRANCHES.md) |

`python tools/producer.py doctor` shows the same lines. The Guardian asks once a day and tells the Producer, who repairs or
queues each one. **A rule that nobody checks is a wish:** ours were broken until a command looked for each of them.

## 7. Do not overdo it

We played thirty invented deliveries of a small shop (18 small, 8 middle, 4 large on branches) through the tools of a fresh
clone, once by the old rule "each task a report and a register row", once by the rules above, on 26 December 2026:

| | old rule | this order |
|---|---|---|
| report files | 28 (2 more on forgotten branches) | 12; 8 of them could leave after 30 days, all 8 still readable |
| reports no page names | 28 | 0 |
| finished branches left lying | 4, two of them never joined | 0 |
| text written beside the code, tokens | 15,600 | 12,500 |
| tokens read to answer three questions | 4,200 when the register row led straight to the report; 11,000 when every report of the area was read | 1,100 |

So it pays from the first month, but not by much: a few thousand tokens. The large gain comes with hundreds of reports. The texts were
made by a script, so the sizes are ours; the counting was done by the real tools.

**What we made smaller because of it:** no register row for a report that a page names, no branch row for a branch that is joined the
same day, no second repository. If you work alone and have fewer than about ten pages, keep the index and the daily check
and leave the rest until you miss it.
