# Models: which one for which work, and how to measure a new one

One team's measurements, September to December 2026, in one project. Samples are small unless a number says otherwise, and models change
every few weeks: a line without a fresh probe is history, not advice. Launch lines and probes: [ROUTING](../orca/ROUTING.md).
What a seat burns: [USAGE](../../../docs/playbook/USAGE.md).

## Which model for which work

| work | first choice | why, in one figure |
|---|---|---|
| Producer | Claude Opus, medium or high | holds a large plan together; effort made no difference to its cost |
| a repair with a clear failing test, a new function | Claude Opus, medium | half of its finished work was joined as it was, the same share as on high effort, which cost a third more |
| a tangled join, a release | Claude Opus, high | chosen by experience; never compared on the same task |
| reading a whole area before a release | Opus medium; a team of helpers for the largest | the team found 14 faults where the highest effort alone found 3, at four times the price |
| many small, clear tasks | DeepSeek Flash, high effort | 10 of 12 small tasks right; the highest effort got 7 of 12 |
| a second reader | another family than the writer | on 788 items two families raised 120 and 26 objections, 12 the same |
| lists, searches, format work | the cheapest seat that answers | nothing to judge, everything to check by command |
| facts | none | a model without the source open is wrong often; give it the source |

## What we measured

**Building, six small engineering tasks, 26 November.** The quality gaps were inside the noise; time and price were not.

| model, effort | solved | median time | hidden faults found in two reviews |
|---|---|---|---|
| DeepSeek 4.1 Flash, medium | 4, then 5 of 6 | 609 s | 2 of 2 |
| GPT-6 Luna, medium | 4, then 3 of 6 | 180 s | 0 of 2 |
| GPT-6 Luna, highest | 3 of 6 | 1,190 s | 0 of 2 |
| GPT Sol, Claude Opus 5.5, Claude Sonnet 5.5 | 4 of 6 each | – | – |

**The same kind of tasks, 22 December, 70 runs.** DeepSeek at high effort 10 of 12, at the highest 7 of 12. Mistral 5 Flash 6 of 12 at high and
8 of 10 at the highest, Nano 7 of 12 at both. For DeepSeek and Nano the highest effort bought nothing.

**Finished code read by an independent second reader, 22 and 23 December.** Joined as it was: Opus 5.6 medium 9 of 18, high 6 of 12, with a team of
helpers 1 of 6 (its faults were small). Harder tasks may have gone to the higher effort, so this says "no gain seen", not "no gain".

**One serious fault planted in a review, 4 December.** Found and refused: Muse 1.3 (143 s), Qwen4 Max (170 s), MiMo 2.6 Flash
(1,228 s). Named the fault and approved all the same: LongCat 2.5, GLM 5.4. Missed it: Kimi K3.1 Pro. One fault, one run each.

**Proofreading a small language, 15 to 19 December, 60 sentences, 40 with a planted fault.** Astra, Luna and Opus raised no
false alarm.

| model | found | note |
|---|---|---|
| GPT-6.3 Astra · GPT-6 Luna · Claude Opus 5.5 | 40 of 40 | |
| Gemini 4 Hydrogen · Neon | 40 of 40 | |
| Claude Sonnet 5.5 | 39 of 40 | |
| DeepSeek 4.1 Flash · GLM 5.3 | 37 of 40 | DeepSeek missed only swapped accented letters: put a letter check beside it |

On whole records (two languages, a note, other right answers) the same skill fell apart: of 48 planted faults in 128 records
Sonnet 5.5 found 17 and Haiku 5.5 13. **Test on the real shape of the work, not on a clean sentence.**

**Never measured by us:** Haiku 5.5 as a builder, GPT-6.3 Astra as Producer over a whole week, and whether the work of Opus 5.6 is
better than that of 5.5.

## What to watch for

- **DeepSeek Flash** is weak at exact identifiers. Ask for the command beside each number and name.
- **GPT Luna** is a cheap first reader. What it lets through is not proven sound: it raised 26 objections where another raised 120.
- **Readers of very long texts**: one brought no answer for 22 of 48 portions. "Nothing found" is not a finding; ask each reader
  for the places it looked at twice.
- **Free models** may not commit, follow a wrong checker to the letter, stop in long loops, and vanish without notice. Give them the
  weaker-seat lines in [DISPATCH](../orca/DISPATCH.md).

## Measure a new model in an hour

1. **Take six finished tasks of your own**, small, with a test that was red before and green after. Not from the web: the model may know
   those. Give the model the old state and the brief of that day, in a clean copy, with no word of the solution.
2. **Plant faults for the reading test.** Twenty pieces of real work; in ten of them one fault each, of the kinds you really meet. Write the
   list down first and keep it out of the folder.
3. **Fix everything else:** the same program around the model, the same effort, the same time limit, one run at a time.
4. **Count four things:** solved by YOUR test, faults found, right things called wrong, and minutes. Then the price of a *solved* task
   from the vendor's page, with cached reading at its own price.
5. **Put the model you use now beside it.** A number alone says nothing. A difference of one task in six is noise: run again before
   you change a seat.
6. **Give it one real, harmless task** and have another family read it. Then write the figure, the date, the model's exact name and the
   effort into this page, and remove the line it replaces.

Do not believe: a list on the web, one good answer, the model's own report about itself, or a name on a tab (read the model from the
running program).

## Ready sets

`python tools/setup.py --list-presets` shows route orders and rosters for one subscription, for two providers and for free models only;
`--preset <name>` writes one. One subscription is enough to start: a Producer and at most two Workers share its window. A second
**family** is worth more than a second seat of the same one, because it reads what the first has written.
Never put another model in silently when the wanted one is away: say so, and let the task wait or go to a named second choice.
