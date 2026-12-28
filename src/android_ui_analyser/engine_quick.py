"""Several plain steps in one call: ``do``. Each step is one ordinary action of the engine.

The words are the ones a person would use (``tap Continue``, ``type Ada into Name``), so a caller
needs no selector syntax and no screen between two steps it already knows.
"""

from __future__ import annotations

import contextlib
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .consequences import consequence, consequence_of_id
from .engine_support import is_field, name_a_field, proved_unchanged
from .errors import (
    AuaError,
    ElementNotFoundError,
    InterruptedInputError,
    SelectorNotFoundError,
    UsageError,
)
from .schema import ActionResult, Element
from .selectors import match_selector

if TYPE_CHECKING:
    from .engine import Engine

_APPEAR_S = 5.0  # a step may name what the step before it is still bringing up
_FIRST_S = 1.5  # nothing was done before the first step, so little is still on its way
_WAIT_MS = 15_000
_MOST = 25
_HELP = (
    "Steps: open X [in PROFILE or APP] · tap X · double-click X · right-click X · hold X · type TEXT [into FIELD] · clear FIELD · key K · back · "
    "menu A > B · window T · wait X · wait gone X · see X · scroll up|down|top|bottom · "
    "scroll to X · turn on|off X · pick CHOICE in X · set X to VALUE. "
    "X is a label, rid:ID or an el: id."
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
        if self.verb == "set":
            return f"set {self.into} to …"
        if self.into:
            return f"{self.verb} {self.what} in {self.into}"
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
            "longpress": "hold", "long-press": "hold", "doubleclick": "double-click",
            "double-tap": "double-click", "rightclick": "right-click"}.get(verb, verb)
    if verb == "back" and not rest:
        return QuickStep("key", "back")
    if verb == "type" and rest:
        # Quotes keep " into " as part of the text. The last one names the field.
        quoted = re.fullmatch(r"""(["'])(.*)\1(?:\s+into\s+(.+))?""", rest, re.DOTALL)
        if quoted:
            return QuickStep("type", quoted[2], _plain(quoted[3] or ""))
        text, found, field = rest.rpartition(" into ")
        return QuickStep("type", text, _plain(field)) if found and text else QuickStep("type", rest)
    if verb == "open" and rest.startswith(("/", "~")) and " in " in rest:
        path, _, app = rest.rpartition(" in ")
        # A file can have spaces and even " in " in its name.
        if "/" not in app and not os.path.exists(os.path.expanduser(rest)):
            return QuickStep("open", path.strip(), _plain(app))
        return QuickStep("open", rest)
    if verb == "open" and (inside := re.fullmatch(r"(\S+[.:/]\S+)\s+in\s+(.+)", rest)):
        return QuickStep("open", inside[1], _plain(inside[2]))
    if verb == "turn" and (switch := re.fullmatch(r"(on|off)\s+(.+)", rest, re.IGNORECASE)):
        return QuickStep(f"turn {switch[1].casefold()}", _plain(switch[2]))
    if verb in {"pick", "choose", "select"} and " in " in rest:
        choice, _, control = rest.rpartition(" in ")
        if choice.strip() and control.strip():
            return QuickStep("pick", _plain(choice), _plain(control))
    if verb == "set" and (change := re.fullmatch(r"(.+?)\s+to\s+(.+)", rest, re.DOTALL)):
        return QuickStep("set", _plain(change[2]), _plain(change[1]))
    if verb == "wait" and rest.casefold().startswith("gone "):
        return QuickStep("wait gone", _plain(rest[5:]))
    if verb == "scroll":
        if rest.casefold().startswith("to "):
            return QuickStep("scroll to", _plain(rest[3:]))
        if rest.casefold() in {"up", "down", "top", "bottom"}:
            return QuickStep("scroll", rest.casefold())
    elif verb in {"open", "tap", "double-click", "right-click", "hold", "clear", "key", "menu", "window", "wait", "see"} and rest:
        return QuickStep(verb, _plain(rest))
    raise UsageError(f"cannot read the step {words!r}", hint=_HELP)


def _named(what: str) -> dict[str, Any]:
    if what.startswith("el:"):
        return {"element_id": what}
    if what.startswith("rid:"):
        return {"selector": {"rid": what[4:]}}
    return {"selector": {"text": what.removeprefix("text:")}}


