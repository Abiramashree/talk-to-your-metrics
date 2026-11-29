# talk-to-your-metrics

[![ci](https://github.com/Abiramashree/talk-to-your-metrics/actions/workflows/ci.yml/badge.svg)](https://github.com/Abiramashree/talk-to-your-metrics/actions/workflows/ci.yml)

**[Live demo](https://ttym-110070077851.us-central1.run.app)**

![A question answered with a chart, a follow-up that keeps the earlier categories, and the query edited by hand](web/static/demo.gif)

Ask an AI agent a business question and it writes SQL and returns a number. On real data the
number is often wrong, not because the SQL fails, but because the question has more than one
reasonable answer and the agent quietly picks one.

On the Olist e-commerce data (99,441 orders, 2016–2018):

| Question | Answers a reasonable query can return |
|---|---|
| What was total revenue? | 13.22M, 13.59M, 15.84M or 16.01M, depending on freight, payments and canceled orders |
| How many customers ordered more than once? | 0 or 2,997. Olist issues a new `customer_id` on every order |
| What share of deliveries were late? | 8.1% or 6.8%. Comparing timestamps counts on-the-day deliveries as late |

The right answer depends on context the agent doesn't have. This project treats that context as
something to engineer: give the agent a piece of context, measure what it gets wrong, trace each
failure to the context that was missing, fix it in the right place, and measure again. The context
is a dbt semantic layer, descriptions written for agents, a harness that selects context per
question, and checks on every answer, served to the agent over MCP and a REST API.

## Problems found and solved

Same model throughout (Groq `gpt-oss-120b`, temperature 0), one run per question. Correct answers
are SQL on the raw tables; questions were committed before the runs that score them.

| # | Problem | Missing context | Fix | Result |
|---|---|---|---|---|
| 1 | The agent guesses what "revenue" and "customer" mean | Business definitions | A semantic layer | 10 → 26 of 30 |
| 2 | Rules written in the prompt are still broken | Rules applied, not just stated | Rules live in the metrics | 26 of 30 against 25, with no rules in the prompt |
| 3 | Metric names alone are ambiguous | What each metric means, in words | Descriptions, synonyms, example values | 26 → 30 of 30 (not significant) |
| 4 | "Canceled orders by category" has no honest answer | How orders relate to categories | Metrics that count an order in each of its categories | 8 of 8 checks |
| 5 | "And 2018?" loses the earlier question | The conversation | The previous query sent with each follow-up | 9 of 9 turns |
| 6 | Every request repeats the whole catalog | Only what this question needs | A harness that selects context | 62% fewer tokens, same accuracy |
| 7 | Trimmed context hid the state codes; a made-up value was accepted | The values that exist | The layer refuses unknown values and lists real ones | Fixed on rerun |
| 8 | "Revenue in US dollars" answered in reais | What the data can't convert | Money metrics say there are no exchange rates | Fixed on rerun |

### 1–3. Which context makes the agent right

Same 30 questions, frozen before the semantic model was written. Only the context changes.

| The agent is given | Correct | Tokens per question |
|---|---|---|
| Raw tables; it writes its own SQL | 10 / 30 | ~2,300 |
| Raw tables, with the business definitions in its prompt | 25 / 30 | ~3,400 |
| The semantic layer, metric names only | 26 / 30 | ~3,300 |
| The semantic layer modeled for agents | 30 / 30 | ~5,400 |

- **Definitions (1).** Writing its own SQL, the agent guessed what terms mean. Asked how many
  customers ordered more than once, it answered 0; the answer is 2,997. With the semantic layer it
  reaches 26 (exact paired test, p = 0.0001).
- **Rules applied, not stated (2).** Given the definitions in its prompt, the raw-SQL agent reaches 25
  (p = 0.00006) but still breaks rules it was told: payments on every order instead of delivered ones,
  timestamps instead of dates, every review instead of the latest. The semantic layer applies them.
- **Descriptions (3).** Scored 30, but at 30 questions that is not shown (p = 0.13), and they add
  about 65% more tokens.

| Why answers were wrong | Raw SQL | + definitions | Names only | Modeled |
|---|---|---|---|---|
| Wrong business definition | 16 | 5 | 0 | 0 |
| Misread the question | 1 | 0 | 1 | 0 |
| Tool call rejected by the provider | 3 | 0 | 3 | 0 |
| **Wrong** | **20** | **5** | **4** | **0** |

[Runs](bench/results/runs-test) · [scoring rules](bench/scoring.md) · [predictions](bench/predictions.md)

### 4–5. Questions the first model couldn't hold

- **Levels of detail (4).** An order can hold items from several categories and be paid several
  ways (727 and 2,246 orders do), so "canceled orders by category" had no metric. Two metrics now
  count an order once in each of its categories or payment types, and when a split isn't possible the
  layer says why and which metrics work. Checked on [8 questions](bench/app_checks.yaml), 3 of which
  should be declined: 8 of 8.
- **Conversation (5).** A follow-up such as "by category?" or "and 2018?" now arrives with the
  previous question and its query, and the agent changes only what was asked. Checked on
  [5 conversations](bench/chat_checks.yaml): 9 of 9 turns.

### 6. Less context, same answers

The modeled layer sends the whole catalog: all 20 metrics, then their dimensions, repeated in every
later request. The harness ([`harness.py`](src/ttym/harness.py)) is code around the agent, with no
model calls of its own:

- **Selects context.** The metrics most likely to fit, their dimensions, and the values the question
  names, given up front: 1,857 characters on average, against 6,177 the agent otherwise fetched.
  Every tool stays available when the selection doesn't fit.
- **Shows verified queries.** The two most similar of [19 checked question → query pairs](context/verified_queries.yaml),
  each tested against the correct answer, taken only from questions written before the held-out set.
- **Checks each answer.** Rows copied wrong, empty results, a year the query ignores, a ranking without
  an order, a named value the query ignores; the agent gets one chance to fix what is found.

On [30 new questions](bench/heldout.yaml), committed before any harness code:

| | Correct (30) | Requests per question (30) | Tokens per question (13 comparable) |
|---|---|---|---|
| Semantic layer modeled for agents | 29 | 3.7 | 7,137 |
| The same, with the harness | 28 | 1.9 | 2,745 |

Tokens are compared on the 13 questions where neither run had a request rejected by the provider,
since rejected requests report no usage. Accuracy differs on one question (p = 1). The answer checks
ran on every answer and found nothing to fix, so they are untested here. The three parts were run
together, so this doesn't show what each contributes, the verified queries included.

[Runs](bench/results/heldout) · [scores](bench/results/heldout/summary.json)

### 7–8. What the new questions exposed

Every wrong run is tagged by code ([`diagnose.py`](bench/diagnose.py)); a wrong query is traced to the
part that broke it by swapping each part into the correct query and re-running it.

- **Values that exist (7).** Tagged `filter`. To save tokens the harness left out long value lists, so
  the agent never saw the state codes and filtered `state != 'São Paulo'`. The layer accepted a value
  that doesn't exist, the filter removed nothing, and the answer was all revenue. The layer now
  refuses unknown values and lists the real ones, for every client, and the harness lists the 27 state
  codes.
- **What can't be converted (8).** Tagged `answered_unanswerable`, in both setups. Asked for revenue in
  US dollars, the agent returned the figure in reais with a dollar sign. The money metrics now
  say amounts are in Brazilian reais (BRL) and the data has no exchange rates.

Rerun after the fixes, both were answered correctly ([runs](bench/results/after-fixes/H)). The fixes
were written after seeing these questions, so they no longer count as held out.

## How it's checked

- Correct answers are SQL on the raw tables, never the semantic layer ([questions](bench/questions.yaml),
  [definitions](bench/definitions.md)). Each held-out answer is also checked against one semantic-layer
  query before any model sees it ([`check_heldout.py`](bench/check_heldout.py)).
- Questions, scoring rules and predictions are committed before the runs they score.
- `make gate` runs on every push, with no model calls: 169 tests, a lint of the context the agent reads
  (every metric and dimension described, no dangling names, no synonym shared by two metrics), the
  held-out answer checks, and the scorer, which flags saved runs made with older context.

## Limitations

- One model, one dataset, one run per question; 30 benchmark and 30 held-out questions written for this study.
- The questions probe known ambiguities in this data, so accuracy is a comparison between setups, not
  an estimate for questions in general.
- The semantic layer and the correct answers follow the same written definitions, as a business's
  metrics would; the correct answers are computed independently, from the raw tables.
- The app checks (4) and chat checks (5) were written after the benchmark and are not held out; they
  ran at commit `d5a746f`.
- Setup "raw SQL + definitions" was added after the first benchmark run; its prediction (16–24) was
  committed before it ran. The paired tests were chosen after the runs; the rules committed beforehand
  report Wilson intervals ([benchmark](bench/results/summary-test.json), [held-out](bench/results/heldout/summary.json)).
- After the benchmark the scorer was fixed to accept a month written `YYYY-MM`; re-scoring changed one answer.
- Token counts exclude requests the provider rejected (the model calling a tool that doesn't exist);
  the harness setup had more of them (16 against 10), all recovered.
- The benchmark ran at commit `9625327`, the held-out comparison at `e9bb5a2`. Later context changes
  make those saved runs stale; the scorer reports them as stale rather than mixing them in.

## What's here

| Path | |
|---|---|
| `dbt/` | Staging and mart models, 20 MetricFlow metrics, data tests, a reconciliation against the raw tables |
| `src/ttym/core.py` | The one query core: validated metrics, dimensions, filters and values to MetricFlow |
| `src/ttym/mcp_server.py`, `api.py` | MCP server and REST API over that core |
| `src/ttym/agent.py` | The agent loop, which reaches data only through MCP tools |
| `src/ttym/harness.py`, `context/` | The harness and its verified queries |
| `src/ttym/sql_server.py` | The raw-SQL baseline: read-only raw tables, no semantic layer |
| `bench/` | Questions, correct SQL, scoring rules, predictions, runners, scorers, failure tagging, every saved run |
| `web/` | The agent page |

## Run

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv sync
make data            # downloads Olist and loads it into DuckDB
make build           # builds the dbt models and runs the data tests
make gate            # tests, context lint, held-out checks; no model calls
make score           # re-scores the saved benchmark runs
make heldout-score   # re-scores and tags the saved held-out runs
```

## Use

Three tools, the same over MCP and REST: `list_metrics`, `get_dimensions`, `query_metrics`.
Queries name metrics, dimensions and filters; MetricFlow writes the SQL. The database is opened read-only.

Claude Code, hosted:

```bash
claude mcp add --transport http talk-to-your-metrics https://ttym-110070077851.us-central1.run.app/mcp
```

Or local:

```bash
claude mcp add talk-to-your-metrics -- uv run --directory /path/to/talk-to-your-metrics python -m ttym.mcp_server
```

The page at `/`, REST, and MCP over HTTP at `/mcp` (asking questions needs `GROQ_API_KEY` in `.env`; the query panel works without it):

```bash
make serve   # http://localhost:8000
curl -s localhost:8000/query -H 'content-type: application/json' \
  -d '{"metrics": ["revenue"], "group_by": ["metric_time__year"]}'
```

## Data

[Brazilian E-Commerce Public Dataset by Olist](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce),
CC BY-NC-SA 4.0. Downloaded by `make data`, never stored in this repository.

## License

Code: MIT.
