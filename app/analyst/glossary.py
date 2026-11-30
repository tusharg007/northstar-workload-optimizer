"""Business-term lookup: North Star's certified terms plus the team's own definitions."""

from __future__ import annotations

import re
from typing import Callable

_STOP = frozenset("the a an of in on for to and or is are what which how".split())


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", (text or "").lower().replace("_", " "))
    return {w[:-1] if w.endswith("s") and len(w) > 3 else w for w in words if len(w) > 2 and w not in _STOP}


class Glossary:
    """Answers "what does this term mean here?" from governed sources only.

    Certified terms come from the governed context registry (versioned, with a
    trust state). Team definitions come from analyst memory. The agent is told
    to prefer them over its own assumptions.
    """

    def __init__(
        self,
        context_service=None,
        memory_recall: Callable[[str, int], list[dict]] | None = None,
    ) -> None:
        self.context = context_service
        self.memory_recall = memory_recall

    def _certified(self, term: str) -> list[dict]:
        if self.context is None:
            return []
        wanted = _tokens(term)
        if not wanted:
            return []
        try:
            summaries = self.context.list_terms()
        except Exception:  # noqa: BLE001 - registry unavailable: answer from memory only
            return []
        matches = []
        for summary in summaries:
            haystack = _tokens(f"{summary.get('term_key', '')} {summary.get('canonical_name', '')}")
            if wanted & haystack:
                matches.append(summary["term_key"])
        found = []
        for key in matches[:3]:
            try:
                resolved = self.context.resolve_business_term(key)
            except Exception:  # noqa: BLE001 - skip terms without an effective version
                continue
            found.append(
                {
                    "term_key": resolved["term_key"],
                    "name": resolved.get("canonical_name"),
                    "definition": resolved.get("definition"),
                    "version": resolved.get("version_number"),
                    "trust": (resolved.get("trust") or {}).get("state"),
                }
            )
        return found

    def _team(self, term: str) -> list[dict]:
        if self.memory_recall is None:
            return []
        return [
            {"kind": item["kind"], "definition": item["text"]}
            for item in self.memory_recall(term, 5)
            if item["kind"] in ("definition", "correction")
        ][:3]

    def lookup(self, term: str) -> dict:
        certified, team = self._certified(term), self._team(term)
        result = {"term": term, "certified_terms": certified, "team_definitions": team}
        if not certified and not team:
            result["note"] = "No governed definition found. State your assumption in the answer."
        return result
