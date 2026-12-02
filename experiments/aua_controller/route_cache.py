"""Replay a passing run's own actions first, on the next run of the same goal.

A model-driven run pays a chat-model turn, and often a decision-model request, for every step,
even when neither the app nor the goal has changed since the last run that passed. This replays
that run's executed actions as host actions instead, through the controller's ordinary tool
path. Each replayed step therefore leaves the same journal entry, evidence frame and judge input
as a step a model chose, and the primary-flow export still sees one ordinary action suffix.

Element ids are minted per observation, so a cached step remembers what its target looked like
(resource id, text, description) and finds that element again on the screen in front of it. The
first step that does not land - a target still absent after one short wait, an ambiguous match,
or an action AUA reports as failed - ends the replay. The run then carries on from that screen
with the navigator and the chat model, exactly as it would without a cache. When that run
passes, its own journal becomes the next cache entry: the replayed prefix and the repair together.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from experiments.aua_controller.agent_loop import definitive_selector_miss
from experiments.aua_controller.session_state import observation_frame

FORMAT = "aua-cached-route-v1"
#: Reads, assertions and the finish claim are the model's own checks, not route.
NOT_REPLAYED = frozenset({
    "analyze_screen", "session_progress", "session_finish", "expect_and_analyze",
    "job_start", "job_status", "job_cancel",
})
#: What a target is recognised by. Bounds are only a tie-break between equal matches.
TARGET_FIELDS = (("resource_id", "rid"), ("text",), ("content_desc", "desc"))
#: Reads with a timeout: one that did not see what it waited for changed nothing on screen.
WAITS = frozenset({"wait_and_analyze"})
TEXT_LIMIT = 200  # resolved targets keep at most this much of an element's text
WAIT_FOR_TARGET_MS = 8000


def route_from_journal(records: Iterable[Any]) -> list[dict[str, Any]]:
    """The replayable actions of a finished run, in order.

    A selector AUA refused before sending anything is skipped: nothing happened. So is a wait that
    ran out - among them the replay's own wait for a target that had been renamed, which would
    otherwise cut the repaired route short at the very step it repaired. The route stops
    at the first action whose effect is unknown or whose target cannot be named again, because
    every later step depends on the screen that action left.
    """
    route: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, Mapping) or record.get("executed") is not True:
            continue
        tool = record.get("tool")
        if not isinstance(tool, str) or tool in NOT_REPLAYED:
            continue
        result = record.get("result")
        if definitive_selector_miss(result):
            continue
        if not isinstance(result, Mapping) or result.get("ok") is not True:
            if tool in WAITS:
                continue
            break
        arguments = dict(record.get("arguments") or {})
        step: dict[str, Any] = {"tool": tool, "arguments": arguments}
        if "id" in arguments:
            target = _target_of(record.get("resolved_target"))
            if target is None:
                break
            del arguments["id"]
            step["target"] = target
        route.append(step)
    return route


def _target_of(resolved: Any) -> dict[str, Any] | None:
    if not isinstance(resolved, Mapping):
        return None
    target: dict[str, Any] = {}
    for names in TARGET_FIELDS:
        value = next((resolved.get(name) for name in names if isinstance(resolved.get(name), str)), None)
        if value and value.strip():
            target[names[0]] = value[:TEXT_LIMIT]
    bounds = resolved.get("bounds")
    if isinstance(bounds, list):
        target["bounds"] = list(bounds)
    if not target.keys() - {"bounds"}:
        # An unlabelled icon (a back arrow, a gear): only the same kind of control in the very
        # same place is the same choice, and a moved layout simply ends the replay there.
        if not isinstance(bounds, list) or not isinstance(resolved.get("type"), str):
            return None
        target["type"] = resolved["type"]
    return target


def write_route(path: Path, route: Sequence[dict[str, Any]], *, goal: str) -> None:
    path.write_text(json.dumps({"format": FORMAT, "goal": goal, "route": list(route)},
                               ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_route(path: Path, *, goal: str) -> list[dict[str, Any]]:
    """A cached route for exactly this goal; a route recorded for other words is not this goal's."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ValueError("not a cached route")
    if data.get("goal") != goal:
        raise ValueError("the cached route was recorded for a different goal")
    route = data.get("route")
    if not isinstance(route, list) or not all(
            isinstance(step, dict) and isinstance(step.get("tool"), str)
            and isinstance(step.get("arguments"), dict) for step in route):
        raise ValueError("cached route steps are malformed")
    return route


def _value(element: Mapping[str, Any], names: Sequence[str]) -> str | None:
    for name in names:
        value = element.get(name)
        if isinstance(value, str):
            return value[:TEXT_LIMIT]
    return None


