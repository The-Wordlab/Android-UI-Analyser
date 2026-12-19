"""Guardrails for a short navigation request. No device or model access."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from .engine_support import _parse_await_terms
from .errors import UsageError
from .memory import RouteStep, is_destructive_step
from .schema import AnalyzeResult, Element, Source

# Extra caution for delegated navigation. This is a refusal list, never a proof
# that unknown JS or a native handler is reversible.
_CONSEQUENTIAL = (
    "delete", "remove", "submit", "send", "buy", "pay", "order", "purchase", "subscribe",
    "unsubscribe", "checkout", "check out", "save", "publish", "upload", "download",
    "sign in", "sign out", "sign up", "log in", "login", "logout", "log out", "register",
    "share", "grant", "allow", "authorize", "approve", "install", "uninstall", "accept",
    "confirm", "transfer", "apply", "invite", "post", "archive", "block", "dismiss",
    "reset", "password", "passkey", "credential", "permission", "authentication",
    "enable", "disable", "agree", "cancel", "discard", "connect", "disconnect", "unlock",
    "create", "add", "edit", "toggle", "update", "redeem", "revoke", "clear", "erase",
)


class StopWalk(Exception):
    """Stop now, preserving the trace. No compensating input on an uncertain state."""


@dataclass(frozen=True)
class Step:
    target: str = ""
    option: str | None = None
    until: str | None = None
    intent: str | None = None


def parse_steps(steps: Any, compare: bool) -> list[Step]:
    if not isinstance(steps, list) or not 1 <= len(steps) <= 4 or type(compare) is not bool:
        raise UsageError("Supply one to four navigation steps.")
    result = []
    for item in steps:
        if isinstance(item, str):
            item = {"target": item}
        if (
            not isinstance(item, dict) or ("target" in item) == ("intent" in item)
            or set(item) - {"target", "option", "until", "intent"}
            or any(
                not isinstance(s, str) or not s.strip() or len(s) > 256 or not s.isprintable()
                for s in item.values()
            )
        ):
            raise UsageError("Use an exact target, or an intent with a visible until condition.")
        step = Step(**item)
        if step.intent and (step.option or not step.until or compare):
            raise UsageError("An intent requires until and cannot compare or select an option.")
        if step.until:
            terms = _parse_await_terms(step.until, require_positive=True)
            if any(term.by not in {"text", "desc", "rid"} for term in terms):
                raise UsageError("Use only visible text, desc or rid conditions for a walk.")
        result.append(step)
    if compare and (len(result) != 2 or any(step.option for step in result)):
        raise UsageError("Compare requires exactly two navigation targets without selections.")
    return result


def _normalized(s: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", s).casefold().split())


def _matches(target: str, element: Element) -> bool:
    if target.startswith("el:"):
        return target == element.handle
    if target.startswith("rid:"):
        return target[4:] == element.resource_id
    return any(_normalized(target) == _normalized(value)
               for value in (element.text, element.content_desc) if value)


def resolve(step: Step, frame: AnalyzeResult, forbidden: list[str]) -> Element:
    """Resolve against one frame. A disabled or obstructed twin still creates ambiguity."""
    matches = [
        e for e in frame.elements
        if (e.clickable or e.pointer_blocked or e.type == "ComboBox") and _matches(step.target, e)
    ]
    if len(matches) != 1:
        raise StopWalk("ambiguous_target" if matches else "target_missing")
    e = matches[0]
    kind = e.type.casefold()
    if (
        e.source != Source.hierarchy or e.window not in (None, "app", "sheet") or e.named_by
        or e.busy or e.clipped or e.pointer_blocked or not e.enabled or not e.clickable
        or e.checkable or e.checked or e.selected or e.indeterminate or e.password
        or e.id_reusable is False or not e.handle
        or any(k in kind for k in (
            "input", "textfield", "edittext", "secure", "toggle", "checkbox", "switch",
            "slider", "stepper", "radio", "password", "textarea",
        ))
        or not (e.text or e.content_desc or e.resource_id)
        or (step.option and kind != "combobox")
    ):
        raise StopWalk("unsafe_target")
    for value in (e.text, e.content_desc, (e.resource_id or "").rsplit("/", 1)[-1], step.option):
        if not value:
            continue
        label = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", value)
        label = _normalized(re.sub(r"[\W_]+", " ", label))
        if is_destructive_step(RouteStep(kind="tap", label=label), (*_CONSEQUENTIAL, *forbidden)):
            raise StopWalk("consequential_target")
    return e


def screen_key(frame: AnalyzeResult) -> tuple[Any, ...]:
    """Full semantic state and layout, excluding volatile hashes, focus and handles."""
    return (
        frame.screen.app_id, frame.screen.surface_id, frame.screen.width, frame.screen.height,
        tuple(
            (e.type, e.window, e.resource_id, e.text, None if e.named_by else e.content_desc,
             e.clickable, e.enabled, e.checked, e.selected, e.busy, e.pointer_blocked, e.bounds)
            for e in frame.elements if e.source == Source.hierarchy and e.window != "system"
        ),
    )


def labels(frame: AnalyzeResult, *, controls: bool = False) -> list[str]:
    return list(dict.fromkeys(
        v for e in frame.elements
        if not (e.password or e.named_by or e.window in ("system", "ime"))
        and (not controls or (e.clickable and e.enabled and not e.pointer_blocked))
        if (v := e.text or e.content_desc) and len(v) <= 160
    ))
