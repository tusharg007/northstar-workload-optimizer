"""Saved spreadsheet reports and deterministic monitors.

Both re-run stored SQL through the same guard, role and scope as the agent.
No model is involved: a monitor is a guarded query compared to a threshold,
which keeps alerting predictable and auditable.
"""

from __future__ import annotations

import operator
import threading
from typing import Callable
from uuid import uuid4

from sqlalchemy import select

from app.analyst.connectors import ConnectorUnavailable, SpreadsheetConnector, safe_sheet_name
from app.analyst.sql_guard import SQLRejected, validate_sql
from app.analyst.warehouse import QueryResult, WarehouseError, run_query, valid_scope
from app.db.base import utc_now
from app.db.models import AnalystAlert, AnalystMonitor, AnalystReport, AnalystRun
from app.db.session import Database

COMPARISONS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le}
ALERTS_SHEET = "analyst_alerts"
MONITORS_SHEET = "analyst_monitors"


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _report_view(r: AnalystReport) -> dict:
    return {
        "report_id": r.report_id, "sheet": r.sheet_name, "question": r.question, "sql": r.sql_text,
        "scope": r.scope, "keep_updated": r.keep_updated, "last_row_count": r.last_row_count,
        "last_exported_at": _iso(r.last_exported_at), "source_run_id": r.source_run_id,
    }


def _monitor_view(m: AnalystMonitor) -> dict:
    return {
        "monitor_id": m.monitor_id, "name": m.name, "sql": m.sql_text, "scope": m.scope,
        "comparison": m.comparison, "threshold": m.threshold, "enabled": m.enabled,
        "last_value": m.last_value, "last_status": m.last_status, "last_checked_at": _iso(m.last_checked_at),
    }


