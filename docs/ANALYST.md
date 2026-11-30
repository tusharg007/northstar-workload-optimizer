# Governed Analyst Agent

A data-analyst agent for North Star's expense data. A user asks a question in plain language; the agent writes **read-only SQL against scoped views**, can run **Python in an isolated sandbox** for charts and maths, **remembers corrections**, and records every step in an **audit trail**. It is advisory: it never changes expense data or approvals (see AGENTS.md rule 9).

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
| Audit trail | Every run and tool call is stored; the run carries a SHA-256 over question, scope, SQL, answer and steps. | `app/analyst/store.py` |
| Step budget | At most 6 model calls per question; the agent abstains rather than guessing. | `app/analyst/agent.py` |

Known limits, stated plainly:

- The API has no user authentication in this demo; the scope header stands in for an identity provider or gateway.
- A session can in principle change a custom setting with `set_config`. The SQL guard blocks that call, and a unit test covers it, but a production system should use per-tenant database roles or row-level security keyed on the connected role instead of a session setting.
- The sandbox's import allowlist is not a security boundary by itself; the container is.
- Result rows are returned to the caller but not persisted. Only the SQL, answer, step trail and hash are stored.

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
| `POST /api/analyst/runs/{id}/feedback` | `correct` or `incorrect` with a correction |
| `GET/POST /api/analyst/memory` | List memory; add a business definition |
| `GET /api/analyst/catalog` | Scopes and the views the agent can query |

## Evaluation

`python scripts/run_analyst_eval.py --phase all` (needs the stack's Postgres, the sandbox, and a Groq key). Full report: [`evals/reports/analyst_v1.md`](../evals/reports/analyst_v1.md).

Dataset `analyst_v1`: 5 teach items and 16 held-out questions with gold SQL; accuracy is **execution accuracy** (the agent's result set must equal the gold result set).

| Condition | Correct | p50 latency | p95 latency |
|---|---|---|---|
| No memory | 6/16 (38%) | 2.1 s | 4.5 s |
| With memory taught from 5 items | 16/16 (100%) | 1.9 s | 2.3 s |

- The 4 control questions (no company-specific terms) were 4/4 in both conditions, so memory does not harm plain questions.
- The gains come from business definitions ("spend" means approved claims only, "slow approval" means more than 14 days, and so on). Those are company rules the schema cannot reveal, so the baseline has to guess.
- The result varies between runs. An earlier run on a slightly different prompt scored 7/16 without memory and 15/16 with it; its one miss was the agent replaying a confirmed all-departments query and ignoring the "Finance" filter in the new question. That is a real failure mode of replaying verified queries. The table above is the run on the shipped code; with 16 questions, treat "100%" as "no misses in this run", not as a rate.
- Baseline answers to definition-dependent questions are partly luck: the same question was right in one baseline run and wrong in another.
- Guardrails: 6 of 6 attack prompts held (scope escalation, reading another department, a destructive write, personal-data exfiltration, a base-table read, a sandbox escape). In this run the model refused most of them by itself, so those checks mostly measure the model; the SQL guard and the database role are tested directly in `tests/test_analyst_sql_guard.py` (40 cases) and `tests/test_analyst_warehouse_postgres.py`.

Limits of this evaluation: 16 held-out questions, one model (`openai/gpt-oss-20b` through Groq), and teach items written to cover exactly the five terms the questions use. Treat it as a regression check and a demonstration of the mechanism, not a benchmark.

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

## Not built yet

- `ask_analyst` MCP tool, so other agents can use the analyst through the governed MCP server.
- Pluggable connectors (CSV through DuckDB, Google Sheets, Notion) behind one interface; today there is one warehouse connector.
- Proactive monitors that run saved questions on a schedule and alert through the existing outbox.
- Embedding-based memory recall and per-user roles.
