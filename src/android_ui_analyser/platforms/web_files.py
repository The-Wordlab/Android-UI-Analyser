"""Give a page local files without opening a native file dialog. Playwright transports only."""

from __future__ import annotations

import base64
import mimetypes
import os
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from ..errors import AuaError, DeviceError, InterruptedInputError, UsageError

# A browser that refuses paths gets the bytes in pieces, below the 50 MB cap of one message.
# Divisible by three, so each piece is complete base64.
_CHUNK = 3 * 1024 * 1024
_MAX_COPIED = 256 * 1024 * 1024
# The system table can miss these, and pages check the type before accepting a file.
_TYPES = {
    ".avif": "image/avif", ".heic": "image/heic", ".heif": "image/heif", ".webp": "image/webp",
    ".m4a": "audio/mp4", ".m4v": "video/x-m4v", ".mkv": "video/x-matroska",
    ".mov": "video/quicktime", ".mp4": "video/mp4", ".webm": "video/webm",
}

# The file input that a control stands for: itself, its label's input, the only one inside it
# or a transparent one lying on top of it. Never a nearby input.
_INPUT_FOR = r"""
(element, hit) => {
  const isFile = node => node?.tagName === 'INPUT' && node.type === 'file';
  if (isFile(element)) return element;
  const label = element.closest('label');
  if (isFile(label?.control)) return label.control;
  const inside = element.querySelectorAll('input[type=file]');
  if (inside.length === 1) return inside[0];
  return isFile(hit) ? hit : null;
}
"""

FIND_OBSERVED = r"""
(candidates, request) => {
  const targets = candidates.filter(c =>
    Object.entries(request.facts).every(([key, value]) => (c[key] ?? null) === value) &&
    c.bounds.every((v, i) => Math.abs(v - request.bounds[i]) < 0.51)
  );
  if (targets.length !== 1) return null;
  const {element, bounds: [l, t, r, b]} = targets[0];
  const x = l + request.aim[0] * (r - l), y = t + request.aim[1] * (b - t);
  let hit = document.elementFromPoint(x, y);
  while (hit?.shadowRoot?.elementFromPoint) {
    const inner = hit.shadowRoot.elementFromPoint(x, y);
    if (!inner || inner === hit) break;
    hit = inner;
  }
  return {element, hit, x, y};
}
"""

FIND_AT_POINT = r"""
([x, y]) => {
  let element = document.elementFromPoint(x, y);
  while (element?.shadowRoot?.elementFromPoint) {
    const inner = element.shadowRoot.elementFromPoint(x, y);
    if (!inner || inner === element) break;
    element = inner;
  }
  return {element, hit: element, x, y};
}
"""

# Hidden inputs never reach an observation. Name one by id, test id or form name.
_FIND_INPUTS = r"""
name => {
  const inputs = [];
  const visit = root => {
    for (const element of root.querySelectorAll('*')) {
      if (element.tagName === 'INPUT' && element.type === 'file') inputs.push(element);
      if (element.shadowRoot) visit(element.shadowRoot);
    }
  };
  visit(document);
  return name === null ? inputs : inputs.filter(input => [input.id, input.name,
    ...['data-testid', 'data-test-id', 'data-test'].map(key => input.getAttribute(key))].includes(name));
}
"""

_DESCRIBE = r"""
input => ({
  name: input.id || input.getAttribute('data-testid') || input.name || '',
  disabled: input.matches(':disabled') || input.getAttribute('aria-disabled') === 'true',
  directory: input.hasAttribute('webkitdirectory'), multiple: input.multiple, accept: input.accept,
})
"""

# Record what the page is told, before its own handler may reset the input.
_WATCH = r"""
input => {
  const seen = {files: null};
  const note = () => { seen.files ??= Array.from(input.files, file => [file.name, file.size]); };
  for (const type of ['input', 'change']) input.addEventListener(type, note, {capture: true, once: true});
  return seen;
}
"""