class AnalystAutomation:
    def __init__(
        self,
        database: Database,
        connector: SpreadsheetConnector,
        *,
        query_fn: Callable[..., QueryResult] = run_query,
    ) -> None:
        self.database = database
        self.connector = connector
        self.query_fn = query_fn
        self._refresh_lock = threading.Lock()

    # ----- reports ------------------------------------------------------
    def _run_sql(self, sql: str, scope: str) -> QueryResult:
        return self.query_fn(validate_sql(sql), valid_scope(scope))

    def save_report_from_run(self, run_id: str, sheet: str, keep_updated: bool) -> dict:
        sheet = safe_sheet_name(sheet)
        if sheet in (ALERTS_SHEET, MONITORS_SHEET):
            raise ValueError(f"'{sheet}' is reserved for monitor output.")
        with self.database.transaction() as session:
            run = session.get(AnalystRun, run_id)
            if run is None:
                raise LookupError("Run not found.")
            if not run.sql_text:
                raise ValueError("This run produced no SQL to export.")
            report = session.scalars(select(AnalystReport).where(AnalystReport.sheet_name == sheet)).first()
            if report is None:
                report = AnalystReport(report_id=str(uuid4()), sheet_name=sheet)
                session.add(report)
            report.question, report.sql_text, report.scope = run.question, run.sql_text, run.scope
            report.source_run_id, report.keep_updated = run_id, keep_updated
            session.flush()
            return _report_view(report)

    def export_report(self, report_id: str) -> dict:
        with self.database.session() as session:
            report = session.get(AnalystReport, report_id)
            if report is None:
                raise LookupError("Report not found.")
            view = _report_view(report)
        data = self._run_sql(view["sql"], view["scope"])
        receipt = self.connector.write_sheet(
            view["sheet"], data.columns, data.rows,
            {"question": view["question"], "scope": view["scope"], "report_id": report_id, "generated_at": utc_now().isoformat()},
        )
        with self.database.transaction() as session:
            report = session.get(AnalystReport, report_id)
            report.last_row_count, report.last_exported_at = data.row_count, utc_now()
        return receipt

    def list_reports(self) -> list[dict]:
        with self.database.session() as session:
            return [_report_view(r) for r in session.scalars(select(AnalystReport).order_by(AnalystReport.sheet_name))]

    # ----- monitors -----------------------------------------------------
    def add_monitor(self, name: str, sql: str, scope: str, comparison: str, threshold: float) -> dict:
        validate_sql(sql)  # reject unsafe SQL at creation time, not only at run time
        if comparison not in COMPARISONS:
            raise ValueError(f"comparison must be one of {sorted(COMPARISONS)}")
        with self.database.transaction() as session:
            monitor = AnalystMonitor(
                monitor_id=safe_sheet_name(name)[:64], name=name, sql_text=sql,
                scope=valid_scope(scope), comparison=comparison, threshold=float(threshold), enabled=True,
            )
            session.add(monitor)
            session.flush()
            return _monitor_view(monitor)

    def list_monitors(self) -> list[dict]:
        with self.database.session() as session:
            return [_monitor_view(m) for m in session.scalars(select(AnalystMonitor).order_by(AnalystMonitor.monitor_id))]

    def list_alerts(self, limit: int = 50) -> list[dict]:
        with self.database.session() as session:
            names = {m.monitor_id: m.name for m in session.scalars(select(AnalystMonitor))}
            rows = session.scalars(select(AnalystAlert).order_by(AnalystAlert.created_at.desc()).limit(limit))
            return [
                {"alert_id": a.alert_id, "monitor_id": a.monitor_id, "monitor": names.get(a.monitor_id),
                 "value": a.value, "message": a.message, "created_at": _iso(a.created_at)}
                for a in rows
            ]

    def evaluate_monitors(self) -> list[dict]:
        """Run every enabled monitor; raise an alert when one newly crosses its threshold."""
        results = []
        for monitor in [m for m in self.list_monitors() if m["enabled"]]:
            try:
                data = self._run_sql(monitor["sql"], monitor["scope"])
                value = float(data.rows[0][0]) if data.rows and data.rows[0] and data.rows[0][0] is not None else None
            except (SQLRejected, WarehouseError, ValueError, TypeError) as exc:
                results.append({**monitor, "status": "ERROR", "error": str(exc)[:200]})
                self._record(monitor["monitor_id"], None, "ERROR")
                continue
            breached = value is not None and COMPARISONS[monitor["comparison"]](value, monitor["threshold"])
            status = "ALERT" if breached else "OK"
            alert = None
            if breached and monitor["last_status"] != "ALERT":
                alert = f"{monitor['name']}: value {value:g} {monitor['comparison']} threshold {monitor['threshold']:g}"
            self._record(monitor["monitor_id"], value, status, alert)
            results.append({**monitor, "last_value": value, "status": status, "new_alert": alert})
        return results

    def _record(self, monitor_id: str, value: float | None, status: str, alert: str | None = None) -> None:
        with self.database.transaction() as session:
            monitor = session.get(AnalystMonitor, monitor_id)
            monitor.last_value, monitor.last_status, monitor.last_checked_at = value, status, utc_now()
            if alert:
                session.add(AnalystAlert(alert_id=str(uuid4()), monitor_id=monitor_id, value=value, message=alert[:500]))

    # ----- the scheduled refresh n8n triggers --------------------------------
    def refresh(self) -> dict:
        """Evaluate monitors, then rewrite every kept report plus the monitor and alert sheets."""
        if not self._refresh_lock.acquire(blocking=False):
            return {"status": "skipped", "reason": "a refresh is already running"}
        try:
            summary: dict = {"monitors": self.evaluate_monitors(), "sheets": [], "errors": []}
            for report in [r for r in self.list_reports() if r["keep_updated"]]:
                try:
                    summary["sheets"].append(self.export_report(report["report_id"]))
                except (ConnectorUnavailable, SQLRejected, WarehouseError, LookupError) as exc:
                    summary["errors"].append({"sheet": report["sheet"], "error": str(exc)[:200]})
            monitors = summary["monitors"]
            alerts = self.list_alerts(500)
            tables = {
                MONITORS_SHEET: (
                    ["monitor", "status", "value", "comparison", "threshold", "checked_at"],
                    [[m["name"], m.get("status"), m.get("last_value"), m["comparison"], m["threshold"], utc_now().isoformat()] for m in monitors],
                ),
                ALERTS_SHEET: (
                    ["created_at", "monitor", "value", "message"],
                    [[a["created_at"], a["monitor"], a["value"], a["message"]] for a in alerts],
                ),
            }
            for sheet, (columns, rows) in tables.items():
                try:
                    summary["sheets"].append(self.connector.write_sheet(sheet, columns, rows, {"generated_at": utc_now().isoformat()}))
                except ConnectorUnavailable as exc:
                    summary["errors"].append({"sheet": sheet, "error": str(exc)[:200]})
            summary["status"] = "completed" if not summary["errors"] else "completed_with_errors"
            return summary
        finally:
            self._refresh_lock.release()