def _until_found(act: Callable[[], Any], patience: float) -> Any:
    """Act on what may still be appearing. Not finding it proves that nothing was sent."""
    end = time.monotonic() + patience
    while True:
        try:
            return act()
        except InterruptedInputError:
            raise
        except (ElementNotFoundError, SelectorNotFoundError):
            if time.monotonic() >= end:
                raise
        except UsageError as exc:
            # Nothing was pressed, and what lies over it may just be closing.
            if exc.code != "control_covered" or time.monotonic() >= end:
                raise
        time.sleep(0.15)


class _Guard:
    """Asks for permission by what a control really says, not only by what the caller called it."""

    def __init__(self, engine: Engine, allowed: bool) -> None:
        self._words = tuple(engine.config.memory.destructive_labels)
        self.allowed = allowed

    def words(self, step: QuickStep, *labels: str | None) -> None:
        self._refuse(step, consequence(labels, self._words))

    def _refuse(self, step: QuickStep, word: str | None) -> None:
        if word is not None and not self.allowed:
            raise UsageError(
                f"{step} ({word!r}) can delete, send, pay or end something, so it needs explicit permission",
                code="destructive_step_refused",
                hint="It was not done. With the user's approval add --allow-destructive "
                "(MCP allow_destructive=true).",
            )

    def identifier(self, step: QuickStep, name: str) -> None:
        self._refuse(step, consequence_of_id(name, self._words))

    def element(self, step: QuickStep, el: Element) -> None:
        # An id is a developer's word, such as post_title, so it only counts for a nameless control.
        if el.text or el.content_desc:
            self.words(step, el.text, el.content_desc)
        elif el.resource_id:
            self.identifier(step, el.resource_id)


def _asks(self: Engine, el: Element) -> bool:
    own = self.config.memory.destructive_labels
    if el.text or el.content_desc:
        return consequence((el.text, el.content_desc), own) is not None
    return bool(el.resource_id) and consequence_of_id(el.resource_id or "", own) is not None


# These press whatever has the focus.
_PRESSING = frozenset({"space", "62", "dpad_center", "23", "center", "select", "button_select", "button_a", "96"})


_HARMLESS_KEYS = frozenset("0123456789.,+-*/=%?")


def _key_is_safe(self: Engine, key: str) -> bool:
    """Return can send what was written, and Delete can delete what is selected."""
    name = key.strip().casefold().rsplit("+", 1)[-1].replace("-", "_").removeprefix("keycode_")
    ends = name in {"enter", "return", "send", "go", "done", "search", "next", "numpad_enter", "66", "160"}
    deletes = name in {"delete", "del", "backspace", "forward_delete", "forwarddelete", "forward_del", "67", "112"}
    held = key.strip().casefold().split("+")[:-1] if len(key.strip()) > 1 else []
    # Mail and other web apps delete, archive or send on one letter. Digits and sums do not.
    letter = len(key.strip()) == 1 and key.strip() not in _HARMLESS_KEYS or (
        len(name) == 1 and bool(held) and set(held) <= {"shift", "alt", "option", "opt"}
    )
    if name not in _PRESSING and not ends and not deletes and not letter:
        return True
    seen = self.analyze(source="hierarchy", with_ocr=False, record=False, with_image=False)
    focused = [el for el in seen.elements if el.focused and is_field(el)]
    if letter:
        return bool(focused)
    if name in _PRESSING:
        # In a field it is a space. Anywhere else it presses what has the focus.
        return bool(focused) or not any(el.focused and _asks(self, el) for el in seen.elements)
    if deletes:
        return bool(focused) and "+" not in key
    # In a field of one line Return confirms or searches. In a larger one it can send a message.
    return bool(focused) and not any(el.type.casefold().endswith("textarea") for el in focused)


def _field(self: Engine, name: str) -> dict[str, Any]:
    """The text field of that name. Its caption often carries the same words."""
    how = _named(name)
    if "element_id" in how:
        return how
    seen = self.analyze(source="hierarchy", with_ocr=False, record=False, with_image=False)
    every = [el for el in seen.elements if is_field(el)]
    fields: list[Element] = []
    if "text" in how["selector"]:
        # A field is known by its name first. What is typed in it is only its content.
        fields = match_selector(every, desc=how["selector"]["text"])
    if len(fields) != 1:
        fields = match_selector(every, **how["selector"])
    if len(fields) == 1:
        if fields[0].password:
            raise UsageError(f"{name!r} is a password field", hint="Ask the user to enter it.")
        return {"element_id": fields[0].published_id}
    if not fields and "text" in how["selector"]:
        # Its caption may be there already, but a caption takes no text.
        raise ElementNotFoundError(f"no text field is called {name!r}")
    return how  # Several fields: the ordinary lookup says so, with what is there.