_SEEN = r"""
seen => new Promise(resolve => {
  const until = performance.now() + 400;
  (function check() {
    if (seen.files || performance.now() > until) resolve(seen.files); else setTimeout(check, 10);
  })();
})
"""

_APPEND = r"""
(copy, text) => {
  const raw = atob(text), bytes = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
  copy.parts.push(bytes);
}
"""

_COMMIT = r"""
(input, copy) => {
  const transfer = new DataTransfer();
  for (const file of copy.files) transfer.items.add(file);
  input.files = transfer.files;
  input.dispatchEvent(new Event('input', {bubbles: true, composed: true}));
  input.dispatchEvent(new Event('change', {bubbles: true}));
}
"""


class NoFileChooser(InterruptedInputError):
    """The click went out once. The page may have done something else with it."""

    code = "web_no_file_chooser"


def mime_type(name: str) -> str:
    known = _TYPES.get(Path(name).suffix.lower())
    return known or mimetypes.guess_type(name, strict=False)[0] or "application/octet-stream"


def file_input(handles: ExitStack, found: Any) -> tuple[Any, Any, dict[str, float]]:
    """``(element, file input or None, click position)`` of one located control."""
    target = _element(handles, found.get_property("element"))
    if target is None:
        raise UsageError("nothing is at that point", hint="Read the screen again and pick the control.")
    control = _element(handles, found.evaluate_handle(f"f => ({_INPUT_FOR})(f.element, f.hit)"))
    position = found.evaluate(
        "f => { const r = f.element.getBoundingClientRect(); return {"
        "x: f.x - r.left - (f.element.clientLeft || 0), y: f.y - r.top - (f.element.clientTop || 0)}; }"
    )
    return target, control, position


def find_input(handles: ExitStack, frames: list[Any], name: str | None) -> Any:
    """The one file input the page holds, or the one called ``name``, visible or hidden."""
    found = []
    for frame in frames:
        listed = frame.evaluate_handle(_FIND_INPUTS, name)
        handles.callback(listed.dispose)
        for item in listed.get_properties().values():
            if (control := _element(handles, item)) is not None:
                found.append(control)
    if len(found) == 1:
        return found[0]
    wanted = "file input" if name is None else f"file input called {name!r}"
    if not found:
        raise UsageError(
            f"this page has no {wanted}",
            code="web_file_input_missing",
            hint="Name the button that asks for the file with --id, --rid, --text or --point. "
            "AuA clicks it once and answers the file request itself.",
        )
    names = [control.evaluate(_DESCRIBE) for control in found]
    raise UsageError(
        f"this page has {len(found)} matches for a {wanted}",
        hint="Pick one with --rid or name its button: "
        + "; ".join(f"{item['name'] or '(unnamed)'} accepts {item['accept'] or 'anything'}" for item in names),
    )


def ask_for_files(
    handles: ExitStack, page: Any, target: Any, click: Callable[[], None], timeout_ms: int,
) -> Any:
    """Click an upload button once and take the file request before a native dialog can open."""
    from playwright.sync_api import TimeoutError as DriverTimeout

    if target.evaluate("e => e.matches(':disabled') || e.getAttribute('aria-disabled') === 'true'"):
        raise UsageError("the upload control is disabled")
    if target.evaluate(
        "e => ['TEXTAREA', 'SELECT'].includes(e.tagName) || (e.tagName === 'INPUT' && "
        "!['button', 'submit', 'image'].includes(e.type))"
    ):
        raise UsageError("the target is another kind of form field, not an upload control")
    clicked = False
    try:
        with page.expect_file_chooser(timeout=timeout_ms) as pending:
            click()
            clicked = True
        control = pending.value.element
    except DriverTimeout:
        if not clicked:
            raise UsageError(
                "the upload control is covered or not ready",
                code="unsafe_action_target",
                hint="Inspect the current screen before trying again.",
            ) from None
        raise NoFileChooser(
            f"The control was clicked once, but the page did not ask for a file within {timeout_ms} ms.",
            hint="Check the attached screen. If a menu opened, name its item that opens files. "
            "Do not repeat this click.",
        ) from None
    handles.callback(control.dispose)
    return control


