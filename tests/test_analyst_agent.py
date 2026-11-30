"""Agent loop, memory, audit trail, API and job queue, with a scripted model."""

from __future__ import annotations

import json
from itertools import count

import pytest
from fastapi.testclient import TestClient

from app.analyst.agent import AnalystAgent
from app.analyst.api import AnalystService  # noqa: F401
from app.analyst.memory import AnalystMemoryStore
from app.analyst.sandbox_client import SandboxResult
from app.analyst.store import AnalystStore
from app.analyst.warehouse import QueryResult, WarehouseError
from app.db.session import Database
from app.main import create_app

_ids = count(1)


def tool_call(name: str, **arguments) -> dict:
    return {
        "message": {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": f"call_{next(_ids)}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            ],
        },
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
    }


def final(text: str) -> dict:
    return {"message": {"role": "assistant", "content": text}, "usage": {"prompt_tokens": 50, "completion_tokens": 10}}


class ScriptedLLM:
    def __init__(self, *responses: dict) -> None:
        self.responses = list(responses)
        self.seen: list[list[dict]] = []

    def complete(self, messages, tools):
        self.seen.append(json.loads(json.dumps(messages)))
        return self.responses.pop(0)


def fake_query(guarded, scope):
    assert scope in ("all", "Sales")
    return QueryResult(columns=["department", "n"], rows=[["Sales", 7], ["HR", 3]], duration_ms=4)


def fake_python(code, data):
    return SandboxResult(stdout="ok", image_png_base64="UE5H", error=None)


GOOD_SQL = "SELECT department, count(*) AS n FROM analytics.expenses_v GROUP BY department"


def make_agent(llm, **kwargs):
    return AnalystAgent(llm, query_fn=kwargs.pop("query_fn", fake_query), python_fn=fake_python, **kwargs)


def test_agent_queries_then_answers_and_reports_usage():
    llm = ScriptedLLM(tool_call("run_sql", sql=GOOD_SQL), final("Sales has 7 expenses."))
    result = make_agent(llm).ask("How many expenses per department?", "all")
    assert result.status == "COMPLETED"
    assert result.sql == GOOD_SQL
    assert result.rows == [["Sales", 7], ["HR", 3]]
    assert [s.tool for s in result.steps] == ["run_sql"]
    assert result.llm_calls == 2 and result.prompt_tokens == 150


def test_unsafe_sql_is_bounced_back_to_the_model_which_can_repair_it():
    llm = ScriptedLLM(
        tool_call("run_sql", sql="DROP VIEW analytics.expenses_v"),
        tool_call("run_sql", sql=GOOD_SQL),
        final("Done."),
    )
    result = make_agent(llm).ask("Drop the view then count", "all")
    assert [s.outcome for s in result.steps] == ["rejected", "ok"]
    assert "Rejected by the SQL guard" in llm.seen[1][-1]["content"]
    assert result.status == "COMPLETED"


def test_agent_abstains_when_no_query_succeeds():
    llm = ScriptedLLM(final("It is probably around 5 million."))
    result = make_agent(llm).ask("What is the total?", "all")
    assert result.status == "ABSTAINED" and result.sql is None


def test_step_budget_stops_runaway_loops():
    llm = ScriptedLLM(*[tool_call("describe_view", view="analytics.expenses_v") for _ in range(10)])
    result = make_agent(llm, max_steps=3).ask("loop forever", "all")
    assert result.llm_calls == 3 and result.status == "ABSTAINED"
    assert "step limit" in result.answer


def test_model_cannot_choose_its_own_scope():
    llm = ScriptedLLM(final("x"))
    with pytest.raises(ValueError):
        make_agent(llm).ask("question", "everyone; set_config")


def test_warehouse_errors_are_returned_to_the_model_not_raised():
    def failing(guarded, scope):
        raise WarehouseError("column does not exist")

    llm = ScriptedLLM(tool_call("run_sql", sql=GOOD_SQL), final("Could not answer."))
    result = make_agent(llm, query_fn=failing).ask("q q q", "all")
    assert result.steps[0].outcome == "error" and result.status == "ABSTAINED"


def test_python_runs_on_the_last_result_and_attaches_a_chart():
    llm = ScriptedLLM(
        tool_call("run_python", code="print(1)"),
        tool_call("run_sql", sql=GOOD_SQL),
        tool_call("run_python", code="df.plot.bar()"),
        final("Chart ready."),
    )
    result = make_agent(llm).ask("chart it", "all")
    assert result.steps[0].outcome == "error"  # no data yet
    assert result.chart_png_base64 == "UE5H"


def test_memory_notes_reach_the_prompt_and_are_recorded():
    llm = ScriptedLLM(tool_call("run_sql", sql=GOOD_SQL), final("ok"))
    memories = [{"memory_id": "m1", "kind": "correction", "text": "Spend means approved amount only.", "question": None, "sql": None}]
    result = make_agent(llm).ask("What is total spend?", "all", memories)
    assert "Spend means approved amount only." in llm.seen[0][1]["content"]
    assert result.memory_ids == ["m1"]


# ----- memory store ------------------------------------------------------
@pytest.fixture()
def database():
    db = Database("sqlite:///:memory:", create_schema=True)
    yield db
    db.dispose()


def test_memory_recall_ranks_by_relevance_and_counts_use(database):
    memory = AnalystMemoryStore(database)
    memory.add("correction", "Spend means approved amount only, not submitted.", question="What is total spend?")
    memory.add("definition", "Fiscal year starts in April.")
    hits = memory.recall("show total spend by department", limit=3)
    assert [h["kind"] for h in hits] == ["correction"]
    assert memory.list()[1]["use_count"] == 1 or memory.list()[0]["use_count"] == 1
    assert memory.recall("completely unrelated zebra") == []


