"""The sandbox runner executes analyst Python with limits (run locally, no Docker)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("resource", reason="the sandbox runner needs POSIX resource limits")

RUNNER = Path(__file__).resolve().parents[1] / "analyst_sandbox" / "runner.py"


def _run(code: str, columns=None, rows=None, timeout=20) -> dict:
    payload = {"code": code, "columns": columns or [], "rows": rows or []}
    completed = subprocess.run(
        [sys.executable, "-I", str(RUNNER)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return json.loads(completed.stdout)


def test_dataframe_is_available_and_stdout_is_captured():
    result = _run(
        "print(df['amount'].sum())",
        columns=["department", "amount"],
        rows=[["Sales", 10], ["Sales", 5], ["HR", 1]],
    )
    assert result["error"] is None
    assert result["stdout"].strip() == "16"


def test_charts_are_returned_as_png():
    result = _run(
        "df.plot.bar(x='department', y='amount')",
        columns=["department", "amount"],
        rows=[["Sales", 10], ["HR", 1]],
    )
    assert result["error"] is None
    assert result["image_png_base64"]


def test_disallowed_imports_are_rejected():
    for module in ("os", "subprocess", "socket", "sys"):
        result = _run(f"import {module}")
        assert result["error"] and "not allowed" in result["error"]


def test_file_access_is_not_available():
    result = _run("open('/etc/passwd').read()")
    assert result["error"]


def test_runtime_errors_are_reported_to_the_agent():
    result = _run("1 / 0")
    assert result["error"].startswith("ZeroDivisionError")


def test_stdout_is_capped():
    result = _run("print('x' * 50000)")
    assert result["stdout_truncated"] and len(result["stdout"]) == 10000
