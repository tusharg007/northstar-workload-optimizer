"""HTTP surface for the governed analyst agent."""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Annotated, Callable, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from app.analyst import catalog
from app.analyst.agent import AgentResult, AnalystAgent
from app.analyst.automation import AnalystAutomation
from app.analyst.connectors import ConnectorUnavailable, N8nSpreadsheetConnector, SpreadsheetConnector, to_csv
from app.analyst.sql_guard import SQLRejected, validate_sql
from app.analyst.glossary import Glossary
from app.analyst.llm import ChatClient, GroqChatClient, LLMUnavailable
from app.analyst.memory import AnalystMemoryStore
from app.analyst.store import AnalystStore
from app.analyst.warehouse import WarehouseError, WarehouseNotConfigured, run_query, valid_scope
from app.context.service import ContextService
from app.db.session import Database

MEMORY_RECALL_LIMIT = 3

ScopeHeader = Annotated[
    str | None,
    Header(
        alias="X-Northstar-Scope",
        description="Local development only: 'all' or one department. Ignored when tokens are configured.",
    ),
]
AuthHeader = Annotated[str | None, Header(alias="Authorization")]


def _token_scopes() -> dict[str, str]:
    """NORTHSTAR_ANALYST_TOKENS='{"<token>": "all", "<token>": "Marketing"}' turns on token mode."""
    raw = os.getenv("NORTHSTAR_ANALYST_TOKENS", "").strip()
    if not raw:
        return {}
    try:
        mapping = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("NORTHSTAR_ANALYST_TOKENS must be a JSON object") from exc
    return {str(token): valid_scope(str(scope)) for token, scope in mapping.items()}


def _resolve_scope(authorization: str | None, header_scope: str | None, *, required: bool) -> str:
    tokens = _token_scopes()
    if tokens:
        token = (authorization or "").removeprefix("Bearer ").strip()
        if token not in tokens:
            raise HTTPException(401, "A valid analyst token is required.")
        return tokens[token]
    if header_scope is None:
        if required:
            raise HTTPException(422, "X-Northstar-Scope header is required.")
        return "all"  # local development default for read-only views
    try:
        return valid_scope(header_scope)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def caller_scope(authorization: AuthHeader = None, scope: ScopeHeader = None) -> str:
    """Scope for endpoints that run queries: never defaulted."""
    return _resolve_scope(authorization, scope, required=True)


def reader_scope(authorization: AuthHeader = None, scope: ScopeHeader = None) -> str:
    """Scope for reading history; defaults to 'all' only in local development."""
    return _resolve_scope(authorization, scope, required=False)


CallerScope = Annotated[str, Depends(caller_scope)]
ReaderScope = Annotated[str, Depends(reader_scope)]


def _visible(caller: str, owner_scope: str) -> bool:
    return caller == "all" or caller == owner_scope


class AskRequest(BaseModel):
    question: str = Field(min_length=3, max_length=500)


class FeedbackRequest(BaseModel):
    verdict: Literal["correct", "incorrect"]
    correction: str | None = Field(default=None, max_length=500)


class MemoryRequest(BaseModel):
    text: str = Field(min_length=3, max_length=500)


class ExportRequest(BaseModel):
    sheet: str = Field(min_length=1, max_length=64)
    keep_updated: bool = True


class MonitorRequest(BaseModel):
    name: str = Field(min_length=3, max_length=128)
    sql: str = Field(min_length=10, max_length=4000)
    comparison: Literal[">", ">=", "<", "<="]
    threshold: float