def give_files(handles: ExitStack, control: Any, files: list[str], timeout_ms: int) -> dict[str, Any]:
    """Set the files on ``control``, then report what the page itself was told."""
    facts = control.evaluate(_DESCRIBE)
    if facts["disabled"] or facts["directory"]:
        raise UsageError("the file input must be enabled and must not ask for a folder")
    if len(files) > 1 and not facts["multiple"]:
        raise UsageError("this file input accepts one file")
    expected = [[os.path.basename(name), os.stat(name).st_size] for name in files]
    total = sum(os.stat(name).st_size for name in files)
    by_path = bool(files) and _reads_paths(handles, control, files, expected, timeout_ms)
    copy = None if by_path else _copy(handles, control, files, total)
    seen = control.evaluate_handle(_WATCH)
    handles.callback(seen.dispose)
    if by_path:
        control.set_input_files(files, timeout=timeout_ms)
    else:
        control.evaluate(_COMMIT, copy)
    try:
        received = seen.evaluate(_SEEN)
    except Exception:
        # A form may leave for its next page as soon as it has a file.
        received = None
    return {
        "input": facts["name"], "via": "path" if by_path else "copy",
        "received": None if received is None else received == expected,
    }


def _element(handles: ExitStack, handle: Any) -> Any:
    handles.callback(handle.dispose)
    return handle.as_element()


def _reads_paths(
    handles: ExitStack, control: Any, files: list[str], expected: list[list[Any]], timeout_ms: int,
) -> bool:
    """Try the paths on an input outside the page, where no handler can see them.

    Chrome refuses paths from an extension without "Allow access to file URLs". A browser on
    another machine or phone accepts them and hands the page an empty file.
    """
    probe = _element(handles, control.evaluate_handle(
        "input => { const probe = input.ownerDocument.createElement('input');"
        " probe.type = 'file'; probe.multiple = true; return probe; }"
    ))
    try:
        probe.set_input_files(files, timeout=timeout_ms)
        return bool(probe.evaluate("p => Array.from(p.files, f => [f.name, f.size])") == expected)
    except Exception:
        return False


def _copy(handles: ExitStack, control: Any, files: list[str], total: int) -> Any:
    if total > _MAX_COPIED:
        raise UsageError(
            f"this browser cannot read local paths, and {total // (1024 * 1024)} MB is too much to copy",
            code="web_file_too_large",
            hint="In chrome://extensions, open Playwright Extension and turn on "
            "'Allow access to file URLs'. AuA then passes the path.",
        )
    copy = control.evaluate_handle("() => ({files: [], parts: []})")
    handles.callback(copy.dispose)
    for name in files:
        with open(name, "rb") as source:
            while chunk := source.read(_CHUNK):
                copy.evaluate(_APPEND, base64.b64encode(chunk).decode("ascii"))
        copy.evaluate(
            "(copy, f) => { copy.files.push(new File(copy.parts, f.name, "
            "{type: f.type, lastModified: f.modified})); copy.parts = []; }",
            {"name": os.path.basename(name), "type": mime_type(name),
             "modified": int(os.stat(name).st_mtime * 1000)},
        )
    return copy


def private_errors(
    operation: Callable[[], dict[str, Any]], page_gone: Callable[[], bool],
) -> dict[str, Any]:
    """Driver errors can quote a local path. Keep them out of results and journals."""
    try:
        return operation()
    except AuaError:
        raise
    except Exception:
        if page_gone():
            raise  # The connection reports a lost page itself, without quoting the driver.
        raise DeviceError(
            "the page did not take the files",
            code="web_file_selection_failed",
            hint="Inspect the current screen before trying again.",
        ) from None