def _type_after_tap(self: Engine, text: str, name: str, patience: float) -> None:
    """Type into the field that the step before tapped, where the platform never says what has the focus."""
    try:
        field = _until_found(lambda: _look(self, _field(self, name).get("element_id") or name), patience)
    except ElementNotFoundError as exc:
        exc.hint = exc.hint or 'Nothing was typed. Name the field: "type hello into Message".'
        raise
    if not is_field(field) or field.password:
        raise UsageError(
            f"{name!r} was tapped, but it is no text field", hint='Name the field: "type hello into Message".',
        )
    with self._acting("type"):
        self.platform.runtime_capability("ui.input", self.device).send_text(text, clear=False)
    end = time.monotonic() + 2.0
    while True:
        seen = self.analyze(source="hierarchy", with_ocr=False, record=False, with_image=False)
        if any(is_field(el) and text in (el.text or "") for el in seen.elements):
            return
        if time.monotonic() >= end:
            raise UsageError(
                "no text field shows the text", code="input_unconfirmed",
                hint="Look at the field before you type again.",
            )
        time.sleep(0.15)


def _type_here(self: Engine, text: str, patience: float) -> None:
    """Type into the field that has the focus, when there is exactly one."""
    end = time.monotonic() + patience
    while True:
        seen = self.analyze(source="hierarchy", with_ocr=False, record=False, with_image=False)
        fields = [el for el in seen.elements if el.focused and not el.password and is_field(el)]
        # The step before may have opened a field that takes the cursor a moment later.
        if len(fields) == 1 or time.monotonic() >= end:
            break
        time.sleep(0.15)
    if len(fields) != 1:
        raise UsageError(
            "no single text field has the focus",
            hint='Name it: "type hello into Message".',
        )
    # Nothing was named, so nothing is replaced: this only adds at the cursor.
    with self._acting("type"):
        self.platform.runtime_capability("ui.input", self.device).send_text(text, clear=False)


def _look(self: Engine, name: str) -> Element:
    how = _named(name)
    if "element_id" in how:
        return self._resolve_action_key(how["element_id"])
    return self.resolve_selector(**how["selector"], prefer_clickable=True)


def _switch(self: Engine, name: str, wanted: bool, patience: float) -> None:
    """Bring a switch into one state. Pressing it blindly could turn it the wrong way."""
    seen = _until_found(lambda: _look(self, name), patience)
    if seen.checked is None:
        raise UsageError(f"{name!r} is not a switch or a check box", hint=f'Use "tap {name}".')
    if seen.checked is wanted:
        return
    self.tap(seen.published_id, observe=False)
    end = time.monotonic() + 2.0
    while _look(self, name).checked is not wanted:
        if time.monotonic() >= end:
            raise UsageError(f"{name!r} did not turn {'on' if wanted else 'off'}", code="no_change")
        time.sleep(0.1)


def _right_click(self: Engine, name: str, patience: float) -> None:
    """Open the menu of one item. What it holds is on the next screen, ready to be tapped."""
    menus = self.platform.runtime_capability("ui.item_menu", self.device)
    seen = _until_found(lambda: _look(self, name), patience)
    with self._acting("right-click"):
        menus.show_item_menu(seen)


def _pick(self: Engine, step: QuickStep, guard: _Guard, patience: float) -> None:
    choice, control = step.what, step.into
    if self.platform.supports("ui.select"):
        try:
            _until_found(lambda: self.select_option(label=choice, **_named(control), observe=False), patience)
            return
        except UsageError as exc:
            if exc.code != "not_a_native_select":
                raise  # Nothing was sent: this list is drawn by the page itself, so it is tapped.
    if self.platform.supports("ui.page_choice"):
        seen = _until_found(lambda: _look(self, control), patience)
        guard.element(step, seen)
        pages = self.platform.runtime_capability("ui.page_choice", self.device)
        with self._acting("pick"):
            if pages.choose_in_page(seen, choice):
                return
    _until_found(lambda: self.tap(
        **_named(control), observe=False, _before_input=lambda el: guard.element(step, el)
    ), patience)
    _until_found(lambda: self.tap(
        **_named(choice), observe=False, _before_input=lambda el: guard.element(step, el)
    ), _APPEAR_S)


