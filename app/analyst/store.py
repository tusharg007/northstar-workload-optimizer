"""Persistence for analyst runs, audit steps and background jobs."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

from sqlalchemy import or_, select

from app.analyst.agent import AgentResult
from app.context.hashing import sha256_content
from app.db.base import utc_now
from app.db.models import AnalystJob, AnalystRun, AnalystStep
from app.db.session import Database

LEASE_SECONDS = 120
MAX_ATTEMPTS = 2


def step_hash(step: dict, previous: str) -> str:
    """Each step's hash covers its content and the previous step's hash."""
    return sha256_content(
        {
            "index": step["index"],
            "tool": step["tool"],
            "arguments": step["arguments"],
            "outcome": step["outcome"],
            "detail": step["detail"],
            "previous": previous,
        }
    )


def run_fingerprint(question: str, scope: str, sql: str | None, answer: str, chain_head: str) -> dict:
    return {"question": question, "scope": scope, "sql": sql, "answer": answer, "steps_head": chain_head}


def _run_view(run: AnalystRun, steps: list[AnalystStep] | None = None) -> dict:
    view = {
        "run_id": run.run_id,
        "scope": run.scope,
        "question": run.question,
        "status": run.status,
        "answer": run.answer,
        "sql": run.sql_text,
        "row_count": run.row_count,
        "steps_used": run.steps_used,
        "latency_ms": run.latency_ms,
        "memory_ids": run.memory_ids,
        "run_hash": run.run_hash,
        "created_at": run.created_at.isoformat() if run.created_at else None,
    }
    if steps is not None:
        view["steps"] = [
            {
                "index": s.step_index,
                "tool": s.tool,
                "arguments": s.arguments,
                "outcome": s.outcome,
                "detail": s.detail,
                "duration_ms": s.duration_ms,
                "step_hash": s.step_hash,
            }
            for s in steps
        ]
    return view


def _job_view(job: AnalystJob) -> dict:
    return {
        "job_id": job.job_id,
        "status": job.status,
        "question": job.question,
        "scope": job.scope,
        "run_id": job.run_id,
        "error": job.error,
        "attempt_count": job.attempt_count,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
    }


class AnalystStore:
    def __init__(self, database: Database) -> None:
        self.database = database

    # ----- runs -------------------------------------------------------
    def save_run(self, question: str, scope: str, result: AgentResult) -> dict:
        run_id = str(uuid4())
        chain: list[str] = []
        previous = ""
        for s in result.steps:
            previous = step_hash(
                {"index": s.index, "tool": s.tool, "arguments": s.arguments, "outcome": s.outcome, "detail": s.detail},
                previous,
            )
            chain.append(previous)
        fingerprint = run_fingerprint(question, scope, result.sql, result.answer, previous)
        with self.database.transaction() as session:
            run = AnalystRun(
                run_id=run_id,
                scope=scope,
                question=question,
                status=result.status,
                answer=result.answer,
                sql_text=result.sql,
                row_count=result.row_count,
                steps_used=result.llm_calls,
                latency_ms=result.latency_ms,
                memory_ids=result.memory_ids,
                run_hash=sha256_content(fingerprint),
            )
            session.add(run)
            session.flush()
            rows = []
            for step, digest in zip(result.steps, chain):
                row = AnalystStep(
                    run_id=run_id,
                    step_index=step.index,
                    tool=step.tool,
                    arguments=step.arguments,
                    outcome=step.outcome,
                    detail=step.detail,
                    duration_ms=step.duration_ms,
                    step_hash=digest,
                )
                session.add(row)
                rows.append(row)
            session.flush()
            return _run_view(run, rows)

    def verify_run(self, run_id: str) -> dict | None:
        """Recompute the step chain and the run hash from what is stored."""
        with self.database.session() as session:
            run = session.get(AnalystRun, run_id)
            if run is None:
                return None
            steps = session.scalars(
                select(AnalystStep).where(AnalystStep.run_id == run_id).order_by(AnalystStep.step_index)
            ).all()
            previous, first_bad = "", None
            for s in steps:
                expected = step_hash(
                    {"index": s.step_index, "tool": s.tool, "arguments": s.arguments, "outcome": s.outcome, "detail": s.detail},
                    previous,
                )
                if first_bad is None and expected != s.step_hash:
                    first_bad = s.step_index
                previous = expected
            run_ok = sha256_content(
                run_fingerprint(run.question, run.scope, run.sql_text, run.answer, previous)
            ) == run.run_hash
            return {
                "run_id": run_id,
                "valid": run_ok and first_bad is None,
                "run_hash_valid": run_ok,
                "steps_checked": len(steps),
                "first_invalid_step": first_bad,
                "run_hash": run.run_hash,
            }

    def get_run(self, run_id: str) -> dict | None:
        with self.database.session() as session:
            run = session.get(AnalystRun, run_id)
            if run is None:
                return None
            steps = session.scalars(
                select(AnalystStep).where(AnalystStep.run_id == run_id).order_by(AnalystStep.step_index)
            ).all()
            return _run_view(run, list(steps))

    def list_runs(self, limit: int = 25) -> list[dict]:
        with self.database.session() as session:
            rows = session.scalars(
                select(AnalystRun).order_by(AnalystRun.created_at.desc()).limit(limit)
            ).all()
            return [_run_view(run) for run in rows]

    # ----- jobs -------------------------------------------------------
    def enqueue_job(self, question: str, scope: str) -> dict:
        with self.database.transaction() as session:
            job = AnalystJob(job_id=str(uuid4()), question=question, scope=scope, status="PENDING")
            session.add(job)
            session.flush()
            return _job_view(job)

    def get_job(self, job_id: str) -> dict | None:
        with self.database.session() as session:
            job = session.get(AnalystJob, job_id)
            return _job_view(job) if job else None

    def list_jobs(self, limit: int = 25) -> list[dict]:
        with self.database.session() as session:
            rows = session.scalars(
                select(AnalystJob).order_by(AnalystJob.created_at.desc()).limit(limit)
            ).all()
            return [_job_view(job) for job in rows]

    def claim_job(self, worker_id: str) -> dict | None:
        """Lease the oldest runnable job; concurrent workers never claim the same one."""
        now = utc_now()
        with self.database.transaction() as session:
            job = session.scalars(
                select(AnalystJob)
                .where(
                    or_(
                        AnalystJob.status == "PENDING",
                        (AnalystJob.status == "RUNNING") & (AnalystJob.lease_expires_at < now),
                    ),
                    AnalystJob.attempt_count < MAX_ATTEMPTS,
                )
                .order_by(AnalystJob.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            ).first()
            if job is None:
                return None
            job.status = "RUNNING"
            job.lease_owner = worker_id
            job.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
            job.attempt_count += 1
            session.flush()
            return _job_view(job)

    def finish_job(self, job_id: str, worker_id: str, *, run_id: str | None, error: str | None) -> bool:
        """Publish a result only while this worker still holds the lease."""
        now = utc_now()
        with self.database.transaction() as session:
            job = session.get(AnalystJob, job_id)
            if (
                job is None
                or job.status != "RUNNING"
                or job.lease_owner != worker_id
                or (job.lease_expires_at is not None and job.lease_expires_at < now)
            ):
                return False
            job.status = "FAILED" if error else "COMPLETED"
            job.run_id = run_id
            job.error = (error or "")[:500] or None
            job.lease_owner = None
            job.lease_expires_at = None
            job.completed_at = now
            return True