class AnalystService:
    """Wires the agent, memory, audit store and the background job worker."""

    def __init__(
        self,
        database: Database,
        *,
        llm_factory: Callable[[], ChatClient] = GroqChatClient,
        agent_factory: Callable[[ChatClient], AnalystAgent] | None = None,
        connector: SpreadsheetConnector | None = None,
    ) -> None:
        self.database = database
        self.automation = AnalystAutomation(database, connector or N8nSpreadsheetConnector())
        self.last_refresh: dict | None = None
        self.store = AnalystStore(database)
        self.memory = AnalystMemoryStore(database)
        self.glossary = Glossary(ContextService(database), self.memory.recall)
        self._llm_factory = llm_factory
        self._agent_factory = agent_factory or (
            lambda llm: AnalystAgent(
                llm,
                glossary_fn=self.glossary.lookup,
                memory_fn=lambda query: self.memory.recall(query, 5),
            )
        )
        self._worker: threading.Thread | None = None
        self._stop = threading.Event()
        self._worker_lock = threading.Lock()
        self.worker_id = f"analyst-worker-{uuid4().hex[:8]}"

    def ask(self, question: str, scope: str, *, use_memory: bool = True) -> tuple[dict, AgentResult]:
        scope = valid_scope(scope)
        memories = self.memory.recall(question, MEMORY_RECALL_LIMIT) if use_memory else []
        agent = self._agent_factory(self._llm_factory())
        result = agent.ask(question, scope, memories)
        saved = self.store.save_run(question, scope, result)
        return saved, result

    # ----- background jobs -------------------------------------------
    def ensure_worker(self) -> None:
        with self._worker_lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._stop.clear()
            self._worker = threading.Thread(target=self._loop, name=self.worker_id, daemon=True)
            self._worker.start()

    def stop(self) -> None:
        self._stop.set()

    def refresh_in_background(self) -> bool:
        """Run the scheduled refresh off the request thread.

        n8n triggers the refresh and the refresh writes sheets back through an
        n8n webhook; answering first avoids a deadlock under n8n's
        one-execution-at-a-time production limit.
        """
        def run() -> None:
            try:
                self.last_refresh = self.automation.refresh()
            except Exception as exc:  # noqa: BLE001 - keep the API alive
                self.last_refresh = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:300]}

        threading.Thread(target=run, name="analyst-refresh", daemon=True).start()
        return True

    def _loop(self) -> None:
        while not self._stop.is_set():
            job = self.store.claim_job(self.worker_id)
            if job is None:
                time.sleep(1.0)
                continue
            try:
                saved, _ = self.ask(job["question"], job["scope"])
                self.store.finish_job(job["job_id"], self.worker_id, run_id=saved["run_id"], error=None)
            except Exception as exc:  # noqa: BLE001 - a bad job must not kill the worker
                self.store.finish_job(job["job_id"], self.worker_id, run_id=None, error=f"{type(exc).__name__}: {exc}")


def _answer_payload(saved: dict, result: AgentResult) -> dict:
    return {
        **saved,
        "columns": result.columns,
        "rows": result.rows,
        "truncated": result.truncated,
        "chart_png_base64": result.chart_png_base64,
        "memory_used": result.memory_ids,
        "tokens": {"prompt": result.prompt_tokens, "completion": result.completion_tokens},
    }