def _is_target(element: Mapping[str, Any], target: Mapping[str, Any]) -> bool:
    labels = [names for names in TARGET_FIELDS if names[0] in target]
    if labels:
        return all(_value(element, names) == target[names[0]] for names in labels)
    # An unlabelled icon: the same kind of control in the very same place.
    return element.get("type") == target.get("type") and element.get("bounds") == target.get("bounds")


def find_target(frame: Mapping[str, Any] | None, target: Mapping[str, Any]) -> tuple[str, Any]:
    """('found', id), ('absent', None) or ('ambiguous', None) on this one frame."""
    if frame is None:
        return "absent", None
    matches = [element for element in frame.get("elements") or []
               if isinstance(element, Mapping) and _is_target(element, target)]
    if not matches:
        return "absent", None
    if len(matches) > 1 and isinstance(target.get("bounds"), list):
        # Equal rows: only the one where the passing run pressed is the same choice.
        matches = [element for element in matches if element.get("bounds") == target["bounds"]]
    if len(matches) != 1:
        return "ambiguous", None
    return "found", matches[0].get("id")


class RouteReplay:
    """A host that replays one cached route, then hands every later step to *inner*.

    *inner* is the run's own navigator, or None to leave later steps with the chat model. The
    agent loop reads ``engine``/``provider``/``model``/``last_decision``/``last_declined`` from
    its host, so those name the cache while it answers and *inner* afterwards.
    """

    def __init__(self, route: Sequence[dict[str, Any]], *, offered: Iterable[str], inner: Any = None):
        self.route = list(route)
        self.offered = set(offered)
        self.inner = inner
        self.position = 0  # the next cached step
        self.pending: str | None = None  # "action" or "wait" while the loop runs our proposal
        self.waited = False  # the one short wait the current step may spend
        self.retried = False  # the one fresh read the current step may spend
        self.stopped: dict[str, Any] | None = None
        self.serving = False

    def _attribute(self, name: str, cached: Any) -> Any:
        return cached if self.serving else getattr(self.inner, name, None)

    engine = property(lambda self: self._attribute("engine", "route-cache"))
    provider = property(lambda self: self._attribute("provider", None))
    model = property(lambda self: self._attribute("model", None))
    last_decision = property(lambda self: self._attribute("last_decision", None))
    last_declined = property(lambda self: self._attribute("last_declined", None))

    def _stop(self, reason: str) -> None:
        step = self.route[self.position]
        self.stopped = {"at": self.position, "tool": step["tool"], "reason": reason}

    def forget(self) -> None:
        """AUA refused our action as stale before sending it: read again, retry once, then stop."""
        if not self.serving:
            forget = getattr(self.inner, "forget", None)
            if callable(forget):
                forget()
            return
        self.pending = None
        if self.retried:
            self._stop("the target was refused as stale twice")
        self.retried = True

    async def __call__(self, result: Any) -> dict[str, Any] | None:
        if self.stopped is None and self.position < len(self.route):
            action = self._next(result)
            if action is not None:
                self.serving = True
                return action
            if self.stopped is None:
                # Every step fitted. In the run that recorded the route, the next move was the
                # chat model's own (its checks and its finish claim), so give it this turn
                # rather than first spending a navigator request on a screen it would decline.
                self.serving = False
                return None
        self.serving = False
        return await self.inner(result) if self.inner is not None else None

    def _next(self, result: Any) -> dict[str, Any] | None:
        if self.pending == "action":
            self.pending = None
            if not isinstance(result, Mapping) or result.get("ok") is not True:
                error = result.get("error") if isinstance(result, Mapping) else None
                code = error.get("code") if isinstance(error, Mapping) else None
                self._stop(f"the action returned {code or 'no success'}")
                return None
            self.position += 1
            self.waited = self.retried = False
            if self.position >= len(self.route):
                return None
        self.pending = None
        step = self.route[self.position]
        if step["tool"] not in self.offered:
            self._stop("this run does not offer the tool")
            return None
        arguments = dict(step["arguments"])
        target = step.get("target")
        if isinstance(target, Mapping):
            status, element_id = find_target(observation_frame(result), target)
            if status == "ambiguous":
                self._stop("more than one element matches the target")
                return None
            if status == "absent":
                if self.waited or "wait_and_analyze" not in self.offered:
                    self._stop("the target is not on the screen")
                    return None
                self.waited = True
                self.pending = "wait"
                wait: dict[str, Any] = {"timeout": WAIT_FOR_TARGET_MS}
                if target.get("text"):
                    wait["for_"] = target["text"]
                else:
                    wait["idle"] = True
                return {"tool": "wait_and_analyze", "arguments": wait,
                        "reason": f"cached route step {self.position + 1}: waiting for its target"}
            arguments["id"] = element_id
        self.pending = "action"
        return {"tool": step["tool"], "arguments": arguments,
                "reason": f"cached route step {self.position + 1} of {len(self.route)}"}

    def report(self) -> dict[str, Any]:
        return {"steps": len(self.route), "replayed": self.position, "stopped": self.stopped}
