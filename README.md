# Text-to-SQL POC — self-service contact data

Describe an audience of IT professionals in Slack, get a count, refine it, buy
the list. A learning project for AI agent development.

```
Slack  →  n8n Cloud  →  Anthropic API      (decides what to do)
                     →  Render tool server (validates, builds SQL)
                            →  Neon Postgres

GitHub →  auto-deploys the tool server on push
       →  runs 44 eval cases against a throwaway Neon branch
```

## Start here

You can run the whole tool server with **no database account, no cloud, no API
key**:

**Python 3.10+ required** — macOS ships 3.9 as the default `python3`, and a venv
made with it will fail once you import the filter models. Name the interpreter
explicitly:

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python scripts/generate_data.py     # 20,000 synthetic contacts -> data/contacts.csv

make offline                        # terminal 1: server backed by SQLite
make try                            # terminal 2: walk through every endpoint
```

`make try` runs `scripts/try_tools.py`, which sends the same JSON bodies n8n
would send and prints the request and response for each. Twelve steps: seven
happy paths, then five failure paths — a hallucinated enum value, an empty
filter, a blocked column, an unknown field, a missing token. The failure paths
are the ones worth reading; they decide whether the agent recovers or spirals,
and you can't observe them once everything works.

Once that makes sense, wire up the real thing.

## Build order

Each step is independently testable. Don't skip ahead — if step 2 is broken,
step 4 will look like a model problem.

**1. Neon.** Create a project and note its region — `render.yaml` must match it,
or every query takes a cross-region hop. Copy the direct connection string into
`.env` (see `.env.example`), pick a `PG_RO_PASSWORD`, then:

```bash
make data                       # creates schema, generates and COPYs 20k rows
python scripts/check_db.py      # confirms both roles can connect on both endpoints
python tests/test_sql_parity.py # confirms the SQL and Python derivations agree
```

`check_db.py` is worth running before anything else touches the database. It
tries owner/direct, ro/direct, ro/pooled and ro/pooled-without-channel-binding,
and compares `PG_RO_PASSWORD` against the password embedded in
`NEON_DATABASE_URL` — two values that must agree by hand, and whose mismatch
looks exactly like a hostname or TLS problem.

Two Neon URLs, differing in **host and role**:

| Variable | Host | Role | Used by |
|---|---|---|---|
| `NEON_DIRECT_DATABASE_URL` | direct | owner | `load_data.py` only — DDL and COPY |
| `NEON_DATABASE_URL` | `-pooler` | `texttosql_ro` | tool server, CLI, evals |

Both differences matter. PgBouncer's transaction mode can't carry the session
state COPY needs, and the pooled credential ends up in a public web service, so
it must be read-only.

**2. Tool server, locally against Neon.**

```bash
make serve                                    # terminal 1
python scripts/try_tools.py                   # terminal 2
```

Same twelve steps, now against real Postgres. If the counts differ from the
SQLite run, that's a dialect difference worth understanding before you deploy.

**3. Render.** In Render: **New → Blueprint**, point it at this repo. It reads
`render.yaml`. Set `NEON_DATABASE_URL` by hand in the dashboard (it's marked
`sync: false` so it never lands in Git); Render generates `TOOL_SERVER_TOKEN`
for you — copy it from the Environment tab.

```bash
python scripts/try_tools.py --base https://your-service.onrender.com --token "$TOKEN"
```

Twelve green steps here means the backend is done.

**4. n8n and Slack.** See [`n8n/SETUP.md`](n8n/SETUP.md).

**5. Iterate.**

```bash
make evals      # score 44 cases
make cli        # chat in a terminal, no n8n, no deploy
```

## The two tracks

**Track A** (`agent_dsl.py`, and what the tool server exposes) — the model never
touches SQL. It fills in a `ContactFilter` that Pydantic validates, and Python
compiles it into a parameterised query. Injection is structurally impossible,
invented enum values are rejected with an error naming the legal ones, and the
compiler is testable with no LLM in the loop.

**Track B** (`agent_sql.py`) — the model writes PostgreSQL directly, behind a
`sqlglot` AST guard. More flexible (it can answer "top 5 companies by contact
count", which the DSL can't express), less predictable. Eval-only; not exposed
through the tool server.

Running both against one eval set is the point of the exercise.

## Where the difficulty actually is

There's no intent-classification step in this design, which surprises people
coming from iPaaS. With three tools and one obviously correct choice, picking
the tool is trivial — the model just decides, and for an off-topic message like
"hello" it calls nothing at all and replies in text.

The difficulty moved into **constructing the arguments**. Turning "enterprise
fintech decision makers in EMEA" into

```json
{"seniority_level":["C-Suite","VP","Director"],
 "industry":["Financial Services"],
 "company_size_band":["1001-5000","5001-10000","10001+"],
 "country":["United Kingdom","Germany","France","Netherlands","Ireland"]}