def create_analyst_router(service: AnalystService) -> APIRouter:
    router = APIRouter(prefix="/api/analyst", tags=["analyst"])
    internal = APIRouter(prefix="/api/internal/analyst", tags=["analyst-internal"])

    def visible_run_or_404(run_id: str, caller: str) -> dict:
        run = service.store.get_run(run_id)
        if run is None or not _visible(caller, run["scope"]):
            raise HTTPException(404, "Run not found.")
        return run

    @router.get("/catalog")
    def get_catalog() -> dict:
        return {
            "scopes": ["all", *catalog.DEPARTMENTS],
            "views": [catalog.describe_view(view) for view in catalog.VIEWS],
        }

    @router.post("/ask")
    def ask(body: AskRequest, scope: CallerScope) -> dict:
        try:
            saved, result = service.ask(body.question, scope)
        except WarehouseNotConfigured as exc:
            raise HTTPException(503, str(exc)) from exc
        except LLMUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc
        return _answer_payload(saved, result)

    @router.get("/runs")
    def list_runs(caller: ReaderScope, limit: Annotated[int, Query(ge=1, le=100)] = 25) -> list[dict]:
        return [run for run in service.store.list_runs(limit) if _visible(caller, run["scope"])]

    @router.get("/runs/{run_id}")
    def get_run(run_id: str, caller: ReaderScope) -> dict:
        return visible_run_or_404(run_id, caller)

    @router.get("/runs/{run_id}/verify")
    def verify_run(run_id: str, caller: ReaderScope) -> dict:
        visible_run_or_404(run_id, caller)
        return service.store.verify_run(run_id)

    @router.get("/runs/{run_id}/export.csv", response_class=PlainTextResponse)
    def export_csv(run_id: str, caller: CallerScope) -> PlainTextResponse:
        run = visible_run_or_404(run_id, caller)
        if not run["sql"]:
            raise HTTPException(409, "This run produced no SQL to export.")
        try:
            data = run_query(validate_sql(run["sql"]), run["scope"])
        except (SQLRejected, WarehouseError, WarehouseNotConfigured) as exc:
            raise HTTPException(503, str(exc)) from exc
        return PlainTextResponse(
            to_csv(data.columns, data.rows),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="analyst-{run_id[:8]}.csv"'},
        )

    @router.post("/runs/{run_id}/spreadsheet")
    def export_to_spreadsheet(run_id: str, body: ExportRequest, caller: CallerScope) -> dict:
        visible_run_or_404(run_id, caller)
        try:
            report = service.automation.save_report_from_run(run_id, body.sheet, body.keep_updated)
            receipt = service.automation.export_report(report["report_id"])
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ConnectorUnavailable as exc:
            raise HTTPException(502, str(exc)) from exc
        except (WarehouseError, WarehouseNotConfigured) as exc:
            raise HTTPException(503, str(exc)) from exc
        return {"report": report, "receipt": receipt}

    @router.post("/runs/{run_id}/feedback")
    def feedback(run_id: str, body: FeedbackRequest, caller: ReaderScope) -> dict:
        run = visible_run_or_404(run_id, caller)
        if body.verdict == "correct":
            if not run["sql"]:
                raise HTTPException(409, "This run produced no SQL to remember.")
            item = service.memory.add(
                "verified_query",
                f"Confirmed answer for: {run['question']}",
                question=run["question"],
                sql=run["sql"],
                source_run_id=run_id,
            )
        else:
            if not body.correction or not body.correction.strip():
                raise HTTPException(422, "Tell the analyst what the correct reading is.")
            item = service.memory.add(
                "correction",
                body.correction,
                question=run["question"],
                source_run_id=run_id,
            )
        return {"memory": item}

    @router.get("/memory")
    def list_memory() -> list[dict]:
        return service.memory.list()

    @router.post("/memory", status_code=201)
    def add_definition(body: MemoryRequest) -> dict:
        return service.memory.add("definition", body.text)

    @router.post("/jobs", status_code=202)
    def create_job(body: AskRequest, scope: CallerScope) -> dict:
        job = service.store.enqueue_job(body.question, scope)
        service.ensure_worker()
        return job

    @router.get("/jobs")
    def list_jobs(caller: ReaderScope) -> list[dict]:
        return [job for job in service.store.list_jobs() if _visible(caller, job["scope"])]

    @router.get("/jobs/{job_id}")
    def get_job(job_id: str, caller: ReaderScope) -> dict:
        job = service.store.get_job(job_id)
        if job is None or not _visible(caller, job["scope"]):
            raise HTTPException(404, "Job not found.")
        if job["run_id"]:
            job["run"] = service.store.get_run(job["run_id"])
        return job

    # ----- spreadsheets, monitors and alerts -------------------------------
    @router.get("/reports")
    def list_reports(caller: ReaderScope) -> list[dict]:
        return [r for r in service.automation.list_reports() if _visible(caller, r["scope"])]

    @router.get("/monitors")
    def list_monitors(caller: ReaderScope) -> list[dict]:
        return [m for m in service.automation.list_monitors() if _visible(caller, m["scope"])]

    @router.post("/monitors", status_code=201)
    def add_monitor(body: MonitorRequest, scope: CallerScope) -> dict:
        try:
            return service.automation.add_monitor(body.name, body.sql, scope, body.comparison, body.threshold)
        except (SQLRejected, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.get("/alerts")
    def list_alerts(caller: ReaderScope) -> list[dict]:
        scopes = {m["monitor_id"]: m["scope"] for m in service.automation.list_monitors()}
        return [a for a in service.automation.list_alerts() if _visible(caller, scopes.get(a["monitor_id"], "all"))]

    @internal.post("/refresh", status_code=202)
    def refresh() -> dict:
        """Called by the n8n schedule: evaluate monitors and rewrite every kept sheet."""
        service.refresh_in_background()
        return {"status": "accepted"}

    @internal.get("/refresh/last")
    def last_refresh() -> dict:
        return service.last_refresh or {"status": "never_run"}

    parent = APIRouter()
    parent.include_router(router)
    parent.include_router(internal)
    return parent
