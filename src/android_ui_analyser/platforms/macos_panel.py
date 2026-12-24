"""Pick files in an open macOS Open panel, and select the rows Peekaboo cannot click.

The panel is drawn by another process, so ordinary background input misses it. Accessibility
can still select its rows without taking the user's focus. Only a folder the panel cannot show
needs its "Go to Folder" box, which macOS opens for the front app alone.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

from ..errors import DeviceError, InterruptedInputError, UsageError
from .macos_ax import MacAccessError
from .macos_host import MacHost, until

OPEN_PANEL = "open-panel"
_PANELS = frozenset({OPEN_PANEL, "save-panel"})
_VIEWS = frozenset({"ListView", "ColumnView", "IconView"})
_LONG = frozenset({"AXOutline", "AXBrowser", "AXList", "AXTable"})
_G, _RETURN, _ESCAPE = 5, 36, 53
_MAX_NODES = 20_000
_T = TypeVar("_T")


@dataclass(frozen=True)
class _Item:
    """One file or folder on show: ``unit`` is what its ``holder`` selects."""

    path: str
    unit: Any
    holder: Any
    view: str


def _too_large() -> DeviceError:
    return DeviceError("The folder on show is too large to check.", code="macos_file_not_selected")


class FilePanel:
    """The single Open window of one process."""

    kind = OPEN_PANEL
    missing = "The app has no file window open."
    advice = "Press the app's own Open or Upload button first, then name the file."

    def __init__(self, access: MacHost, pid: int) -> None:
        self._ax = access
        self._pid = pid
        found = self._open_panels()
        if not found:
            raise DeviceError(self.missing, code="macos_no_file_panel", hint=self.advice)
        if len(found) != 1 or access.get(found[0][1], "AXIdentifier") != self.kind:
            raise DeviceError(
                "AuA needs a single file window of the right kind: `pick-file` works in an Open "
                "window, `save-as` in a Save window.",
                code="macos_no_file_panel", hint="Close the other file windows, or ask the user.",
            )
        self._window, self._panel = found[0]

    # -- reading ---------------------------------------------------------------------------

    def _open_panels(self) -> list[tuple[Any, Any]]:
        ax = self._ax
        return [
            (window, element)
            for window in ax.get(ax.application(self._pid), "AXWindows") or ()
            for element in (window, *ax.children(window))
            if ax.get(element, "AXIdentifier") in _PANELS
        ]

    def _named(self, root: Any, identifier: str) -> Any:
        return next(
            (e for e in self._walk(root) if self._ax.get(e, "AXIdentifier") == identifier), None
        )

    def _walk(self, root: Any) -> Iterator[Any]:
        """Everything but the contents of lists, which can hold thousands of files."""
        pending = [root]
        for _ in range(_MAX_NODES):
            if not pending:
                return
            element = pending.pop()
            yield element
            if self._ax.get(element, "AXRole") not in _LONG:
                pending.extend(reversed(self._ax.children(element)))
        raise _too_large()

    def _items(self) -> list[_Item]:
        """Files and folders on show in list, column or icon view, without the sidebar."""
        ax = self._ax
        items: list[_Item] = []
        pending: list[tuple[Any, Any, Any, str]] = [(self._panel, None, None, "")]
        for _ in range(_MAX_NODES):
            if not pending:
                return items
            element, unit, holder, view = pending.pop()
            try:
                role, identifier, url, children = ax.attrs(
                    element, ("AXRole", "AXIdentifier", "AXURL", "AXChildren")
                )
            except MacAccessError:
                continue  # Gone since its parent was read, as when a folder opens.
            if role == "AXScrollBar" or (role == "AXOutline" and identifier not in _VIEWS):
                continue  # The other outline is the sidebar.
            if unit is not None and url is not None and (path := ax.path(url)):
                items.append(_Item(path, unit, holder, view))
                continue
            view = identifier if identifier in _VIEWS else view
            holds = bool(view) and role in {"AXList", "AXOutline"}
            children = list(children or ())
            if role == "AXRow":
                children = children[:1]  # The other cells are the size, kind and date.
            for child in reversed(children):
                pending.append((child, child, element, view) if holds else (child, unit, holder, view))
        raise _too_large()

    def _selected(self) -> list[str]:
        ax = self._ax
        chosen: list[str] = []
        holder, picked = None, []
        for item in self._items():
            if item.view != "ColumnView":
                if self._is_on(item):
                    chosen.append(item.path)
                continue
            if item.holder is not holder:
                holder = item.holder
                picked = list(ax.get(holder, "AXSelectedChildren") or ())
                # Each column keeps its open folder selected. The last one names the choice.
                chosen = [] if picked else chosen
            if any(ax.same(item.unit, other) for other in picked):
                chosen.append(item.path)
        return chosen

    def _is_on(self, item: _Item) -> bool:
        ax = self._ax
        return bool(ax.get(item.unit, "AXSelected")) or (
            item.view == "IconView"
            and any(ax.get(child, "AXSelected") for child in ax.children(item.unit))
        )

    def _go_to_box(self) -> Any:
        ax = self._ax
        return next((e for e in ax.children(self._panel) if ax.get(e, "AXRole") == "AXSheet"), None)

    # -- selecting -------------------------------------------------------------------------

    def _pick(self, items: Sequence[_Item]) -> None:
        for view, name in (("ListView", "AXSelectedRows"), ("ColumnView", "AXSelectedChildren")):
            if units := [item.unit for item in items if item.view == view]:
                self._ax.set(items[0].holder, name, units)

    def _sidebar(self) -> list[tuple[str, Any]]:
        ax = self._ax
        outline = next(
            (e for e in self._walk(self._panel) if ax.get(e, "AXRole") == "AXOutline"
             and ax.get(e, "AXIdentifier") not in _VIEWS), None,
        )
        rows = [] if outline is None else list(ax.get(outline, "AXRows") or ())
        return [
            (next((str(ax.get(e, "AXValue")) for e in self._walk(row)
                   if ax.get(e, "AXRole") == "AXStaticText"), ""), row)
            for row in rows
        ]

    def _show(self, file: str) -> bool:
        """Open the file's folder by selections alone, from what the panel shows already."""
        above = [os.path.dirname(file)]
        while (parent := os.path.dirname(above[-1])) != above[-1]:
            above.append(parent)
        opened: set[str] = set()
        shortcuts: list[Any] | None = None
        while True:
            items = self._items()
            if any(item.path == file for item in items):
                return True
            step = next(
                (item for name in above if name not in opened for item in items
                 if item.path == name and item.view != "IconView"), None,
            )
            if step is not None:
                opened.add(step.path)
                if step.view == "ListView":
                    self._ax.set(step.unit, "AXDisclosing", True)
                else:
                    self._pick([step])
            else:
                if shortcuts is None:
                    # A sidebar name is only a label. The paths it leads to are what counts.
                    rows = self._sidebar()
                    shortcuts = [row for name in above for label, row in rows
                                 if label.replace("\xa0", " ") == self._ax.display_name(name)]
                if not shortcuts:
                    return False
                self._ax.set(shortcuts.pop(0), "AXSelected", True)
            shown = [item.path for item in items]
            until(lambda known=shown: [i.path for i in self._items()] != known, 1.5)  # type: ignore[misc]

    def _go_to(self, file: str) -> float:
        """Type the path into the panel's own box. The app is in front for about a second."""
        ax = self._ax
        panel_process = next(
            (pid for e in self._walk(self._panel) if (pid := ax.owner(e)) not in (None, self._pid)),
            self._pid,
        )
        with ax.in_front(self._pid, self._window) as front:
            if front.ready and self._go_to_box() is None:
                ax.key(panel_process, _G, command_shift=True)
            try:
                box = front.wait(self._go_to_box, 1.5) if front.ready else None
                field = None if box is None else self._named(box, "PathTextField")
                if field is not None:
                    ax.set(field, "AXValue", file)
                    time.sleep(0.15)  # The box looks the path up before Return may use it.
                    front.leave_to_user()
                    if ax.get(field, "AXValue") == file and ax.front() == self._pid:
                        ax.key(panel_process, _RETURN)
                        until(lambda: self._go_to_box() is None or front.touched(), 2.5)
            finally:
                if self._go_to_box() is not None:
                    ax.key(panel_process, _ESCAPE)
        return front.seconds

    def go(self, path: str) -> str:
        """Show a folder, or select a file, without pressing Open."""
        wanted = self._ax.canonical(path)
        inside = None
        if os.path.isdir(wanted):
            names = sorted(name for name in os.listdir(wanted) if not name.startswith("."))
            inside = os.path.join(wanted, names[0]) if names else None
        target, front = inside or wanted, 0.0
        shown = self._go_to_box() is None and self._show(target)
        if not shown:
            front = self._go_to(wanted)
            shown = until(lambda: any(item.path == target for item in self._items()), 2.0)
        if not shown and inside is not None:
            raise DeviceError(
                "The file window did not open that folder.", code="macos_file_not_selected",
                hint="Check the file window, or ask the user.",
            )
        if inside is None and os.path.isfile(wanted):
            self._pick([item for item in self._items() if item.path == wanted][:1])
        note = f"{os.path.basename(wanted) or wanted} in the file window. Open was not pressed"
        return note + (f". The app was in front for {front:.1f} s" if front else "")

    def choose(self, files: Sequence[str]) -> dict[str, Any]:
        """Select exactly ``files``, prove it, and only then press Open."""
        ax = self._ax
        wanted = sorted(ax.canonical(file) for file in files)
        if len({os.path.dirname(file) for file in wanted}) != 1 or len(set(wanted)) != len(wanted):
            raise UsageError("a file window takes different files from one folder at a time")

        def right() -> bool:
            return sorted(self._selected()) == wanted

        def pick() -> bool:
            for _ in range(3):
                # An opened folder can list a file that a group such as Recents shows as well.
                found = {item.path: item for item in reversed(self._items()) if item.path in wanted}
                self._pick(list(found.values()))
                if until(right, 1.0):
                    return True
                # Rows move while a large folder is still loading. Look the files up again.
            return False

        icons = any(item.view == "IconView" for item in self._items())
        if icons and len(wanted) > 1:
            raise DeviceError(
                "AuA can pick only one file in icon view. Nothing was picked.",
                code="macos_file_not_selected",
                hint="Switch the file window to list view, or pick the files one at a time.",
            )
        front = 0.0
        shown = self._go_to_box() is None and self._show(wanted[0])
        if not (shown and pick()):
            if shown and not icons:
                # The files are right there. The app only takes other types, or a single file.
                raise self._refused()
            front = self._go_to(wanted[0])
            if self._go_to_box() is not None:
                # Another app came to the front first, so the path was never confirmed.
                front += self._go_to(wanted[0])
            if self._go_to_box() is not None or not (until(right, 2.0) or pick()):
                raise DeviceError(
                    "The file window did not select exactly the requested files. Open was not pressed.",
                    code="macos_file_not_selected",
                    hint="Its Go to Folder box may still be open. Leave the Mac alone for a moment "
                    "and try again, or ask the user.",
                )
        button = self._named(self._panel, "OKButton")
        if button is None or not until(lambda: bool(ax.get(button, "AXEnabled")), 1.0):
            raise self._refused()
        if not right():
            raise DeviceError("The selection changed. Open was not pressed.", code="macos_file_not_selected")
        ax.perform(button, "AXPress")
        if not until(lambda: not self._open_panels(), 5.0):
            raise InterruptedInputError(
                "Open was pressed, but the file window is still there.",
                hint="Check the window before continuing. Do not repeat the action.",
            )
        note = "The file window had exactly this selection and closed."
        if front:
            note += (
                f" The app was in front for {front:.1f} s, because the file window could not be "
                "taken there in the background."
            )
        return {"received": True, "evidence": note}

    @staticmethod
    def _refused() -> DeviceError:
        return DeviceError(
            "The file window does not accept this selection. Open was not pressed.",
            code="macos_file_refused",
            hint="The app may want another file type, or one file instead of several.",
        )

    def select_at(self, x: float, y: float) -> bool:
        """Select the row under a screen point. False when no selectable row is there."""
        ax = self._ax
        rows: list[tuple[Any, _Item | None]] = [(row, None) for _, row in self._sidebar()]
        rows += [(item.unit, item) for item in self._items()]
        for unit, item in rows:
            holder = ax.get(unit, "AXParent")
            if all(self._covers(e, x, y) for e in (unit, ax.get(holder, "AXParent"))):
                return self._select_row(unit, item)
        return False

    def _select_row(self, unit: Any, item: _Item | None) -> bool:
        if item is None:
            self._ax.set(unit, "AXSelected", True)
            return bool(until(lambda: self._ax.get(unit, "AXSelected"), 0.5))
        if item.view == "IconView":
            return False
        self._pick([item])
        return until(lambda: self._selected() == [item.path], 0.5)

    def _covers(self, element: Any, x: float, y: float) -> bool:
        try:
            box = self._ax.box(element)
        except MacAccessError:
            return False
        return bool(box and box[0] <= x < box[0] + box[2] and box[1] <= y < box[1] + box[3])


__all__ = ["FilePanel"]
