"""Output connectors: where analyst results go after they are computed.

The API computes every table (guarded SQL, caller scope); connectors only
deliver it. The spreadsheet connector hands the table to an n8n workflow,
which writes and keeps the spreadsheet updated, so delivery stays in n8n
like every other North Star integration.
"""

from __future__ import annotations

import csv
import io
import os
import re
from typing import Any, Protocol

import httpx

DEFAULT_SHEET_WEBHOOK = "http://n8n:5679/webhook/northstar-analyst-sheet"


class ConnectorUnavailable(RuntimeError):
    """The destination cannot be reached or rejected the delivery."""


def safe_sheet_name(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", (name or "").strip().lower()).strip("_-")
    if not cleaned:
        raise ValueError("Sheet name must contain letters or numbers.")
    return cleaned[:64]


def rows_as_records(columns: list[str], rows: list[list[Any]]) -> list[dict[str, Any]]:
    return [dict(zip(columns, row)) for row in rows]


def to_csv(columns: list[str], rows: list[list[Any]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(columns)
    writer.writerows(rows)
    return buffer.getvalue()


class SpreadsheetConnector(Protocol):
    name: str

    def write_sheet(self, sheet: str, columns: list[str], rows: list[list[Any]], meta: dict) -> dict:
        """Replace the sheet's contents with this table and return a receipt."""


class N8nSpreadsheetConnector:
    """Posts a table to the n8n 'Analyst Spreadsheet Connector' workflow."""

    name = "n8n_spreadsheet"

    def __init__(self, url: str | None = None, timeout: float = 30.0) -> None:
        self.url = url or os.getenv("N8N_ANALYST_SHEET_WEBHOOK_URL", DEFAULT_SHEET_WEBHOOK)
        self.timeout = timeout

    def write_sheet(self, sheet: str, columns: list[str], rows: list[list[Any]], meta: dict) -> dict:
        payload = {
            "sheet": safe_sheet_name(sheet),
            "columns": columns,
            "rows": rows_as_records(columns, rows) or [{column: None for column in columns}],
            "row_count": len(rows),
            "meta": meta,
        }
        try:
            response = httpx.post(self.url, json=payload, timeout=self.timeout)
        except httpx.HTTPError as exc:
            raise ConnectorUnavailable(f"n8n spreadsheet workflow unreachable: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            raise ConnectorUnavailable(f"n8n spreadsheet workflow returned {response.status_code}")
        try:
            receipt = response.json()
        except ValueError:
            receipt = {}
        if not isinstance(receipt, dict) or not receipt.get("file"):
            # n8n answers only after the file node succeeds; no receipt means it did not.
            raise ConnectorUnavailable("n8n did not confirm the spreadsheet was written")
        return {"connector": self.name, "sheet": payload["sheet"], "rows": len(rows), **receipt}