def _set(self: Engine, control: str, value: str, patience: float) -> None:
    """Give a field its text, or a slider its number."""
    how: dict[str, Any] = {}
    with contextlib.suppress(ElementNotFoundError):
        how = _field(self, control)
    if "element_id" not in how:
        # No field of that name is there. It is a slider, or it is still coming up.
        seen = _until_found(lambda: _look(self, control), patience)
        if not is_field(seen):
            if not self.platform.supports("ui.adjust") or not re.fullmatch(r"-?\d+(\.\d+)?", value):
                raise UsageError(f"{control!r} takes no value", hint=f'Use "pick CHOICE in {control}".')
            with self._acting("adjust"):
                self.platform.runtime_capability("ui.adjust", self.device).adjust(seen, float(value))
            return
        how = {"element_id": seen.published_id}
    _landed(self.input_text(text=value, **how, observe=False))


def _landed(result: ActionResult) -> None:
    if not result.ok:
        raise UsageError(
            "the field does not show the text", code="input_unconfirmed",
            hint="Look at the field before you type again.",
        )


def _wait_gone(self: Engine, what: str) -> None:
    by = "id" if what.startswith("rid:") else "text"
    end = time.monotonic() + _WAIT_MS / 1000
    while self.has(what.removeprefix("rid:"), by=by).found or getattr(self.device, "read_was_cut", False) is True:
        if time.monotonic() >= end:
            raise UsageError(f"{what!r} is still on the screen", code="wait_timeout")
        time.sleep(0.2)


def _run(
    self: Engine, step: QuickStep, *, guard: _Guard, patience: float, before: QuickStep | None = None
) -> str | None:
    """Do one step. Says something when it led to a place that only the user may work in."""
    verb, what = step.verb, step.what
    if verb == "open":
        where: dict[str, Any] = {"profile": step.into} if step.into else {}
        opened = self.open_link(what, observe=False, **where)
        if opened.not_for_agents:
            return opened.detail
    elif verb == "tap":
        _until_found(lambda: self.tap(
            **_named(what), observe=False, _before_input=lambda el: guard.element(step, el)
        ), patience)
    elif verb == "double-click":
        seen = _until_found(lambda: _look(self, what), patience)
        guard.element(step, seen)
        self.double_tap(seen.published_id, observe=False)
    elif verb == "right-click":
        _right_click(self, what, patience)
    elif verb == "hold":
        seen = _until_found(lambda: _look(self, what), patience)
        guard.element(step, seen)
        self.long_press(seen.published_id, observe=False)
    elif verb == "type":
        if step.into:
            _landed(_until_found(
                lambda: self.input_text(text=what, **_field(self, step.into), observe=False), patience
            ))
        elif before is not None and before.verb == "tap" and not self.platform.reports_focus:
            _type_after_tap(self, what, before.what, patience)
        else:
            _type_here(self, what, patience)
    elif verb == "clear":
        _until_found(lambda: self.clear(**_field(self, what), observe=False), patience)
    elif verb in {"turn on", "turn off"}:
        _switch(self, what, verb == "turn on", patience)
    elif verb == "pick":
        _pick(self, step, guard, patience)
    elif verb == "set":
        _set(self, step.into, what, patience)
    elif verb == "key":
        if not guard.allowed and not _key_is_safe(self, what):
            guard_hint = (
                "Return can send a message here, Delete can delete what is selected, and one letter "
                "can be a shortcut outside a text field."
            )
            raise UsageError(
                f"{step} needs explicit permission", code="destructive_step_refused",
                hint=f"{guard_hint} It was not pressed. Tap the button by name, or add --allow-destructive.",
            )
        self.key(what, observe=False)
    elif verb == "menu":
        self.menu(what, allow_destructive=guard.allowed, observe=False)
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
        by = "id" if what.startswith("rid:") else "text"
        name = what.removeprefix("rid:")
        # Later items first, then back over what was already passed.
        if not any(
            self.scroll_to(name, by=by, direction=way, max_swipes=40, observe=False).ok
            for way in ("up", "down")
        ):
            raise UsageError(f"{what!r} was not found by scrolling", code="scroll_target_not_found")
    else:
        ends = {"top": {"to_start": True}, "bottom": {"to_end": True}}
        moved = self.scroll(
            **ends.get(what, {"direction": "page-up" if what == "up" else "page-down"}),
            observe=False,
        )
        if not moved.ok:
            raise UsageError(f"it did not scroll: {moved.detail}", code="scroll_no_movement")
    return None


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
    guard = _Guard(self, allow_destructive)
    for step in plan:
        if step.verb in {"tap", "double-click", "hold", "pick"}:
            named = (step.what, step.into if step.verb == "pick" else None)
            for name in named:
                if name and name.startswith("rid:"):
                    guard.identifier(step, name[4:])
                elif name and not name.startswith("el:"):
                    guard.words(step, name)
    self.device.hold_window(True)  # No target, or one in use: say that. No step has run yet.
    try:
        return _run_plan(self, plan, guard, observe, with_image)
    finally:
        with contextlib.suppress(AuaError):
            self.device.hold_window(False)