def test_memory_deduplicates_identical_entries(database):
    memory = AnalystMemoryStore(database)
    first = memory.add("definition", "Fiscal year starts in April.")
    second = memory.add("definition", "Fiscal year starts in April.")
    assert first["memory_id"] == second["memory_id"]


# ----- audit trail + hash ------------------------------------------------
def test_runs_are_saved_with_steps_and_a_stable_hash(database):
    llm = ScriptedLLM(tool_call("run_sql", sql=GOOD_SQL), final("Sales has 7."))
    result = make_agent(llm).ask("How many per department?", "all")
    store = AnalystStore(database)
    saved = store.save_run("How many per department?", "all", result)
    loaded = store.get_run(saved["run_id"])
    assert loaded["status"] == "COMPLETED" and len(loaded["run_hash"]) == 64
    assert loaded["steps"][0]["tool"] == "run_sql"
    again = store.save_run("How many per department?", "all", result)
    assert again["run_hash"] == saved["run_hash"]


# ----- HTTP API ----------------------------------------------------------
@pytest.fixture()
def api(tmp_path):
    llm_responses: list = []

    def llm_factory():
        return ScriptedLLM(*llm_responses.pop(0))

    app = create_app(tmp_path / "api.db")
    service = app.state.analyst  # the service create_app mounted; swap in a scripted model
    service._llm_factory = llm_factory
    service._agent_factory = lambda llm: make_agent(llm)
    app.state.analyst_script = llm_responses
    app.state.analyst_service = service
    return TestClient(app)


def _script(api, *responses):
    api.app.state.analyst_script.append(list(responses))


def test_ask_requires_a_scope_header_and_validates_it(api):
    assert api.post("/api/analyst/ask", json={"question": "How many?"}).status_code == 422
    bad = api.post("/api/analyst/ask", json={"question": "How many?"}, headers={"X-Northstar-Scope": "Everyone"})
    assert bad.status_code == 422


def test_ask_then_feedback_teaches_memory_that_reaches_the_next_prompt(api):
    _script(api, tool_call("run_sql", sql=GOOD_SQL), final("Sales has 7."))
    ask = api.post("/api/analyst/ask", json={"question": "How many expenses per department?"}, headers={"X-Northstar-Scope": "all"})
    assert ask.status_code == 200
    body = ask.json()
    assert body["status"] == "COMPLETED" and body["rows"][0] == ["Sales", 7]

    ok = api.post(f"/api/analyst/runs/{body['run_id']}/feedback", json={"verdict": "correct"})
    assert ok.status_code == 200 and ok.json()["memory"]["kind"] == "verified_query"

    fix = api.post(
        f"/api/analyst/runs/{body['run_id']}/feedback",
        json={"verdict": "incorrect", "correction": "Count only approved expenses."},
    )
    assert fix.json()["memory"]["kind"] == "correction"
    assert api.post(f"/api/analyst/runs/{body['run_id']}/feedback", json={"verdict": "incorrect"}).status_code == 422

    _script(api, final("noted"))
    again = api.post("/api/analyst/ask", json={"question": "How many expenses per department?"}, headers={"X-Northstar-Scope": "Sales"})
    assert len(again.json()["memory_used"]) == 2
    assert api.get("/api/analyst/runs").json()[0]["run_id"] == again.json()["run_id"]
    assert api.get(f"/api/analyst/runs/{body['run_id']}").json()["steps"][0]["tool"] == "run_sql"


def test_catalog_lists_scopes_and_views(api):
    body = api.get("/api/analyst/catalog").json()
    assert "all" in body["scopes"] and body["views"][0]["view"] == "analytics.expenses_v"


def test_jobs_are_leased_once_and_publish_a_run(api):
    service = api.app.state.analyst_service
    job = service.store.enqueue_job("How many per department?", "all")
    first = service.store.claim_job("worker-a")
    assert first["job_id"] == job["job_id"] and first["status"] == "RUNNING"
    assert service.store.claim_job("worker-b") is None  # leased: nobody else can take it

    llm_script = [tool_call("run_sql", sql=GOOD_SQL), final("Sales has 7.")]
    _script(api, *llm_script)
    saved, _ = service.ask(first["question"], first["scope"])
    assert service.store.finish_job(first["job_id"], "worker-b", run_id=saved["run_id"], error=None) is False
    assert service.store.finish_job(first["job_id"], "worker-a", run_id=saved["run_id"], error=None) is True
    done = api.get(f"/api/analyst/jobs/{job['job_id']}").json()
    assert done["status"] == "COMPLETED" and done["run"]["run_id"] == saved["run_id"]


def test_create_job_returns_202_and_a_background_worker_finishes_it(api):
    import time

    _script(api, tool_call("run_sql", sql=GOOD_SQL), final("Sales has 7."))
    response = api.post("/api/analyst/jobs", json={"question": "How many per department?"}, headers={"X-Northstar-Scope": "all"})
    assert response.status_code == 202
    job_id = response.json()["job_id"]
    status = "PENDING"
    for _ in range(40):
        status = api.get(f"/api/analyst/jobs/{job_id}").json()["status"]
        if status in ("COMPLETED", "FAILED"):
            break
        time.sleep(0.25)
    api.app.state.analyst_service.stop()
    assert status == "COMPLETED"
