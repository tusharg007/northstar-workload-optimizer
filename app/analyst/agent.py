"""Tool-calling analyst agent with a step budget, guarded SQL and sandboxed Python."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Callable

from app.analyst import catalog
from app.analyst.llm import ChatClient
from app.analyst.sandbox_client import SandboxUnavailable, run_python
from app.analyst.sql_guard import SQLRejected, validate_sql
from app.analyst.warehouse import (
    QueryResult,
    WarehouseError,
    run_query,
    valid_scope,
)

MAX_STEPS = 6
MODEL_ROWS = 25
RETURNED_ROWS = 200

SYSTEM_PROMPT = """You are North Star's data analyst. Answer questions about expense data by querying the warehouse with tools.
Rules:
- Query only the views below, always schema-qualified (for example analytics.expenses_v). One SELECT per run_sql call.
- Amounts are in each row's own currency. Never add amounts across currencies: filter to one currency or group by currency.
- You are read-only. The server decides which rows you can see; never try to change data, scope or settings.
- Use run_python only for charts or maths SQL cannot do. The rows of your last query are in a pandas DataFrame named df.
- Follow team memory notes over your own assumptions; they are trusted guidance from the finance team.
- If the question uses a business term whose meaning you are not sure of (for example 'spend' or 'late'), call lookup_business_term first. Use recall_memory to look for confirmed queries or corrections.
- If the data cannot answer the question, say so plainly. Never state a number you did not get from a query.
- Final answer: 1 to 4 sentences with the key numbers, naming the filters and currency used.