def _run_plan(
    self: Engine, plan: list[QuickStep], guard: _Guard, observe: bool, with_image: bool | str | None
) -> ActionResult:
    done, trouble, left_to_user = 0, None, None
    for step in plan:
        try:
            self.device.hold_window(True)
            left_to_user = _run(
                self, step, guard=guard,
                patience=_APPEAR_S if done else _FIRST_S,
                before=plan[done - 1] if done else None,
            )
        except AuaError as exc:
            trouble = exc
            break
        done += 1
        if left_to_user is not None and done < len(plan) and plan[done].verb != "open":
            # The next step would land in whatever was there before.
            trouble = UsageError(
                f"the step before it left the screen to the user. {left_to_user}",
                hint="Open that place in the last step, or on its own.",
            )
            break
    if trouble is None:
        said = f"{done} of {len(plan)} steps done" + (f". {left_to_user}" if left_to_user else "")
        result = self._observe(
            ActionResult(ok=True, action="do", detail=said),
            observe and left_to_user is None, with_image,
            # A last step that saw what it waited for has settled the screen already.
            settle=plan[-1].verb not in {"wait", "see", "wait gone"},
        )
        last, hint = plan[-1], None
        if last.verb == "tap":
            seen = result.observation.elements if result.observation is not None else []
            if not any(
                el.focused and is_field(el)
                and (
                    last.what.casefold() in {(el.text or "").casefold(), (el.content_desc or "").casefold()}
                    or (last.what.startswith("el:") and el.published_id.startswith(last.what))
                )
                for el in seen
            ):
                hint = self.platform.ignored_tap_hint(mouse=False)
        elif last.verb in {"key", "menu"}:
            hint = self.platform.unanswered_command_hint(last.what)
        if (
            hint and proved_unchanged(result.change)
            and not getattr(self.device, "read_was_cut", False)
        ):
            result.detail, result.hint = f"{said}, but nothing to read changed after the last {last.verb}", hint
            if last.verb == "key":
                name_a_field(result)
        return result
    if not done and trouble.code == "no_target":
        raise trouble  # Nothing was named to act in, so nothing can have run.
    failed = plan[done]
    left = "; ".join(str(step) for step in plan[done + 1:])
    result = ActionResult(
        ok=False, action="do",
        detail=f"stopped at step {done + 1} of {len(plan)} ({failed}): {trouble.message}"
        + (f". Not run: {left}" if left else ""),
        note="Steps before it are done. Do not repeat them." if done else None,
        hint=trouble.hint,
    )
    # A name that was not found was looked for in the settled screen, and nothing was sent.
    looked = failed.verb in {"wait", "see", "wait gone"} or isinstance(
        trouble, (ElementNotFoundError, SelectorNotFoundError)
    )
    advice = result.note
    answer = self._observe(result, observe, with_image, settle=not looked)
    if not answer.observation_error and str(answer.note or "").startswith("Action dispatched"):
        answer.note = advice  # nobody knows here that this step was sent, only that it failed
    return answer


__all__ = ["QuickStep", "do_steps", "parse_quick_step"]
