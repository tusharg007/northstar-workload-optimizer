"""HTTP client for the isolated Python sandbox service."""

from __future__ import annotations

import os
from dataclasses import dataclass

import httpx

from app.analyst.warehouse import QueryResult

DEFAULT_URL = "http://analyst-sandbox:8100"


class SandboxUnavailable(RuntimeError):
    """The sandbox service cannot be reached."""


@dataclass
class SandboxResult:
    stdout: str
    image_png_base64: str | None
    error: str | None


def run_python(code: str, data: QueryResult, *, timeout: float = 15.0) -> SandboxResult:
    url = os.getenv("NORTHSTAR_SANDBOX_URL", DEFAULT_URL).rstrip("/")
    payload = {"code": code, "columns": data.columns, "rows": data.rows}
    try:
        response = httpx.post(f"{url}/run", json=payload, timeout=timeout)
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise SandboxUnavailable(f"Python sandbox is unavailable: {type(exc).__name__}") from exc
    return SandboxResult(
        stdout=body.get("stdout", ""),
        image_png_base64=body.get("image_png_base64"),
        error=body.get("error"),
    )
