"""Glossary, memory and catalog tools, plus the tamper-evident step hash chain."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from app.analyst.agent import AnalystAgent
from app.analyst.glossary import Glossary
from app.analyst.memory import AnalystMemoryStore
from app.analyst.store import AnalystStore
from app.db.models import AnalystRun, AnalystStep
from app.main import create_app
from app.runtime_store import RuntimeStore

from tests.test_analyst_agent import GOOD_SQL, ScriptedLLM, fake_python, fake_query, final, tool_call


@pytest.fixture()
def runtime(tmp_path):
    store = RuntimeStore(tmp_path / "tools.db")  # SQLite store seeds the governed context registry
    yield store
    store.database.dispose()


def agent_with(llm, glossary=None, memory=None):
    return AnalystAgent(
        llm,
        query_fn=fake_query,
        python_fn=fake_python,
        glossary_fn=glossary.lookup if glossary else None,
        memory_fn=(lambda q: memory.recall(q, 5)) if memory else None,
    )


def test_list_views_returns_only_the_governed_views():
    llm = ScriptedLLM(tool_call("list_views"), final("Three views."))
    result = agent_with(llm).ask("What can you query?", "all")
    payload = json.loads(llm.seen[1][-1]["content"])
    assert {v["view"] for v in payload["views"]} == {
        "analytics.expenses_v", "analytics.employees_v", "analytics.live_expenses_v",
    }
    assert result.steps[0].outcome == "ok"


def test_glossary_returns_certified_terms_from_the_governed_registry(runtime):
    glossary = Glossary(runtime.context)
    found = glossary.lookup("supporting receipt")
    assert found["certified_terms"][0]["term_key"] == "SUPPORTING_RECEIPT"
    assert found["certified_terms"][0]["trust"] == "TRUSTED"
    assert glossary.lookup("zebra unicorn")["note"].startswith("No governed definition")


def test_glossary_includes_team_definitions_from_memory(runtime):
    memory = AnalystMemoryStore(runtime.database)
    memory.add("correction", "Spend means approved claims only.", question="total spend")
    found = Glossary(runtime.context, memory.recall).lookup("spend")
    assert found["team_definitions"] == [{"kind": "correction", "definition": "Spend means approved claims only."}]


def test_agent_can_look_up_terms_and_search_memory(runtime):
    memory = AnalystMemoryStore(runtime.database)
    memory.add("definition", "A late submission is more than 30 days after the spend.")
    glossary = Glossary(runtime.context, memory.recall)
    llm = ScriptedLLM(
        tool_call("lookup_business_term", term="late submission"),
        tool_call("recall_memory", query="late submission"),
        tool_call("run_sql", sql=GOOD_SQL),
        final("Done."),
    )
    result = agent_with(llm, glossary, memory).ask("How many late submissions?", "all")
    assert [s.tool for s in result.steps] == ["lookup_business_term", "recall_memory", "run_sql"]
    term_payload = json.loads(llm.seen[1][-1]["content"])
    assert "30 days" in term_payload["team_definitions"][0]["definition"]
    memory_payload = json.loads(llm.seen[2][-1]["content"])
    assert memory_payload["memory"][0]["kind"] == "definition"


def test_tools_report_when_not_configured():
    llm = ScriptedLLM(tool_call("lookup_business_term", term="spend"), tool_call("recall_memory", query="x"), final("ok"))
    result = agent_with(llm).ask("q q q", "all")
    assert [s.outcome for s in result.steps] == ["error", "error"]


# ----- hash chain -------------------------------------------------------------
def _saved_run(runtime):
    llm = ScriptedLLM(tool_call("describe_view", view="analytics.expenses_v"), tool_call("run_sql", sql=GOOD_SQL), final("Sales has 7."))
    result = agent_with(llm).ask("How many per department?", "all")
    store = AnalystStore(runtime.database)
    return store, store.save_run("How many per department?", "all", result)


def test_every_step_gets_a_chained_hash_and_the_run_verifies(runtime):
    store, saved = _saved_run(runtime)
    hashes = [s["step_hash"] for s in saved["steps"]]
    assert len(hashes) == 2 and all(len(h) == 64 for h in hashes) and hashes[0] != hashes[1]
    verdict = store.verify_run(saved["run_id"])
    assert verdict["valid"] and verdict["steps_checked"] == 2


def test_editing_a_stored_step_breaks_verification(runtime):
    store, saved = _saved_run(runtime)
    with runtime.database.transaction() as session:
        session.execute(
            update(AnalystStep)
            .where(AnalystStep.run_id == saved["run_id"], AnalystStep.step_index == 1)
            .values(outcome="rejected")
        )
    verdict = store.verify_run(saved["run_id"])
    assert verdict["valid"] is False and verdict["first_invalid_step"] == 1


def test_editing_the_stored_answer_breaks_the_run_hash(runtime):
    store, saved = _saved_run(runtime)
    with runtime.database.transaction() as session:
        session.execute(update(AnalystRun).where(AnalystRun.run_id == saved["run_id"]).values(answer="Sales has 9000."))
    verdict = store.verify_run(saved["run_id"])
    assert verdict["valid"] is False and verdict["run_hash_valid"] is False


def test_verify_endpoint(tmp_path):
    app = create_app(tmp_path / "verify.db")
    service = app.state.analyst
    service._llm_factory = lambda: ScriptedLLM(tool_call("run_sql", sql=GOOD_SQL), final("Sales has 7."))
    service._agent_factory = lambda llm: agent_with(llm)
    client = TestClient(app)
    ask = client.post("/api/analyst/ask", json={"question": "How many per department?"}, headers={"X-Northstar-Scope": "all"})
    body = ask.json()
    assert body["steps"][0]["step_hash"]
    assert client.get(f"/api/analyst/runs/{body['run_id']}/verify").json()["valid"] is True
    assert client.get("/api/analyst/runs/missing/verify").status_code == 404
