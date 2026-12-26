# Usage: what fills a week, and what a token really costs

Two kinds of paying behave differently. A **subscription** gives a window (five hours, a week) that fills and starts again. A
**metered** key takes money for each token. Below: one team's figures, September to December 2026. They hold for these
models and this kind of work (long coding sessions). Measure your own.

## What a seat burns in an hour

Percent of a normal week of one large subscription, for one seat that works without a break:

| seat | % of the week in an hour | measured |
|---|---|---|
| Claude Opus 5.5, high effort, as Producer | 0.20 to 0.22, about 35 a week when it runs all the time | early December 2026, hourly meter |
| Claude Opus 5.5, as Worker | 0.25 to 0.30 | same |
| Claude Sonnet 5.5, high effort | 0.10 to 0.15 | same |
| GPT Astra, high effort | about 2.1 (provisional) | 113 hours up to 11 December 2026 |
| GPT Sol, medium · high | about 1.4 · 0.5 (the wrong way round for effort, so measure again) | same |
| GPT Terra, medium | about 0.5 | same |
| GPT Luna, highest effort | about 0.2 | same |

The two families have different plans, so do not compare the upper rows with the lower ones. Between the dearest and the
cheapest seat lies a factor of ten at GPT and of about three at Claude: **the choice of model decides how long a week lasts.**

## What a finished task takes

| task done by | % of a normal week |
|---|---|
| Sonnet, high effort | 0.14 |
| Opus, medium | 0.22 |
| Opus, high | 0.30 |
| Opus, highest | 0.54 |
| Opus with a team of helpers | 1.3 |

Medians of 333 tasks, mostly Claude Opus 5.6 and Sonnet 5.6, 21 to 23 December 2026, read from the token logs and checked against
the meter; a task ran for about three hours. That week was a doubled one, so the figures here are doubled.

**By these figures one normal week of a large plan holds:** one Producer round the clock (0.20 to 0.22 % an hour for
168 hours = 34 to 37 %, about 35 %), 14 Opus tasks a day on medium (14 × 7 × 0.22 = 21.6 %), 5 a day on high
(5 × 7 × 0.30 = 10.5 %), 5 a week on the highest effort (5 × 0.54 = 2.7 %) and 3 with a team of helpers (3 × 1.3 = 3.9 %).
That is about 74 %; the rest is needed for what goes wrong. It is reckoned, not yet lived through.

Sonnet's list price is half of Opus's, but on the plan's meter a Sonnet task saved clearly only on repairs. The meter does not follow the
price list: measure on the meter you pay with.

The Producer is the largest single eater, and it eats more the more tasks report to it; its effort level made no difference.

## How to read a meter

- **Whole percents cannot measure one hour.** An hour in which the number stood still was not free. Let one model run alone:
  about 3½ hours for a strong one, 18 for a light one.
- **Vendors double a week now and then.** Write beside each figure which week it was. In our doubled weeks the same work took
  half the percent (measured 1.9 to 2.3 times).
- **The meter can be late.** One said 100 % and the model still answered. Only the model's own refusal says that a window is empty; a late reading is no leave to go past the limit.
- `python tools/usage.py` shows the windows, `tools/usage_log.py tick` writes them down every hour, `tools/pool_burn.py table`
  makes the rate of it.

## Fresh, cached, written

A model reads the whole conversation again at every step. What it has just read comes from a cache and costs a small part.

- In one week our Workers on one cheap model read 21.9 billion tokens from the cache, 0.23 billion fresh, and wrote 0.10 billion.
  In long sessions **the price of cached reading is the price.** The input price at the top of a price list says little.
- Prices of the vendors, USD for a million tokens, read on 2026-12-26:

| model | fresh | cached | output | source |
|---|---|---|---|---|
| Claude Opus 5.6 | 4.00 | 0.20 | 20.00 | [vendor page](https://platform.claude.com/docs/en/about-claude/pricing) |
| Claude Sonnet 5.6 | 2.00 | 0.10 | 10.00 | same |
| Claude Haiku 5.5, prompts up to 100,000 tokens | 0.10 | 0.01 | 0.50 | same |
| GPT-6.3 Astra | 8.00 | 0.40 | 40.00 | [vendor page](https://developers.openai.com/api/docs/pricing) |
| GPT-6.2 Sol | 2.00 | 0.10 | 10.00 | same |
| GPT-6.1 Terra | 1.00 | 0.05 | 5.00 | same |
| GPT-6 Luna | 0.10 | 0.01 | 0.50 | same |
| DeepSeek 4.1 Flash, off-peak (twice that at peak hours) | 0.15 | 0.003 | 0.60 | [vendor page](https://api-docs.deepseek.com/quick_start/pricing) |

  Writing into the cache costs extra at Claude (1.25 times fresh for five minutes, twice for an hour) and at GPT. GPT prices
  rise above 272,000 tokens of input, Haiku's above 100,000. Open the page before you rely on a line: prices change.
- **What breaks the cache:** a change near the beginning of the conversation (rules, tool list, the date), a pause longer than
  the cache lives, another provider behind the same name. Through a gateway without a fixed provider 39 % of our reading came
  from the cache, with a fixed one 85 %. At the DeepSeek prices above that makes the input 3.7 times cheaper.
- **What fills a conversation:** whole files, long logs, pictures, the same file read twice. Search, read a range, cut the output.

## When a sale pays

1. **Count the finished task, not the token.** At equal quality one model cost us four to seven times another on the same
   work. A discount of half does not repair that.
2. **See whether the discount is already in the listed price.** Once we took it off twice, and the forecast came out three
   times too low.
3. **Ask for the price of cached reading.** A host without one would have cost us thirty times as much for the same month.
4. **A subscription beats a metered key when it is full**, and loses when it stands idle. One plan we measured gave 3.4 to 5
   times the work of the cheapest metered offer for the same money, because it ran day and night.
5. **Read the terms before the price.** A cheap preview may keep and train on what you send. Nothing private goes there.
6. **Buy after the measurement, for one month.** Models and prices changed every few weeks.

What you may do with an account stands in its vendor's terms. When a window is empty the honest ways on are to wait, to give the work
to another model you pay for, or a larger plan.

## Spend it on purpose

- Start the week with the strong model on what only it can do: new design, live data, the last review. Lists and searches
  go to the cheap seat.
- Effort costs. The highest one is for one hard question, not a default ([MODEL_ADVICE](../../work/agents/knowledge/MODEL_ADVICE.md)).
- Near the end of a window stop starting. At 2 % left every Worker commits what it has; the last percent belongs to the Producer.