```

requires a written rule for every one of those mappings. That's what
`app/semantic_layer.py` is, why it's 7,000 characters, and why there's an eval
suite scoring it.

## Layout

| Path | What it is |
|---|---|
| `app/semantic_layer.py` | Column descriptions, allowed values, interpretation rules, behaviour rules. **The highest-leverage file here.** |
| `app/vocabulary.py` | Every controlled value, defined once. |
| `app/filters.py` | The `ContactFilter` DSL and its SQL compiler. |
| `app/sql_guard.py` | AST validation of model-authored SQL, plus a Snowflake transpiler. |
| `app/db.py` | Neon connection pool. |
| `server/api.py` | The tool server n8n calls. |
| `scripts/try_tools.py` | The step-through walkthrough. |
| `scripts/serve_offline.py` | The server backed by SQLite, for zero-setup testing. |
| `render.yaml` | Deploy config. |
| `n8n/` | Workflow scaffolds and setup runbook. |
| `db/01_schema.sql` | DDL, derivation functions, generated columns, read-only role. |
| `evals/` | 44 cases and the scorer. |

## The computed columns

`seniority_level` and `company_size_band` are `GENERATED ALWAYS AS ... STORED`
columns backed by `IMMUTABLE` SQL functions. The agent filters on the enum; it
never writes `job_title LIKE '%VP%'`, which would match "VPN Engineer" and miss
"Head of Infrastructure".

Two ordering decisions in `derive_seniority()` are worth knowing, because the
parity test caught both and reading the code did not:

- The **VP branch runs before the C-Suite branch.** Otherwise "Executive Vice
  President" matches "president" and lands in C-Suite.
- **"owner" is not a C-Suite keyword.** "Product Owner" is an IC title and
  vastly outnumbers "Business Owner" in IT contact data. Including it inflated
  C-Suite from 4% of the file to 7%.

`tests/test_sql_parity.py` asserts the SQL functions and their Python mirrors
agree. If it fails, your evals are measuring a different dataset from the one
the agent queries.

## Evals

```bash
make check                          # no DB, no key, no cloud. Under a minute.
python evals/run_eval.py            # both tracks, all cases
python evals/run_eval.py --track dsl --case combo_classic --verbose
python evals/run_eval.py --repeat 3 # variance
```

Scoring is **execution accuracy**: two filters are equivalent if they select the
same `contact_id` set. Comparing filter JSON directly would fail
`employee_count_min: 1001` against a gold of
`company_size_band: [1001-5000, ...]` even though both return identical rows.

Case types: `filter` (one turn), `multi` (refinement — catches the bug where
"now just Germany" discards earlier constraints), and `clarify` (the right
answer is a question). There are `no_clarify_*` counter-cases too, because
over-asking is its own failure mode.

CI runs the suite on a **Neon branch** — a copy-on-write snapshot created in a
second and dropped afterwards. Every run sees byte-identical data, so when the
score moves it moved because the prompt changed.

**When a case fails, the fix usually belongs in `app/semantic_layer.py`.**

## Guardrails

| Layer | Mechanism |
|---|---|
| Transport | Bearer token on every tool endpoint. The Render URL is public, so this is the only barrier. It lives in n8n's credential store, never in workflow JSON. |
| Track A | Every literal is a bound parameter; identifiers are hard-coded. Pydantic rejects unknown enum values and unknown fields. |
| Track B | `sqlglot` AST checks — one statement, SELECT only, one table, no `SELECT *`, email/phone blocked in the projection but allowed in `WHERE`, `LIMIT` injected and capped. |
| Database | `texttosql_ro` with SELECT on one table, read-only transactions, `SET LOCAL statement_timeout`. |
| Errors | 500s return a generic message; connection strings and stack traces stay in the logs. |

Blocklists on raw SQL strings aren't enough — `DROP` inside a string literal is
harmless and `dr/**/op` defeats naive matching. Parsing sidesteps both.

## Two health endpoints, on purpose

`/health/live` doesn't touch the database and is what Render polls. `/health`
does, and is the n8n keep-warm target.

If Render's checker hit the database instead, a Neon outage — or simply running
out of free-tier compute hours — would look like a crashed web service, and
Render would restart the container in a loop while the real fault sat
elsewhere.

Render's paid plan keeps the web service always-on, so the only remaining cold
start is Neon scaling its compute from zero (~1–3s). The keep-warm workflow in
`n8n/` pings `/health` every five minutes to prevent that. Turn it off when
you're not demoing — the free tier is 100 compute hours a month and this holds
compute open around the clock.

## Costs

| | |
|---|---|
| Neon | free — 100 CU-hours, 0.5 GB, 10 branches. 20k contacts ≈ 6 MB. |
| Render | $7/mo starter (the free plan sleeps after 15 min and takes ~50s to wake) |
| GitHub | free |
| n8n Cloud | ~$24/mo starter |
| Anthropic API | ~$5–15/mo at POC volume; evals are most of it |

## Deliberately left out

**A vector database.** For 14 columns with fixed enums, putting the allowed
values in the prompt beats retrieval on accuracy, latency and cost. It earns
its place once you have thousands of distinct raw job titles needing fuzzy
resolution — add it then as a separate resolution step *before* the filter is
built, so you can measure whether it helped.

**Snowflake.** `app/sql_guard.transpile()` converts a validated Postgres query
to Snowflake. If you migrate: run the DDL (swap `GENERATED ALWAYS AS` for a view
or task), `COPY INTO` the same CSV, change the connection. ILIKE and date
arithmetic are the sticking points.

**Lambda.** Was built and then removed in favour of Render. `server/api.py` is a
plain FastAPI app with no host-specific code, so going back is a `Dockerfile` or
a Mangum handler away.

**MCP.** The three HTTP tool nodes could collapse into one n8n MCP Client Tool
node, with schemas served from Python instead of retyped in the n8n UI. Worth
doing once the tool count grows — and the same server would then work in Claude
Desktop.

## Gaps for a real product

- **Entitlements and credits** — who bought which `contact_id`, and dedup so a
  customer isn't sold the same record twice.
- **Suppression lists** — customers upload contacts to exclude.
- **Compliance** — GDPR/CCPA deletions must propagate to already-exported lists.
  `last_verified_at` exists partly for this.
- **Observability** — every NL → SQL → rowcount triple should be logged and
  reviewable. The `trace` on both agents is the hook; right now it only lives in
  memory.
