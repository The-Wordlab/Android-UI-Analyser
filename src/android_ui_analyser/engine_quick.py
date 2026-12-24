"""Several plain steps in one call: ``do``. Each step is one ordinary action of the engine.

The words are the ones a person would use (``tap Continue``, ``type Ada into Name``), so a caller
needs no selector syntax and no screen between two steps it already knows.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .errors import (
    AuaError,
    ElementNotFoundError,
    InterruptedInputError,
    SelectorNotFoundError,
    UsageError,
)
from .memory import RouteStep, is_destructive_step
from .schema import ActionResult, Element
from .selectors import match_selector

if TYPE_CHECKING:
    from .engine import Engine

_APPEAR_S = 5.0  # a step may name what the step before it is still bringing up
_WAIT_MS = 15_000
_MOST = 25
_HELP = (
    "Steps: open X [in PROFILE] · tap X · hold X · type TEXT [into FIELD] · clear FIELD · key K · back · "
    "menu A > B · window T · wait X · wait gone X · see X · scroll up|down|top|bottom · "
    "scroll to X. X is a label, rid:ID or an el: id."
)


@dataclass(frozen=True)
class QuickStep:
    verb: str
    what: str = ""
    into: str = ""

    def __str__(self) -> str:
        # What is typed can be private and never belongs in a report.
        if self.verb == "type":
            return "type …" + (f" into {self.into}" if self.into else "")
        return f"{self.verb} {self.what}".strip()


def _plain(value: str) -> str:
    value = value.strip()
    if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def parse_quick_step(line: str) -> QuickStep:
    words = str(line or "").strip()
    verb, _, rest = words.partition(" ")
    verb, rest = verb.casefold(), rest.strip()
    verb = {"click": "tap", "press": "key", "input": "type", "assert": "see", "goto": "open",
            "longpress": "hold", "long-press": "hold"}.get(verb, verb)
    if verb == "back" and not rest:
        return QuickStep("key", "back")
    if verb == "type" and rest:
        # Quotes keep " into " as part of the text. The last one names the field.
        quoted = re.fullmatch(r"""(["'])(.*)\1(?:\s+into\s+(.+))?""", rest, re.DOTALL)
        if quoted:
            return QuickStep("type", quoted[2], _plain(quoted[3] or ""))
        text, found, field = rest.rpartition(" into ")
        return QuickStep("type", text, _plain(field)) if found and text else QuickStep("type", rest)
    if verb == "open" and (inside := re.fullmatch(r"(\S+[.:/]\S+)\s+in\s+(.+)", rest)):
        return QuickStep("open", inside[1], _plain(inside[2]))
    if verb == "wait" and rest.casefold().startswith("gone "):
        return QuickStep("wait gone", _plain(rest[5:]))
    if verb == "scroll":
        if rest.casefold().startswith("to "):
            return QuickStep("scroll to", _plain(rest[3:]))
        if rest.casefold() in {"up", "down", "top", "bottom"}:
            return QuickStep("scroll", rest.casefold())
    elif verb in {"open", "tap", "hold", "clear", "key", "menu", "window", "wait", "see"} and rest:
        return QuickStep(verb, _plain(rest))
    raise UsageError(f"cannot read the step {words!r}", hint=_HELP)


def _named(what: str) -> dict[str, Any]:
    if what.startswith("el:"):
        return {"element_id": what}
    if what.startswith("rid:"):
        return {"selector": {"rid": what[4:]}}
    return {"selector": {"text": what.removeprefix("text:")}}


def _until_found(act: Callable[[], Any]) -> Any:
    """Act on what may still be appearing. Not finding it proves that nothing was sent."""
    end = time.monotonic() + _APPEAR_S
    while True:
        try:
            return act()
        except InterruptedInputError:
            raise
        except (ElementNotFoundError, SelectorNotFoundError):
            if time.monotonic() >= end:
                raise
            time.sleep(0.15)


def _is_field(el: Element) -> bool:
    return any(word in el.type.casefold() for word in ("field", "area", "edit", "input", "combo"))


def _field(self: Engine, name: str) -> dict[str, Any]:
    """The text field of that name. Its caption often carries the same words."""
    how = _named(name)
    if "element_id" in how:
        return how
    seen = self.analyze(source="hierarchy", with_ocr=False, record=False, with_image=False)
    fields = [el for el in match_selector(seen.elements, **how["selector"]) if _is_field(el)]
    if len(fields) != 1:
        fields = match_selector([el for el in seen.elements if _is_field(el)], **how["selector"])
    # Several fields or none: the ordinary lookup says so, with what is there.
    return {"element_id": fields[0].published_id} if len(fields) == 1 else how


def _type_here(self: Engine, text: str) -> None:
    """Type into the field that has the focus, when there is exactly one."""
    seen = self.analyze(source="hierarchy", with_ocr=False, record=False, with_image=False)
    fields = [el for el in seen.elements if el.focused and not el.password and _is_field(el)]
    if len(fields) != 1:
        raise UsageError(
            "no single text field has the focus",
            hint='Name it: "type hello into Message".',
        )
    self.input_text(fields[0].published_id, text, observe=False)


def _wait_gone(self: Engine, what: str) -> None:
    by = "id" if what.startswith("rid:") else "text"
    end = time.monotonic() + _WAIT_MS / 1000
    while self.has(what.removeprefix("rid:"), by=by).found:
        if time.monotonic() >= end:
            raise UsageError(f"{what!r} is still on the screen", code="wait_timeout")
        time.sleep(0.2)


def _run(self: Engine, step: QuickStep, *, allow_destructive: bool) -> None:
    verb, what = step.verb, step.what
    if verb == "open":
        where: dict[str, Any] = {"profile": step.into} if step.into else {}
        self.open_link(what, observe=False, **where)
    elif verb == "tap":
        _until_found(lambda: self.tap(**_named(what), observe=False))
    elif verb == "hold":
        _until_found(lambda: self.long_press(**_named(what), observe=False))
    elif verb == "type":
        if step.into:
            _until_found(lambda: self.input_text(text=what, **_field(self, step.into), observe=False))
        else:
            _type_here(self, what)
    elif verb == "clear":
        _until_found(lambda: self.clear(**_field(self, what), observe=False))
    elif verb == "key":
        self.key(what, observe=False)
    elif verb == "menu":
        self.menu(what, allow_destructive=allow_destructive, observe=False)
    elif verb == "window":
        self.app_window(what, observe=False)
    elif verb in {"wait", "see"}:
        by = "id" if what.startswith("rid:") else "text"
        limit = _WAIT_MS if verb == "wait" else 2_000
        if not self.has(what.removeprefix("rid:"), by=by, timeout_ms=limit).found:
            raise UsageError(f"{what!r} is not on the screen", code="wait_timeout")
    elif verb == "wait gone":
        _wait_gone(self, what)
    elif verb == "scroll to":
        found = self.scroll_to(what, observe=False)
        if not found.ok:
            raise UsageError(f"{what!r} was not found by scrolling", code="scroll_target_not_found")
    else:
        ends = {"top": {"to_start": True}, "bottom": {"to_end": True}}
        moved = self.scroll(
            **ends.get(what, {"direction": "page-up" if what == "up" else "page-down"}),
            observe=False,
        )
        if not moved.ok:
            raise UsageError(f"it did not scroll: {moved.detail}", code="scroll_no_movement")


def do_steps(
    self: Engine,
    steps: Sequence[str],
    *,
    allow_destructive: bool = False,
    observe: bool = True,
    with_image: bool | str | None = None,
) -> ActionResult:
    """Run plain steps in order and return the last screen. Stops at the first that fails.

    Every step is read before the first one runs, and a step that names something destructive
    needs ``allow_destructive``.
    """
    plan = [parse_quick_step(line) for line in steps]
    if not plan or len(plan) > _MOST:
        raise UsageError(f"give 1 to {_MOST} steps", hint=_HELP)
    lexicon = self.config.memory.destructive_labels
    for number, step in enumerate(plan, 1):
        label = RouteStep(kind="tap", label=step.what)
        if step.verb in {"tap", "hold"} and not allow_destructive and is_destructive_step(label, lexicon):
            raise UsageError(
                f"step {number} ({step}) can delete, send or pay, so it needs explicit permission",
                code="destructive_step_refused",
                hint="Nothing was done. With the user's approval add --allow-destructive "
                "(MCP allow_destructive=true).",
            )
    done, trouble = 0, None
    for step in plan:
        try:
            _run(self, step, allow_destructive=allow_destructive)
        except AuaError as exc:
            trouble = exc
            break
        done += 1
    if trouble is None:
        return self._observe(
            ActionResult(ok=True, action="do", detail=f"{done} of {len(plan)} steps done"),
            observe, with_image,
            # A last step that saw what it waited for has settled the screen already.
            settle=plan[-1].verb not in {"wait", "see", "wait gone"},
        )
    failed = plan[done]
    left = "; ".join(str(step) for step in plan[done + 1:])
    result = ActionResult(
        ok=False, action="do",
        detail=f"stopped at step {done + 1} of {len(plan)} ({failed}): {trouble.message}"
        + (f". Not run: {left}" if left else ""),
        note=trouble.hint or "Steps before it are done. Do not repeat them.",
    )
    return self._observe(result, observe, with_image)


__all__ = ["QuickStep", "do_steps", "parse_quick_step"]
