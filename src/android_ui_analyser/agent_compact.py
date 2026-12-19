"""Small agent-facing results. Opt-in shared view for MCP and the native client."""

from __future__ import annotations

from collections import Counter
from typing import Any

from .schema import drop_default_flags


def _elements(rows: list[Any]) -> list[Any]:
    # Preserve order and every row. Equal labels can be distinct controls in
    # different list items. Never collapse them or shorten a user-facing string.
    def label(row: dict[str, Any]) -> str:
        return str(row.get("text") or row.get("content_desc") or "")

    counts = Counter(label(row) for row in rows if isinstance(row, dict))
    result: list[Any] = []
    for row in rows:
        if not isinstance(row, dict) or "id" not in row:
            result.append(row)
            continue
        item = drop_default_flags(row)
        # Explicit state is valuable even when the hierarchy omits checkable.
        for state in ("checked", "selected"):
            if row.get(state) is False:
                item[state] = False
        item.pop("center", None)
        if item.get("source") == "hierarchy":
            item.pop("source")
        if item.get("id_reusable") is not False and item.get("id"):
            item.pop("stable_key", None)
        if label(row) and counts[label(row)] == 1 and not any(
            row.get(key) for key in ("clickable", "checkable", "scrollable", "long_clickable")
        ):
            item.pop("bounds", None)
        result.append(item)
    return result


def _frame(data: dict[str, Any]) -> dict[str, Any]:
    frame = dict(data)
    if isinstance(data.get("elements"), list):
        frame["elements"] = _elements(data["elements"])
    meta = data.get("meta")
    if isinstance(meta, dict):
        small = {
            k: v for k, v in meta.items() if v is not None and v != [] and v != {}
            and k not in {"ask", "research_tasks", "caller", "map_hint"}
        }
        diagnostics = small.get("browser_diagnostics")
        if isinstance(diagnostics, dict) and diagnostics.get("status") == "ok" and not any(
            diagnostics.get(key) for key in (
                "events", "count", "total_count", "omitted_count", "truncated", "buffer_overflow",
            )
        ):
            small["browser_diagnostics"] = {"status": "ok"}
        frame["meta"] = small
    return frame


def compact_result(data: dict[str, Any]) -> dict[str, Any]:
    """Suppress redundant formatting, keeping evidence, recovery and negative outcomes."""
    if data.get("error") or data.get("ok") is False:
        return data
    result = _frame({k: v for k, v in data.items() if v is not None})
    if isinstance(data.get("observation"), dict):
        result["observation"] = _frame(data["observation"])
    arrival = data.get("arrival")
    if isinstance(arrival, dict) and isinstance(arrival.get("observation"), dict):
        proof = {k: v for k, v in arrival.items() if v is not None}
        frame = _frame(arrival["observation"])
        if frame.get("elements") and frame["elements"] == result.get("elements"):
            # Only share identical published rows, never substitute a stale frame.
            del frame["elements"]
            frame["elements_ref"] = "#/elements"
        proof["observation"] = frame
        result["arrival"] = proof
    result.pop("caller", None)
    result.pop("relevant_capabilities", None)
    progress = data.get("goal_progress")
    if isinstance(progress, dict):
        brief = dict(progress)
        phase = brief.get("current")
        if isinstance(phase, dict):
            brief["current"] = {
                k: v for k, v in phase.items()
                if v is not None and v != [] and k not in {"source_span", "intent"}
            }
        checkpoint = brief.get("checkpoint")
        if isinstance(checkpoint, dict):
            brief["checkpoint"] = {
                k: v for k, v in checkpoint.items() if k not in {"cli", "note"}
            }
        if "recommended_call" in result and brief.get("next_call") == result["recommended_call"]:
            brief.pop("next_call", None)
        result["goal_progress"] = brief
    return result
