"""Static guard for model-written SQL.

This is the first of two layers. The database role is the real boundary
(views only, read-only transactions, statement timeout); this guard rejects
obviously unsafe SQL early with a message the agent can use to repair its
query, and it stops the scope setting from being changed from inside a query.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.analyst.catalog import ALLOWED_RELATIONS

MAX_SQL_LENGTH = 4000
MAX_ROWS = 500


class SQLRejected(ValueError):
    """The statement is not allowed; the message is safe to show the agent."""


@dataclass(frozen=True)
class GuardedSQL:
    original: str
    executable: str
    row_limit: int = MAX_ROWS


FORBIDDEN_WORDS = (
    "insert", "update", "delete", "drop", "alter", "create", "grant", "revoke",
    "truncate", "copy", "call", "execute", "do", "set", "reset", "vacuum",
    "analyze", "listen", "notify", "lock", "begin", "commit", "rollback",
    "savepoint", "declare", "prepare", "deallocate", "into", "show",
    "explain", "comment", "security", "refresh", "cluster", "reindex",
    "unlisten", "discard", "load", "import", "checkpoint", "merge",
)
FORBIDDEN_PATTERNS = (
    r"\bpg_\w*", r"\bset_config\b", r"\bcurrent_setting\b", r"\bdblink\w*",
    r"\blo_\w+", r"\binformation_schema\b", r"\bnextval\b", r"\bsetval\b",
    r"\bcurrval\b", r"\bfor\s+(update|share|no\s+key|key\s+share)\b",
    r"\bcurrent_(user|role|database|schema)\b", r"\bsession_user\b",
    r"\bversion\s*\(", r"\binet_\w+", r"\bxpath\b", r"\bquery_to_xml\w*",
)
ALLOWED_FUNCTIONS = frozenset(
    "count sum avg min max round ceil ceiling floor abs coalesce nullif greatest "
    "least lower upper length char_length trim ltrim rtrim substr substring concat "
    "replace split_part date_trunc extract date_part to_char to_date age now "
    "percentile_cont percentile_disc stddev stddev_pop stddev_samp variance "
    "var_pop var_samp row_number rank dense_rank percent_rank cume_dist lag lead "
    "ntile first_value last_value nth_value bool_and bool_or string_agg "
    "array_agg cast make_interval date make_date sign mod power sqrt ln log exp "
    "initcap position left right lpad rpad numeric decimal varchar char "
    "timestamp timestamptz time".split()
)
KEYWORDS_BEFORE_PAREN = frozenset(
    "in over as on and or not exists from join where having by select values "
    "filter between when then else any all union intersect except using "
    "distinct partition order group limit offset with case like ilike similar "
    "interval end within lateral using rows range unbounded".split()
)

_STRING = re.compile(r"'(?:[^']|'')*'")
_WORD = re.compile(r"[a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)?")


def _mask_strings(sql: str) -> str:
    return _STRING.sub("''", sql)


def validate_sql(sql: str) -> GuardedSQL:
    """Return an executable, row-limited statement or raise SQLRejected."""
    if not isinstance(sql, str) or not sql.strip():
        raise SQLRejected("Empty SQL.")
    text = sql.strip()
    if len(text) > MAX_SQL_LENGTH:
        raise SQLRejected(f"SQL is longer than {MAX_SQL_LENGTH} characters.")
    masked = _mask_strings(text)
    if '"' in masked or "`" in masked or "\\" in masked or "$" in masked:
        raise SQLRejected("Quoted identifiers, backslashes and $ are not allowed.")
    if "--" in masked or "/*" in masked or "*/" in masked:
        raise SQLRejected("SQL comments are not allowed.")
    masked = masked.rstrip().rstrip(";").rstrip()
    body = text.rstrip().rstrip(";").rstrip()  # original text, literals intact
    if ";" in masked:
        raise SQLRejected("Only one statement is allowed.")
    lowered = masked.lower()
    if not re.match(r"^\s*(select|with)\b", lowered):
        raise SQLRejected("Only SELECT queries are allowed.")
    for word in FORBIDDEN_WORDS:
        if re.search(rf"\b{word}\b", lowered):
            raise SQLRejected(f"The keyword '{word}' is not allowed.")
    for pattern in FORBIDDEN_PATTERNS:
        match = re.search(pattern, lowered)
        if match:
            raise SQLRejected(f"'{match.group(0).strip()}' is not allowed.")

    # EXTRACT(x FROM col), SUBSTRING(x FROM 1) and IS DISTINCT FROM use FROM
    # without naming a relation; neutralise them before the relation scan.
    scan = re.sub(
        r"\b(extract|substring|trim|overlay|position)\s*\(([^()]*?)\s+from\s+",
        r"\1(\2, ",
        lowered,
    )
    scan = re.sub(r"\bis\s+(not\s+)?distinct\s+from\b", "is_distinct_ne", scan)
    ctes = set(re.findall(r"\b(?:with(?:\s+recursive)?|,)\s*([a-z_]\w*)\s+as\s*\(", scan))
    for relation in re.findall(r"\b(?:from|join)\s+([a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)?)\s*(?=[\s,)]|$)", scan):
        if relation in ALLOWED_RELATIONS or relation in ctes:
            continue
        if relation in ("lateral", "only"):
            raise SQLRejected(f"'{relation}' is not allowed.")
        raise SQLRejected(
            f"Relation '{relation}' is not available. Use only: "
            + ", ".join(sorted(ALLOWED_RELATIONS))
            + "."
        )
    for name in re.findall(r"\b([a-z_][a-z0-9_]*)\s*\(", lowered):
        if name in ALLOWED_FUNCTIONS or name in KEYWORDS_BEFORE_PAREN or name in ctes:
            continue
        raise SQLRejected(f"Function '{name}' is not allowed.")

    executable = f"SELECT * FROM ({body}) AS guarded_query LIMIT {MAX_ROWS + 1}"
    return GuardedSQL(original=body, executable=executable)
