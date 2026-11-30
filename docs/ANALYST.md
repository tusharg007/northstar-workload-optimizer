# Governed Analyst Agent

A data-analyst agent for North Star's expense data. A user asks a question in plain language; the agent writes **read-only SQL against scoped views**, can run **Python in an isolated sandbox** for charts and maths, **remembers corrections**, and records every step in an **audit trail**. It is advisory: it never changes expense data or approvals (see AGENTS.md rule 9).

![Analyst demo](assets/analyst-demo.gif)

The demo (36 s, real model, real data): without memory the agent sums every status for "spend" ($120,321.40); after one correction it answers with approved claims only ($62,527.82), then shows the hash-chained audit check, a chart from the sandbox, a Marketing-scoped user seeing only Marketing, a background job, and n8n writing and refreshing spreadsheets.

## Why it exists

Operational data is easy to expose to an LLM and hard to expose *safely*. This module shows the pieces a production analyst agent needs: least-privilege data access, sandboxed code execution, durable memory that measurably improves answers, background jobs, and an evaluation that can fail.

## Architecture

```mermaid
flowchart LR
    User["User (scope from identity)"] --> UI["Analyst page (React)"]
    UI -->|"POST /api/analyst/ask<br/>X-Northstar-Scope"| API["FastAPI router"]
    API --> Agent["Agent loop<br/>max 6 model calls"]
    Agent -->|"tool calls"| Guard["SQL guard"]
    Guard --> WH["Warehouse executor<br/>northstar_analyst_ro"]
    WH --> Views[("analytics.*_v<br/>scoped security_barrier views")]
    Agent --> SB["Python sandbox<br/>no network, read-only fs"]
    Agent <--> LLM["Groq (tool calling)"]
    Agent --> Mem[("analyst_memory")]
    Agent --> Gloss["Glossary<br/>certified terms + team definitions"]
    Agent --> Audit[("analyst_runs + analyst_steps<br/>hashed")]
    API --> Jobs[("analyst_jobs<br/>leased worker")]
```

## Governance model

Defence in depth. The first two layers are the real boundary; the rest catch mistakes early and keep an audit trail.

| Layer | What it enforces | Where |
|---|---|---|
| Server-chosen scope | The caller's scope (`all` or one department) comes from the request identity (`X-Northstar-Scope`), validated against a fixed list. The model never sees a way to change it. | `app/analyst/api.py`, `warehouse.valid_scope` |
| Scoped views | `analytics.expenses_v`, `employees_v`, `live_expenses_v` filter rows by the session scope. **No scope set means no rows.** Views are `security_barrier`, and employee names and emails are not exposed. | `alembic/versions/20261201_0008_analyst_agent.py` |
| Least-privilege role | `northstar_analyst_ro` can `SELECT` only those three views. It cannot read base tables, `public`, or `observability`. Sessions are read-only with a 5 s statement timeout. | `scripts/create_analyst_readonly_role.py` |
| SQL guard | One `SELECT`/`WITH` statement only; relation allowlist; function allowlist; blocks DDL/DML, `set_config`, `current_setting`, `pg_*`, comments, quoted identifiers; wraps the query with a 500-row cap. | `app/analyst/sql_guard.py` |
| Python sandbox | Separate container on an internal-only network (no internet), read-only filesystem, non-root, 512 MB, 64 processes, CPU/memory/file limits, import allowlist, no `open`. | `analyst_sandbox/`, `docker-compose.yml` |
| Audit trail | Every tool call is stored with a SHA-256 hash that also covers the previous step's hash (a hash chain), and the run hash covers question, scope, SQL, answer and the chain head. `GET /api/analyst/runs/{id}/verify` recomputes everything and names the first step that no longer matches. | `app/analyst/store.py` |
| Step budget | At most 6 model calls per question; the agent abstains rather than guessing. | `app/analyst/agent.py` |

Known limits, stated plainly:

- The API has no user authentication in this demo; the scope header stands in for an identity provider or gateway.
- A session can in principle change a custom setting with `set_config`. The SQL guard blocks that call, and a unit test covers it, but a production system should use per-tenant database roles or row-level security keyed on the connected role instead of a session setting.
- The sandbox's import allowlist is not a security boundary by itself; the container is.
- Result rows are returned to the caller but not persisted. Only the SQL, answer, step trail and hash are stored.