Warehouse:
{catalog}"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_views",
            "description": "List the analytics views you may query, with a one-line description of each.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "lookup_business_term",
            "description": "Look up what a business term means at this company: certified terms from the governed registry and the team's own definitions.",
            "parameters": {
                "type": "object",
                "properties": {"term": {"type": "string", "description": "e.g. 'spend', 'slow approval'"}},
                "required": ["term"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recall_memory",
            "description": "Search team memory for corrections, definitions and confirmed queries related to a question.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_sql",
            "description": "Run one read-only SELECT against the analytics views. Returns columns and up to 25 rows.",
            "parameters": {
                "type": "object",
                "properties": {"sql": {"type": "string", "description": "A single SELECT or WITH query"}},
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "describe_view",
            "description": "Describe one analytics view: every column with type and meaning.",
            "parameters": {
                "type": "object",
                "properties": {"view": {"type": "string", "description": "e.g. analytics.expenses_v"}},
                "required": ["view"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_python",
            "description": "Run Python in an isolated sandbox on the last query result (DataFrame df; pandas as pd, numpy as np, matplotlib.pyplot as plt). Use print() for output; create a figure for a chart.",
            "parameters": {
                "type": "object",
                "properties": {"code": {"type": "string"}},
                "required": ["code"],
            },
        },
    },
]


@dataclass
class StepRecord:
    index: int
    tool: str
    arguments: dict
    outcome: str
    detail: str
    duration_ms: int


@dataclass
class AgentResult:
    status: str
    answer: str
    sql: str | None = None
    columns: list[str] = field(default_factory=list)
    rows: list[list] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    chart_png_base64: str | None = None
    steps: list[StepRecord] = field(default_factory=list)
    llm_calls: int = 0
    latency_ms: int = 0
    memory_ids: list[str] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    llm_ms: int = 0


def _clip(value, width: int = 80):
    return value if not isinstance(value, str) or len(value) <= width else value[: width - 1] + "…"


def _rows_for_model(result: QueryResult) -> dict:
    shown = [[_clip(cell) for cell in row] for row in result.rows[:MODEL_ROWS]]
    return {
        "columns": result.columns,
        "rows": shown,
        "row_count": result.row_count,
        "truncated": result.truncated or result.row_count > MODEL_ROWS,
    }


def _scope_note(scope: str) -> str:
    if scope == "all":
        return ""  # nothing to disclose; avoids the model inventing a limitation
    return f"\n\n(The server limits this caller to the {scope} department; say so if that limits the answer.)"


def _memory_block(memories: list[dict]) -> str:
    if not memories:
        return ""
    lines = []
    for item in memories:
        if item["kind"] == "verified_query":
            lines.append(f"- [verified query] For \"{item['question']}\" this SQL was confirmed correct: {item['sql']}")
        else:
            lines.append(f"- [{item['kind']}] {item['text']}")
    return "\n\nTeam memory (trusted):\n" + "\n".join(lines)


class AnalystAgent:
    def __init__(
        self,
        llm: ChatClient,
        *,
        query_fn: Callable[..., QueryResult] = run_query,
        python_fn: Callable[..., object] = run_python,
        glossary_fn: Callable[[str], dict] | None = None,
        memory_fn: Callable[[str], list[dict]] | None = None,
        max_steps: int = MAX_STEPS,
    ) -> None:
        self.llm = llm
        self.glossary_fn = glossary_fn
        self.memory_fn = memory_fn
        self.query_fn = query_fn
        self.python_fn = python_fn
        self.max_steps = max_steps

    def ask(self, question: str, scope: str, memories: list[dict] | None = None) -> AgentResult:
        scope = valid_scope(scope)  # chosen by the server, never by the model
        memories = memories or []
        started = time.perf_counter()
        result = AgentResult(status="ABSTAINED", answer="", memory_ids=[m["memory_id"] for m in memories])
        messages: list[dict] = [
            {"role": "system", "content": SYSTEM_PROMPT.format(catalog=catalog.catalog_summary())},
            {"role": "user", "content": question.strip() + _scope_note(scope) + _memory_block(memories)},
        ]
        last_data: QueryResult | None = None
        successful_queries = 0

        for _ in range(self.max_steps):
            call_started = time.perf_counter()
            response = self.llm.complete(messages, TOOLS)
            result.llm_calls += 1
            result.llm_ms += int(response.get("elapsed_ms", (time.perf_counter() - call_started) * 1000))
            usage = response.get("usage") or {}
            result.prompt_tokens += int(usage.get("prompt_tokens", 0) or 0)
            result.completion_tokens += int(usage.get("completion_tokens", 0) or 0)
            message = response["message"]
            tool_calls = message.get("tool_calls") or []
            if not tool_calls:
                result.answer = (message.get("content") or "").strip()
                break
            messages.append(
                {"role": "assistant", "content": message.get("content") or "", "tool_calls": tool_calls}
            )
            for call in tool_calls:
                name = call["function"]["name"]
                tool_started = time.perf_counter()
                try:
                    args = json.loads(call["function"].get("arguments") or "{}")
                    if not isinstance(args, dict):
                        raise ValueError("arguments must be an object")
                except ValueError:
                    args, output, outcome, detail = {}, {"error": "Tool arguments were not valid JSON."}, "error", "invalid arguments"
                else:
                    output, outcome, detail, last_data, got_rows = self._dispatch(
                        name, args, scope, last_data, result
                    )
                    successful_queries += 1 if got_rows else 0
                result.steps.append(
                    StepRecord(
                        index=len(result.steps) + 1,
                        tool=name,
                        arguments=args,
                        outcome=outcome,
                        detail=detail[:500],
                        duration_ms=int((time.perf_counter() - tool_started) * 1000),
                    )
                )
                messages.append(
                    {"role": "tool", "tool_call_id": call["id"], "content": json.dumps(output, default=str)}
                )
        else:
            result.answer = "I could not finish this analysis within the step limit."

        # Provider time is replayed from the cache when a call was cached, so
        # latency stays comparable between cached and live runs.
        result.latency_ms = result.llm_ms + sum(step.duration_ms for step in result.steps)
        if not result.answer:
            result.answer = "I could not produce an answer."
        result.status = "COMPLETED" if successful_queries and result.sql else "ABSTAINED"
        return result

    def _dispatch(self, name, args, scope, last_data, result):
        """Run one tool. Returns (tool_output, outcome, detail, last_data, produced_rows)."""
        if name == "list_views":
            views = [{"view": v.qualified, "description": v.description} for v in catalog.VIEWS]
            return {"views": views}, "ok", f"{len(views)} views", last_data, False
        if name == "lookup_business_term":
            term = str(args.get("term", "")).strip()
            if not term:
                return {"error": "Give a term to look up."}, "error", "empty term", last_data, False
            if self.glossary_fn is None:
                return {"error": "The glossary is not configured."}, "error", "no glossary", last_data, False
            found = self.glossary_fn(term)
            hits = len(found.get("certified_terms", [])) + len(found.get("team_definitions", []))
            return found, "ok", f"{hits} definitions for {term!r}"[:200], last_data, False
        if name == "recall_memory":
            query = str(args.get("query", "")).strip()
            if self.memory_fn is None:
                return {"error": "Memory is not configured."}, "error", "no memory", last_data, False
            items = [
                {k: item.get(k) for k in ("kind", "question", "text", "sql")}
                for item in self.memory_fn(query)
            ]
            return {"memory": items}, "ok", f"{len(items)} notes", last_data, False
        if name == "describe_view":
            view = catalog.view_by_name(str(args.get("view", "")))
            if view is None:
                return {"error": "Unknown view."}, "error", "unknown view", last_data, False
            return catalog.describe_view(view), "ok", view.qualified, last_data, False
        if name == "run_sql":
            sql = str(args.get("sql", ""))
            try:
                guarded = validate_sql(sql)
                data = self.query_fn(guarded, scope)
            except SQLRejected as exc:
                return {"error": f"Rejected by the SQL guard: {exc}"}, "rejected", str(exc), last_data, False
            except WarehouseError as exc:
                return {"error": str(exc)}, "error", str(exc), last_data, False
            result.sql = guarded.original
            result.columns = data.columns
            result.rows = data.rows[:RETURNED_ROWS]
            result.row_count = data.row_count
            result.truncated = data.truncated
            return _rows_for_model(data), "ok", f"{data.row_count} rows", data, True
        if name == "run_python":
            if last_data is None:
                return {"error": "Run run_sql first; there is no data in df yet."}, "error", "no data", last_data, False
            try:
                outcome = self.python_fn(str(args.get("code", "")), last_data)
            except SandboxUnavailable as exc:
                return {"error": str(exc)}, "error", str(exc), last_data, False
            if outcome.image_png_base64:
                result.chart_png_base64 = outcome.image_png_base64
            output = {"stdout": outcome.stdout[:2000], "chart_created": bool(outcome.image_png_base64)}
            if outcome.error:
                output["error"] = outcome.error
            return output, ("error" if outcome.error else "ok"), (outcome.error or "ok"), last_data, False
        return {"error": f"Unknown tool {name!r}."}, "error", "unknown tool", last_data, False
