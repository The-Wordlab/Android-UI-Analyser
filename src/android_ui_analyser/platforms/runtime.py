"""Platform-neutral runtime contract for one connected automation target.

Adapters return a ``TargetRuntime`` from :meth:`PlatformAdapter.connect`.  The contract uses
semantic UI operations and AUA's canonical screen-coordinate space; native transports, selector
grammars, key codes, paths, and diagnostic formats belong to the platform implementation.

``android_ui_analyser.device.Device`` remains as a compatibility name for the historical Android
runtime surface.  New adapters should inherit this class directly.
"""

from __future__ import annotations

import time
from abc import ABC
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from ..errors import DeviceError
from ..providers.base import Bounds, ScreenImage
from ..read_budget import ReadBudget
from ..schema import AppContext, Element, MatchMode, ShellResult
from .geometry import DisplayGeometry


@dataclass(frozen=True)
class ScrollStep:
    """What one step of :meth:`TargetRuntime.scroll_container` did, read back from the target."""

    moved: bool
    distance: int = 0
    """Canonical pixels the content travelled; 0 when it moved by an unknown amount."""
    evidence: str | None = None
    """``scroll-offset`` | ``content-turnover`` | ``scroll-edge`` | ``into-view`` |
    ``container-unverified``."""
    box: Bounds | None = None
    """Where the same container is now. Its visible part can grow or shrink at either end."""
    hint: str | None = None
    """What to do when the container could not be scrolled."""
    via: str | None = None
    """The platform's name for the way that moved it, when it has more than one."""


@dataclass(frozen=True)
class ListRow:
    """One row of a list, with the parts of it the app names."""

    text: str
    fields: tuple[tuple[str, str], ...] = ()

    @property
    def key(self) -> tuple[str, tuple[tuple[str, str], ...]]:
        return (self.text, self.fields)


@dataclass(frozen=True)
class Opened:
    """Where ``open_link`` arrived.

    ``observe`` is false when there is nothing to read after it. ``user_only`` says that the place
    is not for agents at all. ``settled`` is true when the target was there already, so nothing on
    screen is still loading.
    """

    detail: str
    observe: bool = True
    settled: bool = False
    user_only: bool = False


