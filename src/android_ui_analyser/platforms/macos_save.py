"""Save under an exact path through an app's own Save window, and prove it on disk."""

from __future__ import annotations

import os
from typing import Any

from ..errors import DeviceError, InterruptedInputError, UsageError
from .macos_host import loose, read_plist, until
from .macos_panel import FilePanel

_WORDS = "/System/Library/Frameworks/AppKit.framework/Resources/SavePanel.loctable"
Stamp = tuple[int, int, int]


class SaveQuestion(InterruptedInputError):
    """The app asks something else before it saves. Nothing is saved yet."""

    code = "macos_save_question"


def _stamp(path: str) -> Stamp | None:
    try:
        found = os.stat(path)
    except OSError:
        return None
    return found.st_ino, found.st_mtime_ns, found.st_size


def _listing(folder: str) -> dict[str, Stamp | None]:
    try:
        return {name: _stamp(os.path.join(folder, name)) for name in os.listdir(folder)}
    except OSError:
        return {}


def _titles(english: str) -> set[str]:
    """macOS's own words for one button, in every language."""
    tables = read_plist(_WORDS).values()
    found = {loose(str(words[english])) for words in tables if isinstance(words, dict) and english in words}
    return found | {loose(english)}


class SavePanel(FilePanel):
    kind = "save-panel"
    missing = "The app has no Save window open."
    advice = "Run the app's own Save As or Export command first, then name the file."

    def save(self, path: str, *, overwrite: bool = False) -> dict[str, Any]:
        """Fill in folder and name, prove both, press Save once and check the file itself."""
        ax = self._ax
        folder, name = ax.canonical(os.path.dirname(path)), os.path.basename(path)
        wanted = os.path.join(folder, name)
        before, listed = _stamp(wanted), _listing(folder)
        if before is not None and not overwrite:
            raise UsageError(
                "a file with that name is there already, and replacing it needs explicit permission",
                code="destructive_step_refused",
                hint="Choose another name, or pass --allow-destructive (MCP allow_destructive=true) "
                "with the user's approval.",
            )
        front = self._reach(folder)
        if before is not None and self._folder() != folder and not self._unfolded(folder):
            raise DeviceError(
                "AuA cannot see which folder the Save window is in, so it did not replace a file.",
                code="macos_save_unproven",
                hint="Expand the Save window with the arrow beside the name, then try again.",
            )
        field = self._named(self._panel, "saveAsNameTextField")
        if field is None:
            raise DeviceError("The Save window has no name field.", code="macos_no_file_panel")
        ax.set(field, "AXValue", name)
        button = self._named(self._panel, "OKButton")
        ready = button is not None and until(lambda: bool(ax.get(button, "AXEnabled")), 1.0)
        if not ready or ax.get(field, "AXValue") != name or not self._at(folder):
            raise DeviceError(
                "The Save window did not take that folder and name. Save was not pressed.",
                code="macos_save_unproven", hint="Check the Save window, or ask the user.",
            )
        ax.perform(button, "AXPress")
        self._finish(replace=before is not None)
        saved = until(lambda: (now := _stamp(wanted)) is not None and now != before, 5.0)
        if saved:
            size = os.path.getsize(wanted)
            note = f"Saved as {name} ({size} bytes), checked on disk."
            return {"saved": True, "path": wanted, "evidence": note + self._front_note(front)}
        other = [
            entry for entry, stamp in _listing(folder).items()
            if stamp != listed.get(entry) and entry.startswith(os.path.splitext(name)[0])
        ]
        if len(other) == 1:
            return {
                "saved": False, "path": os.path.join(folder, other[0]),
                "evidence": f"The app chose the name itself and saved {other[0]}, not {name}.",
            }
        raise InterruptedInputError(
            "Save was pressed and the window closed, but no such file has appeared.",
            hint="The app may still be writing. Check the folder before saving again.",
        )

    @staticmethod
    def _front_note(seconds: float) -> str:
        return f" The app was in front for {max(seconds, 0.1):.1f} s." if seconds else ""

    # -- the folder ------------------------------------------------------------------------

    def _folder(self) -> str | None:
        """The folder whose contents are on show. None when the window shows no files."""
        items = self._items()
        if not items:
            return None
        if items[0].view == "ColumnView":
            chosen = self._selected()
            if chosen and os.path.isdir(chosen[0]):
                return chosen[0]  # An empty folder adds no column of its own.
            return os.path.dirname(items[-1].path)
        # Opened folders add deeper rows. The shallowest rows belong to the folder itself.
        return os.path.dirname(min((item.path for item in items), key=lambda path: path.count(os.sep)))

    def _unfolded(self, folder: str) -> bool:
        """Open the small Save window to see its folder's real path, then fold it again."""
        ax = self._ax

        def arrow() -> Any:
            return self._named(self._panel, "NS_OPEN_SAVE_DISCLOSURE_TRIANGLE")

        found = arrow()
        if found is None or str(ax.get(found, "AXValue")) not in {"0", "False"}:
            return False
        ax.perform(found, "AXPress")
        right = until(lambda: self._folder() == folder, 3.0)
        if (found := arrow()) is not None and str(ax.get(found, "AXValue")) in {"1", "True"}:
            ax.perform(found, "AXPress")
            until(lambda: not self._items(), 2.0)
        return right

    def _at(self, folder: str) -> bool:
        shown = self._folder()
        if shown is not None:
            return shown == folder
        # A small Save window, or an empty folder, only names the folder.
        popup = self._named(self._panel, "where popup")
        value = "" if popup is None else str(self._ax.get(popup, "AXValue") or "")
        # macOS wraps names in direction marks and may add " — iCloud".
        plain = "".join(char for char in value if char.isprintable()).split(" — ")[0]
        return loose(plain) == loose(self._ax.display_name(folder))

    def _reach(self, folder: str) -> float:
        if self._go_to_box() is None:
            if self._folder() == folder:
                return 0.0
            for label, row in self._sidebar():
                if label.replace("\xa0", " ") == self._ax.display_name(folder):
                    self._ax.set(row, "AXSelected", True)
                    if until(lambda: self._folder() == folder, 1.5):
                        return 0.0
        front = self._go_to(folder)
        if not until(lambda: self._go_to_box() is None and self._at(folder), 2.0):
            # Another app may have come to the front first. Only the folder is chosen here.
            front += self._go_to(folder)
        if self._go_to_box() is not None or not until(lambda: self._at(folder), 2.0):
            raise DeviceError(
                "The Save window did not open that folder. Save was not pressed.",
                code="macos_save_unproven",
                hint="Its Go to Folder box may still be open. Try again in a moment, or ask the user.",
            )
        return front

    # -- after pressing Save ---------------------------------------------------------------

    def _question(self) -> Any:
        """A sheet that the Save window put up itself, such as the one about replacing."""
        ax = self._ax
        return next(
            (e for e in ax.children(self._panel)
             if ax.get(e, "AXRole") == "AXSheet" and ax.get(e, "AXIdentifier") != "GoToWindow"), None,
        )

    def _finish(self, *, replace: bool) -> None:
        ax = self._ax
        until(lambda: not self._open_panels() or self._question() is not None, 5.0)
        question = self._question() if self._open_panels() else None
        if question is not None:
            buttons = {
                loose(str(ax.get(e, "AXTitle") or "")): e for e in self._walk(question)
                if ax.get(e, "AXRole") == "AXButton"
            }
            confirm = next((buttons[title] for title in _titles("Replace") if title in buttons), None)
            if confirm is None:
                raise SaveQuestion(
                    "The app asks a question before it saves. Nothing is saved yet.",
                    hint="Read the attached screen and answer it with one tap.",
                )
            if not replace:
                # No such file was in the folder AuA named, so this is some other file.
                cancel = next((buttons[t] for t in _titles("Cancel") if t in buttons), None)
                if cancel is not None:
                    ax.perform(cancel, "AXPress")
                raise DeviceError(
                    "The app would replace a file that AuA did not expect. Nothing was replaced.",
                    code="macos_save_unproven", hint="Check the folder in the Save window.",
                )
            ax.perform(confirm, "AXPress")
        if not until(lambda: not self._open_panels(), 5.0):
            raise InterruptedInputError(
                "Save was pressed, but the Save window is still there.",
                hint="Check the window before continuing. Do not repeat the action.",
            )


__all__ = ["SavePanel", "SaveQuestion"]
