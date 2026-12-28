"""Android target runtime backed by ``uiautomator2`` (PRD §6, §14).

This module owns Android selector translation, shell grammar, paths, key codes, discovery,
and connection behavior. Reusable layers type against :class:`TargetRuntime`; the historical
``android_ui_analyser.device`` module re-exports these names for compatibility.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from .. import read_budget
from ..errors import DeviceError, UsageError
from ..providers.base import Bounds, ScreenImage
from ..schema import AppContext, DeviceInfo, MatchMode, ShellResult
from .drag_path import drag_path
from .runtime import TargetRuntime

logger = logging.getLogger("android_ui_analyser.platforms.android_device")

# `screenrecord` rejects a --time-limit above this and exits at once, so asking for
# more records nothing. The platform also stops at this limit on its own.
_SCREENRECORD_MAX_S = 180
_SCREENRECORD_FINALIZE_TIMEOUT_S = 8.0

# ``pm clear`` waits for app-data deletion, but Android may still be destroying a removed task.
# Keep the launch side of ``launch --clear`` behind that lifecycle boundary. Android's activity
# destroy timeout is 10 seconds; the small margin keeps a slow emulator from racing the timeout.
_APP_CLEAR_SETTLE_TIMEOUT_S = 12.0
_APP_CLEAR_SETTLE_POLL_S = 0.05
_ACTIVITY_DUMP_SENTINEL = "ACTIVITY MANAGER ACTIVITIES"

_RECONNECT_WARN_WINDOW_S = 30.0
_last_reconnect_warn: dict[str, float] = {}
_SHELL_OUTPUT_LIMIT_BYTES = 256 * 1024
# `settings get secure navigation_mode` under gesture navigation, the only mode with a back gesture.
NAVIGATION_MODE_GESTURE = 2

# Ordered by authority: the user-set locale, the settings fallback older/OEM builds
# populate instead, then the build default.
_LOCALE_READS = (
    "getprop persist.sys.locale",
    "settings get system system_locales",
    "getprop ro.product.locale",
)

_RUNTIME_PERMISSION_LINE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_.]+):\s+granted=(true|false)\b")


def parse_locale(raw: str | None) -> str | None:
    """First BCP-47 tag from a device locale read (``"en-US,es-ES"`` → ``"en-US"``).

    Shell reads come back as ``""``/``"null"`` on devices where a source is unset —
    those mean "unknown", not a locale.
    """
    if not raw:
        return None
    first = raw.strip().split(",")[0].strip()
    if not first or first.lower() in ("null", "undefined"):
        return None
    return first


def parse_runtime_permissions(raw: str | None) -> dict[str, bool]:
    """Runtime-permission grants from one ``dumpsys package`` response.

    Android prints other permission sections with the same ``granted=`` spelling (install-time
    and fixed/system permissions).  Only rows nested below an exact ``runtime permissions:``
    heading are safe to pass to ``pm grant``/``pm revoke`` during teardown.
    """

    if not raw:
        return {}
    grants: dict[str, bool] = {}
    section_indent: int | None = None
    for line in raw.splitlines():
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        if stripped == "runtime permissions:":
            section_indent = indent
            continue
        if section_indent is None:
            continue
        if stripped and indent <= section_indent:
            section_indent = None
            continue
        match = _RUNTIME_PERMISSION_LINE.match(line)
        if match is not None:
            grants[match.group(1)] = match.group(2) == "true"
    return grants


def finalized_mp4(path: Path) -> bool:
    """Return whether *path* has a complete top-level MP4 container.

    Android's ``screenrecord`` writes the ``moov`` box only while shutting down.  A non-empty
    file (and even a successful ``adb pull``) is therefore not proof that a recording can be
    decoded.  Walk the ISO BMFF top-level boxes instead of depending on ffmpeg being installed.
    """

    try:
        total = path.stat().st_size
        if total < 16:
            return False
        saw_ftyp = False
        saw_moov = False
        with path.open("rb") as handle:
            offset = 0
            while offset + 8 <= total:
                handle.seek(offset)
                header = handle.read(8)
                if len(header) != 8:
                    return False
                box_size = int.from_bytes(header[:4], "big")
                box_type = header[4:8]
                header_size = 8
                if box_size == 1:
                    extended = handle.read(8)
                    if len(extended) != 8:
                        return False
                    box_size = int.from_bytes(extended, "big")
                    header_size = 16
                elif box_size == 0:
                    box_size = total - offset
                if box_size < header_size or offset + box_size > total:
                    return False
                saw_ftyp = saw_ftyp or box_type == b"ftyp"
                saw_moov = saw_moov or box_type == b"moov"
                offset += box_size
        return saw_ftyp and saw_moov and offset == total
    except OSError:
        return False


_READ_ONLY_PM_ACTIONS = frozenset(
    {
        "dump",
        "get-app-links",
        "get-moduleinfo",
        "has-feature",
        "list",
        "list-permissions",
        "path",
        "query-activities",
        "resolve-activity",
    }
)
_READ_ONLY_CMD_PACKAGE_ACTIONS = frozenset(
    {
        "dump",
        "get-app-links",
        "get-moduleinfo",
        "has-feature",
        "list",
        "list-permissions",
        "path",
        "query-activities",
        "resolve-activity",
    }
)
_READ_ONLY_SIMPLE_COMMANDS = frozenset(
    {
        "df",
        "getprop",
        "id",
        "pidof",
        "printenv",
        "ps",
        "pwd",
        "stat",
        "uname",
        "which",
        "whoami",
    }
)


#: ``dumpsys`` services admitted for a **bare** dump, with no arguments at all.
#:
#: A bare ``dumpsys <service>`` invokes that service's ``dump()`` and nothing else, so the risk lives
#: entirely in the arguments — ``battery set level 5`` and ``deviceidle force-idle`` mutate, while
#: ``dumpsys battery`` does not. These are therefore admitted argument-free rather than the branch
#: being opened up per service.
#:
#: Kept to services a run actually needs by name. ``audio`` and ``media.audio_flinger`` are how an
#: active playback track is proven, which the QA scenario text and its decisions log both name
#: explicitly. Refusing them did not make anything safer: the run that needed the answer fell back to
#: raw ``adb shell``, which is the platform-boundary bypass this surface exists to prevent. A
#: read-only surface that refuses the sanctioned read just gets walked around.
_READ_ONLY_DUMPSYS_BARE_SERVICES = frozenset({"audio", "media.audio_flinger"})


def _android_shell_is_read_only(argv: list[str]) -> bool:
    """Conservatively recognize commands that cannot intentionally change Android state.

    This is intentionally an allow-list, not a list of known-dangerous commands. Android grows
    new shell verbs over time, and an unknown verb must not become a mutation escape hatch merely
    because AUA has not learned its name yet. :func:`_quote_android_shell_argv` separately makes
    every accepted argument one literal remote-shell word.
    """

    if not argv or any(not isinstance(part, str) or "\x00" in part for part in argv):
        return False
    command = argv[0]
    rest = argv[1:]
    if command in _READ_ONLY_SIMPLE_COMMANDS:
        return True
    if command == "pm":
        if not rest or rest[0] not in _READ_ONLY_PM_ACTIONS:
            return False
        return rest[0] not in {"dump", "path"} or len(rest) >= 2
    if command == "cmd":
        if len(rest) < 2 or rest[0] != "package" or rest[1] not in _READ_ONLY_CMD_PACKAGE_ACTIONS:
            return False
        return rest[1] not in {"dump", "path"} or len(rest) >= 3
    if command == "settings":
        return bool(rest) and rest[0] in {"get", "list"}
    if command == "content":
        return bool(rest) and rest[0] == "query"
    if command == "wm":
        return len(rest) == 1 and rest[0] in {"density", "size"}
    if command == "date":
        return not rest or (len(rest) == 1 and rest[0].startswith("+"))
    if command == "logcat":
        blocked = ("-c", "--clear", "-f", "--file", "-r", "--rotate-kbytes")
        return "-d" in rest and not any(
            part.startswith(prefix) for part in rest for prefix in blocked
        )
    if command == "dumpsys":
        if not rest:
            return False
        service, args = rest[0], rest[1:]
        if service == "package":
            return bool(args) and any(not part.startswith("-") for part in args)
        if service == "window":
            return not args or (
                len(args) == 1 and args[0] in {"displays", "policy", "tokens", "windows"}
            )
        if service == "activity":
            return not args or (len(args) == 1 and args[0] in {"activities", "processes", "top"})
        if service == "cpuinfo":
            return "--reset" not in args and "reset" not in args
        if service == "meminfo":
            return bool(args) and "--reset" not in args and "reset" not in args
        if service == "gfxinfo":
            return bool(args) and "reset" not in args
        if service in _READ_ONLY_DUMPSYS_BARE_SERVICES:
            return not args
        return False
    if command == "ip" and rest:
        forbidden = {"add", "change", "delete", "del", "flush", "replace", "set"}
        return rest[0] in {"addr", "address", "link", "neigh", "route", "rule"} and not any(
            part in forbidden for part in rest[1:]
        )
    return False


def _quote_android_shell_argv(argv: list[str]) -> str:
    """Encode argv as one POSIX-shell command with every metacharacter kept literal.

    ``adb shell`` reconstructs and passes a command string to Android's remote shell. Supplying
    separate host argv entries therefore does *not* stop ``;``, ``|``, redirection, substitutions,
    or newlines from being interpreted remotely. ``shlex.join`` is the inverse of
    ``shlex.split`` for these words and quotes each risky entry before adb sees it.
    """

    return shlex.join(argv)


def _drain_shell_stream(
    stream: BinaryIO,
    sink: bytearray,
    truncated: list[bool],
    *,
    limit_bytes: int,
) -> None:
    """Drain one subprocess stream without retaining more than *limit_bytes* in memory."""

    while chunk := stream.read(64 * 1024):
        remaining = max(0, limit_bytes - len(sink))
        if remaining:
            sink.extend(chunk[:remaining])
        if len(chunk) > remaining:
            truncated[0] = True


def _warn_reconnect(name: str, exc: Exception) -> None:
    """One line per op per window: a detached device retries forever and floods the log."""
    now = time.monotonic()
    if now - _last_reconnect_warn.get(name, 0.0) < _RECONNECT_WARN_WINDOW_S:
        return
    _last_reconnect_warn[name] = now
    logger.warning("device op '%s' failed (%s); reconnecting once", name, exc)


def _bounds_from_info(info: dict[str, Any]) -> Bounds | None:
    b = info.get("bounds") if isinstance(info, dict) else None
    if not isinstance(b, dict):
        return None
    try:
        return (int(b["left"]), int(b["top"]), int(b["right"]), int(b["bottom"]))
    except (KeyError, TypeError, ValueError):  # pragma: no cover - defensive
        return None


def _foreground_from_window_dump(output: str) -> dict[str, str] | None:
    """Parse the focused Android component from ``dumpsys window`` output."""
    for line in output.splitlines():
        if "mCurrentFocus=" not in line and "mFocusedApp=" not in line:
            continue
        match = re.search(r"\bu\d+\s+([^\s/]+)/([^\s}]+)", line)
        if match is None:
            continue
        package, activity = match.groups()
        if activity.startswith("."):
            activity = package + activity
        return {"package": package, "activity": activity}
    return None


#: Lines carrying one of these are diagnostic references to a *slot*, not proof that Android
#: still holds a live Task/ActivityRecord for the package — the platform keeps updating them
#: well after the object they once pointed at is gone. Pre-RootTask-refactor Android tracked a
#: stack's ``mLastPausedActivity``/``mLastStartActivity``/``mLastCrashedActivity`` as a single
#: reused slot; a ``proc=``/``UID `` line is a process-record reference (the shape
#: ``dumpsys activity processes`` prints), never a task or activity record.
_NON_LIVE_DUMP_LINE_MARKERS = (
    "mLastPausedActivity",
    "mLastStartActivity",
    "mLastCrashedActivity",
    "proc=",
)
#: `Recent #N: Task{...}` (recent-task/"Overview" history) reuses the identical `Task{...}`
#: serialization as a live task, for an entry no longer attached to any display.
_RECENT_TASK_LINE_PREFIX = "Recent #"


def _activity_dump_mentions_package(output: str, package: str) -> bool:
    """Whether an activity/task dump shows real evidence of a *live* task/activity record.

    Android renders exactly two ``toString()`` forms when ActivityTaskManager still holds an
    in-memory ``Task`` or ``ActivityRecord`` naming this package: ``Task{... A=<uid>:<pkg>
    ...}`` (or its ``I=``/``aI=`` intent/affinity-intent fallback — see
    ``Task.toString()``) and ``ActivityRecord{... <pkg>/<Component> ...}`` (see
    ``ActivityRecord.toString()``), both in
    ``services/core/java/com/android/server/wm/`` (confirmed against current AOSP source,
    ``main`` branch, fetched 2026-08-19 — the ``dumpsys activity activities`` handler,
    ``ActivityTaskManagerService.dumpActivitiesLocked`` /
    ``RootWindowContainer.dumpActivities``, never calls into ``RecentTasks`` or a
    process-record dump itself).

    Requiring one of those two tokens — instead of treating any textual mention of the
    package anywhere in the dump as evidence — is what makes the barrier below reachable at
    all. The same substring legitimately shows up in a ``Recent #N:`` entry (recent-task/
    Overview history reusing that identical ``Task{...}`` serialization for a task no longer
    attached to any display) and in single-slot diagnostic fields the platform does not clear
    promptly (an ``mLastPausedActivity``-style reference, or a cached/dying process record
    printed as ``proc=ProcessRecord{...}`` / a ``UID ...`` line) — none of which is proof that
    a task or activity for the package still exists.
    """
    token = rf"(?<![A-Za-z0-9_.]){re.escape(package)}(?![A-Za-z0-9_.])"
    live_evidence = re.compile(
        r"Task\{[^{}]*\bA=(?:\d+:)?" + token + r"(?=[/\s}])"
        r"|Task\{[^{}]*\bI=" + token + r"/"
        r"|Task\{[^{}]*\baI=" + token + r"/"
        r"|ActivityRecord\{[^{}]*" + token + r"/"
    )
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith(_RECENT_TASK_LINE_PREFIX) or stripped.startswith("UID "):
            continue
        if any(marker in line for marker in _NON_LIVE_DUMP_LINE_MARKERS):
            continue
        if live_evidence.search(line):
            return True
    return False


def _is_recognizable_activity_dump(output: str) -> bool:
    """Reject empty/error shell output before treating package absence as evidence."""
    return any(line.startswith(_ACTIVITY_DUMP_SENTINEL) for line in output.splitlines())


def _app_clear_unsettled(package: str, reason: str) -> DeviceError:
    """A post-wipe verification failure that indicates a broken device connection.

    Reserved for cases where the barrier could not even ask the question — ``dumpsys``
    failed to run, exited non-zero, or returned something unrecognizable. Recovery must not
    repeat the wipe (see the hint): the data is already gone.
    """
    return DeviceError(
        f"cleared app data for {package}, but {reason}",
        code="app_clear_unsettled",
        hint=(
            "The wipe already happened; do not run --clear again. Wait for Android to settle, "
            f"then run `aua app launch {package}` without --clear."
        ),
    )


def _app_clear_unsettled_warning(package: str, reason: str) -> str:
    """Text for a barrier that timed out *without proof*, though the wipe is done and final.

    Unlike :func:`_app_clear_unsettled`, this is not raised: the dump was readable throughout
    and simply kept showing live evidence for the package (or briefly stopped being able to
    prove otherwise) until the deadline. That is "could not prove quiescence in time", not
    "something is broken" — the wipe already happened, cannot be repeated, and aborting an
    entire caller (e.g. a multi-step flow) over an unproven barrier is a worse outcome than
    handing back a warning the caller can act on.
    """
    return (
        f"cleared app data for {package}, but {reason}; quiescence could not be proven within "
        f"{_APP_CLEAR_SETTLE_TIMEOUT_S:g}s. The wipe already happened and will not be repeated — "
        f"if the next launch behaves oddly, wait a moment and run `aua app launch {package}` "
        "again without --clear."
    )


_UNRESOLVED_LINK = re.compile(r"^Error: .*unable to resolve Intent", re.MULTILINE)


def _typed_into(before: str, text: str, after: str | None) -> bool:
    """Is *after* the old value with *text* added somewhere? The cursor may stand in the middle.

    An empty field reports its hint as its value, and then *text* stands alone.
    """
    if not text or after is None or after == before:
        return False
    return after == text or any(
        after == before[:at] + text + before[at:] for at in range(len(before) + 1)
    )


class AndroidRuntimeBase(TargetRuntime, ABC):
    """Legacy Android runtime surface retained behind :class:`AndroidPlatform`.

    ``TargetRuntime`` is the neutral contract. This base retains Android's compatibility
    helpers and defaults so moving the implementation changes no existing Android behavior.
    New platform plugins must inherit ``TargetRuntime`` directly instead.
    """

    target_id: str

    @property
    def serial(self) -> str:
        """Mutable compatibility spelling used by existing Android test/runtime setup."""

        return self.target_id

    @serial.setter
    def serial(self, value: str) -> None:
        self.target_id = value

    # -- capture -----------------------------------------------------------
    @abstractmethod
    def window_size(self) -> tuple[int, int]: ...

    @abstractmethod
    def dump_hierarchy(self, compressed: bool = False) -> str: ...

    @abstractmethod
    def screenshot(self) -> ScreenImage: ...

    def screencap_png(self) -> ScreenImage:
        """Lossless PNG via ``adb exec-out screencap -p`` when available; else :meth:`screenshot`.

        This is the *pixel-exact* path, not the fast one: it makes the device encode a
        full-resolution PNG, which measures ~2.2x slower than :meth:`screenshot` on both an
        emulator and a physical device. Callers should prefer :meth:`screenshot` unless they
        genuinely need lossless pixels (see ``perf.capture_adb_screencap``).
        """
        return self.screenshot()

    @abstractmethod
    def current_app(self) -> AppContext: ...

    # -- raw input primitives ---------------------------------------------
    @abstractmethod
    def click(self, x: int, y: int) -> None: ...

    def click_once(self, x: int, y: int) -> None:
        """Send one non-retrying tap whose delivery may be ambiguous on failure.

        Toggle controls cannot safely use :meth:`click`: reconnecting and repeating a tap can
        undo a start or re-enable a stop.  Implementations that cannot guarantee one attempt
        fail closed; the normal click API and all existing callers remain unchanged.
        """

        raise DeviceError(
            "this device adapter cannot guarantee a single-attempt tap",
            code="single_tap_unsupported",
            hint="Use the default hold gesture, or update the device adapter with click_once support.",
        )

    @abstractmethod
    def long_click(self, x: int, y: int, duration_ms: int = 600) -> None: ...

    @abstractmethod
    def touch_down(self, x: int, y: int) -> None:
        """Begin a touch that remains held until :meth:`touch_up`."""

    @abstractmethod
    def touch_up(self, x: int, y: int) -> None:
        """Release a touch begun with :meth:`touch_down`."""

    @abstractmethod
    def send_text(self, text: str, *, clear: bool = True) -> None: ...

    @abstractmethod
    def clear_text(self) -> None: ...

    @abstractmethod
    def send_ime_action(self, action: str = "search") -> None: ...

    @abstractmethod
    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None: ...

    @abstractmethod
    def press(self, key: str) -> None: ...

    def back_gesture(self) -> None:
        """Swipe inward from Android's left edge using canonical screen coordinates.

        The caller asks for the semantic operation, never pixel coordinates. Android owns the
        deterministic geometry so a small controller cannot turn this into an arbitrary swipe.
        Starting one percent inside the edge remains inside the system gesture region while
        avoiding transports that reject coordinate zero; the endpoint crosses far enough for
        Android to commit the back gesture on phone and tablet aspect ratios.

        Only gesture navigation has a system back gesture. Under button navigation the same swipe
        reaches the app as an ordinary drag: a side drawer opens, or nothing happens. It used to be
        performed anyway and reported ok, so a run comparing the Back button with the gesture saw
        two different outcomes and two judges failed a working app, on two clean runs. Refuse it
        instead; an unknown mode (the setting is unset, or there is no shell) still swipes.
        """

        width, height = self.window_size()
        if width < 3 or height < 3:
            raise DeviceError(
                f"invalid Android display size for a back gesture: {width}x{height}",
                code="invalid_screen_geometry",
            )
        mode = self.navigation_mode()
        if mode is not None and mode != NAVIGATION_MODE_GESTURE:
            raise DeviceError(
                f"this device uses button navigation (navigation_mode={mode}), where a left-edge "
                "swipe is an ordinary drag the app receives, not Android's back gesture",
                code="gesture_navigation_off",
                hint=(
                    "Use `key back` for the system Back. Comparing Back with the gesture needs a "
                    "target booted with gesture navigation."
                ),
            )
        start_x = max(1, min(width - 2, width // 100))
        end_x = max(start_x + 1, min(width - 1, width * 2 // 5))
        y = max(1, min(height - 2, height // 2))
        self.swipe(start_x, y, end_x, y, 300)

    def navigation_mode(self) -> int | None:
        """Android's `secure navigation_mode`: 0 three-button, 1 two-button, 2 gesture.

        None when the device cannot say: no shell, or a build that never wrote the setting.
        """
        try:
            raw = self.shell("settings get secure navigation_mode").strip()
        except DeviceError:
            return None
        return int(raw) if raw.isdigit() else None

    # -- hierarchy selectors (T0/T1) --------------------------------------
    # `rid` is the spelling of the resource-id everywhere else in the vocabulary — the
    # `--rid` flag, the selector dict key, `_SELECTOR_FIELDS` — so `--by rid` is what a
    # runner reaches for. It used to fall through to the text/desc default, meaning
    # `wait --for containerLogin --by rid` searched the *label* for "containerLogin",
    # found nothing and timed out on a screen where that container was plainly present.
    _BY_FIELDS = {
        "id": ["resourceId"],
        "rid": ["resourceId"],
        "desc": ["description"],
        "text": ["text", "description"],
    }

    def _fields_for(self, by: str) -> list[str]:
        """Fields to search for a ``by`` token — refusing one it does not know.

        This used to `.get(..., ["text", "description"])`, so an unrecognised token quietly
        became a label search. That is how `--by rid` (before it was a synonym) spent a full
        15s timeout looking for the literal string "containerLogin" in the *text* of a screen
        where that container was plainly present, and then reported the screen wrong.

        A degrade is worse than a refusal here because of what the caller concludes. A refusal
        says "you held it wrong" and costs one turn; a silent text search says "the element is
        not on this screen", which is a claim about the *product* — and it arrives with a
        screenshot that contradicts it, so it also costs the reader's trust in the tool. The
        `tap` family already refused an unknown `--by` loudly (`cli.py:_selector`), so the two
        surfaces disagreed about the same token, which is the divergence being closed.
        """
        fields = self._BY_FIELDS.get((by or "text").lower())
        if fields is None:
            raise UsageError(
                f"unknown selector field 'by={by}'",
                hint="Choose one of: " + ", ".join(sorted(self._BY_FIELDS)) + ".",
            )
        return fields

    @abstractmethod
    def find_text(
        self,
        text: str,
        *,
        match: MatchMode | str = MatchMode.contains,
        ignore_case: bool = False,
        by: str = "text",
    ) -> Bounds | None:
        """Cheap selector locate — return the box of the first match, or None.

        ``by``: ``"text"`` searches text + content-desc (default); ``"id"`` (or ``"rid"``)
        matches the resource-id (a bare tail like ``containerDetail`` matches the id's suffix)
        — this can find containers that the parsed element list prunes; ``"desc"`` is
        content-desc only. Resolve it through :meth:`_fields_for`, which is where the one
        vocabulary lives: an implementation that maps ``by`` itself will drift from the real
        device, and a test double that drifts makes a fix look green when it is not.
        """

    # -- optional metadata (best-effort; default unknown) -----------------
    def app_version(self, package: str) -> str | None:
        """Best-effort app versionName for memory freshness; ``None`` if unknown."""
        return None

    def device_locale(self) -> str | None:
        """Best-effort device UI locale (BCP-47, e.g. ``es-ES``); ``None`` if unsupported."""
        return None

    # -- composed helpers (built on the primitives; usually not overridden)-
    def input_text(
        self, x: int, y: int, text: str, *, clear: bool = True, submit: bool = False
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

    def wait_idle(self, timeout_ms: int = 5000) -> None:  # overridden by real device
        return None

    def launch_app(
        self, package: str, *, activity: str | None = None, arguments: Sequence[str] = ()
    ) -> None:
        raise DeviceError("app launch requires a real device")  # overridden by real device

    def launcher_activities(self, package: str) -> list[str]:
        """Fully-qualified MAIN/LAUNCHER Activity classes *package* declares, in manifest order.

        More than one means a cold start is ambiguous — dev builds commonly ship a Dev Tools
        icon beside the product one — so the caller should pin an entry rather than let the
        platform pick. Empty when unknown or unsupported.
        """
        return []

    def stop_app(self, package: str) -> None:  # overridden by real device
        raise DeviceError("app stop requires a real device")

    def clear_app(self, package: str) -> str | None:  # overridden by real device
        """Wipe app data/cache (``pm clear``) — Maestro ``clearState``.

        Returns ``None`` on a proven-quiescent wipe, or a non-fatal warning string when the
        wipe succeeded but post-wipe quiescence could not be proven in time (see
        :func:`_app_clear_unsettled_warning`). A genuinely broken device connection still
        raises :class:`DeviceError`.
        """
        raise DeviceError("app clear requires a real device")

    def grant_permissions(self, package: str) -> None:  # overridden by real device
        """Auto-grant runtime permissions for *package* (best-effort)."""
        raise DeviceError("app grant requires a real device")

    def granted_permissions(self, package: str) -> list[str]:
        raise DeviceError("app permission reads require a real device")

    def restore_permissions(self, package: str, granted: Sequence[str]) -> None:
        raise DeviceError("app permission restore requires a real device")

    def open_link(self, uri: str, *, package: str | None = None) -> None:
        raise DeviceError("open-link requires a real device")  # overridden by real device

    def query_uri_handlers(self, uri: str) -> list[str]:
        """Packages that claim *uri* (best-effort; empty when unknown)."""
        return []

    def double_click(self, x: int, y: int) -> None:
        """Double-tap at pixel coordinates (default: two quick clicks)."""
        self.click(x, y)
        time.sleep(0.05)
        self.click(x, y)

    def hide_keyboard(self) -> None:
        """Dismiss the soft keyboard without navigating away when possible.

        Prefers ``KEYCODE_ESCAPE`` (does not finish the activity); falls back to
        ``back``, which on Android usually only hides the IME when it is showing.
        """
        try:
            self.press("KEYCODE_ESCAPE")
        except Exception:  # pragma: no cover - device-specific
            self.press("back")

    def keyboard_visible(self) -> bool | None:
        """Whether a software keyboard is visible; ``None`` when the platform cannot tell."""

        # Compatibility bridge for Device plugins written before this semantic operation was
        # added. New runtimes should override it; older Android-like runtimes commonly already
        # implement ``shell`` and therefore keep their previous verification behavior.
        try:
            out = self.shell("dumpsys input_method | grep -m1 mInputShown")
        except Exception:  # pragma: no cover - unsupported runtime
            return None
        text = (out or "").strip()
        if "mInputShown=true" in text:
            return True
        if "mInputShown=false" in text:
            return False
        return None

    # -- Maestro-style device controls (best-effort; emulators fare better) ---------

    def set_clipboard(self, text: str) -> None:
        raise DeviceError("clipboard requires a real device")

    def get_clipboard(self) -> str:
        raise DeviceError("clipboard requires a real device")

    def paste(self) -> None:
        """Paste clipboard into the focused field (``KEYCODE_PASTE``)."""
        self.press("KEYCODE_PASTE")

    def set_location(self, lat: float, lon: float) -> None:
        raise DeviceError("location requires a real device")

    def set_orientation(self, mode: str) -> None:
        raise DeviceError("orientation requires a real device")

    def get_orientation(self) -> str:
        return "unknown"

    def set_airplane_mode(self, enabled: bool) -> None:
        raise DeviceError("airplane mode requires a real device")

    def get_airplane_mode(self) -> bool | None:
        return None

    def media_directory(self, requested: str | None = None) -> str:
        return requested or "/sdcard/DCIM/Camera"

    def add_media(self, local_path: str, *, remote_dir: str) -> str:
        raise DeviceError("add media requires a real device")

    def remove_added_media(self, local_path: str, *, remote_dir: str) -> None:
        raise DeviceError("media removal requires a real device")

    def recording_destination(self, requested: str | None = None) -> str:
        return requested or "/sdcard/aua_recording.mp4"

    def start_recording(self, remote_path: str) -> str:
        raise DeviceError("screen recording requires a real device")

    def active_recording(self) -> str | None:
        raise DeviceError("screen recording status requires a real device")

    def stop_recording(self, local_path: str) -> str:
        raise DeviceError("screen recording requires a real device")

    def discard_recording(self, remote_path: str) -> None:
        raise DeviceError("screen recording cleanup requires a real device")

    def focused_text(self) -> str | None:
        """Current value of the focused text field, or None when it cannot be read.

        None means "unknown", never "empty" — the caller must not treat an unreadable
        field as an unchanged one.
        """
        return None

    def instance_token(self) -> str | None:
        """Identity of *this boot* of this device, or None when it cannot be read.

        A serial is not an identity: console ports are recycled, so `emulator-5554` may be
        three different devices in an hour. Anything cached against a serial needs to know
        when the thing behind it was replaced.
        """
        return None

    def set_clock(self, timestamp_ms: int) -> None:
        raise DeviceError("clock travel requires a real device")

    def get_clock_ms(self) -> int | None:
        """Current device wall-clock as unix ms, or None if unreadable."""
        return None

    def utc_offset_minutes(self) -> int | None:
        """The device's UTC offset in minutes, or None if unreadable.

        ``-v threadtime`` timestamps are device-local with no zone, so this is what turns
        one into an epoch. Only the degraded post-filter path needs it.
        """
        return None

    def erase_chars(self, count: int) -> None:
        """Delete *count* characters before the caret in the focused field."""
        for _ in range(max(0, count)):
            self.press("KEYCODE_DEL")

    def shell(self, command: str) -> str:
        """Run a shell command on the device; return combined stdout text."""
        raise DeviceError("shell requires a real device")

    def run_read_only_shell(self, argv: list[str], *, timeout_s: float = 30.0) -> ShellResult:
        """Run one structured read-only target command, or refuse when unsupported."""
        raise DeviceError(
            "this device adapter does not support structured read-only shell commands",
            code="unsupported_capability",
        )

    def read_app_file(self, package: str, path: str) -> bytes:
        """Read one private app file as bytes through Android ``run-as``."""
        raise DeviceError("private app file reads require a real device")

    def write_app_file(self, package: str, path: str, data: bytes) -> None:
        """Atomically replace one private app file through Android ``run-as``."""
        raise DeviceError("private app file writes require a real device")

    def remove_app_files(self, package: str, paths: list[str]) -> None:
        """Remove private app files through Android ``run-as``."""
        raise DeviceError("private app file removal requires a real device")

    def a11y_action(self, x: int, y: int, action: str) -> None:
        """Perform an accessibility action on the node at *(x, y)*."""
        raise DeviceError("a11y action requires a real device")

    def set_http_proxy(self, host_port: str | None) -> None:
        """Set or clear the global HTTP proxy (``host:port`` or ``None`` to clear)."""
        raise DeviceError("http proxy requires a real device")

    def adb_reverse(self, device_port: int, host_port: int) -> None:
        """``adb reverse tcp:device_port tcp:host_port``."""
        raise DeviceError("adb reverse requires a real device")

    def adb_reverse_remove(self, device_port: int) -> None:
        """Remove a reverse port mapping (no-op if absent)."""
        return None

    def reverse_port(self, device_port: int, host_port: int) -> None:
        """Expose a host TCP port to the target using the platform's native transport."""

        # Compatibility bridge for older Device plugins. New implementations should override
        # this semantic name; Android's historical ``adb_reverse`` method remains callable.
        self.adb_reverse(device_port, host_port)

    def remove_reverse_port(self, device_port: int) -> None:
        """Remove a mapping created by :meth:`reverse_port`."""

        self.adb_reverse_remove(device_port)

    def logcat(
        self, *, since_ms: int | None = None, dump: bool = True, pid: str | None = None
    ) -> str:
        """Dump (or clear) logcat. ``dump=False`` clears the buffer and returns ``""``.

        *since_ms* is a **device**-clock epoch and an implementation MUST apply it — the
        caller does no time filtering of its own. Raise :class:`DeviceError` if
        unavailable.

        *pid* scopes the dump to one process. It is a device-side filter on purpose: matching
        a package name against message text downloads the whole buffer and still misses every
        line an app logs under a library's tag.
        """
        raise DeviceError("logcat requires a real device")

    def close(self) -> None:  # overridden by real device
        """Release the device connection / on-device agent (no-op by default)."""
        return None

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
        w, h = self.window_size()
        for _ in range(max_swipes):
            self.swipe(w // 2, int(h * 0.7), w // 2, int(h * 0.3), 300)
            found = self.find_text(query, match=match, ignore_case=ignore_case, by=by)
            if found is not None:
                return found
        return None


# --------------------------------------------------------------------------- real impl


_PRESS_ALIASES = {
    "back": "back",
    "home": "home",
    "enter": "enter",
    "recents": "recent",
    "recent": "recent",
    "menu": "menu",
    "search": "search",
    "power": "power",
    "volume_up": "volume_up",
    "volume_down": "volume_down",
    "del": "del",
    "delete": "del",
    "backspace": "del",
    "paste": "paste",
}

# Same alias set as keycode names, for the `input keyevent` path. Measured on a headless
# emulator over one uiautomator2 connection: `shell("input keyevent KEYCODE_BACK")` takes
# ~103 ms, `press("back")` ~1125 ms for the identical keystroke. A `key back` is the second
# half of most navigation steps, so that second was pure loop tax.
_KEYCODE_NAMES = {
    "back": "KEYCODE_BACK",
    "home": "KEYCODE_HOME",
    "enter": "KEYCODE_ENTER",
    "recents": "KEYCODE_APP_SWITCH",
    "recent": "KEYCODE_APP_SWITCH",
    "menu": "KEYCODE_MENU",
    "search": "KEYCODE_SEARCH",
    "power": "KEYCODE_POWER",
    "volume_up": "KEYCODE_VOLUME_UP",
    "volume_down": "KEYCODE_VOLUME_DOWN",
    "del": "KEYCODE_DEL",
    "delete": "KEYCODE_DEL",
    "backspace": "KEYCODE_DEL",
    "paste": "KEYCODE_PASTE",
}

_ORIENTATION_ALIASES = {
    "portrait": "n",
    "natural": "n",
    "n": "n",
    "landscape": "l",
    "left": "l",
    "l": "l",
    "right": "r",
    "r": "r",
    "upsidedown": "u",
    "u": "u",
}


_CONNECT_ATTEMPTS = 3
_CONNECT_RETRY_S = 1.0


class Uiautomator2Device(AndroidRuntimeBase):
    """Warm ``uiautomator2`` connection with single auto-reconnect."""

    def __init__(self, serial: str, settle_wait: float = 0.0) -> None:
        self.serial = serial
        self._settle = settle_wait
        self._d: Any = None
        self._winsize: tuple[int, int] | None = None
        self._device_locale_memo: str | None = None
        self._device_locale_read = False
        self._recording_remote: str | None = None
        self._recording_proc: subprocess.Popen[bytes] | None = None
        self._recording_report: dict[str, Any] | None = None
        self._connect()

    # -- connection --------------------------------------------------------

    def read_deadline(
        self, budget: read_budget.ReadBudget
    ) -> contextlib.AbstractContextManager[None]:
        return read_budget.activate(budget)

    def _bounded_rpc(self, method: str, params: list[Any]) -> Any:
        from .android_bounded_reads import rpc

        budget = read_budget.current()
        assert budget is not None

        def call() -> Any:
            return rpc(
                self._d._dev._client.host,
                self._d._dev._client.port,
                self.serial,
                self._d._device_server_port,
                method,
                params,
                budget,
            )

        try:
            return call()
        except read_budget.ReadDeadlineExceeded:
            raise
        except DeviceError as first:
            error = first
        # One bad reply is not a broken device. A wait's poll lost its whole 60 s budget to a
        # single failed read twice on 2026-09-28, while the next read would have worked. Retry once
        # while the budget allows; a second failure is the answer, unless it is uiautomator's
        # StaleObjectException, which reports only that the tree changed under the dump. A
        # streaming reply does that for seconds: on 2026-09-29 both tries of two waits hit it, and
        # the row failed. That one keeps being read while the budget lasts.
        while budget.remaining() >= 0.5:
            time.sleep(0.2)
            try:
                return call()
            except DeviceError as again:
                error = again
                if "StaleObjectException" not in str(again):
                    break
        raise error

    def _bounded_shell(self, command: str) -> str:
        return self._bounded_command(["shell", command])

    def _bounded_command(self, args: list[str]) -> str:
        budget = read_budget.current()
        assert budget is not None
        try:
            proc = subprocess.run(  # noqa: S603
                ["adb", "-s", self.serial, *args],
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
                timeout=budget.remaining(),
            )
        except subprocess.TimeoutExpired as exc:
            raise read_budget.ReadDeadlineExceeded("Android shell read deadline reached") from exc
        budget.check()
        if proc.returncode:
            raise DeviceError("bounded Android shell read failed")
        return proc.stdout

    def _connect(self) -> None:
        try:
            import adbutils
            import uiautomator2 as u2
        except ImportError as exc:  # pragma: no cover - exercised only without dep
            raise DeviceError(
                "uiautomator2 is not installed",
                hint="pip install 'android-ui-analyser' (uiautomator2 is a base dependency).",
            ) from exc
        for attempt in range(1, _CONNECT_ATTEMPTS + 1):
            try:
                self._d = u2.connect(self.serial)
                break
            except adbutils.AdbError as exc:
                # A busy adb server can answer the server push with a bare FAIL and accept the
                # same push a second later; other failures are not transient, so fail at once.
                if attempt == _CONNECT_ATTEMPTS:
                    raise self._connect_error(exc) from exc
                time.sleep(_CONNECT_RETRY_S)
            except Exception as exc:
                raise self._connect_error(exc) from exc
        # Don't block on idle for our reads; we manage waits explicitly.
        with contextlib.suppress(Exception):  # pragma: no cover - older u2
            self._d.settings["wait_timeout"] = 5.0

    def _connect_error(self, exc: Exception) -> DeviceError:
        return DeviceError(
            f"could not connect to device '{self.serial}': {exc}",
            hint="Run `aua doctor`, then inspect the target state with `aua devices`.",
        )

    def close(self) -> None:
        """Stop the on-device uiautomator2 server, releasing the UiAutomation slot.

        Without this, the server (an ``app_process``) survives ``aua daemon stop`` and
        blocks other tools (``adb uiautomator dump``, Maestro, and AUA's own on-device
        helper) that need UiAutomation.

        ``stop_uiautomator`` alone does not deliver that. It kills the subprocess handle the
        *calling client* created, and a client that merely attached to an already-running
        server has none — which is the normal case, because the server outlives the command
        that started it. Measured: two clients, both closed, server still running. So the
        promise in the first line was not kept, and the slot stayed held until something
        killed the process by name.
        """
        d = self._d
        self._d = None
        # Kill first, ask second. ``stop_uiautomator`` waits up to ten seconds for the server
        # to stop answering, and when this client merely *attached* to a server someone else
        # started it has no handle to kill — so it waits out the whole ten seconds and the
        # server is still there at the end. Measured: 1.1s when this client owned the server,
        # 10.6s when it did not, which was most of the cost of every handover. Killing by name
        # first makes the wait return immediately and is the only step that actually works in
        # both cases.
        #
        # Scoped to this serial, so a parallel agent on another device is untouched. Within a
        # device AUA's leases give one agent the target at a time.
        with contextlib.suppress(Exception):
            subprocess.run(  # noqa: S603
                ["adb", "-s", self.serial, "shell", "pkill", "-f", "com.wetest.uia2.Main"],
                capture_output=True,
                check=False,
                timeout=15,
            )
        if d is not None:
            with contextlib.suppress(Exception):
                d.stop_uiautomator()

    def _call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        """Invoke a uiautomator2 attribute (method OR property) with one auto-reconnect.

        Name-based dispatch (so the reconnect rebind is correct) plus a callable check
        (so it tolerates u2 versions exposing ``window_size``/``app_current`` as either a
        method or a property — the source of the ``'dict' object is not callable`` error).
        """

        if read_budget.current() is not None:
            # Bounded waits reach the explicit read methods below. Never let an incidental
            # operation enter u2's reconnect/restart path while a passive deadline is active.
            raise DeviceError(
                f"{name} has no bounded read implementation", code="unsupported_capability"
            )

        def invoke() -> Any:
            attr = getattr(self._d, name)
            return attr(*args, **kwargs) if callable(attr) else attr

        try:
            return invoke()
        except Exception as exc:
            _warn_reconnect(name, exc)
            try:
                self._recover_connection(name, exc)
                return invoke()
            except Exception as exc2:
                raise DeviceError(
                    f"device operation '{name}' failed after reconnect: {exc2}",
                    hint="Check the device is still attached (`aua devices`).",
                ) from exc2

    def _recover_connection(self, name: str, error: Exception) -> None:
        """Reconnect once; AndroidPlatform may refine teardown for known stale runtimes."""

        self._connect()

    # -- capture -----------------------------------------------------------

    def window_size(self) -> tuple[int, int]:
        # Screen size is effectively static within a session; memoize to save an RPC
        # on the warm hierarchy hot path (PRD G1 < 150 ms).
        if self._winsize is None:
            if read_budget.current() is not None:
                info = self._bounded_rpc("deviceInfo", [])
                return int(info["displayWidth"]), int(info["displayHeight"])
            ws = self._call("window_size")
            self._winsize = (int(ws[0]), int(ws[1]))
        return self._winsize

    def dump_hierarchy(self, compressed: bool = False) -> str:
        if read_budget.current() is not None:
            return str(self._bounded_rpc("dumpWindowHierarchy", [compressed, 50]))
        return str(self._call("dump_hierarchy", compressed=compressed))

    def screenshot(self) -> ScreenImage:
        if read_budget.current() is not None:
            import base64

            data = self._bounded_rpc("takeScreenshot", [1, 80])
            if not data:
                raise DeviceError("bounded screenshot unavailable")
            return ScreenImage(base64.b64decode(data))
        img = self._call("screenshot")  # PIL.Image by default
        return ScreenImage.from_pil(img)

    def screencap_png(self) -> ScreenImage:
        """Lossless PNG via ``adb exec-out screencap -p``; fall back to u2 on any failure.

        Slower than :meth:`screenshot` (device-side PNG encode) — see the base-class note.
        """
        if read_budget.current() is not None:
            return self.screenshot()
        try:
            proc = subprocess.run(  # noqa: S603
                ["adb", "-s", self.serial, "exec-out", "screencap", "-p"],
                check=True,
                capture_output=True,
                timeout=8,
            )
            raw = proc.stdout
            if raw and raw[:8] == b"\x89PNG\r\n\x1a\n":
                return ScreenImage(raw)
        except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired) as exc:
            logger.debug("adb screencap failed (%s); using u2 screenshot", exc)
        return self.screenshot()

    def current_app(self) -> AppContext:
        # uiautomator2's `app_current` shells through `dumpsys activity top`. On Android 16
        # that command waits about five seconds even when the answer is already available,
        # adding the delay to every observed action's change evidence. `dumpsys window`
        # exposes the same focused component in ~20ms. Keep u2 as the compatibility fallback.
        if read_budget.current() is not None:
            focused = _foreground_from_window_dump(self._bounded_shell("dumpsys window"))
            return AppContext.coerce(focused or {})
        try:
            proc = subprocess.run(  # noqa: S603
                ["adb", "-s", self.serial, "shell", "dumpsys", "window"],
                check=False,
                capture_output=True,
                text=True,
                timeout=1.0,
            )
            if proc.returncode == 0:
                focused = _foreground_from_window_dump(proc.stdout)
                if focused is not None:
                    return AppContext.coerce(focused)
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
            logger.debug("fast foreground query failed (%s); using u2 app_current", exc)
        info = self._call("app_current") or {}
        return AppContext(
            app_id=info.get("package") or None,
            surface_id=info.get("activity") or None,
        )

    def app_version(self, package: str) -> str | None:
        if read_budget.current() is not None:
            return None  # optional metadata must not enter an unbounded package-manager RPC
        try:
            info = self._d.app_info(package)
        except Exception:  # pragma: no cover - best effort / app not installed
            return None
        if isinstance(info, dict) and info.get("versionName"):
            return str(info["versionName"])
        return None

    def device_locale(self) -> str | None:
        """Best-effort Android UI locale, memoized for this connected runtime."""
        if not self._device_locale_read:
            self._device_locale_read = True
            for cmd in _LOCALE_READS:
                try:
                    raw = self.shell(cmd)
                except Exception as exc:
                    logger.debug("locale read %r failed: %s", cmd, exc)
                    continue
                locale = parse_locale(raw)
                if locale:
                    self._device_locale_memo = locale
                    break
        return self._device_locale_memo

    # -- input -------------------------------------------------------------

    def click(self, x: int, y: int) -> None:
        self._call("click", x, y)

    def click_once(self, x: int, y: int) -> None:
        """Tap through one adb process; never enter uiautomator2's internal retry path."""

        command = ["adb", "-s", self.serial, "shell", "input", "tap", str(x), str(y)]
        try:
            completed = subprocess.run(  # noqa: S603
                command,
                check=False,
                capture_output=True,
                text=True,
                timeout=10.0,
            )
        except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
            raise DeviceError(
                "the single-attempt tap did not return a confirmation and may have landed",
                code="tap_delivery_uncertain",
                hint=(
                    "Do not repeat the tap blindly. Inspect the current UI/control state before "
                    "deciding how to continue."
                ),
            ) from exc
        if completed.returncode != 0:
            raise DeviceError(
                "the single-attempt tap did not return a confirmation and may have landed",
                code="tap_delivery_uncertain",
                hint=(
                    "Do not repeat the tap blindly. Inspect the current UI/control state before "
                    "deciding how to continue."
                ),
            )

    def long_click(self, x: int, y: int, duration_ms: int = 600) -> None:
        self._call("long_click", x, y, duration_ms / 1000.0)

    def touch_down(self, x: int, y: int) -> None:
        try:
            self._d.touch.down(x, y)
        except Exception as exc:
            raise DeviceError(
                "device touch-down failed",
                hint="Check the device is still attached (`aua devices`).",
            ) from exc

    def touch_up(self, x: int, y: int) -> None:
        try:
            self._d.touch.up(x, y)
        except Exception as exc:
            raise DeviceError(
                "device touch-up failed; the hold may not have been released cleanly",
                hint="Check the device is still attached before sending another action.",
            ) from exc

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 500,
        hold_ms: int = 0,
    ) -> None:
        """One held touch: down, optional still hold, interpolated moves, up at the end."""
        points, pause = drag_path(x1, y1, x2, y2, duration_ms)
        touch = self._d.touch
        try:
            touch.down(x1, y1)
            if hold_ms > 0:
                time.sleep(hold_ms / 1000.0)
            for x, y in points:
                touch.move(x, y)
                time.sleep(pause)
            touch.up(x2, y2)
        except Exception as exc:
            with contextlib.suppress(Exception):
                touch.up(x2, y2)  # never leave the pointer pressed
            raise DeviceError(
                "device drag failed",
                hint="Check the device is still attached (`aua devices`).",
            ) from exc

    def focused_text(self) -> str | None:
        """Read back the focused field's value, so `input` can check its own effect."""
        try:
            value = self._d(focused=True).get_text()
        except Exception as exc:
            logger.debug("could not read the focused field (%s)", exc)
            return None
        return value if isinstance(value, str) else None

    def send_text(self, text: str, *, clear: bool = True) -> None:
        """Type *text* into the focused field, preferring fast one-shot paths.

        Order:
        1. Accessibility ``ACTION_SET_TEXT`` via u2 ``set_text`` (replace) — fastest when it works.
        2. Lease-local clipboard set + ``KEYCODE_PASTE`` — fast for long strings and when
           ``set_text`` is unavailable; the field effect is verified and the transient clipboard
           is cleared, never restored from unrelated device state.
        3. IME ``send_keys`` — last resort (slow / char-by-char on some devices).
        """
        if clear:
            try:
                self._d(focused=True).set_text(text)
                return
            except Exception as exc:
                logger.debug(
                    "set_text on focused field failed (%s); trying clipboard paste",
                    type(exc).__name__,
                )
            if self._paste_via_clipboard(text, clear=True):
                return
            # The paste path already cleared once, before attempting clipboard input.
            # u2 send_keys(clear=True) invokes AdbKeyboard's retrying clear broadcast again.
            if self.focused_text() != "":
                raise DeviceError(
                    "cannot verify an empty focused field before fallback input",
                    hint="No fallback text was sent. Reobserve and refocus the intended editable field.",
                )
            self._call("send_keys", text, clear=False)
            return

        # Append: set_text would replace, so skip straight to paste / keys.
        if self._paste_via_clipboard(text, clear=False):
            return
        self._call("send_keys", text, clear=False)

    def _paste_via_clipboard(self, text: str, *, clear: bool) -> bool:
        """Paste a transient value, verify the field, and leave no clipboard content behind.

        ``False`` means failure happened *before* paste, so the caller may safely use another
        input method.  Once KEYCODE_PASTE is sent, an unverifiable outcome raises instead of
        retrying: a second method could duplicate text that did land.  The old device clipboard
        is deliberately never read or restored; it may belong to another lease or a human user,
        and restoring it is precisely how unrelated private text resurfaced in a paste overlay.
        """
        clipboard_written = False
        paste_dispatched = False
        before = ""
        try:
            if clear:
                self.clear_text()
                cleared = self.focused_text()
                if cleared != "":
                    logger.debug("could not verify an empty field before clipboard paste")
                    return False
            else:
                current = self.focused_text()
                if current is None:
                    logger.debug("could not read focused field before append paste")
                    return False
                before = current
            clipboard_written = True
            self.set_clipboard(text)
            if self.get_clipboard() != text:
                logger.debug("clipboard readback did not match the transient input")
                return False
            self.paste()
            paste_dispatched = True

            for attempt in range(4):
                after = self.focused_text()
                if after == text if clear else _typed_into(before, text, after):
                    return True
                if attempt < 3:
                    time.sleep(0.03)
            raise DeviceError(
                "clipboard paste was sent but its field effect could not be verified",
                hint=(
                    "The transient clipboard was cleared and no second input was attempted. "
                    "Re-read the field, then retry with a stable selector if it is still empty."
                ),
            )
        except DeviceError:
            raise
        except Exception as exc:
            # Clipboard exceptions have been known to echo method arguments.  Log only the
            # exception class so typed values never become diagnostic output.
            logger.debug("clipboard paste path failed (%s)", type(exc).__name__)
            if paste_dispatched:
                raise DeviceError(
                    "clipboard paste was sent but verification failed",
                    hint=(
                        "The transient clipboard was cleared and no second input was attempted. "
                        "Re-read the focused field before retrying."
                    ),
                ) from exc
            return False
        finally:
            if clipboard_written:
                with contextlib.suppress(Exception):
                    self.set_clipboard("")

    def clear_text(self) -> None:
        try:
            self._d(focused=True).set_text("", timeout=1.0)
            return
        except Exception as exc:
            logger.debug("accessibility clear failed (%s); checking editable focus", type(exc).__name__)
        # AdbKeyboard CLEAR_TEXT can repeatedly throw when ExtractedText.text is null.
        # It is not a broken connection: reconnecting multiplies u2's broadcast retries.
        # Refocus one *verified* editable node through its semantic selector, not coordinates.
        try:
            field = self._d(focused=True)
            before = field.info
            if not isinstance(before, dict) or not (
                before.get("editable") is True
                or str(before.get("className") or "").rsplit(".", 1)[-1] == "EditText"
            ) or before.get("enabled") is False:
                raise ValueError("focused node is not a verified editable field")
            field.click(timeout=1.0)
            after = self._d(focused=True).info
            identity = ("className", "resourceName", "packageName", "bounds")
            if not isinstance(after, dict) or any(before.get(key) != after.get(key) for key in identity):
                raise ValueError("focused field identity changed")
            self._d(focused=True).set_text("", timeout=1.0)
            if self._d(focused=True).get_text(timeout=1.0) != "":
                raise ValueError("empty field could not be verified")
        except Exception as exc:
            raise DeviceError(
                "focused editable field could not be cleared after one semantic refocus",
                hint="No IME clear broadcast or reconnect was attempted. Reobserve the intended field before retrying.",
            ) from exc

    def send_ime_action(self, action: str = "search") -> None:
        try:
            self._call("send_action", action)
        except Exception:  # pragma: no cover - fall back to ENTER
            self._call("press", "enter")

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
        self._call("swipe", x1, y1, x2, y2, duration_ms / 1000.0)

    def press(self, key: str) -> None:
        """Inject a keystroke, preferring `input keyevent` — see :data:`_KEYCODE_NAMES`.

        Falls back to uiautomator2's own press for keys with no keycode name, so an exotic
        key still works (slowly) rather than failing.
        """
        k = key.strip()
        keycode = k.upper() if k.upper().startswith("KEYCODE_") else _KEYCODE_NAMES.get(k.lower())
        if keycode is not None:
            try:
                self.shell(f"input keyevent {keycode}")
                return
            except DeviceError:
                pass  # a device that refuses `input` still deserves the keystroke
        mapped = _PRESS_ALIASES.get(k.lower())
        self._call("press", mapped if mapped is not None else k)

    # -- selectors ---------------------------------------------------------

    def _selector_kwargs(self, text: str, match: MatchMode, ignore_case: bool, field: str) -> dict:
        if match is MatchMode.regex:
            pattern = f"(?i){text}" if ignore_case else text
            return {f"{field}Matches": pattern}
        if ignore_case:
            esc = re.escape(text)
            pattern = f"(?i){esc}" if match is MatchMode.exact else f"(?i).*{esc}.*"
            return {f"{field}Matches": pattern}
        if match is MatchMode.exact:
            return {field: text}
        return {f"{field}Contains": text}

    def _resource_id_kwargs(self, text: str, match: MatchMode) -> dict:
        """Selector for a resource-id. A full ``pkg:id/name`` matches exactly; a bare tail
        (``containerDetail``) matches any id ending in ``:id/<tail>``."""
        if ":id/" in text:
            return (
                {"resourceId": text}
                if match is not MatchMode.contains
                else {"resourceIdMatches": f".*{re.escape(text)}.*"}
            )
        if match is MatchMode.contains:
            return {"resourceIdMatches": f".*{re.escape(text)}.*"}
        return {"resourceIdMatches": f".*:id/{re.escape(text)}$"}

    def find_text(
        self,
        text: str,
        *,
        match: MatchMode | str = MatchMode.contains,
        ignore_case: bool = False,
        by: str = "text",
    ) -> Bounds | None:
        match = MatchMode(match)
        for field in self._fields_for(by):
            kwargs = (
                self._resource_id_kwargs(text, match)
                if field == "resourceId"
                else self._selector_kwargs(text, match, ignore_case, field)
            )
            if read_budget.current() is not None:
                from uiautomator2._selector import Selector

                selector = Selector(**kwargs)
                if self._bounded_rpc("exist", [selector]):
                    return _bounds_from_info(self._bounded_rpc("objInfo", [selector]))
                continue
            try:
                el = self._d(**kwargs)
                exists = el.exists
                if exists() if callable(exists) else exists:
                    info = el.info
                    bounds = _bounds_from_info(info() if callable(info) else info)
                    if bounds is not None:
                        return bounds
            except Exception as exc:  # pragma: no cover - bad regex etc.
                logger.debug("selector %s failed: %s", kwargs, exc)
        return None

    def wait_idle(self, timeout_ms: int = 5000) -> None:
        if read_budget.current() is not None:
            self._bounded_rpc("waitForIdle", [timeout_ms])
            return
        try:
            self._d.jsonrpc.waitForIdle(timeout_ms)
        except Exception:  # pragma: no cover - best effort
            time.sleep(0.1)

    def launcher_activities(self, package: str) -> list[str]:
        resolved = self.shell(
            "cmd package query-activities --brief "
            "-a android.intent.action.MAIN -c android.intent.category.LAUNCHER "
            f"-p {shlex.quote(package)}"
        )
        # PackageManager emits manifest/query order, which is what makes "the first one" a
        # stable choice rather than a coin flip across runs.
        return [
            match.group(0).split("/", 1)[1]
            for line in resolved.splitlines()
            if (match := re.search(r"[A-Za-z0-9._]+/[A-Za-z0-9._$]+", line))
            and match.group(0).split("/", 1)[0] == package
        ]

    def launch_app(
        self, package: str, *, activity: str | None = None, arguments: Sequence[str] = ()
    ) -> None:
        if arguments:
            # `am start` carries intent extras, not argv; there is no process argument an
            # Android app would read. Refusing is better than a launch that silently ignored
            # what the caller passed and then looks like the flag "didn't work".
            raise UsageError(
                "launch arguments are not supported on Android",
                hint="Android apps have no process arguments. Set up state with a feature-flag "
                "deeplink or `aua flags` instead; `--arg` is for iOS simulators.",
            )
        if activity is None:
            # uiautomator2 falls back to Monkey for an unresolved launcher, which prints a
            # page of warnings into agent transcripts and obscures the actual launch result.
            # Ask Android for the exported launcher component and start it explicitly first.
            activities = self.launcher_activities(package)
            # Choosing the first exported launcher avoids both ResolverActivity and Monkey when
            # a dev build has a second tools icon. Callers can still pin a different entry with
            # --activity, and `app launch` pins one durably in the app's memory.
            if not activities:
                installed = self.shell(f"pm path {shlex.quote(package)}")
                if not any(line.strip().startswith("package:") for line in installed.splitlines()):
                    raise DeviceError(
                        f"package {package!r} is not installed",
                        hint=(
                            "`--app` needs an Android package id, not the app's display name. "
                            "Omit --app to reuse the current screen, or run `aua app current` "
                            "to read the foreground package."
                        ),
                    )
                self._call("app_start", package)
                return
            activity = activities[0]
        # `am start` prints its refusal (commonly a non-exported Activity) and exits 0, and
        # uiautomator2's app_start discards that output — so the caller learned nothing and
        # went on to drive a screen that was never opened. Run it here and read the answer.
        component = f"{package}/{activity}"
        out = self.shell(f"am start -n {component}")
        lowered = out.lower()
        if "permission denial" in lowered or "securityexception" in lowered or "error:" in lowered:
            first = next(
                (
                    line.strip()
                    for line in out.splitlines()
                    if line.strip().startswith(("Error", "java."))
                ),
                out.strip().splitlines()[-1] if out.strip() else "am start failed",
            )
            raise DeviceError(
                f"am start refused {component}: {first}",
                hint="Pick an exported launcher Activity, or drop --activity to let the "
                "platform resolve one (`aua app launch <pkg>`).",
            )

    def stop_app(self, package: str) -> None:
        self._call("app_stop", package)

    def clear_app(self, package: str) -> str | None:
        # u2 wraps `pm clear` — resets to a fresh-install state (Maestro clearState).
        self._call("app_clear", package)
        # ``pm clear``'s data observer can complete while ActivityTaskManager is still destroying
        # a removed task. If that task had a visible Activity from another package, Android defers
        # its ``remove task`` process kill until that Activity reports destroyed. Launching the
        # cleared package in that window lets the deferred cleanup kill the brand-new process.
        # The old package remains in ``dumpsys activity activities`` until that callback has run,
        # so absence is the causal barrier; a sleep or blind relaunch would only hide the race.
        #
        # The barrier itself can fail two different ways, and only one of them is a hard error.
        # If ``dumpsys`` cannot even answer the question (a timed-out/failed/unreadable shell
        # call — see the ``except``/``returncode``/``_is_recognizable_activity_dump`` branches
        # below), that indicates a broken device connection and still raises. But running out of
        # time *while the dump keeps reading fine* only proves "quiescence was not proven in
        # time", not "something is broken" — and the wipe is already durable and non-retryable
        # (see the hint in ``_app_clear_unsettled_warning``). Aborting a caller such as a
        # multi-step flow over an unproven barrier is strictly worse than handing back a
        # warning it can see and continue past.
        deadline = time.monotonic() + _APP_CLEAR_SETTLE_TIMEOUT_S
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _app_clear_unsettled_warning(package, "its removed task did not settle")
            try:
                proc = subprocess.run(  # noqa: S603
                    [
                        "adb",
                        "-s",
                        self.serial,
                        "shell",
                        "dumpsys",
                        "activity",
                        "activities",
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=remaining,
                )
            except subprocess.TimeoutExpired as exc:
                raise _app_clear_unsettled(
                    package,
                    "the bounded activity-task read timed out before proving quiescence",
                ) from exc
            except (FileNotFoundError, OSError) as exc:
                raise _app_clear_unsettled(
                    package,
                    f"the activity-task read could not run ({exc})",
                ) from exc
            activities = proc.stdout
            if proc.returncode != 0:
                raise _app_clear_unsettled(
                    package,
                    f"the activity-task read failed with exit status {proc.returncode}",
                )
            if not _is_recognizable_activity_dump(activities):
                raise _app_clear_unsettled(
                    package,
                    "the activity-task read returned no recognizable successful dump",
                )
            if not _activity_dump_mentions_package(activities, package):
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _app_clear_unsettled_warning(package, "its removed task did not settle")
            time.sleep(min(_APP_CLEAR_SETTLE_POLL_S, remaining))

    def grant_permissions(self, package: str) -> None:
        # Best-effort grant of all declared dangerous permissions (camera/mic/…).
        self._call("app_auto_grant_permissions", package)

    def granted_permissions(self, package: str) -> list[str]:
        """Exact granted runtime-permission set used by the write-ahead undo ledger."""

        quoted = shlex.quote(package)
        installed = self.shell(f"pm path {quoted}")
        if not any(line.strip().startswith("package:") for line in installed.splitlines()):
            return []
        state = parse_runtime_permissions(self.shell(f"dumpsys package {quoted}"))
        return sorted(permission for permission, granted in state.items() if granted)

    def restore_permissions(self, package: str, granted: Sequence[str]) -> None:
        """Restore runtime grants without touching fixed/install-time permissions."""

        wanted = {str(permission).strip() for permission in granted if str(permission).strip()}
        current = set(self.granted_permissions(package))
        quoted_package = shlex.quote(package)
        for permission in sorted(current - wanted):
            self._permission_change(
                f"pm revoke {quoted_package} {shlex.quote(permission)}",
                package=package,
                permission=permission,
            )
        for permission in sorted(wanted - current):
            self._permission_change(
                f"pm grant {quoted_package} {shlex.quote(permission)}",
                package=package,
                permission=permission,
            )
        after = set(self.granted_permissions(package))
        if after != wanted:
            raise DeviceError(
                f"could not restore runtime permissions for {package}",
                code="permission_restore_unverified",
                hint="Keep the teardown record and retry after the package manager is responsive.",
            )

    def _permission_change(self, command: str, *, package: str, permission: str) -> None:
        output = self.shell(command)
        lowered = output.casefold()
        if any(marker in lowered for marker in ("exception", "error:", "failure")):
            raise DeviceError(
                f"could not restore {permission} for {package}: {output.strip()}",
                code="permission_restore_failed",
            )

    def double_click(self, x: int, y: int) -> None:
        self._call("double_click", x, y)

    def hide_keyboard(self) -> None:
        # KEYCODE_ESCAPE (111) dismisses the IME without finishing the Activity; fall
        # back to back if the shell path is unavailable on this OEM/build.
        try:
            self._d.shell("input keyevent 111")
            return
        except Exception as exc:
            logger.debug("hide_keyboard escape failed (%s); using back", exc)
        self.press("back")

    def set_clipboard(self, text: str) -> None:
        self._call("set_clipboard", text)

    def get_clipboard(self) -> str:
        clip = self._d.clipboard
        return str(clip) if clip is not None else ""

    def paste(self) -> None:
        self._d.shell("input keyevent 279")  # KEYCODE_PASTE

    def set_location(self, lat: float, lon: float) -> None:
        # Emulator console accepts longitude first; physical devices may need mock-location.
        try:
            subprocess.run(
                ["adb", "-s", self.serial, "emu", "geo", "fix", str(lon), str(lat)],
                check=True,
                capture_output=True,
                timeout=15,
            )
            return
        except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
            pass
        try:
            self._d.shell(f"cmd location set-location {lat} {lon}")
        except Exception as exc:
            raise DeviceError(
                f"could not set location to {lat},{lon}",
                hint="On emulators use an AVD; on physical devices enable mock locations.",
            ) from exc

    def set_orientation(self, mode: str) -> None:
        key = _ORIENTATION_ALIASES.get(mode.lower())
        if key is None:
            raise DeviceError(
                f"unknown orientation {mode!r}",
                hint="Use portrait|landscape|left|right|natural (or n|l|r|u).",
            )
        self._call("set_orientation", key)

    def get_orientation(self) -> str:
        try:
            return str(self._d.orientation or "unknown")
        except Exception:  # pragma: no cover - best effort
            return "unknown"

    def set_airplane_mode(self, enabled: bool) -> None:
        val = "1" if enabled else "0"
        self._d.shell(f"settings put global airplane_mode_on {val}")
        state = "true" if enabled else "false"
        self._d.shell(f"am broadcast -a android.intent.action.AIRPLANE_MODE --ez state {state}")

    def get_airplane_mode(self) -> bool | None:
        try:
            out = self._d.shell("settings get global airplane_mode_on")
            raw = str(out if isinstance(out, str) else getattr(out, "output", out)).strip()
            if raw in ("0", "1"):
                return raw == "1"
        except Exception:  # pragma: no cover
            return None
        return None

    def add_media(self, local_path: str, *, remote_dir: str) -> str:
        src = Path(local_path).expanduser().resolve()
        if not src.is_file():
            raise DeviceError(f"media file not found: {src}")
        remote = f"{remote_dir.rstrip('/')}/{src.name}"
        exists = self.shell(f"if [ -e {shlex.quote(remote)} ]; then echo AUA_MEDIA_EXISTS; fi")
        if "AUA_MEDIA_EXISTS" in exists:
            raise DeviceError(
                f"refusing to overwrite existing target media: {remote}",
                code="media_already_exists",
                hint="Rename the local file or choose another --remote-dir, then retry.",
            )
        self._call("push", str(src), remote)
        self._d.shell(
            "am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d "
            f"{shlex.quote(f'file://{remote}')}"
        )
        return remote

    def remove_added_media(self, local_path: str, *, remote_dir: str) -> None:
        remote = f"{remote_dir.rstrip('/')}/{Path(local_path).expanduser().name}"
        self.shell(f"rm -f {shlex.quote(remote)}")
        remains = self.shell(f"if [ -e {shlex.quote(remote)} ]; then echo AUA_MEDIA_REMAINS; fi")
        if "AUA_MEDIA_REMAINS" in remains:
            raise DeviceError(
                f"could not remove added target media: {remote}",
                code="media_cleanup_unverified",
            )
        # Ask MediaProvider to reconcile its index with the now-absent file.
        self._d.shell(
            "am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d "
            f"{shlex.quote(f'file://{remote}')}"
        )

    def _recording_state_path(self) -> Path:
        """Where an in-flight recording is noted on disk, keyed by serial.

        Recording state cannot live only in process memory. The normal usage is
        ``aua record start`` … many separate ``aua`` calls … ``aua record stop``, so an
        in-memory handle makes that sequence fail with "no screen recording in progress"
        and silently loses the evidence — worse than never recording. Honour
        ``AUA_CACHE__DIR`` so per-worker caches stay isolated, exactly as the proxy does.
        """
        base = os.environ.get("AUA_CACHE__DIR") or "~/.cache/android-ui-analyser"
        d = Path(base).expanduser() / "recordings"
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{self.serial.replace(':', '_')}.json"

    def instance_token(self) -> str | None:
        """The kernel's boot id — a fresh UUID for every boot, so it names this instance.

        Measured at ~10ms on the emulator pool, which is why the caller can afford to ask
        once per invocation rather than inventing a heuristic about elapsed time.
        """
        with contextlib.suppress(Exception):
            token = self.shell("cat /proc/sys/kernel/random/boot_id").strip()
            # Guard against a shell that answers with an error page rather than failing.
            if 30 <= len(token) <= 40 and token.count("-") == 4:
                return token
        return None

    def _live_recording(self) -> tuple[bool, str | None]:
        """Ask the *device* whether a ``screenrecord`` is running: ``(observed, remote)``.

        The on-disk handle is not authoritative and cannot be, because it is addressed by
        two things that both move underneath it:

        - **the cache directory.** The handle lives under ``AUA_CACHE__DIR``, so a worker
          that exports a per-worker cache dir *between* its ``record start`` and its
          ``record stop`` looks somewhere else at stop time and finds nothing — reporting
          "no screen recording in progress" for a recording that plainly ran, and losing
          the video rather than truncating it.
        - **the serial.** Console ports are recycled within minutes, so a handle orphaned
          by a killed worker makes the *next* worker's first ``record start`` fail with
          "already in progress" before it has started anything.

        ``ps`` describes this boot of this device, so it answers both. The first element
        distinguishes "nothing is recording" from "``ps`` could not be read" — without
        that, an unreadable ``ps`` would look like an idle device and we would clear a live
        handle and start a second recorder over the top of the first.
        """
        try:
            text = self.shell("ps -A -o ARGS")
        except DeviceError:
            return False, None
        for line in text.splitlines():
            if "screenrecord" not in line:
                continue
            # `screenrecord [options] <remote.mp4>` — the destination is the trailing
            # argument. Match on shape rather than position so an added option (or a
            # recorder started by something other than aua) is still recognised.
            tail = line.split()[-1] if line.split() else ""
            return True, tail if tail.startswith("/") else None
        return True, None

    def active_recording(self) -> str | None:
        from . import android_recording

        state = android_recording.recover(self, quarantine_stale=True)
        if state is not None:
            # Even a stopped supervisor owns pending evidence until stop/discard collects it.
            return str(state["remote"])
        return android_recording.active_output(self)

    def recording_is_inert(self) -> bool:
        from . import android_recording

        return android_recording.is_inert(self)

    def clear_failed_recording_state(self) -> None:
        self._recording_state_path().unlink(missing_ok=True)

    def failed_recording_start(self) -> bool:
        from . import android_recording

        state = android_recording._state(self)
        return bool(state and state.get("state") == "starting")

    def archive_stale_recording(self, remote_path: str, instance_token: str) -> str | None:
        from . import android_recording

        if not android_recording._ROOT.fullmatch(remote_path):
            # Legacy one-file undos still require deliberate cleanup; preserve its hint.
            return None
        return android_recording.archive_stale(self, remote_path, instance_token)

    def recording_path_is_unrecoverable(
        self, remote_path: str, *, provenance: str | None = None
    ) -> bool:
        from . import android_recording

        return android_recording.is_unrecoverable_recording_root(
            remote_path, provenance=provenance
        )

    def recording_destination(self, requested: str | None = None) -> str:
        from . import android_recording

        return android_recording.destination(requested)

    def recording_metadata(self) -> dict[str, Any] | None:
        from . import android_recording

        return getattr(self, "_recording_report", None) or android_recording.recover(self)

    def start_recording(self, remote_path: str, *, time_limit_s: int = 1800) -> str:
        if time_limit_s > _SCREENRECORD_MAX_S:
            from . import android_recording

            if self.active_recording() is not None:
                raise DeviceError("a screen recording is already in progress")
            if not android_recording._ROOT.fullmatch(remote_path):
                remote_path = android_recording.destination(remote_path)
            return android_recording.start(self, remote_path, time_limit_s=time_limit_s)
        state = self._recording_state_path()
        observed, live_remote = self._live_recording()
        if live_remote is not None:
            raise DeviceError(
                "a screen recording is already in progress",
                hint="Run `aua record stop <path>` before starting another.",
            )
        if self._recording_remote is not None:
            if not observed:
                # `ps` unreadable: trust the handle rather than start a second recorder.
                raise DeviceError(
                    "a screen recording is already in progress",
                    hint="Run `aua record stop <path>` before starting another.",
                )
            # A stop that raised leaves this set. In the warm-daemon shape start and stop
            # share one Device, so that handle refused every later `record start` and made
            # every later `record stop` report on the *first* recording's remote path. The
            # on-disk handle already defers to `ps`; so does this one.
            logger.info(
                "clearing an in-memory recording handle the device is not honouring: %s",
                self._recording_remote,
            )
            self._recording_remote = None
        if state.exists():
            if not observed:
                # `ps` unreadable: fall back to trusting the handle, as before. Refusing on
                # an unverifiable handle risks a duplicate recorder; that is the safer error.
                raise DeviceError(
                    "a screen recording is already in progress",
                    hint="Run `aua record stop <path>` before starting another.",
                )
            # The device says nothing is recording, so this handle is an orphan from a
            # previous instance on this serial. Drop it rather than refusing the caller.
            logger.info("clearing an orphaned recording handle at %s", state)
            with contextlib.suppress(Exception):
                state.unlink()
        self._recording_remote = remote_path
        # `screenrecord` refuses anything above 180s - "Time limit 1800s outside acceptable
        # range [1,180]" - and exits immediately. An earlier attempt to defeat the platform's
        # silent 180s truncation by asking for 1800 therefore recorded *nothing at all*, while
        # `record start` still reported ok. Two lanes of a sweep lost their video to it. Clamp
        # to what the platform accepts, and say what the effective limit was.
        limit = max(1, min(int(time_limit_s), _SCREENRECORD_MAX_S))
        self._recording_proc = subprocess.Popen(  # noqa: S603
            [
                "adb",
                "-s",
                self.serial,
                "shell",
                "screenrecord",
                "--time-limit",
                str(limit),
                remote_path,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # Confirm it is actually recording before claiming success. `screenrecord` writes its
        # container header straight away, so the file appearing is the signal; without this
        # check any future rejection is silent again, which is the whole defect.
        if not self._wait_for_remote_file(remote_path, timeout_s=4.0):
            self._recording_remote = None
            with contextlib.suppress(Exception):
                self._recording_proc.kill()
            self._recording_proc = None
            raise DeviceError(
                f"screen recording did not start (no {remote_path} on device)",
                hint=(
                    "Check `adb -s <serial> shell screenrecord --time-limit "
                    f"{limit} {remote_path}` by hand; some emulator images and headless GPU "
                    "modes refuse to encode. Screenshots remain a valid evidence fallback."
                ),
            )
        with contextlib.suppress(Exception):
            state.write_text(json.dumps({"remote": remote_path, "time_limit_s": limit}))
        return remote_path

    def _wait_for_remote_file(self, remote_path: str, *, timeout_s: float) -> bool:
        """True once *remote_path* exists on the device, within *timeout_s*."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with contextlib.suppress(Exception):
                out = self._d.shell(f"ls -l {remote_path} 2>/dev/null")
                text = out if isinstance(out, str) else getattr(out, "output", "")
                if remote_path.split("/")[-1] in str(text):
                    return True
            time.sleep(0.25)
        return False

    def _wait_for_recording_exit(self, remote_path: str, *, timeout_s: float) -> bool:
        """Wait until this recording process is gone, which is when ``moov`` is committed."""

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            observed, live_remote = self._live_recording()
            if observed and live_remote != remote_path:
                return True
            time.sleep(0.1)
        return False

    def stop_recording(self, local_path: str) -> str:
        from . import android_recording

        segmented = android_recording.recover(self)
        if segmented is not None:
            return android_recording.stop(self, local_path, segmented)
        state_file = self._recording_state_path()
        if self._recording_remote is None and state_file.exists():
            # Started by an earlier `aua` invocation — recover the handle from disk.
            with contextlib.suppress(Exception):
                self._recording_remote = json.loads(state_file.read_text()).get("remote")
        if self._recording_remote is None:
            # No handle here — but the recording may still be running, started under a
            # different cache directory. The device knows where it is writing.
            _, live_remote = self._live_recording()
            if live_remote is not None:
                logger.info("recovered a running recording from the device: %s", live_remote)
                self._recording_remote = live_remote
        if self._recording_remote is None:
            raise DeviceError(
                "no screen recording in progress", hint="Start one with `aua record start`."
            )
        remote = self._recording_remote
        proc = self._recording_proc
        subprocess.run(  # noqa: S603
            ["adb", "-s", self.serial, "shell", "pkill", "-l", "2", "screenrecord"],
            check=False,
            capture_output=True,
            timeout=10,
        )

        # SIGINT asks screenrecord to finalize; it does not mean finalization has completed.
        # In the normal CLI shape ``record start`` and ``record stop`` are different processes,
        # so there is no local Popen handle to await. The device process is authoritative.
        #
        # Wait for it *before* touching the local ``adb shell`` client. Signalling that client
        # tears down the device-side shell session and takes ``screenrecord`` with it while the
        # muxer is still writing the moov box: measured on emulator-5556, the remote file froze
        # at 3232 bytes — ftyp plus the ``free`` placeholder the moov box was going to fill —
        # for a 4-second clip and for a two-minute one alike, and every recording in a QA sweep
        # was lost. Left alone, the client exits by itself once the device process is done.
        finished = self._wait_for_recording_exit(remote, timeout_s=_SCREENRECORD_FINALIZE_TIMEOUT_S)
        if proc is not None:
            with contextlib.suppress(Exception):
                if not finished and proc.poll() is None:
                    proc.send_signal(signal.SIGINT)
                proc.wait(timeout=5)
        self._recording_proc = None
        if not finished:
            with contextlib.suppress(Exception):
                state_file.parent.mkdir(parents=True, exist_ok=True)
                state_file.write_text(json.dumps({"remote": remote}))
            raise DeviceError(
                "screenrecord did not finish finalizing its MP4 container",
                hint=(
                    f"The remote recording was kept at {remote}. Wait briefly and retry "
                    "`aua record stop <path>`; do not process the partial file with ffmpeg."
                ),
            )
        dest = Path(local_path).expanduser().resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        # `adb pull` of a remote path that does not exist creates a *directory* at the
        # destination and returns success, so a failed recording used to land as an empty
        # `evidence.mp4/` folder while `record stop` reported ok. Check before pulling, and
        # check what arrived, because an empty directory named .mp4 is worse than an error:
        # the agent files it as evidence and nobody looks inside.
        if not self._wait_for_remote_file(remote, timeout_s=2.0):
            raise DeviceError(
                f"no recording found on the device at {remote}",
                hint=(
                    "The recording never started, or the platform stopped it. Nothing was "
                    "written locally. Screenshots remain a valid evidence fallback."
                ),
            )
        if dest.is_dir():
            raise DeviceError(
                f"recording destination is a directory: {dest}",
                hint="Choose a file path ending in .mp4.",
            )

        # Pull to a sibling temporary file. A corrupt new recording must not overwrite a valid
        # piece of evidence already at the requested destination.
        with tempfile.NamedTemporaryFile(
            prefix=f".{dest.name}.", suffix=".partial", dir=dest.parent, delete=False
        ) as partial_handle:
            partial = Path(partial_handle.name)
        try:
            self._call("pull", remote, str(partial))
            if not finalized_mp4(partial):
                with contextlib.suppress(Exception):
                    state_file.parent.mkdir(parents=True, exist_ok=True)
                    state_file.write_text(json.dumps({"remote": remote}))
                raise DeviceError(
                    "screenrecord produced an incomplete MP4 (the moov box is missing)",
                    hint=(
                        f"The remote recording was kept at {remote}. Retry `aua record stop "
                        "<path>`; AuA did not report or install the corrupt file as evidence."
                    ),
                )
            os.replace(partial, dest)
        finally:
            with contextlib.suppress(OSError):
                partial.unlink()

        self._recording_remote = None
        with contextlib.suppress(Exception):
            state_file.unlink()
        with contextlib.suppress(Exception):
            self._d.shell(f"rm {shlex.quote(remote)}")
        return str(dest)

    def discard_recording(self, remote_path: str) -> None:
        """Stop this AUA recording and delete its unfinished target artifact.

        A ledger reaper must never kill an unrelated recorder merely because a stale local
        handle exists.  The target process is authoritative, and its destination must match the
        path written into the ledger before it is signalled.
        """

        from . import android_recording

        if android_recording._ROOT.fullmatch(remote_path):
            android_recording.discard(self, remote_path)
            return
        observed, live_remote = self._live_recording()
        if not observed:
            raise DeviceError(
                "could not determine whether the abandoned screen recording is still running",
                code="recording_cleanup_unverified",
            )
        if live_remote is not None and live_remote != remote_path:
            raise DeviceError(
                f"another screen recording is active at {live_remote}; left it alone",
                code="recording_cleanup_conflict",
            )
        if live_remote == remote_path:
            subprocess.run(  # noqa: S603
                ["adb", "-s", self.serial, "shell", "pkill", "-l", "2", "screenrecord"],
                check=False,
                capture_output=True,
                timeout=10,
            )
            if not self._wait_for_recording_exit(
                remote_path, timeout_s=_SCREENRECORD_FINALIZE_TIMEOUT_S
            ):
                raise DeviceError(
                    f"screen recording at {remote_path} did not stop during teardown",
                    code="recording_cleanup_unverified",
                )
        self.shell(f"rm -f {shlex.quote(remote_path)}")
        remains = self.shell(
            f"if [ -e {shlex.quote(remote_path)} ]; then echo AUA_RECORDING_REMAINS; fi"
        )
        if "AUA_RECORDING_REMAINS" in remains:
            raise DeviceError(
                f"unfinished screen recording remains at {remote_path}",
                code="recording_cleanup_unverified",
            )
        self._recording_remote = None
        self._recording_proc = None
        state_file = self._recording_state_path()
        with contextlib.suppress(OSError, json.JSONDecodeError):
            state = json.loads(state_file.read_text(encoding="utf-8"))
            if state.get("remote") == remote_path:
                state_file.unlink(missing_ok=True)

    def set_clock(self, timestamp_ms: int) -> None:
        from ..clock import verify_clock_readback

        dt = datetime.fromtimestamp(timestamp_ms / 1000.0, tz=UTC)
        stamp = dt.strftime("%m%d%H%M%Y.%S")
        started = time.monotonic()
        try:
            # The stamp is UTC; interpreting it in the device's local zone shifts it by hours.
            result = self._d.shell(f"date -u {stamp}")
        except Exception as exc:
            raise DeviceError(
                "could not set device clock",
                code="clock_write_failed",
                hint="Usually works on emulators/rooted devices only (Maestro travel).",
            ) from exc
        if getattr(result, "exit_code", 0) != 0:
            raise DeviceError(
                "device refused the clock write",
                code="clock_write_failed",
                hint="Clock travel requires permission to set system time; the restore point is retained.",
            )
        verify_clock_readback(self, timestamp_ms, started)

    def get_clock_ms(self) -> int | None:
        try:
            out = (
                self._bounded_shell("date +%s%3N")
                if read_budget.current() is not None
                else self._d.shell("date +%s%3N")
            )
            text = out if isinstance(out, str) else getattr(out, "output", str(out))
            digits = "".join(c for c in str(text).strip() if c.isdigit())
            if len(digits) >= 10:
                # %s%3N → seconds + millis; fall back to seconds*1000
                if len(digits) >= 13:
                    return int(digits[:13])
                return int(digits[:10]) * 1000
        except Exception:
            return None
        return None

    def utc_offset_minutes(self) -> int | None:
        try:
            out = (
                self._bounded_shell("date +%z")
                if read_budget.current() is not None
                else self._d.shell("date +%z")
            )
            text = out if isinstance(out, str) else getattr(out, "output", str(out))
            m = re.search(r"([+-])(\d{2})(\d{2})", str(text).strip())
            if not m:
                return None
            sign = -1 if m.group(1) == "-" else 1
            return sign * (int(m.group(2)) * 60 + int(m.group(3)))
        except Exception:
            return None

    def erase_chars(self, count: int) -> None:
        for _ in range(max(0, count)):
            self._d.shell("input keyevent 67")  # KEYCODE_DEL

    def shell(self, command: str) -> str:
        if read_budget.current() is not None:
            if command not in (*_LOCALE_READS, "cat /proc/sys/kernel/random/boot_id"):
                raise DeviceError(
                    "shell operation has no bounded read contract", code="unsupported_capability"
                )
            return self._bounded_shell(command)
        try:
            out = self._d.shell(command)
        except Exception as exc:
            raise DeviceError(
                f"shell failed: {exc}",
                hint="Run `aua doctor`, inspect `aua devices`, and verify the command is valid.",
            ) from exc
        return out if isinstance(out, str) else str(getattr(out, "output", out) or "")

    def run_read_only_shell(self, argv: list[str], *, timeout_s: float = 30.0) -> ShellResult:
        """Run a conservative read-only argv through adb, pinned to this runtime's serial."""

        args = [str(part) for part in argv]
        if not _android_shell_is_read_only(args):
            command = args[0] if args else "<empty>"
            raise UsageError(
                f"aua shell refuses {command!r}: it is unknown or may mutate device state",
                code="shell_mutation_refused",
                hint=(
                    "`aua shell` is read-only by design. Use the structured AuA surface for "
                    "mutations so ownership, confirmation, verification, and cleanup remain "
                    "enforced (for example `aua app`, `aua install`, `aua network`, `aua flags`, "
                    "or an analyzed input action)."
                ),
            )
        from ..emulator import adb_bin

        started = time.perf_counter()
        remote_command = _quote_android_shell_argv(args)
        try:
            process = subprocess.Popen(  # noqa: S603
                [adb_bin(), "-s", self.serial, "shell", remote_command],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise DeviceError(
                "adb is not on PATH",
                code="adb_missing",
                hint="Install Android SDK platform-tools, then re-run `aua doctor`.",
            ) from exc
        stdout = bytearray()
        stderr = bytearray()
        stdout_truncated = [False]
        stderr_truncated = [False]
        assert process.stdout is not None  # PIPE above
        assert process.stderr is not None  # PIPE above
        drains = [
            threading.Thread(
                target=_drain_shell_stream,
                args=(process.stdout, stdout, stdout_truncated),
                kwargs={"limit_bytes": _SHELL_OUTPUT_LIMIT_BYTES},
                daemon=True,
            ),
            threading.Thread(
                target=_drain_shell_stream,
                args=(process.stderr, stderr, stderr_truncated),
                kwargs={"limit_bytes": _SHELL_OUTPUT_LIMIT_BYTES},
                daemon=True,
            ),
        ]
        for drain in drains:
            drain.start()
        try:
            returncode = process.wait(timeout=max(0.1, float(timeout_s)))
        except subprocess.TimeoutExpired as exc:
            process.kill()
            process.wait()
            for drain in drains:
                drain.join(timeout=2.0)
            raise DeviceError(
                f"read-only shell command timed out after {timeout_s:g}s on {self.serial}",
                code="shell_timeout",
                hint="Narrow the query or raise --shell-timeout (maximum 120 seconds).",
            ) from exc
        for drain in drains:
            drain.join()
        return ShellResult(
            ok=returncode == 0,
            serial=self.serial,
            argv=args,
            stdout=stdout.decode("utf-8", errors="replace"),
            stderr=stderr.decode("utf-8", errors="replace"),
            stdout_truncated=stdout_truncated[0],
            stderr_truncated=stderr_truncated[0],
            output_limit_bytes=_SHELL_OUTPUT_LIMIT_BYTES,
            exit_code=int(returncode),
            duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
        )

    def read_app_file(self, package: str, path: str) -> bytes:
        try:
            result = subprocess.run(  # noqa: S603
                ["adb", "-s", self.serial, "exec-out", "run-as", package, "cat", path],
                check=False,
                capture_output=True,
                timeout=60,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise DeviceError(f"could not read {package}/{path}: {exc}") from exc
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise DeviceError(f"could not read {package}/{path}: {detail or 'adb failed'}")
        return result.stdout

    def write_app_file(self, package: str, path: str, data: bytes) -> None:
        from shlex import quote

        target = Path(path)
        temporary = str(target.with_name(f".aua-{target.name}-{os.getpid()}-{time.time_ns()}"))
        script = f"umask 077; cat > {quote(temporary)}"
        try:
            result = subprocess.run(  # noqa: S603
                ["adb", "-s", self.serial, "exec-in", "run-as", package, "sh", "-c", script],
                input=data,
                check=False,
                capture_output=True,
                timeout=60,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise DeviceError(f"could not write {package}/{path}: {exc}") from exc
        if result.returncode != 0:
            with contextlib.suppress(Exception):
                self.remove_app_files(package, [temporary])
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise DeviceError(f"could not write {package}/{path}: {detail or 'adb failed'}")
        try:
            moved = subprocess.run(  # noqa: S603
                ["adb", "-s", self.serial, "shell", "run-as", package, "mv", temporary, path],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            with contextlib.suppress(Exception):
                self.remove_app_files(package, [temporary])
            raise DeviceError(f"could not replace {package}/{path}: {exc}") from exc
        if moved.returncode != 0:
            with contextlib.suppress(Exception):
                self.remove_app_files(package, [temporary])
            detail = (moved.stderr or moved.stdout).strip()
            raise DeviceError(f"could not replace {package}/{path}: {detail or 'adb failed'}")

    def remove_app_files(self, package: str, paths: list[str]) -> None:
        if not paths:
            return
        try:
            result = subprocess.run(  # noqa: S603
                ["adb", "-s", self.serial, "shell", "run-as", package, "rm", "-f", *paths],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise DeviceError(f"could not remove private files for {package}: {exc}") from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise DeviceError(
                f"could not remove private files for {package}: {detail or 'adb failed'}"
            )

    def a11y_action(self, x: int, y: int, action: str) -> None:
        """Resolve the smallest hierarchy node containing *(x, y)* and perform *action*."""
        action_u = (action or "").strip().upper().replace("-", "_")
        node = self._node_at(x, y)
        if node is None:
            raise DeviceError(
                f"no accessibility node at ({x}, {y})",
                hint="Re-analyze and pass a visible element id / selector.",
            )
        obj = self._u2_object_for(node)
        try:
            if action_u in ("CLICK", "ACTION_CLICK"):
                if obj is not None:
                    obj.click()
                else:
                    self.click(x, y)
                return
            if action_u in ("LONG_CLICK", "ACTION_LONG_CLICK", "LONG_PRESS"):
                if obj is not None:
                    obj.long_click()
                else:
                    self.long_click(x, y)
                return
            if action_u in ("SCROLL_FORWARD", "ACTION_SCROLL_FORWARD", "FORWARD"):
                if obj is None:
                    raise DeviceError("SCROLL_FORWARD needs a selectable scrollable node")
                obj.scroll.forward()
                return
            if action_u in ("SCROLL_BACKWARD", "ACTION_SCROLL_BACKWARD", "BACKWARD"):
                if obj is None:
                    raise DeviceError("SCROLL_BACKWARD needs a selectable scrollable node")
                obj.scroll.backward()
                return
            if action_u in ("EXPAND", "ACTION_EXPAND"):
                if obj is None:
                    raise DeviceError(f"{action_u} needs a selectable node")
                with contextlib.suppress(Exception):
                    obj.expand()
                    return
                raise DeviceError(f"action {action_u} unsupported on this node")
            if action_u in ("COLLAPSE", "ACTION_COLLAPSE"):
                if obj is None:
                    raise DeviceError(f"{action_u} needs a selectable node")
                with contextlib.suppress(Exception):
                    obj.collapse()
                    return
                raise DeviceError(f"action {action_u} unsupported on this node")
            if action_u in ("DISMISS", "ACTION_DISMISS"):
                if obj is None:
                    raise DeviceError(f"{action_u} needs a selectable node")
                with contextlib.suppress(Exception):
                    obj.dismiss()
                    return
                raise DeviceError(f"action {action_u} unsupported on this node")
            if action_u in ("SET_TEXT", "ACTION_SET_TEXT"):
                raise DeviceError(
                    "SET_TEXT via a11y action needs a value — use `aua input-and-analyze` instead",
                )
        except DeviceError:
            raise
        except Exception as exc:
            raise DeviceError(
                f"a11y action {action_u} failed: {exc}",
                hint="The node may not support that accessibility action.",
            ) from exc
        raise DeviceError(
            f"unsupported a11y action {action!r}",
            hint="Supported: CLICK, LONG_CLICK, SCROLL_FORWARD, SCROLL_BACKWARD, "
            "EXPAND, COLLAPSE, DISMISS.",
        )

    def _node_at(self, x: int, y: int) -> dict[str, str] | None:
        """Smallest on-screen node whose bounds contain *(x, y)*."""
        xml = self.dump_hierarchy()
        best: dict[str, str] | None = None
        best_area: int | None = None
        for m in re.finditer(r"<node\b([^>]*)/?>", xml):
            attrs = m.group(1)
            bm = re.search(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', attrs)
            if not bm:
                continue
            x1, y1, x2, y2 = (int(bm.group(i)) for i in range(1, 5))
            if not (x1 <= x < x2 and y1 <= y < y2):
                continue
            area = max(0, x2 - x1) * max(0, y2 - y1)
            if best_area is not None and area >= best_area:
                continue
            info: dict[str, str] = {
                "bounds": f"[{x1},{y1}][{x2},{y2}]",
            }
            for key in ("resource-id", "text", "content-desc", "class", "package"):
                am = re.search(rf'{key}="([^"]*)"', attrs)
                if am and am.group(1):
                    info[key] = am.group(1)
            best, best_area = info, area
        return best

    def _u2_object_for(self, node: dict[str, str]) -> Any | None:
        rid = node.get("resource-id")
        if rid:
            obj = self._d(resourceId=rid)
            if obj.exists:
                return obj
        text = node.get("text")
        if text:
            obj = self._d(text=text)
            if obj.exists:
                return obj
        desc = node.get("content-desc")
        if desc:
            obj = self._d(description=desc)
            if obj.exists:
                return obj
        return None

    def set_http_proxy(self, host_port: str | None) -> None:
        if host_port:
            self.shell(f"settings put global http_proxy {host_port}")
        else:
            # `:0` clears the proxy on modern Android; delete is a fallback.
            self.shell("settings put global http_proxy :0")
            with contextlib.suppress(Exception):
                self.shell("settings delete global http_proxy")

        actual = self.shell("settings get global http_proxy").strip()
        expected = {host_port} if host_port else {":0", "null"}
        if actual not in expected:
            raise DeviceError("Android did not apply the requested HTTP proxy setting")

    def adb_reverse(self, device_port: int, host_port: int) -> None:
        try:
            subprocess.run(  # noqa: S603
                [
                    "adb",
                    "-s",
                    self.serial,
                    "reverse",
                    f"tcp:{device_port}",
                    f"tcp:{host_port}",
                ],
                check=True,
                capture_output=True,
                timeout=15,
            )
        except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise DeviceError(
                f"adb reverse tcp:{device_port} tcp:{host_port} failed",
                hint="Check `adb` is on PATH and the device is reachable.",
            ) from exc

    def adb_reverse_remove(self, device_port: int) -> None:
        target = f"tcp:{device_port}"
        try:
            proc = subprocess.run(  # noqa: S603
                ["adb", "-s", self.serial, "reverse", "--remove", target],
                capture_output=True, text=True, timeout=15, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DeviceError(f"could not remove reverse mapping {target}") from exc
        # A retry after partial cleanup can legitimately find the listener already gone.
        if proc.returncode and f"listener '{target}' not found" not in proc.stderr:
            raise DeviceError(f"could not remove reverse mapping {target}: {proc.stderr.strip()}")

    def _logcat_dump(self, args: list[str]) -> str:
        if read_budget.current() is not None:
            return self._bounded_command(["logcat", "-d", "-v", "threadtime", *args])
        proc = subprocess.run(  # noqa: S603
            ["adb", "-s", self.serial, "logcat", "-d", "-v", "threadtime", *args],
            check=True,
            capture_output=True,
            text=True,
            # Logcat carries whatever bytes an app logged; it is not a UTF-8 channel. A strict
            # decode let one misbehaving line delete every other line for the reader — a dump
            # was clean at 60s and raised `can't decode byte 0xc0` at 300s, 900s and 1800s,
            # one bad byte further in each time. Filtering happens after the decode, so `--tag`
            # could not narrow past it either. A replacement character in one line beats none.
            errors="replace",
            timeout=60,
        )
        return proc.stdout or ""

    def logcat(
        self, *, since_ms: int | None = None, dump: bool = True, pid: str | None = None
    ) -> str:
        if not dump:
            try:
                subprocess.run(  # noqa: S603
                    ["adb", "-s", self.serial, "logcat", "-c"],
                    check=True,
                    capture_output=True,
                    timeout=15,
                )
            except (
                subprocess.CalledProcessError,
                FileNotFoundError,
                subprocess.TimeoutExpired,
            ) as exc:
                raise DeviceError(
                    "could not clear logcat buffer",
                    hint="Check `adb` is on PATH and the device is reachable.",
                ) from exc
            return ""
        # logcat's own `-T <sec.nsec>` compares against the same clock that stamped the
        # lines, which no amount of host-side parsing can match.
        scope = ["--pid", str(pid)] if pid else []
        native = (
            [] if since_ms is None else ["-T", f"{since_ms // 1000}.{since_ms % 1000:03d}000000"]
        )
        try:
            return self._logcat_dump([*scope, *native])
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError) as exc:
            if not native:
                raise DeviceError(
                    "could not dump logcat",
                    hint="Check `adb` is on PATH and the device is reachable.",
                ) from exc
        try:
            # Only `-T` is dropped on retry. Keeping `--pid` matters: an image that rejects the
            # timestamp filter would otherwise silently widen a one-app window to the whole
            # device buffer, which reads to the caller as "the app logged all of this".
            raw = self._logcat_dump(scope)
        except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise DeviceError(
                "could not dump logcat",
                hint="Check `adb` is on PATH and the device is reachable.",
            ) from exc
        from ..logcat import filter_logcat

        return "\n".join(
            filter_logcat(raw, since_ms=since_ms, tz_offset_minutes=self.utc_offset_minutes() or 0)
        )

    def open_link(self, uri: str, *, package: str | None = None) -> None:
        # `am start -a VIEW -d <uri>` jumps straight to a deeplinked screen (or triggers app
        # actions like setting feature flags). Prefer a package-scoped intent to skip the
        # system "Open with…" chooser.
        asked = f"am start -a android.intent.action.VIEW -d {shlex.quote(uri)}"
        if package:
            said = self._d.shell(f"{asked} -p {shlex.quote(package)}")
        else:
            said = self._call("shell", asked)
        # `am` leaves with 0 also when no app takes the address. Only its words say so.
        if _UNRESOLVED_LINK.search(str(getattr(said, "output", said))):
            raise DeviceError(
                f"{package} does not open this address" if package else "no app opens this address",
                code="link_not_handled",
                hint="Nothing was opened. "
                + ("If another app should open it, add `--no-package-pin` or `--package ID`. " if package else "")
                + "To open an app use `aua app launch-and-analyze PACKAGE`.",
            )

    def query_uri_handlers(self, uri: str) -> list[str]:
        from shlex import quote

        try:
            out = self._d.shell(
                f"cmd package resolve-activity --brief -a android.intent.action.VIEW -d {quote(uri)}"
            )
            text = out if isinstance(out, str) else getattr(out, "output", str(out))
        except Exception:
            return []
        pkgs: list[str] = []
        for line in str(text).splitlines():
            line = line.strip()
            if "/" in line and not line.startswith("priority"):
                pkgs.append(line.split("/", 1)[0])
        return pkgs


# --------------------------------------------------------------------------- factory


def resolve_serial(serial: str | None = None) -> str:
    """Resolve an optional Android serial without constructing an automation runtime."""

    if serial is None:
        devices = list_devices()
        online = [d for d in devices if d.state == "device"]
        if not online:
            raise DeviceError(
                "no device found",
                hint="Start an emulator or attach a device; run `aua devices` to list them.",
            )
        if len(online) > 1:
            listing = ", ".join(d.serial for d in online)
            raise DeviceError(
                f"multiple devices attached ({listing})",
                hint="Pass --serial <id> to choose one.",
            )
        serial = online[0].serial
    else:
        _require_attached(serial)
    return serial


def connect(serial: str | None = None) -> AndroidRuntimeBase:
    """Connect to ``serial`` (or the only/first device). Raises DeviceError clearly."""

    return Uiautomator2Device(resolve_serial(serial))


_MISSING_SERIAL_GRACE_S = 1.0


def _require_attached(serial: str) -> None:
    """Fail immediately when *serial* is not attached at all.

    Without this, a pinned serial goes straight to uiautomator2, which retries its way to
    the same conclusion in about 29 seconds - to report something adb answers in 20 ms. It
    matters because losing a device mid-run is routine, not exotic: an emulator hits its
    idle-stop, a CI job runs `pkill -f qemu-system`, a parallel worker tears down the wrong
    instance. An agent then pays half a minute per call, several calls in a row, before it
    can even see that the device is what broke.

    Only a *completely absent* serial fails fast. One that is attached but not yet ready
    (``offline``, ``unauthorized``, still booting) is handed to uiautomator2 as before, so
    the ordinary start-up race keeps working - a booting emulator appears in adb long before
    it is usable. The single short retry covers the narrow window where a just-launched
    emulator has not yet bound its console port.
    """
    for attempt in (0, 1):
        try:
            attached = {d.serial: d.state for d in list_devices()}
        except DeviceError:
            return  # adb itself is the problem; let the normal path report it
        if serial in attached:
            return
        if attempt == 0:
            time.sleep(_MISSING_SERIAL_GRACE_S)

    listing = ", ".join(f"{s} ({st})" for s, st in sorted(attached.items())) or "none"
    raise DeviceError(
        f"device {serial!r} is not attached (attached: {listing})",
        hint=(
            "The device went away or was never started. If a worker owns it, restart it with "
            "`aua emulator start --avd <name>`; `aua devices` lists what adb can see. A "
            "headless emulator also auto-stops after its --idle-stop window."
        ),
    )


_INVENTORY_IO_TIMEOUT_S = 1.0
_INVENTORY_ENRICHMENT_BUDGET_S = 5.0


def list_devices() -> list[DeviceInfo]:
    """List attached devices via adbutils (a uiautomator2 dependency)."""
    try:
        import adbutils
    except ImportError as exc:  # pragma: no cover
        raise DeviceError(
            "adbutils not available",
            hint="Install with the uiautomator2 dependency, or ensure adb is on PATH.",
        ) from exc
    out: list[DeviceInfo] = []
    try:
        # The global adbutils client has no inventory timeout, and its property helpers use
        # a ten-minute shell timeout. A single booting target then holds the host inventory
        # transaction far beyond an emulator's outer startup deadline. Keep discovery cheap
        # and bound enrichment independently of how many targets share this ADB server.
        client = adbutils.AdbClient(socket_timeout=_INVENTORY_IO_TIMEOUT_S)
        enrichment_deadline = time.monotonic() + _INVENTORY_ENRICHMENT_BUDGET_S
        # ``device_list()`` discards every transport whose state is not exactly ``device``.
        # Preserve offline/unauthorized/booting targets so leasing can distinguish a successful
        # inventory from a target that temporarily vanished; only enrich online targets.
        for transport in client.list(extended=True):
            state = str(transport.state or "unknown")
            tags = transport.tags if isinstance(transport.tags, dict) else {}
            model: str | None = str(tags.get("model") or "") or None
            version: str | None = None
            locale: str | None = None
            remaining = enrichment_deadline - time.monotonic()
            if state == "device" and remaining > 0:
                dev = client.device(serial=transport.serial)
                try:
                    # Passing shell(timeout=...) is insufficient: adbutils.open_shell first
                    # opens a transport with its independent 600s default. Bound that handshake
                    # too, then batch the property snapshot on the same bounded connection.
                    with dev.open_transport(
                        timeout=min(_INVENTORY_IO_TIMEOUT_S, remaining)
                    ) as connection:
                        connection.send_command("shell:getprop")
                        connection.check_okay()
                        raw = connection.read_until_close()
                    properties = dict(re.findall(r"^\[([^\]]+)\]: \[(.*)\]$", str(raw), re.M))
                    model = properties.get("ro.product.model") or model
                    version = properties.get("ro.build.version.release") or None
                    locale = parse_locale(
                        properties.get("persist.sys.locale") or properties.get("ro.product.locale")
                    )
                except Exception:  # pragma: no cover - target changed during enrichment
                    state = "offline"
            out.append(
                DeviceInfo(
                    serial=transport.serial,
                    model=model,
                    android_version=version,
                    locale=locale,
                    state=state,
                )
            )
    except Exception as exc:
        raise DeviceError(
            f"could not list devices: {exc}",
            hint=(
                "Run `aua doctor`. AuA coordinates Android transport recovery; do not switch or "
                "release an existing lease because inventory is currently unknown."
            ),
        ) from exc
    return out