class TargetRuntime(ABC):
    """Semantic operations on one connected target.

    Every operation is capability-gated. Conservative defaults make a runtime instantiable with
    only the surfaces its adapter declares, while structural validation rejects a declaration
    whose methods were left on these stubs. This keeps a discovery-only or hierarchy-only plugin
    from implementing unrelated input, lifecycle, or Android behavior merely to satisfy an ABC.

    ``target_id`` is the one required identity. ``serial`` is a read-only compatibility
    projection for historical Android-facing callers; a new runtime implements only
    ``target_id`` and does not need to model Android serials.
    """

    target_id: str
    """Stable adapter-local identifier required at the adapter connection boundary."""

    @property
    def serial(self) -> str:
        """Legacy Android spelling of :attr:`target_id`.

        Shared compatibility surfaces still emit ``serial`` in some payloads. Keeping the alias
        here lets an API-v1 plugin expose only the neutral identity while those callers migrate;
        platform implementations must not treat it as a second identifier.
        """

        return self.target_id

    def display_geometry(self) -> DisplayGeometry:
        """Coordinate transform for this frame, identity for existing runtimes.

        Bounds returned to shared code and coordinates accepted by every input operation are
        canonical screenshot pixels. A runtime backed by native logical points overrides this
        method and performs the inverse transform inside its input methods.
        """

        return DisplayGeometry.identity(*self.window_size())

    # -- capability-gated capture -----------------------------------------

    def execute_development_tool(
        self, operation: str, arguments: list[str], options: dict[str, Any],
        project_dir: str | None, timeout_s: float,
    ) -> dict[str, Any]:
        """Execute a validated developer-tool operation on this exact target."""
        raise DeviceError("target developer tools are unsupported", code="unsupported_capability")

    def restore_development_tool(self, session_id: str) -> dict[str, Any]:
        """Idempotently end an owned diagnostic session and restore its device state."""
        raise DeviceError("target developer tools are unsupported", code="unsupported_capability")

    def prepare_development_ui(self) -> dict[str, Any]:
        """Read the baseline needed to undo a developer tool's temporary UI helper."""
        raise DeviceError("target developer tools are unsupported", code="unsupported_capability")

    def restore_development_ui(self, state: dict[str, Any]) -> dict[str, Any]:
        """Release its UI helper and remove only support software absent from the baseline."""
        raise DeviceError("target developer tools are unsupported", code="unsupported_capability")

    def read_deadline(self, budget: ReadBudget) -> AbstractContextManager[None]:
        """Bound every synchronous UI read in this scope to one absolute deadline.

        Optional ``ui.read_deadline`` contract. Implementations must cancel transport I/O
        before returning and must not reconnect, retry mutations, or leave device workers
        behind. An already connected runtime is required; provisioning has its own budget.
        """
        raise DeviceError(
            "this target cannot enforce a UI-read deadline", code="unsupported_capability"
        )

    def window_size(self) -> tuple[int, int]:
        """Size of AUA's canonical screen-coordinate space."""

        raise DeviceError("screen geometry is unsupported by this target runtime")

    def dump_hierarchy(self, compressed: bool = False) -> str:
        """Return the platform-native accessibility hierarchy."""

        raise DeviceError("UI hierarchy capture is unsupported by this target runtime")

    def screenshot(self) -> ScreenImage:
        """Capture a frame whose pixels use the canonical coordinate space."""

        raise DeviceError("screenshots are unsupported by this target runtime")

    def screencap_png(self) -> ScreenImage:
        """Capture a lossless frame when available, otherwise use :meth:`screenshot`."""

        return self.screenshot()

    def current_app(self) -> AppContext:
        """Return the platform-neutral foreground application context."""

        raise DeviceError("foreground app context is unsupported by this target runtime")

    # -- capability-gated input ------------------------------------------

    def set_files(
        self,
        files: list[str],
        *,
        element: Element | None = None,
        point: tuple[int, int] | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Answer an app's request for local files without leaving a native dialog open.

        ``ui.files`` is optional. Paths are absolute files on the AuA host and ``[]`` clears.
        ``element`` or ``point`` is the file field or the control that asks for one. ``name``
        is a field the screen does not show. With none of them, the app must have exactly one
        pending request. Return ``received``: True or False when the app shows what it
        got, None when it cannot be told.
        """
        raise DeviceError("file selection is unsupported by this target", code="unsupported_capability")

    def save_file(self, path: str, *, overwrite: bool = False) -> dict[str, Any]:
        """Save under ``path`` through the app's open Save window.

        Return ``saved`` and the real ``path``, both checked on disk. A file that exists already
        is replaced only with ``overwrite``.
        """
        raise DeviceError("saving is unsupported by this target", code="unsupported_capability")

    def select_option(
        self, element: Element, *, value: str | None = None, label: str | None = None
    ) -> str:
        """Select exactly one native choice on the resolved control; never type or tap globally."""
        raise DeviceError("native selection is unsupported by this target", code="unsupported_capability")

    def click_element(self, element: Element, x: int, y: int) -> tuple[int, int]:
        """Tap the named control only when it can receive the input, returning the tap point."""
        raise DeviceError("targeted taps are unsupported by this runtime", code="unsupported_capability")

    #: Whether the last read left something out because the window holds too much.
    read_was_cut: bool = False
    window_title: str = ""
    #: Whether this is a browser window whose page could not be read.
    page_is_missing: bool = False

    def hold_window(self, hold: bool) -> None:  # noqa: B027 - one window is the ordinary case
        """Keep to the window in use between the steps of one call, or let go of it again.

        On a desktop the person at it can switch windows meanwhile. Elsewhere there is only one.
        """

    def scroll_container(self, box: Bounds, direction: str, *, percent: int = 70) -> ScrollStep:
        """Scroll the container published at *box* once and report what is proven to have moved.

        Optional ``ui.scroll_container`` contract, for targets where a swipe is not the way to
        scroll. *direction* is the finger's: ``up`` brings later items. An implementation never
        repeats an input whose outcome it does not know, and never sends one that could type,
        submit or change a value.
        """
        raise DeviceError("container scrolling is unsupported", code="unsupported_capability")

    def mouse_click(self, element: Element, x: int, y: int) -> tuple[int, int]:
        """Click a named button with pointer events instead of its accessibility action.

        Optional ``ui.mouse_click`` contract, for targets where a control can accept its action
        and ignore it. Only ever at the caller's request: the first press may have worked.
        """
        raise DeviceError("mouse clicks are unsupported", code="unsupported_capability")

    def reveal(
        self, words: str, box: Bounds, *, match: MatchMode, ignore_case: bool, later: bool
    ) -> bool | None:
        """Jump to the part of a long page that says *words*.

        False when the whole page at *box* was searched without them. None when it was not, as in a
        list that keeps only the rows near the view. Then the caller goes through it step by step.

        Optional ``ui.page_reveal`` contract. The caller reads the screen again to check.
        """
        raise DeviceError("jumping in a page is unsupported", code="unsupported_capability")

    def reveal_end(self, box: Bounds, *, later: bool) -> bool:
        """Jump to the last or the first part of a page. False when nothing moved."""
        raise DeviceError("jumping in a page is unsupported", code="unsupported_capability")

    def choose_in_page(self, element: Element, choice: str) -> bool:
        """Pick *choice* in a list of choices of a web page. False when this is not such a list."""
        raise DeviceError("choices in a page are unsupported", code="unsupported_capability")

    def open_link_in(self, uri: str, profile: str) -> Opened:
        """Open a web address in a new window of the browser profile called *profile*."""
        raise DeviceError("browser profiles are unsupported", code="unsupported_capability")

    def show_item_menu(self, element: Element) -> None:
        """Open the menu that a right click on *element* would open."""
        raise DeviceError("item menus are unsupported", code="unsupported_capability")

    def adjust(self, element: Element, value: float) -> None:
        """Set a slider or stepper to *value*, and prove it by reading it back."""
        raise DeviceError("setting a value is unsupported", code="unsupported_capability")

    def page_access_needed(self, *, before_link: bool = False) -> dict[str, Any] | None:
        """What to record before a browser may show its page here, or None when nothing is due.

        With ``before_link`` it is about the browser that the next address will open in, because
        a page is only sure to show itself when it was asked before it loads.

        Optional ``ui.page_access`` contract, for targets where a browser keeps the text of its
        page out of the accessibility tree until it is asked.
        """
        raise DeviceError("page access is unsupported", code="unsupported_capability")

    def open_page_access(self, access: dict[str, Any]) -> bool:
        """Ask the browser for its page. False when no page showed up in time."""
        raise DeviceError("page access is unsupported", code="unsupported_capability")

    def close_page_access(self, access: dict[str, Any]) -> bool:
        """Undo :meth:`open_page_access`. False when that browser has quit meanwhile."""
        raise DeviceError("page access is unsupported", code="unsupported_capability")

    def list_rows(self, box: Bounds) -> list[ListRow]:
        """Every row the container at *box* reports, in reading order, off-screen ones included.

        Optional ``ui.list_rows`` contract. Reads the accessibility tree only: no recognised
        pixels, no input.
        """
        raise DeviceError("reading list rows is unsupported", code="unsupported_capability")

    def click(self, x: int, y: int) -> None:
        """Tap canonical screenshot-pixel coordinates."""

        raise DeviceError("tap input is unsupported by this target runtime")

    def click_once(self, x: int, y: int) -> None:
        """Send one non-retrying tap, or fail if delivery cannot be bounded to one attempt."""

        raise DeviceError(
            "this target runtime cannot guarantee a single-attempt tap",
            code="single_tap_unsupported",
            hint="Use the default hold gesture, or add click_once support to the adapter.",
        )

    def long_click(self, x: int, y: int, duration_ms: int = 600) -> None:
        raise DeviceError("long-press input is unsupported by this target runtime")

    def touch_down(self, x: int, y: int) -> None:
        """Begin a touch that remains held until :meth:`touch_up`."""

        raise DeviceError("held touch gestures are unsupported by this target runtime")

    def touch_up(self, x: int, y: int) -> None:
        """Release a touch begun with :meth:`touch_down`."""

        raise DeviceError("held touch gestures are unsupported by this target runtime")

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 500,
        hold_ms: int = 0,
    ) -> None:
        """Press at the start, hold still for *hold_ms*, move smoothly to the end over
        *duration_ms*, then release at the end point without a fling."""

        raise DeviceError(
            "drag input is unsupported by this target runtime", code="drag_unsupported"
        )

    def send_text(self, text: str, *, clear: bool = True) -> None:
        raise DeviceError("text input is unsupported by this target runtime")

    def clear_text(self) -> None:
        raise DeviceError("text clearing is unsupported by this target runtime")

    def send_ime_action(self, action: str = "search") -> None:
        raise DeviceError("input submission is unsupported by this target runtime")

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 300,
    ) -> None:
        raise DeviceError("swipe input is unsupported by this target runtime")

    def press(self, key: str) -> str | None:
        """Send a platform-neutral key name such as ``back``, ``home``, or ``enter``.

        A target that runs a named command for the key returns what it ran.
        """

        raise DeviceError("key input is unsupported by this target runtime")

    # -- optional browser-lab operations ---------------------------------

    def browser_storage(self, *, include_values: bool = False) -> dict[str, Any]:
        raise DeviceError("browser storage is unsupported by this target runtime")

    def browser_storage_export(self, path: str) -> dict[str, Any]:
        raise DeviceError("browser storage export is unsupported by this target runtime")

    def browser_storage_import(self, path: str) -> dict[str, Any]:
        raise DeviceError("browser storage import is unsupported by this target runtime")

    def browser_storage_clear(self, kinds: Sequence[str]) -> dict[str, Any]:
        raise DeviceError("browser storage clearing is unsupported by this target runtime")

    def browser_cache_clear(self) -> dict[str, Any]:
        raise DeviceError("browser cache clearing is unsupported by this target runtime")

    def browser_reset(self) -> dict[str, Any]:
        raise DeviceError("browser reset is unsupported by this target runtime")

    def browser_network_status(self) -> dict[str, Any]:
        raise DeviceError("browser network controls are unsupported by this target runtime")

    def browser_set_offline(self, offline: bool) -> dict[str, Any]:
        raise DeviceError("browser offline control is unsupported by this target runtime")

    def browser_set_throttle(
        self,
        *,
        latency_ms: int = 0,
        download_kbps: int = 0,
        upload_kbps: int = 0,
    ) -> dict[str, Any]:
        raise DeviceError("browser throttling is unsupported by this target runtime")

    def browser_set_cors(
        self,
        *,
        origin: str,
        hosts: Sequence[str],
        methods: Sequence[str],
        headers: Sequence[str],
        credentials: bool = False,
    ) -> dict[str, Any]:
        raise DeviceError("browser CORS control is unsupported by this target runtime")

    def browser_clear_cors(self) -> dict[str, Any]:
        raise DeviceError("browser CORS control is unsupported by this target runtime")

    def browser_set_proxy(
        self,
        server: str,
        *,
        bypass: str | None = None,
        username: str | None = None,
        password: str | None = None,
    ) -> dict[str, Any]:
        raise DeviceError("browser proxy control is unsupported by this target runtime")

    def browser_clear_proxy(self) -> dict[str, Any]:
        raise DeviceError("browser proxy control is unsupported by this target runtime")

    def browser_har_start(self, path: str) -> dict[str, Any]:
        raise DeviceError("browser HAR recording is unsupported by this target runtime")

    def browser_har_stop(self) -> dict[str, Any]:
        raise DeviceError("browser HAR recording is unsupported by this target runtime")

    def browser_har_replay(
        self, path: str, *, url: str | None = None, not_found: str = "abort"
    ) -> dict[str, Any]:
        raise DeviceError("browser HAR replay is unsupported by this target runtime")

    def browser_har_clear(self) -> dict[str, Any]:
        raise DeviceError("browser HAR replay is unsupported by this target runtime")

    def browser_mock_add(
        self,
        url: str,
        *,
        status: int = 200,
        body: str = "",
        headers: Mapping[str, str] | None = None,
        abort: bool = False,
    ) -> dict[str, Any]:
        raise DeviceError("browser request mocking is unsupported by this target runtime")

    def browser_mock_clear(self, rule_id: str | None = None) -> dict[str, Any]:
        raise DeviceError("browser request mocking is unsupported by this target runtime")

    def browser_diagnostics(
        self,
        *,
        limit: int = 100,
        kinds: Sequence[str] = (),
        since_ms: int | None = None,
    ) -> dict[str, Any]:
        raise DeviceError("browser diagnostics are unsupported by this target runtime")

    def browser_diagnostics_clear(self) -> dict[str, Any]:
        raise DeviceError("browser diagnostics are unsupported by this target runtime")

    def browser_diagnostics_mark(
        self, name: str, *, clear: bool = False
    ) -> dict[str, Any]:
        raise DeviceError("browser diagnostics are unsupported by this target runtime")

    def browser_pages(self) -> dict[str, Any]:
        raise DeviceError("browser page control is unsupported by this target runtime")

    def browser_page_select(self, page_id: str) -> dict[str, Any]:
        raise DeviceError("browser page control is unsupported by this target runtime")

    def browser_page_close(self, page_id: str) -> dict[str, Any]:
        raise DeviceError("browser page control is unsupported by this target runtime")

    def browser_trace_start(self) -> dict[str, Any]:
        raise DeviceError("browser tracing is unsupported by this target runtime")

    def browser_trace_stop(self, path: str) -> dict[str, Any]:
        raise DeviceError("browser tracing is unsupported by this target runtime")

    def session_state_begin(self, session_id: str) -> dict[str, Any]:
        raise DeviceError("session state isolation is unsupported by this target runtime")

    def session_state_finish(self, session_id: str) -> dict[str, Any]:
        raise DeviceError("session state isolation is unsupported by this target runtime")

    def back_gesture(self) -> None:
        """Perform the platform's semantic edge-back gesture without caller coordinates."""

        raise DeviceError("edge-back gestures are unsupported by this target runtime")

    def find_text(
        self,
        text: str,
        *,
        match: MatchMode | str = MatchMode.contains,
        ignore_case: bool = False,
        by: str = "text",
    ) -> Bounds | None:
        """Return the first matching canonical bounds, or ``None``."""

        raise DeviceError("semantic text search is unsupported by this target runtime")

    def find_texts(
        self,
        queries: Sequence[tuple[str, str]],
        *,
        match: MatchMode | str = MatchMode.contains,
        ignore_case: bool = False,
    ) -> list[Bounds | None]:
        """Match ordered ``(text, field)`` queries; adapters may share one native read.

        The baseline preserves Android's native selector behavior. An adapter whose
        selector reads a whole tree can override this to use one fresh snapshot.
        Results must correspond one-for-one to queries; no snapshot survives this call.
        """
        return [
            self.find_text(text, by=by, match=match, ignore_case=ignore_case)
            for text, by in queries
        ]

    # -- optional metadata ------------------------------------------------

    def app_version(self, app_id: str) -> str | None:
        """Best-effort application version used for memory freshness."""

        return None

    def device_locale(self) -> str | None:
        """Best-effort target UI locale as a BCP-47 tag."""

        return None

    def instance_token(self) -> str | None:
        """Identity of this target boot/runtime instance, if available."""

        return None

    # -- composed baseline helpers ---------------------------------------

    def input_text(
        self,
        x: int,
        y: int,
        text: str,
        *,
        clear: bool = True,
        submit: bool = False,
    ) -> None:
        self.click(x, y)
        self.send_text(text, clear=clear)
        if submit:
            self.send_ime_action("search")

    def wait_for(
        self,
        text: str,
        *,
        match: MatchMode | str = MatchMode.contains,
        ignore_case: bool = False,
        timeout_ms: int = 5000,
        by: str = "text",
    ) -> Bounds | None:
        deadline = time.monotonic() + timeout_ms / 1000.0
        while True:
            found = self.find_text(text, match=match, ignore_case=ignore_case, by=by)
            if found is not None:
                return found
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.2)

    def wait_idle(self, timeout_ms: int = 5000) -> None:
        """Wait for target UI work to settle when the platform can observe it."""

        return None

    def double_click(self, x: int, y: int) -> None:
        self.click(x, y)
        time.sleep(0.05)
        self.click(x, y)

    def scroll_to(
        self,
        query: str,
        *,
        match: MatchMode | str = MatchMode.contains,
        ignore_case: bool = False,
        max_swipes: int = 8,
        by: str = "text",
    ) -> Bounds | None:
        found = self.find_text(query, match=match, ignore_case=ignore_case, by=by)
        if found is not None:
            return found
        width, height = self.window_size()
        for _ in range(max_swipes):
            self.swipe(width // 2, int(height * 0.7), width // 2, int(height * 0.3), 300)
            found = self.find_text(query, match=match, ignore_case=ignore_case, by=by)
            if found is not None:
                return found
        return None

    # -- optional application operations ---------------------------------

    def attach_app(self, app_id: str) -> None:
        """Bind reads and input to a named, running app without launching or activating it."""
        raise DeviceError("application attachment is unsupported", code="unsupported_capability")

    def launch_app(
        self, app_id: str, *, activity: str | None = None, arguments: Sequence[str] = ()
    ) -> None:
        """Start *app_id*. *arguments* are process arguments for the app, on platforms that
        have them (an iOS simulator passes them through ``simctl launch``); a platform without
        them refuses a non-empty list rather than dropping it."""

        raise DeviceError("application launch is unsupported by this target runtime")

    def launcher_activities(self, app_id: str) -> list[str]:
        """Known launch surfaces for an application; empty means unknown or unsupported."""

        return []

    def stop_app(self, app_id: str) -> None:
        raise DeviceError("application stop is unsupported by this target runtime")

    def clear_app(self, app_id: str) -> str | None:
        raise DeviceError("application data clearing is unsupported by this target runtime")

    def grant_permissions(self, app_id: str) -> None:
        raise DeviceError("permission granting is unsupported by this target runtime")

    def granted_permissions(self, app_id: str) -> list[str]:
        """Runtime permissions currently granted to *app_id*.

        This read is part of the lifecycle capability because a permission grant is durable
        device state.  Shared code snapshots it before granting so teardown can restore the
        exact prior set after an interrupted run.
        """

        raise DeviceError("permission inspection is unsupported by this target runtime")

    def restore_permissions(self, app_id: str, granted: Sequence[str]) -> None:
        """Restore *app_id* to an earlier set of granted runtime permissions."""

        raise DeviceError("permission restoration is unsupported by this target runtime")

    def open_link(self, uri: str, *, package: str | None = None) -> Opened | None:
        """Open *uri*. A target that takes more than links returns where it went."""
        raise DeviceError("opening links is unsupported by this target runtime")

    # -- desktop apps, windows and menus ------------------------------------

    def find_app(self, name: str) -> str:
        """The id of the one app that ``name`` loosely names."""
        raise DeviceError("app search is unsupported by this target", code="unsupported_capability")

    def list_apps(self, query: str | None = None) -> dict[str, Any]:
        """Running apps with window titles, or every app that ``query`` names."""
        raise DeviceError("app lists are unsupported by this target", code="unsupported_capability")

    def select_window(self, title: str) -> str:
        """Work in the one window whose title matches ``title``, without taking the front."""
        raise DeviceError("window choice is unsupported by this target", code="unsupported_capability")

    def find_menu(self, words: str) -> list[dict[str, Any]]:
        """Menu commands that match ``words``, closest first. Empty words list them all."""
        raise DeviceError("menus are unsupported by this target", code="unsupported_capability")

    def run_menu(self, path: str, *, allow_destructive: bool = False) -> str:
        """Run one command such as ``File > Export…`` and return its full path."""
        raise DeviceError("menus are unsupported by this target", code="unsupported_capability")

    def query_uri_handlers(self, uri: str) -> list[str]:
        return []

    # -- optional UI/environment operations -------------------------------

    def hide_keyboard(self) -> None:
        raise DeviceError("keyboard dismissal is unsupported by this target runtime")

    def keyboard_visible(self) -> bool | None:
        return None

    def set_clipboard(self, text: str) -> None:
        raise DeviceError("clipboard access is unsupported by this target runtime")

    def get_clipboard(self) -> str:
        raise DeviceError("clipboard access is unsupported by this target runtime")

    def paste(self) -> None:
        raise DeviceError("clipboard paste is unsupported by this target runtime")

    def set_location(self, lat: float, lon: float) -> None:
        raise DeviceError("location changes are unsupported by this target runtime")

    def set_orientation(self, mode: str) -> None:
        raise DeviceError("orientation changes are unsupported by this target runtime")

    def get_orientation(self) -> str:
        return "unknown"

    def set_airplane_mode(self, enabled: bool) -> None:
        raise DeviceError("airplane mode is unsupported by this target runtime")

    def get_airplane_mode(self) -> bool | None:
        return None

    def media_directory(self, requested: str | None = None) -> str:
        """Resolve a caller override or this platform's default media destination."""

        raise DeviceError("media injection is unsupported by this target runtime")

    def add_media(self, local_path: str, *, remote_dir: str) -> str:
        raise DeviceError("media injection is unsupported by this target runtime")

    def remove_added_media(self, local_path: str, *, remote_dir: str) -> None:
        """Remove the artifact that :meth:`add_media` would create for these arguments."""

        raise DeviceError("media removal is unsupported by this target runtime")

    def recording_destination(self, requested: str | None = None) -> str:
        """Resolve a caller override or this platform's default recording destination."""

        raise DeviceError("screen recording is unsupported by this target runtime")

    def start_recording(self, remote_path: str) -> str:
        raise DeviceError("screen recording is unsupported by this target runtime")

    def active_recording(self) -> str | None:
        """Target path of a running recording, or ``None`` when the target is proven idle."""

        raise DeviceError("screen recording status is unsupported by this target runtime")

    def clear_failed_recording_state(self) -> None:
        """Remove local state left by a failed start after liveness was disproved."""

        raise DeviceError("screen recording cleanup is unsupported by this target runtime")

    def failed_recording_start(self) -> bool:
        """Whether persisted recording state specifically represents an unconfirmed start."""

        return False

    def recording_is_inert(self) -> bool:
        """Prove that this runtime has no recorder owner still running."""

        raise DeviceError("screen recording status is unsupported by this target runtime")

    def stop_recording(self, local_path: str) -> str:
        raise DeviceError("screen recording is unsupported by this target runtime")

    def archive_stale_recording(self, remote_path: str, instance_token: str) -> str | None:
        """Preserve old metadata/evidence after proving a different boot and inert path.

        Return the quarantine metadata path, or None for the same boot. Unknown identity,
        unreadable liveness or conflicting ownership must raise without touching evidence.
        The caller retains the original undo under a separate key before recording again.
        """
        raise DeviceError("recording recovery is unsupported by this target runtime")

    def recording_path_is_owned(self, remote_path: str) -> bool:
        """Whether *remote_path* has this platform's verifiable recording shape."""

        return False

    def recording_path_is_unrecoverable(
        self, remote_path: str, *, provenance: str | None = None
    ) -> bool:
        """Whether explicitly marked legacy host metadata cannot be target-recovered."""

        return False

    def recording_metadata(self) -> dict[str, Any] | None:
        """Lifecycle, original segments and coverage limits for device.recording.timeline.

        A successful start confirms startup only. Duration checks and explicit gaps in a
        finalized report must be evaluated before using the recording as continuous evidence.
        None means this runtime has no timeline evidence.
        """
        return None

    def discard_recording(self, remote_path: str) -> None:
        """Stop and delete an unfinished recording without installing it as evidence."""

        raise DeviceError("screen recording cleanup is unsupported by this target runtime")

    def focused_text(self) -> str | None:
        return None

    def set_clock(self, timestamp_ms: int) -> None:
        raise DeviceError("clock changes are unsupported by this target runtime")

    def get_clock_ms(self) -> int | None:
        return None

    def utc_offset_minutes(self) -> int | None:
        return None

    def erase_chars(self, count: int) -> None:
        for _ in range(max(0, count)):
            self.press("delete")

    def run_read_only_shell(self, argv: list[str], *, timeout_s: float = 30.0) -> ShellResult:
        raise DeviceError(
            "structured diagnostics are unsupported by this target runtime",
            code="unsupported_capability",
        )

    def read_app_file(self, app_id: str, path: str) -> bytes:
        raise DeviceError("private application files are unsupported by this target runtime")

    def write_app_file(self, app_id: str, path: str, data: bytes) -> None:
        raise DeviceError("private application files are unsupported by this target runtime")

    def remove_app_files(self, app_id: str, paths: list[str]) -> None:
        raise DeviceError("private application files are unsupported by this target runtime")

    def a11y_action(self, x: int, y: int, action: str) -> None:
        raise DeviceError("accessibility actions are unsupported by this target runtime")

    def set_http_proxy(self, host_port: str | None) -> None:
        raise DeviceError("HTTP proxy changes are unsupported by this target runtime")

    def reverse_port(self, target_port: int, host_port: int) -> None:
        raise DeviceError("reverse port forwarding is unsupported by this target runtime")

    def remove_reverse_port(self, target_port: int) -> None:
        raise DeviceError("reverse port forwarding is unsupported by this target runtime")

    def close(self) -> None:
        """Release the runtime and any target-side automation agent."""

        return None


__all__ = ["TargetRuntime"]
