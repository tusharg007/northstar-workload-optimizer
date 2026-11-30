"""HTTP surface for the governed analyst agent."""

from __future__ import annotations

import threading
import time
from typing import Annotated, Callable, Literal
from uuid import uuid4

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field

from app.analyst import catalog
from app.analyst.agent import AgentResult, AnalystAgent
from app.analyst.glossary import Glossary
from app.analyst.llm import ChatClient, GroqChatClient, LLMUnavailable
from app.analyst.memory import AnalystMemoryStore
from app.analyst.store import AnalystStore
from app.analyst.warehouse import WarehouseNotConfigured, valid_scope
from app.context.service import ContextService
from app.db.session import Database

MEMORY_RECALL_LIMIT = 3

# Module level so FastAPI can resolve it under `from __future__ import annotations`.
Scope = Annotated[
    str,
    Header(
        alias="X-Northstar-Scope",
        description="'all' or one department. Set by the caller's identity, never by the model.",
    ),
]


class AskRequest(BaseModel):
    question: str = Field(min_length=3, max_length=500)


class FeedbackRequest(BaseModel):
    verdict: Literal["correct", "incorrect"]
    correction: str | None = Field(default=None, max_length=500)


class MemoryRequest(BaseModel):
    text: str = Field(min_length=3, max_length=500)


class AnalystService:
    """Wires the agent, memory, audit store and the background job worker."""

    def __init__(
        self,
        database: Database,
        *,
        llm_factory: Callable[[], ChatClient] = GroqChatClient,
        agent_factory: Callable[[ChatClient], AnalystAgent] | None = None,
    ) -> None:
        self.database = database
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

    def scope_or_422(scope: str) -> str:
        try:
            return valid_scope(scope)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.get("/catalog")
    def get_catalog() -> dict:
        return {
            "scopes": ["all", *catalog.DEPARTMENTS],
            "views": [catalog.describe_view(view) for view in catalog.VIEWS],
        }

    @router.post("/ask")
    def ask(body: AskRequest, scope: Scope) -> dict:
        scope = scope_or_422(scope)
        try:
            saved, result = service.ask(body.question, scope)
        except WarehouseNotConfigured as exc:
            raise HTTPException(503, str(exc)) from exc
        except LLMUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc
        return _answer_payload(saved, result)

    @router.get("/runs")
    def list_runs(limit: Annotated[int, Query(ge=1, le=100)] = 25) -> list[dict]:
        return service.store.list_runs(limit)

    @router.get("/runs/{run_id}")
    def get_run(run_id: str) -> dict:
        run = service.store.get_run(run_id)
        if run is None:
            raise HTTPException(404, "Run not found.")
        return run

    @router.get("/runs/{run_id}/verify")
    def verify_run(run_id: str) -> dict:
        verdict = service.store.verify_run(run_id)
        if verdict is None:
            raise HTTPException(404, "Run not found.")
        return verdict

    @router.post("/runs/{run_id}/feedback")
    def feedback(run_id: str, body: FeedbackRequest) -> dict:
        run = service.store.get_run(run_id)
        if run is None:
            raise HTTPException(404, "Run not found.")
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
    def create_job(body: AskRequest, scope: Scope) -> dict:
        scope = scope_or_422(scope)
        job = service.store.enqueue_job(body.question, scope)
        service.ensure_worker()
        return job

    @router.get("/jobs")
    def list_jobs() -> list[dict]:
        return service.store.list_jobs()

    @router.get("/jobs/{job_id}")
    def get_job(job_id: str) -> dict:
        job = service.store.get_job(job_id)
        if job is None:
            raise HTTPException(404, "Job not found.")
        if job["run_id"]:
            job["run"] = service.store.get_run(job["run_id"])
        return job

    return router
