"""Small agent-facing results. Opt-in shared view for MCP and the native client."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from .observation_contract import prioritize_action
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


def _issues(diagnostics: dict[str, Any]) -> dict[str, Any]:
    """Summarize only observed codes and counts. Never promote page-controlled messages."""
    alerts: dict[str, Any] = {}
    codes: set[int] = set()
    for event in diagnostics.get("events") or ():
        if not isinstance(event, dict):
            continue
        level = event.get("level")
        if level in ("error", "warning"):
            alerts[level] = alerts.get(level, 0) + 1
        status = event.get("status")
        if isinstance(status, int) and 400 <= status <= 599:
            codes.add(status)
    if codes:
        alerts["http"] = sorted(codes)
    if diagnostics.get("status") != "ok" or any(
        diagnostics.get(k) for k in ("omitted_count", "truncated", "buffer_overflow")
    ):
        alerts["incomplete"] = True
    return alerts


def _new_controls(
    frame: dict[str, Any], meta: dict[str, Any], change: Any,
) -> list[dict[str, str]]:
    """Index a few unique additions. The complete ordered frame remains authoritative."""
    diff = meta.get("element_diff")
    added = set(diff.get("added") or []) if isinstance(diff, dict) else set()
    # A control can retain its id while gaining a new label. The change
    # summary also works when differential tracking is disabled.
    labels_added = set(change.get("text_added") or []) if isinstance(change, dict) else set()
    if isinstance(change, dict) and change.get("activity_changed"):
        # A new route can replace every handle, including the unchanged
        # header and sidebar. Only changed labels are evidence of new UI.
        added.clear()
    if not added and not labels_added:
        return []
    rows = [r for r in frame.get("elements", []) if isinstance(r, dict)]
    labels = [
        str(r.get("text") or r.get("content_desc") or r.get("desc") or "").strip()
        for r in rows
    ]
    # A nested span repeats the label of its own button. It is not a
    # competing target. Keep the span in the full observation and count
    # unrelated rows, including blocked lookalikes, as ambiguous.
    by_id = {r["id"]: (r, label) for r, label in zip(rows, labels, strict=True) if r.get("id")}
    counts: Counter[str] = Counter()
    for row, label in zip(rows, labels, strict=True):
        parent = by_id.get(row.get("parent"))
        if (
            parent and parent[0].get("clickable") and parent[1].casefold() == label.casefold()
            and not any(row.get(k) for k in ("clickable", "pointer_blocked", "checkable"))
        ):
            continue
        counts[label.casefold()] += 1
    controls: list[dict[str, str]] = []
    other_controls: list[dict[str, str]] = []
    for row, label in zip(rows, labels, strict=True):
        key = row.get("id")
        if (
            isinstance(key, str) and key.startswith("el:")
            and (key in added or label in labels_added)
            and not row.get("pointer_blocked") and row.get("source", "hierarchy") == "hierarchy"
            and not row.get("busy") and not row.get("clipped") and not row.get("named_by")
            and row.get("clickable") and row.get("enabled", True)
            and row.get("id_reusable", True) and not row.get("password")
            and 0 < len(label) <= 80 and counts[label.casefold()] == 1
        ):
            bucket = controls if label in labels_added else other_controls
            if len(bucket) < 4:
                bucket.append({"id": key, "label": label})
            if len(controls) == 4:
                break
    return (controls + other_controls)[:4]


def _action_context(result: dict[str, Any]) -> None:
    frame = result["observation"]
    meta = frame.get("meta")
    if not isinstance(meta, dict):
        return
    result.pop("new_controls", None)
    diagnostics = meta.get("browser_diagnostics")
    if isinstance(diagnostics, dict) and (issues := _issues(diagnostics)):
        result["browser_issues"] = issues
        return
    contract = result.get("observation_contract")
    if (
        isinstance(contract, dict) and contract.get("reusable") and contract.get("evidence_fresh")
        and not result.get("stale_risk") and not meta.get("stale_risk")
        and contract.get("readiness") in ("ready", "not_checked")
        and (controls := _new_controls(frame, meta, result.get("change")))
    ):
        result["new_controls"] = controls


def _trim_verified_action(result: dict[str, Any]) -> None:
    """Keep the evidence and exact rows, shorten only routine success bookkeeping."""
    contract = result.get("observation_contract")
    if not (
        isinstance(contract, dict) and contract.get("readiness") == "ready"
        and contract.get("reusable") and contract.get("evidence_fresh")
        and not result.get("browser_issues") and not result.get("stale_risk")
    ):
        return
    note = result.get("note")
    if isinstance(note, str) and re.fullmatch(
        r"No separate analyze needed; state is in observation\."
        r"(?: Bounded wait observation uses accessibility and available warm OCR; "
        r"cold providers and native log enrichment were omitted\.)?"
        r"(?: Wait capped from \d+ms to \d+ms \(perf\.max_wait_ms\)\.)?",
        note,
    ):
        # The structured contract and wait bounds above already say this.
        result.pop("note")
    capture = result.get("capture_evidence")
    if isinstance(capture, dict) and capture.get("ref") and capture.get("state") == "recording":
        result["capture_evidence"] = {
            k: v for k, v in capture.items() if k in {"ref", "state", "expires_ms"}
        }


def compact_result(data: dict[str, Any]) -> dict[str, Any]:
    """Suppress redundant formatting, keeping evidence, recovery and negative outcomes."""
    if data.get("error") or data.get("ok") is False:
        return data
    result = _frame({k: v for k, v in data.items() if v is not None})
    if isinstance(data.get("observation"), dict):
        result["observation"] = _frame(data["observation"])
        if result.get("action"):
            _action_context(result)
            _trim_verified_action(result)
    arrival = data.get("arrival")
    if isinstance(arrival, dict) and isinstance(arrival.get("observation"), dict):
        proof = {k: v for k, v in arrival.items() if v is not None}
        frame = _frame(arrival["observation"])
        proof["observation"] = frame
        if frame.get("elements") and frame["elements"] == result.get("elements"):
            if result.get("arrival_verified") and proof.get("observation_contract"):
                _action_context(proof)
                _trim_verified_action(proof)
                for field in ("new_controls", "browser_issues"):
                    if field in proof:
                        result[field] = proof.pop(field)
            # Only share identical published rows, never substitute a stale frame.
            del frame["elements"]
            frame["elements_ref"] = "#/elements"
        result["arrival"] = prioritize_action(proof)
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
        next_call = brief.get("next_call")
        if (
            isinstance(next_call, dict) and next_call.get("kind") == "manual_observation"
            and next_call.get("executes") is False
        ):
            brief["next_call"] = {"kind": "manual_observation", "executes": False}
        if brief.get("upcoming") == []:
            brief.pop("upcoming")
        result["goal_progress"] = brief
    return prioritize_action(result)
