"""Short caller-directed navigation using the ordinary analyzed actions."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .action_wait import checking_dispatched_action
from .agent_compact import _issues
from .engine_support import _parse_await_terms
from .errors import AuaError, JobCancelledError, UsageError
from .observation_contract import build_observation_contract, prioritize_action
from .schema import ActionResult, AnalyzeResult, Element, MatchMode
from .walk import Step, StopWalk, labels, parse_steps, resolve, screen_key
from .walk_evidence import WalkEvidence

if TYPE_CHECKING:
    from .engine import Engine
    from .platforms.base import NavigationCheckpoint


def _matches(engine: Engine, frame: AnalyzeResult, predicate: str) -> bool:
    terms = _parse_await_terms(predicate, require_positive=True)
    evidence = engine._await_terms_on_observation(
        terms, [], frame, mode=MatchMode.exact, ignore_case=False,
    )
    return all(item["satisfied"] for item in evidence)


def _condition(engine: Engine, frame: AnalyzeResult, step: Step, following: Step | None) -> str:
    if step.until:
        if _matches(engine, frame, step.until):
            raise StopWalk("condition_already_met")
        return step.until
    # An absent next label is a useful arrival test. Do not treat a control already
    # on the old screen, a durable handle or an OCR match as destination evidence.
    if not following or following.intent or following.target.startswith("el:"):
        return ""
    kind, label = ("rid", following.target[4:]) if following.target.startswith("rid:") else (
        "text", following.target,
    )
    test = kind + ":" + label.replace("\\", "\\\\").replace(",", "\\,")
    if _matches(engine, frame, test):
        return ""
    return test


def _guard_view(engine: Engine, frame: AnalyzeResult) -> None:
    if not frame.elements or not frame.screen.app_id:
        raise StopWalk("missing_screen")
    if any(e.password or e.window in ("system", "ime") or "securetext" in e.type.lower()
           for e in frame.elements if e.clickable or e.password or e.focused):
        raise StopWalk("protected_screen")
    if (frame.meta.stale_risk or engine._observation_is_loading(frame)
            or frame.meta.arrival_state in {"loading", "unconfirmed", "transitioning"}):
        raise StopWalk("unconfirmed_screen")


def _choose(
    engine: Engine, frame: AnalyzeResult, intent: str, deadline: float,
) -> tuple[Element, bool]:
    """Map one guarded choice back to the exact UI row. No model-authored arguments."""
    state = engine._session_state()
    phase = next((p for p in state.phases if p.status != "completed"), None)
    if not phase or phase.kind != "verify" or engine.model_control.intercept_override() is False:
        raise StopWalk("policy_handoff")
    previous = engine._policy_mode_override
    try:
        engine._policy_mode_override = "advisory"
        result = engine._session_policy_output(
            state, phase, frame, recommended_call={"kind": "manual_action"},
            policy_objective=intent, _return_selected=True,
            _selection_timeout=min(1.5, deadline - time.monotonic()),
        )
    finally:
        engine._policy_mode_override = previous
    audit = result.get("policy") or {}
    if audit.get("status") == "selection_timeout":
        raise StopWalk("selection_timeout")
    call = result.get("_selected_policy_call") or {}
    if call.get("tool") != "tap_and_analyze":
        raise StopWalk("policy_handoff")
    matches = [
        e for e in frame.elements
        if e.clickable and e.handle
        and (selector := engine._policy_selector_arguments(e, frame.elements))
        and selector[0] == call.get("arguments")
    ]
    if len(matches) != 1 or not matches[0].handle:
        raise StopWalk("ambiguous_selection")
    return (
        resolve(Step(matches[0].handle), frame, engine.config.memory.destructive_labels),
        bool(audit.get("model_used")),
    )


def _perform(
    engine: Engine, target: Element | None, step: Step, condition: str, deadline: float,
    guard: Callable[[Element], None],
) -> ActionResult:
    if time.monotonic() >= deadline:
        raise StopWalk("time_limit")
    if target is None:
        action = engine.key(step.target, observe=True, with_image=False)
    elif step.option is not None:
        action = engine.select_option(
            target.handle, label=step.option, observe=True, with_image=False,
            _await_arrival=bool(condition), _before_input=guard,
        )
    else:
        action = engine.tap(
            target.handle, observe=True, with_image=False, _await_arrival=bool(condition),
            _before_input=guard,
        )
    if not condition or not action.ok:
        return action
    remaining = max(1, int((deadline - time.monotonic()) * 1000))
    with checking_dispatched_action(condition):
        return engine.await_predicate(
            condition, timeout_ms=min(2000, remaining), poll_ms=80, observe=True,
            match="exact", adopt_action=True, with_image=False,
        )


def session_walk(
    self: Engine,
    steps: list[Any],
    *,
    compare: bool = False,
    with_image: bool | None = None,
    with_video: bool = False,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Run 1–4 named steps, or inspect exactly two choices and verify both returns."""
    plan = parse_steps(steps, compare)
    if with_image is not None and type(with_image) is not bool:
        raise UsageError("with_image must be a boolean")
    if type(with_video) is not bool:
        raise UsageError("with_video must be a boolean")
    if any(step.option for step in plan) and not self.platform.supports("ui.select"):
        raise UsageError("This platform does not support native option selection.")
    state = self._session_state(session_id)
    if state.finished_ms is not None or (session_id and state.session_id != session_id):
        raise UsageError("The requested session is not active.")
    if any(s.intent for s in plan):
        if self.model_control.intercept_override() is False:
            raise UsageError("Local model control is disabled.", code="policy_autopilot_disabled")
        self._require_navigation_policy()
    device = self.device
    if state.serial != device.serial or state.platform != self.platform.name or (
        state.owner and state.owner != (self._lease_owner_resolved or self._lease_owner)
    ):
        raise UsageError("The current target does not own this session.")
    frame = self.analyze(source="hierarchy", with_image=False, with_ocr=False, no_cache=True)
    original = screen_key(frame)
    forbidden = self.config.memory.destructive_labels
    trace: list[dict[str, Any]] = []
    output: dict[str, Any] = {
        "ok": False, "action": "session-walk", "mode": "compare" if compare else "run",
        "session_id": state.session_id, "steps": trace,
    }
    evidence = WalkEvidence(self, state, images=bool(self._effective_with_image(with_image)))
    deadline = evidence.started + 8
    seen: set[tuple[Any, ...]] = set()
    destinations: list[list[str]] = []
    location: NavigationCheckpoint
    current: AnalyzeResult | None = frame
    last: ActionResult | None = None
    active = 1

    def execute(
        step: Step, target: Element | None, condition: str, *, model_used: bool = False,
    ) -> None:
        nonlocal frame, current, last, location
        latest = self._session_state(state.session_id)
        if latest.finished_ms is not None or latest.session_id != state.session_id:
            raise StopWalk("session_finished")
        if step.intent and self.model_control.intercept_override() is False:
            raise StopWalk("policy_handoff")
        if time.monotonic() >= deadline:
            raise StopWalk("time_limit")
        previous = screen_key(frame)

        def recheck(bound: Element) -> None:
            # The normal action has just rebound the handle against a new hierarchy.
            # Validate that exact read, including non-visible browser safety facts.
            rebound = self._last_analyze_result
            if target is None or rebound is None or bound.handle != target.handle:
                raise StopWalk("target_changed")
            _guard_view(self, rebound)
            if previous != screen_key(rebound):
                raise StopWalk("context_changed")
            resolve(Step(bound.handle or "", step.option), rebound, forbidden)
            if self.platform.navigation_checkpoint(device, [bound]) != location:
                raise StopWalk("context_changed")
            if step.intent and self.model_control.intercept_override() is False:
                raise StopWalk("policy_handoff")
            if time.monotonic() >= deadline:
                raise StopWalk("time_limit")

        if target is not None:
            signature = previous, target.handle
            if signature in seen:
                raise StopWalk("repeat_input")
            seen.add(signature)
        elif self.platform.navigation_checkpoint(device) != location:
            raise StopWalk("context_changed")
        row: dict[str, Any] = {
            "step": len(trace) + 1, "choice": active, "start_ms": evidence.elapsed_ms(),
            "action": ("select" if step.option else "open") if target else step.target,
            "status": "unconfirmed",
        }
        if target:
            row["target"] = target.text or target.content_desc or target.resource_id
        if step.intent:
            row["model_used"] = model_used
        if condition:
            row["expected"] = condition
        trace.append(row)
        current = None  # An exception after input must never publish pre-action handles.
        last = None
        try:
            last = _perform(self, target, step, condition, deadline, recheck)
        finally:
            row["end_ms"] = evidence.elapsed_ms()
        after = last.observation
        if after is None:
            raise StopWalk("no_observation")
        location = self.platform.navigation_checkpoint(device)
        if after.screen.app_id != original[0] or location.scope != origin.scope:
            raise StopWalk("target_changed")
        if location.unsafe:
            raise StopWalk("protected_screen")
        _guard_view(self, after)
        current = after
        old, new = labels(frame), labels(after)
        if compare and target is not None:
            destinations.append(new)
        old_set, new_set = set(old), set(new)
        row["appeared"] = [s for s in new if s not in old_set][:12]
        row["disappeared"] = [s for s in old if s not in new_set][:6]
        row["controls"] = labels(after, controls=True)[:10]
        row["fingerprint"] = after.meta.fingerprint
        frame = after
        evidence.attach(row, after)
        if last.await_outcome:
            row["until"] = last.await_outcome
        if after.meta.browser_diagnostics and (issues := _issues(after.meta.browser_diagnostics)):
            row["browser_issues"] = issues
            if issues.get("http") or issues.get("error"):
                raise StopWalk("browser_error")
        if condition and (last.await_outcome != "satisfied" or not _matches(self, frame, condition)):
            row["status"] = "condition_unmet"
            raise StopWalk("condition_unmet")
        if not last.ok or last.stale_risk:
            raise StopWalk("unconfirmed_input")
        if previous == screen_key(after):
            raise StopWalk("unchanged_screen")
        row["status"] = "verified" if condition else "observed"

    try:
        _guard_view(self, frame)
        targets = [resolve(s, frame, forbidden) for s in (plan if compare else plan[:1])
                   if not s.intent]
        if compare and targets[0].handle == targets[1].handle:
            raise StopWalk("same_target")
        origin = location = self.platform.navigation_checkpoint(device, targets)
        if origin.unsafe:
            raise StopWalk("unsafe_context")
        if compare:
            for step in plan:
                _condition(self, frame, step, None)
        for i, step in enumerate(plan):
            active = i + 1
            following = plan[i + 1] if not compare and i + 1 < len(plan) else None
            condition = _condition(self, frame, step, following)
            used = False
            if step.intent:
                current = None
                refusal = None
                try:
                    target, used = _choose(self, frame, step.intent, deadline)
                except StopWalk as exc:
                    refusal = exc
                # The UI may move even if the selector times out or declines.
                fresh = self.analyze(
                    source="hierarchy", with_image=False, with_ocr=False, no_cache=True,
                )
                _guard_view(self, fresh)
                if (fresh.screen.app_id != original[0]
                        or self.platform.navigation_checkpoint(device) != location):
                    raise StopWalk("context_changed")
                current = fresh
                if refusal:
                    raise refusal
                if screen_key(frame) != screen_key(fresh):
                    raise StopWalk("selection_stale")
                frame = fresh
                target = resolve(Step(target.handle or ""), frame, forbidden)
            else:
                target = resolve(step, frame, forbidden)
            if compare and target.handle != targets[i].handle:
                raise StopWalk("target_changed")
            execute(step, target, condition, model_used=used)
            if compare:
                key = location.return_key(origin)
                if not key:
                    raise StopWalk("return_not_proven")
                execute(Step(key), None, "")
                if screen_key(frame) != original or location != origin:
                    raise StopWalk("return_mismatch")
                trace[-1]["status"] = "restored"
        if compare:
            # Compare the complete label lists before clipping the result. A control
            # below a long shared header can be the only useful difference.
            shared = set(destinations[0]).intersection(destinations[1])
            output["comparison"] = [
                {"choice": i + 1, "step": 2 * i + 1, "target": trace[2 * i]["target"],
                 "unique_labels": [s for s in visible if s not in shared][:8]}
                for i, visible in enumerate(destinations)
            ]
        output["ok"] = True
        output["status"] = "compared" if compare else (
            "verified" if trace[-1]["status"] == "verified" else "observed"
        )
    except JobCancelledError:
        raise
    except (StopWalk, AuaError) as exc:
        output.update(
            status="stopped", stopped_at=active, retry_safe=False,
            reason=exc.code if isinstance(exc, AuaError) else str(exc),
            note="Inspect the last evidence. No automatic retry or undo.",
        )
    finally:
        evidence.finish(output, video=with_video)
    if current is not None and output.get("reason") not in {
        "protected_screen", "unconfirmed_screen", "target_changed", "context_changed",
        "unsafe_context", "session_finished", "missing_screen",
    }:
        output["observation"] = current.as_dict()
    if last and last.await_outcome and (output["ok"] or last.await_outcome != "satisfied"):
        output["await_outcome"] = last.await_outcome
    if last and last.stale_risk:
        output["stale_risk"] = last.stale_risk
    output["observation_contract"] = build_observation_contract(output, command="session_walk")
    return prioritize_action(output)
