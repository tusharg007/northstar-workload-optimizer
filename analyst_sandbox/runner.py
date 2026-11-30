"""Execute one analyst Python snippet in an isolated child process.

Reads {"code", "columns", "rows"} as JSON on stdin and writes one JSON result
on stdout. The container (no network, read-only filesystem, non-root, memory
and process limits) is the real boundary; the restrictions here keep honest
mistakes and casual misuse from doing damage.
"""

from __future__ import annotations

import base64
import builtins
import contextlib
import io
import json
import resource
import sys

MAX_STDOUT = 10_000
ALLOWED_IMPORTS = {
    "pandas", "numpy", "matplotlib", "math", "statistics", "datetime",
    "collections", "itertools", "json", "re", "decimal", "functools",
}


def _limits() -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (8, 8))
    resource.setrlimit(resource.RLIMIT_AS, (1_000_000_000, 1_000_000_000))
    resource.setrlimit(resource.RLIMIT_FSIZE, (5_000_000, 5_000_000))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    resource.setrlimit(resource.RLIMIT_NPROC, (16, 16))


def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if name.split(".")[0] not in ALLOWED_IMPORTS:
        raise ImportError(f"import of '{name}' is not allowed in the analyst sandbox")
    return _real_import(name, globals, locals, fromlist, level)


_real_import = builtins.__import__


def main() -> None:
    payload = json.loads(sys.stdin.read())
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np
    import pandas as pd

    _limits()
    frame = pd.DataFrame(payload.get("rows", []), columns=payload.get("columns", []))
    safe_builtins = {
        name: getattr(builtins, name)
        for name in dir(builtins)
        if name not in {"open", "exec", "eval", "compile", "input", "breakpoint",
                        "help", "exit", "quit", "globals", "locals", "vars",
                        "memoryview", "__loader__", "__spec__"}
    }
    safe_builtins["__import__"] = _safe_import
    namespace = {"__builtins__": safe_builtins, "df": frame, "pd": pd, "np": np, "plt": plt}

    stdout = io.StringIO()
    error = None
    try:
        with contextlib.redirect_stdout(stdout):
            exec(compile(payload["code"], "<analyst>", "exec"), namespace)  # noqa: S102
    except BaseException as exc:  # noqa: BLE001 - report every failure to the agent
        error = f"{type(exc).__name__}: {exc}"[:500]

    image = None
    if plt.get_fignums():
        buffer = io.BytesIO()
        plt.gcf().savefig(buffer, format="png", dpi=110, bbox_inches="tight")
        image = base64.b64encode(buffer.getvalue()).decode("ascii")
    out = stdout.getvalue()
    sys.__stdout__.write(json.dumps({
        "stdout": out[:MAX_STDOUT],
        "stdout_truncated": len(out) > MAX_STDOUT,
        "image_png_base64": image,
        "error": error,
    }))


if __name__ == "__main__":
    main()
