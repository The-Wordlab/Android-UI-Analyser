"""Find Mac apps and System Settings panes by the names people use for them."""

from __future__ import annotations

import ctypes
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path

from ..errors import UsageError
from .macos_host import MacHost, loose, matches, read_plist

_FOLDERS = (
    "/Applications", "~/Applications", "/System/Applications",
    "/System/Library/CoreServices/Applications", "/System/Cryptexes/App/System/Applications",
)
_FINDER = "/System/Library/CoreServices/Finder.app"
_SETTINGS = "/System/Library/ExtensionKit/Extensions"
_REGULAR = 0  # NSApplicationActivationPolicyRegular: an app with a Dock icon and a menu bar.


@dataclass(frozen=True)
class App:
    name: str
    bundle_id: str
    path: str
    pids: tuple[int, ...] = ()

    @property
    def app_id(self) -> str:
        return self.bundle_id or self.path


def _process_ids() -> list[int]:
    library = ctypes.CDLL("/usr/lib/libproc.dylib")
    count = library.proc_listallpids(None, 0)
    room = (ctypes.c_int * (count + 64))()
    count = library.proc_listallpids(room, ctypes.sizeof(room))
    return list(room[:max(0, count)])


@cache
def _bundle(path: str, _changed: float) -> str:
    return str(read_plist(Path(path) / "Contents" / "Info.plist").get("CFBundleIdentifier") or "")


class Apps:
    def __init__(self, host: MacHost) -> None:
        self._host = host
        self._installed: tuple[float, list[App]] = (0.0, [])

    def running(self) -> list[App]:
        """Apps with a Dock icon, asked process by process because AppKit's own list goes stale."""
        named = self._host.appkit.NSRunningApplication.runningApplicationWithProcessIdentifier_
        found: dict[str, App] = {}
        for pid in _process_ids():
            app = named(pid) if pid > 0 else None
            if app is None or app.activationPolicy() != _REGULAR:
                continue
            url = app.bundleURL()
            item = App(
                str(app.localizedName() or ""), str(app.bundleIdentifier() or ""),
                str(url.path()) if url is not None else "", (pid,),
            )
            known = found.get(item.app_id or str(pid))
            found[item.app_id or str(pid)] = (
                item if known is None else replace(known, pids=(*known.pids, pid))
            )
        return sorted(found.values(), key=lambda app: app.name.casefold())

    def installed(self) -> list[App]:
        when, apps = self._installed
        if apps and time.monotonic() - when < 60:
            return apps
        paths = [_FINDER]
        for folder in _FOLDERS:
            root = os.path.expanduser(folder)
            for parent, names, _ in os.walk(root):
                bundles = [name for name in names if name.endswith(".app")]
                paths += [os.path.join(parent, name) for name in bundles]
                deep = parent.count("/") - root.count("/") >= 2
                names[:] = [] if deep else [name for name in names if name not in bundles]
        apps = [
            App(
                self._host.display_name(path).removesuffix(".app"),
                _bundle(path, os.path.getmtime(path)), path,
            )
            for path in paths if os.path.isdir(path)
        ]
        self._installed = time.monotonic(), apps
        return apps

    def openers(self, url: str) -> list[App]:
        """Apps that open ``url``, the user's default first."""
        workspace, link = self._host.appkit.NSWorkspace.sharedWorkspace(), self._host.appkit.NSURL
        address = link.URLWithString_(url)
        urls = [workspace.URLForApplicationToOpenURL_(address)]
        urls += list(workspace.URLsForApplicationsToOpenURL_(address) or ())
        paths = dict.fromkeys(str(found.path()) for found in urls if found is not None)
        return [
            App(
                self._host.display_name(path).removesuffix(".app"),
                _bundle(path, os.path.getmtime(path)), path,
            )
            for path in paths if os.path.isdir(path)
        ]

    def search(self, query: str) -> list[App]:
        """Running and installed apps that ``query`` names, the likeliest first."""
        running = self.running()
        known = {app.app_id for app in running}
        ranked = []
        for app in [*running, *(app for app in self.installed() if app.app_id not in known)]:
            if loose(query) == app.bundle_id.casefold() or query == app.path:
                score = 9
            else:
                score = matches(query, [app.name, Path(app.path).stem, app.bundle_id.rsplit(".", 1)[-1]])
            if score:
                ranked.append((-score, not app.pids, len(app.name), app.name, app))
        return [entry[-1] for entry in sorted(ranked, key=lambda entry: entry[:-1])]

    def find(self, query: str) -> App:
        found = self.search(query)
        if not found:
            raise UsageError(
                f"no app on this Mac matches {query!r}", code="macos_app_missing",
                hint="List running apps with `aua --platform macos app list`.",
            )
        return found[0]


@cache
def _panes() -> dict[str, str]:
    """System Settings panes: loose English name to link."""
    panes: dict[str, str] = {}
    for bundle in sorted(Path(_SETTINGS).glob("*.appex")):
        info = read_plist(bundle / "Contents" / "Info.plist")
        kind = info.get("EXAppExtensionAttributes") or {}
        if kind.get("EXExtensionPointIdentifier") != "com.apple.Settings.extension.ui":
            continue
        identifier = str(info.get("CFBundleIdentifier") or "")
        names = {str(info.get(key) or "") for key in ("CFBundleDisplayName", "CFBundleName")}
        english = read_plist(bundle / "Contents/Resources/InfoPlist.loctable").get("en") or {}
        names |= {str(english.get(key) or "") for key in ("CFBundleDisplayName", "CFBundleName")}
        plain = identifier.removeprefix("com.apple.").split(".")[0]
        names.add(plain.replace("-Settings", "").replace("-settings", "").replace("-", " "))
        for name in names:
            if name:
                panes.setdefault(loose(name), f"x-apple.systempreferences:{identifier}")
    return panes


def settings_pane(name: str) -> tuple[str, str]:
    """``(name, link)`` of one System Settings pane. AuA only ever opens it."""
    panes = _panes()
    scored = sorted((-matches(name, [title]), len(title), title) for title in panes)
    best = [entry for entry in scored if entry[0]]
    links = {panes[title] for score, _, title in best if score == best[0][0]}
    if not best or len(links) != 1:
        raise UsageError(
            f"{'several' if best else 'no'} System Settings panes match {name!r}",
            code="macos_pane_missing",
            hint="For example: " + ", ".join(sorted(title for _, _, title in best[:8]) or list(panes)[:8]),
        )
    return best[0][2], panes[best[0][2]]


def describe(apps: Iterable[App]) -> str:
    return ", ".join(app.name for app in apps)


__all__ = ["App", "Apps", "describe", "settings_pane"]
