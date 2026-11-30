"""Tiny HTTP wrapper that runs analyst Python in a short-lived child process."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fastapi import FastAPI
from pydantic import BaseModel, Field

RUNNER = Path(__file__).with_name("runner.py")
TIMEOUT_SECONDS = 10
MAX_CODE = 6000
MAX_ROWS = 500

app = FastAPI(title="North Star analyst sandbox", version="1.0.0")


class RunRequest(BaseModel):
    code: str = Field(min_length=1, max_length=MAX_CODE)
    columns: list[str] = Field(default_factory=list, max_length=64)
    rows: list[list] = Field(default_factory=list, max_length=MAX_ROWS)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/run")
def run(request: RunRequest) -> dict:
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [sys.executable, "-I", str(RUNNER)],
            input=request.model_dump_json(),
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            env={"MPLCONFIGDIR": "/tmp", "HOME": "/tmp", "PATH": "/usr/local/bin:/usr/bin"},
        )
    except subprocess.TimeoutExpired:
        return {"stdout": "", "image_png_base64": None,
                "error": f"Timed out after {TIMEOUT_SECONDS} s and was stopped."}
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError:
        detail = (completed.stderr or "").strip().splitlines()[-1:] or ["stopped by the CPU or memory limit"]
        return {"stdout": "", "image_png_base64": None,
                "error": f"Sandbox process failed: {detail[0][:300]}"}
