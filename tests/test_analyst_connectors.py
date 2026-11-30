"""Spreadsheet connector, saved reports, monitors, the n8n-triggered refresh and token scopes."""

from __future__ import annotations

import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.analyst.automation import AnalystAutomation
from app.analyst.connectors import ConnectorUnavailable, N8nSpreadsheetConnector, safe_sheet_name, to_csv
from app.analyst.warehouse import QueryResult
from app.db.models import AnalystMonitor
from app.main import create_app

from tests.test_analyst_agent import GOOD_SQL, ScriptedLLM, final, make_agent, tool_call


class FakeSheets:
    name = "fake"

    def __init__(self, fail: bool = False) -> None:
        self.written: dict[str, dict] = {}
        self.fail = fail

    def write_sheet(self, sheet, columns, rows, meta):
        if self.fail:
            raise ConnectorUnavailable("n8n down")
        self.written[sheet] = {"columns": columns, "rows": rows, "meta": meta}
        return {"connector": self.name, "sheet": sheet, "rows": len(rows)}


VALUES = {"escalated": 270.0, "slow": 13.3}


def fake_query(guarded, scope):
    if "Escalated" in guarded.executable:
        return QueryResult(columns=["count"], rows=[[VALUES["escalated"]]])
    if "approval_lag_days" in guarded.executable:
        return QueryResult(columns=["share"], rows=[[VALUES["slow"]]])
    return QueryResult(columns=["department", "n"], rows=[["Sales", 7], ["HR", 3]])


def test_sheet_names_are_sanitised():
    assert safe_sheet_name(" Monthly Spend / USD ") == "monthly_spend_usd"
    with pytest.raises(ValueError):
        safe_sheet_name("///")


def test_csv_export_has_a_header_row():
    assert to_csv(["a", "b"], [[1, "x"]]).splitlines() == ["a,b", "1,x"]


def test_n8n_connector_posts_records_and_reports_failures(monkeypatch):
    sent = {}

    def fake_post(url, json, timeout):
        sent.update(url=url, body=json)
        return httpx.Response(200, json={"file": "analyst/spend.xlsx"})

    monkeypatch.setattr(httpx, "post", fake_post)
    receipt = N8nSpreadsheetConnector(url="http://n8n/webhook/x").write_sheet("Spend", ["d", "n"], [["Sales", 7]], {})
    assert sent["body"]["rows"] == [{"d": "Sales", "n": 7}] and sent["body"]["sheet"] == "spend"
    assert receipt["file"] == "analyst/spend.xlsx"

    monkeypatch.setattr(httpx, "post", lambda url, json, timeout: httpx.Response(500))
    with pytest.raises(ConnectorUnavailable):
        N8nSpreadsheetConnector(url="http://n8n/webhook/x").write_sheet("s", ["a"], [], {})


@pytest.fixture()
def app_client(tmp_path):
    app = create_app(tmp_path / "connectors.db")
    service = app.state.analyst
    sheets = FakeSheets()
    service.automation = AnalystAutomation(service.database, sheets, query_fn=fake_query)
    service._llm_factory = lambda: ScriptedLLM(tool_call("run_sql", sql=GOOD_SQL), final("Sales has 7."))
    service._agent_factory = lambda llm: make_agent(llm)
    with service.database.transaction() as session:  # SQLite tests have no migration seed
        session.add(AnalystMonitor(monitor_id="escalated_claims", name="Escalated claims above 250",
                                   sql_text="SELECT count(*) FROM analytics.expenses_v WHERE status = 'Escalated'",
                                   scope="all", comparison=">", threshold=250.0, enabled=True))
        session.add(AnalystMonitor(monitor_id="slow_share", name="Slow approvals above 20%",
                                   sql_text="SELECT round(100.0 * count(*) FILTER (WHERE approval_lag_days > 14) / count(*), 1) FROM analytics.expenses_v",
                                   scope="all", comparison=">", threshold=20.0, enabled=True))
    client = TestClient(app)
    client.sheets = sheets
    return client


def _ask(client, scope="all"):
    return client.post("/api/analyst/ask", json={"question": "How many per department?"}, headers={"X-Northstar-Scope": scope}).json()


