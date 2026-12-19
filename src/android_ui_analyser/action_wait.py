"""Fold one read-only arrival check into the action that already ran."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any

from .engine_support import _parse_await_terms
from .errors import AuaError, ExitCode
from .schema import ActionResult
from .selectors import element_digest, nearest_elements


class _ActionWaitError(AuaError):
    code = "internal_error"
    exit_code = ExitCode.INTERNAL
    retry_safe = False


@contextlib.contextmanager
def checking_dispatched_action(predicate: str) -> Iterator[None]:
    """A readback failure must retain its cause and the fact the action already ran."""
    try:
        yield
    except Exception as exc:
        hint = (
            f"The action was dispatched before the arrival check for {predicate!r} failed. "
            "Do not repeat the action. Read the current screen with `aua analyze` or MCP `analyze_screen`."
        )
        if isinstance(exc, AuaError):
            exc.retry_safe = False
            exc.hint = f"{hint} {exc.hint}" if exc.hint else hint
            raise
        raise _ActionWaitError(f"Arrival check failed: {exc}", hint=hint) from exc


def _regex_literal_hint(predicate: str) -> str | None:
    """Explain regex-looking action predicates, which deliberately use literal matching."""
    with contextlib.suppress(AuaError):
        for term in _parse_await_terms(predicate):
            if term.by not in {"text", "rid", "desc"}:
                continue
            value = term.value
            if (
                value.startswith("^")
                or value.endswith("$")
                or any(token in value for token in (".*", ".+", "\\d", "\\s", "\\w", "(?"))
            ):
                return (
                    f"{term.text!r} looks regex-like, but action `until` terms use literal "
                    "contains matching. Use exact text/resource-id, or run "
                    "`aua await-and-analyze '<predicate>' --match regex` as a standalone wait."
                )
    return None


def _safe_adopted_change(
    previous: dict[str, Any] | None,
    adopted: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Never replace a valid action delta with a false claim made without a baseline."""
    if not isinstance(adopted, dict):
        return adopted
    if adopted.get("node_count_before") is not None or adopted.get("changed") is not False:
        return adopted
    if isinstance(previous, dict) and previous.get("node_count_before") is not None:
        return previous
    uncertain = dict(adopted)
    uncertain["changed"] = None
    return uncertain


def _arrival_check_note(predicate: str, requested_ms: int, awaited: ActionResult) -> str:
    """Describe the evidence actually available without assuming what caused the miss."""
    timeout = awaited.await_outcome == "timeout"
    if timeout:
        budget = awaited.wait_budget_ms if awaited.wait_budget_ms is not None else requested_ms
        note = (
            f"Arrival condition {predicate!r} was unconfirmed within the {budget}ms wait "
            "budget (`--until-timeout` / MCP `until_timeout`)."
        )
    else:
        note = f"The foreground changed before arrival condition {predicate!r} was confirmed."
    note = f"The action was dispatched. {note} Do not repeat the action."
    if awaited.note:
        # A wait can read a fresh frame without proving the requested outcome.
        # Keep actual warnings and omit the generic success-path coaching.
        extra = awaited.note.removeprefix("No separate analyze needed; state is in observation.")
        if extra.strip():
            note += " " + extra.strip()
    regex_hint = _regex_literal_hint(predicate)
    if regex_hint:
        note += " " + regex_hint

    observation = awaited.observation
    if (
        observation is None
        or awaited.stale_risk
        or observation.meta.stale_risk
        or not (observation.elements or observation.meta.raw_image)
    ):
        return note + " Read the current screen with `aua analyze` or MCP `analyze_screen`."

    if timeout and observation.elements:
        # Only a missing UI condition can be clarified by nearby visible controls. If all
        # UI terms held and a log or network term missed, their labels would mislead.
        rows = {r.get("term"): r for r in awaited.await_terms or []}
        candidates = [
            t
            for t in _parse_await_terms(predicate)
            if t.by in {"text", "rid", "desc"} and not rows.get(t.text, {}).get("satisfied")
        ]
        if candidates:
            subject = next((t for t in candidates if not t.negated), candidates[0])
            near = nearest_elements(observation.elements, subject.value, limit=3)
            if near:
                note += " Closest on screen: " + " | ".join(element_digest(el) for el in near) + "."
    return note + " Inspect the returned observation against the original expectation."


def adopted_action_fields(
    awaited: ActionResult,
    *,
    predicate: str,
    requested_ms: int,
    previous_change: dict[str, Any] | None,
) -> dict[str, Any]:
    """Only these fields belong to the awaited frame. Dispatch keeps its own identity and ok."""
    fields = {
        key: getattr(awaited, key)
        for key in (
            "await_outcome",
            "await_terms",
            "arrival_mismatch",
            "unknown_selectors",
            "elapsed_ms",
            "wait_budget_ms",
            "wait_clamped_from_ms",
            "wait_ceiling_ms",
            "wait_ceiling_mode",
            "observation",
            "observation_present",
            "observation_error",
            "observation_empty",
            "settled_unmet",
            "arrival",
            "stale_risk",
            "known_screen",
            "action_diff_summary",
            "next_actions",
            "routes",
            "note",
        )
    }
    fields["change"] = _safe_adopted_change(previous_change, awaited.change)
    if awaited.await_outcome in {"timeout", "screen-changed"}:
        fields["note"] = _arrival_check_note(predicate, requested_ms, awaited)
    return fields