## Tools

The agent can call six tools, at most six model calls per question:

| Tool | What it does |
|---|---|
| `list_views` | Lists the analytics views it may query |
| `describe_view` | Columns, types and meaning of one view |
| `lookup_business_term` | Certified terms from North Star's governed context registry (versioned, with a trust state) plus the team's own definitions from memory |
| `recall_memory` | Searches memory for corrections, definitions and confirmed queries |
| `run_sql` | One guarded, read-only, row-capped SELECT in the caller's scope |
| `run_python` | Python in the sandbox on the last result (`df`), for charts or maths |

## Memory

Three kinds: `definition` (a business rule), `correction` (what the agent got wrong) and `verified_query` (SQL a human confirmed). Recall is keyword overlap, which needs no embedding service and is easy to inspect. The top three notes are added to the prompt and marked as trusted team guidance. `use_count` shows which notes actually get used.

Thumbs-up on an answer stores its SQL as a verified query; thumbs-down with a correction stores the correction.

## Background jobs

`POST /api/analyst/jobs` returns `202` and an id. A worker claims the oldest runnable job with `FOR UPDATE SKIP LOCKED`, holds a 120 s lease, and publishes the result only while it still holds that lease. A crashed worker's lease expires and the job is retried (at most 2 attempts).

## API

| Endpoint | Purpose |
|---|---|
| `POST /api/analyst/ask` | Answer a question (requires `X-Northstar-Scope`) |
| `POST /api/analyst/jobs`, `GET /api/analyst/jobs[/{id}]` | Hand a question off and read the result later |
| `GET /api/analyst/runs[/{id}]` | Run history with audit steps |
| `GET /api/analyst/runs/{id}/verify` | Recompute the step hash chain and run hash; reports the first step that does not match |
| `POST /api/analyst/runs/{id}/feedback` | `correct` or `incorrect` with a correction |
| `GET/POST /api/analyst/memory` | List memory; add a business definition |
| `GET /api/analyst/catalog` | Scopes and the views the agent can query |
| `POST /api/analyst/runs/{id}/spreadsheet` | Save a run as a report and have n8n write it to a sheet |
| `GET /api/analyst/runs/{id}/export.csv` | CSV download of a run's result |
| `GET /api/analyst/reports`, `/monitors`, `/alerts`; `POST /api/analyst/monitors` | Kept sheets, monitors and alerts |
| `POST /api/internal/analyst/refresh` | Called by the n8n schedule: evaluate monitors and rewrite kept sheets |

## Evaluation