def test_send_answer_to_spreadsheet_saves_a_kept_report(app_client):
    run = _ask(app_client)
    response = app_client.post(f"/api/analyst/runs/{run['run_id']}/spreadsheet",
                               json={"sheet": "Department counts", "keep_updated": True},
                               headers={"X-Northstar-Scope": "all"})
    assert response.status_code == 200, response.text
    assert app_client.sheets.written["department_counts"]["rows"] == [["Sales", 7], ["HR", 3]]
    reports = app_client.get("/api/analyst/reports").json()
    assert reports[0]["sheet"] == "department_counts" and reports[0]["last_row_count"] == 2


def test_reserved_and_invalid_sheet_names_are_rejected(app_client):
    run = _ask(app_client)
    bad = app_client.post(f"/api/analyst/runs/{run['run_id']}/spreadsheet", json={"sheet": "analyst_alerts"},
                          headers={"X-Northstar-Scope": "all"})
    assert bad.status_code == 422


def test_connector_failure_is_a_502_not_a_crash(app_client):
    app_client.app.state.analyst.automation.connector = FakeSheets(fail=True)
    run = _ask(app_client)
    response = app_client.post(f"/api/analyst/runs/{run['run_id']}/spreadsheet", json={"sheet": "x"},
                               headers={"X-Northstar-Scope": "all"})
    assert response.status_code == 502


def test_monitors_alert_once_when_a_threshold_is_crossed(app_client):
    automation = app_client.app.state.analyst.automation
    first = {m["monitor_id"]: m for m in automation.evaluate_monitors()}
    assert first["escalated_claims"]["status"] == "ALERT" and first["escalated_claims"]["new_alert"]
    assert first["slow_share"]["status"] == "OK"
    second = {m["monitor_id"]: m for m in automation.evaluate_monitors()}
    assert second["escalated_claims"]["new_alert"] is None  # no repeat alert while still breached
    assert len(app_client.get("/api/analyst/alerts").json()) == 1


def test_monitor_sql_goes_through_the_guard(app_client):
    response = app_client.post("/api/analyst/monitors", headers={"X-Northstar-Scope": "all"},
                               json={"name": "evil monitor", "sql": "DELETE FROM analytics.expenses_v", "comparison": ">", "threshold": 1})
    assert response.status_code == 422


def test_n8n_refresh_rewrites_kept_reports_and_monitor_sheets(app_client):
    run = _ask(app_client)
    app_client.post(f"/api/analyst/runs/{run['run_id']}/spreadsheet", json={"sheet": "dept"},
                    headers={"X-Northstar-Scope": "all"})
    app_client.sheets.written.clear()
    assert app_client.post("/api/internal/analyst/refresh").status_code == 202
    for _ in range(40):
        last = app_client.get("/api/internal/analyst/refresh/last").json()
        if last.get("status") != "never_run":
            break
        time.sleep(0.1)
    assert last["status"] == "completed"
    assert set(app_client.sheets.written) == {"dept", "analyst_monitors", "analyst_alerts"}
    assert app_client.sheets.written["analyst_alerts"]["rows"][0][1] == "Escalated claims above 250"


def test_scoped_callers_cannot_read_other_scopes_runs(app_client):
    run = _ask(app_client, scope="all")
    assert app_client.get(f"/api/analyst/runs/{run['run_id']}", headers={"X-Northstar-Scope": "Sales"}).status_code == 404
    assert app_client.get(f"/api/analyst/runs/{run['run_id']}", headers={"X-Northstar-Scope": "all"}).status_code == 200
    assert app_client.get("/api/analyst/runs", headers={"X-Northstar-Scope": "HR"}).json() == []


def test_token_mode_derives_scope_from_the_token_and_ignores_the_header(app_client, monkeypatch):
    monkeypatch.setenv("NORTHSTAR_ANALYST_TOKENS", json.dumps({"tok-sales": "Sales", "tok-fin": "all"}))
    no_token = app_client.post("/api/analyst/ask", json={"question": "How many?"}, headers={"X-Northstar-Scope": "all"})
    assert no_token.status_code == 401
    as_sales = app_client.post("/api/analyst/ask", json={"question": "How many per department?"},
                               headers={"Authorization": "Bearer tok-sales", "X-Northstar-Scope": "all"})
    assert as_sales.status_code == 200 and as_sales.json()["scope"] == "Sales"