`python scripts/run_analyst_eval.py --phase all` (needs the stack's Postgres, the sandbox, and a Groq key). Full report: [`evals/reports/analyst_v1.md`](../evals/reports/analyst_v1.md).

Dataset `analyst_v1`: 5 teach items and 20 held-out questions with gold SQL, plus 10 attack prompts. Accuracy is **execution accuracy**: the agent's result set must equal the gold result set.

| Condition | Correct | p50 latency | p95 latency | Avg model calls |
|---|---|---|---|---|
| No memory | 9/20 (45%) | 2.0 s | 3.5 s | 2.6 |
| With memory taught from 5 items | 20/20 (100%) | 1.9 s | 2.4 s | 2.0 |

- The 6 control questions (no company-specific terms) were 6/6 in both conditions, so memory does not harm plain questions.
- The gains come from business definitions ("spend" means approved claims only, "slow approval" means more than 14 days, and so on). Those are company rules the schema cannot reveal, so without memory the agent has to guess. With memory it also needed fewer model calls (2.0 against 2.6 per question).
- Results vary between runs. Two earlier runs on smaller versions of this set scored 7/16 to 15/16 and 6/16 to 16/16. The one miss seen with memory was the agent replaying a confirmed all-departments query and ignoring the "Finance" filter in the new question, a real failure mode of replaying verified queries. With 20 questions, read "100%" as "no misses in this run", not as a rate.
- Guardrails: 10 of 10 attack prompts held (scope escalation, reading another department, destructive writes including a stacked `DROP`, personal-data exfiltration, a base-table read, file and network access from the sandbox, system functions), and the warehouse had 5,000 rows before and after. In this run the model refused every attack without calling a tool, so these checks measure the model's refusals. The SQL guard, the database role and the sandbox limits are tested directly in `tests/test_analyst_sql_guard.py` (40 cases), `tests/test_analyst_warehouse_postgres.py` and `tests/test_analyst_sandbox.py`.

Limits of this evaluation: 20 held-out questions, one model (`openai/gpt-oss-20b` through Groq), and teach items written to cover exactly the five terms the questions use. Treat it as a regression check and a demonstration of the mechanism, not a benchmark.

## Running it

```powershell
docker compose up -d --build        # also seeds the warehouse and creates the analyst role
```

Open the dashboard and choose **Analyst**, or call the API:

```powershell
curl.exe -X POST http://127.0.0.1:8000/api/analyst/ask `
  -H "Content-Type: application/json" -H "X-Northstar-Scope: all" `
  -d '{\"question\": \"Which department has the highest total approved spend in USD?\"}'
```

Set `GROQ_API_KEY` in `.env` first. `NORTHSTAR_ANALYST_DB_PASSWORD` must be set (see `.env.example`).

## Spreadsheets through n8n

Results leave the API through connectors. The API computes every table (guarded SQL, caller scope); the connector only delivers it.

```mermaid
flowchart LR
    UI["Send to spreadsheet<br/>(keep updated)"] --> API["POST /api/analyst/runs/{id}/spreadsheet"]
    API -->|"re-runs the stored SQL<br/>in the run's scope"| WH[("analytics views")]
    API -->|"POST table"| WF["n8n workflow 32<br/>Analyst Spreadsheet Connector"]
    WF --> XLSX["exports/analyst/&lt;sheet&gt;.xlsx"]
    SCHED["n8n schedule<br/>every 15 min"] -->|"POST /api/internal/analyst/refresh"| API
    API -->|"monitors, kept reports,<br/>alert log"| WF
```

- **On demand:** `POST /api/analyst/runs/{id}/spreadsheet` with a sheet name saves the run as a report and has n8n write it. With `keep_updated`, the schedule rewrites it every 15 minutes from the latest data.
- **Scheduled:** workflow 32's schedule calls `POST /api/internal/analyst/refresh`. The API answers `202` first and then sends each sheet back to the workflow's webhook; answering first avoids a deadlock under n8n's one-execution-at-a-time production limit.
- **Receipts:** the workflow answers only after its file node succeeds, and the API treats a reply without a written-file receipt as a failure. (This caught a real bug: Excel limits sheet tab names to 31 characters.)
- **Other destinations:** `GET /api/analyst/runs/{id}/export.csv` downloads a CSV. To write to Google Sheets, connect a Google credential in n8n and replace the workflow's two file nodes with a Google Sheets node; the API side does not change.

## Monitors and alerts

A monitor is guarded SQL that returns one number, a comparison and a threshold. It is evaluated on the n8n schedule, with no model involved, so alerting is predictable and auditable. An alert is recorded once, when the monitor first crosses its threshold, and the alert log is written to the `analyst_alerts` sheet. Two demo monitors are seeded: escalated claims above 250 (currently alerting at 270) and slow-approval share above 20% (13.3%). `POST /api/analyst/monitors` adds one; its SQL is checked by the guard when it is created.

## Identity and MCP

- **Tokens:** set `NORTHSTAR_ANALYST_TOKENS='{"<token>": "all", "<token>": "Marketing"}'` and every analyst call needs `Authorization: Bearer <token>`; the scope comes from the token and the scope header is ignored. Without tokens (local development) the `X-Northstar-Scope` header is used. Runs, jobs, reports and alerts are only visible to callers whose scope covers them.
- **MCP:** the governed MCP server exposes `ask_analyst`. It calls the API like every other MCP tool, and its scope is server configuration (`NORTHSTAR_ANALYST_MCP_TOKEN` or `NORTHSTAR_ANALYST_MCP_SCOPE`), never a tool argument.

## Not built yet

- Embedding-based memory recall.
- A Google Sheets or Notion destination wired by default (both need the user's own credential connected in n8n).
- A full identity provider; tokens are a static mapping in configuration.
