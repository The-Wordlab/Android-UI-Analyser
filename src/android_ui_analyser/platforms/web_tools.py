"""Playwright-owned browser transport for the built-in web platform."""

from __future__ import annotations

import json
import sys
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import ExitStack, suppress
from contextvars import copy_context
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Protocol, TypeVar
from urllib.parse import urlsplit, urlunsplit

from .. import read_budget
from ..errors import (
    AuaError,
    ConfigError,
    DeviceError,
    InterruptedInputError,
    JobCancelledError,
    ScreenNotDrawnError,
    TargetClosedError,
    UsageError,
)
from ..schema import Element
from .base import NavigationCheckpoint
from .drag_path import drag_path
from .web_bounded_reads import read as _read
from .web_bounded_reads import require_cancellable_driver
from .web_storage import load_state, open_with_session, save_state
from .web_tap import (
    BUTTON_SURFACES,
    PICK_TARGET,
    POINTER_HIT_TEST,
    TapBinding,
    binding_for,
    refused,
)
from .web_tree import _bounds as _snapshot_bounds


@dataclass(frozen=True)
class WebLaunchOptions:
    browser: str = "chromium"
    headless: bool = True
    channel: str | None = None
    executable_path: str | None = None
    extension_paths: tuple[str, ...] = ()
    viewport_width: int = 1280
    viewport_height: int = 800
    navigation_timeout_ms: int = 30_000
    action_timeout_ms: int = 5_000
    click_timeout_ms: int = 1_800
    storage_state: str | None = None
    ignore_https_errors: bool = False
    bypass_csp: bool = False
    service_workers: str = "allow"
    proxy_server: str | None = None
    proxy_bypass: str | None = None
    proxy_username: str | None = None
    proxy_password: str | None = None


def _window_args(options: WebLaunchOptions) -> list[str]:
    # Contexts render at device_scale_factor 1. On a HiDPI screen a visible Chromium window
    # otherwise redraws at a quarter of its size on every screenshot, so it flickers.
    if options.headless or options.browser != "chromium":
        return []
    return ["--force-device-scale-factor=1"]


class WebConnection(Protocol):
    @property
    def url(self) -> str: ...

    def viewport_size(self) -> tuple[int, int]: ...

    def snapshot(self) -> str: ...

    def screenshot_png(self) -> bytes: ...

    def click_element(self, element: Element, x: int, y: int) -> tuple[int, int]: ...

    def click(self, x: int, y: int) -> None: ...

    def long_click(self, x: int, y: int, duration_ms: int) -> None: ...

    def drag(
        self, x1: int, y1: int, x2: int, y2: int, duration_ms: int, hold_ms: int
    ) -> None: ...

    def type_text(self, text: str) -> None: ...

    def clear_text(self) -> None: ...

    def press(self, key: str) -> None: ...

    def go_back(self) -> None: ...

    def reload(self) -> None: ...

    def scroll(self, x: int, y: int, delta_x: int, delta_y: int) -> None: ...

    def goto(self, url: str) -> None: ...

    def wait_idle(self, timeout_ms: int) -> None: ...

    def storage(self, *, include_values: bool = False) -> dict[str, Any]: ...

    def storage_export(self, path: str) -> dict[str, Any]: ...

    def storage_import(self, path: str) -> dict[str, Any]: ...

    def storage_clear(self, kinds: Sequence[str]) -> dict[str, Any]: ...

    def cache_clear(self) -> dict[str, Any]: ...

    def reset(self) -> dict[str, Any]: ...

    def network_status(self) -> dict[str, Any]: ...

    def set_offline(self, offline: bool) -> dict[str, Any]: ...

    def set_throttle(
        self, *, latency_ms: int, download_kbps: int, upload_kbps: int
    ) -> dict[str, Any]: ...

    def set_cors(
        self,
        *,
        origin: str,
        hosts: Sequence[str],
        methods: Sequence[str],
        headers: Sequence[str],
        credentials: bool,
    ) -> dict[str, Any]: ...

    def clear_cors(self) -> dict[str, Any]: ...

    def set_proxy(
        self,
        server: str,
        *,
        bypass: str | None,
        username: str | None,
        password: str | None,
    ) -> dict[str, Any]: ...

    def clear_proxy(self) -> dict[str, Any]: ...

    def har_start(self, path: str) -> dict[str, Any]: ...

    def har_stop(self) -> dict[str, Any]: ...

    def har_replay(self, path: str, *, url: str | None, not_found: str) -> dict[str, Any]: ...

    def har_clear(self) -> dict[str, Any]: ...

    def mock_add(
        self,
        url: str,
        *,
        status: int,
        body: str,
        headers: Mapping[str, str] | None,
        abort: bool,
    ) -> dict[str, Any]: ...

    def mock_clear(self, rule_id: str | None = None) -> dict[str, Any]: ...

    def diagnostics(
        self, *, limit: int, kinds: Sequence[str], since_ms: int | None
    ) -> dict[str, Any]: ...

    def diagnostics_clear(self) -> dict[str, Any]: ...

    def mark_diagnostics(self, name: str, *, clear: bool = False) -> dict[str, Any]: ...

    def pages(self) -> dict[str, Any]: ...

    def page_select(self, page_id: str) -> dict[str, Any]: ...

    def page_close(self, page_id: str) -> dict[str, Any]: ...

    def trace_start(self) -> dict[str, Any]: ...

    def trace_stop(self, path: str) -> dict[str, Any]: ...

    def session_begin(self, session_id: str) -> dict[str, Any]: ...

    def session_finish(self, session_id: str) -> dict[str, Any]: ...

    def close(self) -> None: ...


class WebLauncher(Protocol):
    def launch(self, url: str, options: WebLaunchOptions) -> WebConnection: ...


# Both frame owners and snapshot nodes must use the same clipping rules. Coordinates
# here are CSS pixels in the element's own document, including inside shadow trees.
_DOM_GEOMETRY_SCRIPT = r"""
  const parentOf = element => element.assignedSlot || element.parentElement || element.getRootNode()?.host;
  let focused = document.activeElement;
  while (focused?.shadowRoot?.activeElement) focused = focused.shadowRoot.activeElement;
  // Focus picks the front dialog when several are open. A modeless dialog
  // and a stale aria-modal marker elsewhere must not hide the rest of the UI.
  const modal = (() => {
    for (let node = focused; node; node = parentOf(node)) {
      if (node.matches('dialog:modal') || (node.getAttribute('aria-modal') === 'true' &&
          node.matches('[role="dialog"], [role="alertdialog"]'))) return node;
    }
    return document.querySelector('dialog:modal');
  })();
  const inSurface = element => {
    if (!modal || modal.contains(element)) return true;
    for (let node = element; node; node = parentOf(node)) {
      if (node === modal) return true;
    }
    return false;
  };
  const viewport = visibleViewport || {left: 0, top: 0, right: innerWidth, bottom: innerHeight};
  const styles = new Map(), clips = new Map();
  const styleOf = el => {
    if (!styles.has(el)) styles.set(el, getComputedStyle(el));
    return styles.get(el);
  };
  const intersect = (a, b) => ({
    left: Math.max(a.left, b.left), top: Math.max(a.top, b.top),
    right: Math.min(a.right, b.right), bottom: Math.min(a.bottom, b.bottom)
  });
  const hasArea = rect => rect.right > rect.left && rect.bottom > rect.top;
  const childClip = el => {
    if (clips.has(el)) return clips.get(el);
    const style = styleOf(el);
    let clip = null;
    // The root scrollport is the viewport. The body's overflow propagates there
    // too when both root overflow axes are visible.
    const rootStyle = styleOf(document.documentElement);
    const viewportScroller = el === document.documentElement ||
      (el === document.body && rootStyle.overflowX === 'visible' && rootStyle.overflowY === 'visible');
    if (!viewportScroller && style.display !== 'contents' && style.display !== 'inline' &&
        (style.overflowX !== 'visible' || style.overflowY !== 'visible')) {
      const box = el.getBoundingClientRect();
      const sx = el.offsetWidth ? box.width / el.offsetWidth : 1;
      const sy = el.offsetHeight ? box.height / el.offsetHeight : 1;
      const left = box.left + el.clientLeft * sx, top = box.top + el.clientTop * sy;
      clip = {
        left: style.overflowX === 'visible' ? -Infinity : left,
        right: style.overflowX === 'visible' ? Infinity : left + el.clientWidth * sx,
        top: style.overflowY === 'visible' ? -Infinity : top,
        bottom: style.overflowY === 'visible' ? Infinity : top + el.clientHeight * sy
      };
    }
    clips.set(el, clip);
    return clip;
  };
  const visibleRect = (element, rect = element.getBoundingClientRect()) => {
    let area = intersect(rect, viewport);
    if (!hasArea(area) || ['hidden', 'collapse'].includes(styleOf(element).visibility)) return null;
    let containingBlock = null;
    for (let node = element; node; node = parentOf(node)) {
      const style = styleOf(node);
      if (node.getAttribute('aria-hidden') === 'true' || style.display === 'none' ||
          Number(style.opacity) === 0 || (node !== element && style.contentVisibility === 'hidden')) return null;
      if (node === containingBlock) containingBlock = null;
      if (node !== element && !containingBlock) {
        const clip = childClip(node);
        if (clip) area = intersect(area, clip);
        if (!hasArea(area)) return null;
      }
      // An absolutely/fixed-positioned box escapes overflow between itself and its containing block.
      if (!containingBlock && (style.position === 'absolute' || style.position === 'fixed')) {
        containingBlock = node.offsetParent || document.documentElement;
      }
    }
    return area;
  };
"""

# The child document's origin is the iframe's content edge (inside its border and
# padding). Return its visible viewport in child CSS pixels, ready for the next frame.
_FRAME_GEOMETRY_SCRIPT = "(element, visibleViewport) => {" + _DOM_GEOMETRY_SCRIPT + r"""
  if (!inSurface(element)) return null;
  const visible = visibleRect(element);
  if (!visible || !element.offsetWidth || !element.offsetHeight) return null;
  const box = element.getBoundingClientRect(), style = styleOf(element);
  const sx = box.width / element.offsetWidth, sy = box.height / element.offsetHeight;
  const left = box.left + (element.clientLeft + parseFloat(style.paddingLeft)) * sx;
  const top = box.top + (element.clientTop + parseFloat(style.paddingTop)) * sy;
  const width = element.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  const height = element.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
  const clip = intersect({left: 0, top: 0, right: width, bottom: height}, {
    left: (visible.left - left) / sx, top: (visible.top - top) / sy,
    right: (visible.right - left) / sx, bottom: (visible.bottom - top) / sy
  });
  return hasArea(clip) ? {left, top, sx, sy, clip} : null;
}
"""

# Wake on semantic mutations. No page data leaves the observer. The engine
# always takes a fresh tree, including nested frames and open shadow roots.
_WAIT_FOR_TREE_ACTIVITY = r"""
({ms, quiet, shell}) => new Promise(resolve => {
  let idle;
  const observer = new MutationObserver(changed);
  const resources = quiet && typeof PerformanceObserver !== 'undefined' &&
    new PerformanceObserver(list => {
      if (list.getEntries().some(e => ['fetch','xmlhttprequest'].includes(e.initiatorType)))
        changed();
    });
  const timeout = setTimeout(finish, ms);
  function changed() {
    if (!quiet) return finish();
    clearTimeout(idle);
    idle = setTimeout(finish, quiet);
  }
  function finish() {
    observer.disconnect();
    if (resources) resources.disconnect();
    clearTimeout(timeout);
    clearTimeout(idle);
    resolve(true);
  }
  observer.observe(document, {
    subtree: true, childList: true, characterData: true,
    attributeFilter: ['aria-busy', 'aria-hidden', 'aria-expanded', 'aria-checked',
      'aria-label', 'aria-selected', 'aria-disabled', 'open', 'hidden', 'disabled']
  });
  if (resources) resources.observe({entryTypes: ['resource']});
  if (quiet && !shell) changed();
})
"""

def _opening_shell(nodes: list[dict[str, Any]]) -> bool:
    """A small custom-element shell can arrive long before the first controls."""
    return (
        len(nodes) <= 10
        and not any(node.get("clickable") or node.get("tag") in {"input", "select", "textarea"}
                    for node in nodes)
        and sum(bool(node.get("text")) for node in nodes) <= 2
        and any(node.get("busy") or "-" in str(node.get("tag", "")) for node in nodes)
    )


_NAVIGATION_STATE = r"""
() => {
  const nav = window.navigation, current = nav?.currentEntry;
  const previous = current && nav.entries()[current.index - 1];
  const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
  return {
    depth: current?.index ?? history.length, entry: current?.key || '',
    previous: previous?.key || '',
    modal: [...document.querySelectorAll('dialog[open],[aria-modal=true]')].some(visible),
    editing: [...document.querySelectorAll('textarea,input,select,[contenteditable=true]')]
      .some(el => visible(el) && (el.isContentEditable ||
        (el.tagName === 'SELECT' ? false : el.type === 'password' ||
         el.value !== el.defaultValue || el.checked !== el.defaultChecked)))
  };
}
"""

_DOM_SNAPSHOT_SCRIPT = "(visibleViewport = null, select = null) => {" + _DOM_GEOMETRY_SCRIPT + r"""
  const skipped = new Set(['HEAD', 'META', 'LINK', 'SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE']);
  const interactiveTags = new Set(['A', 'BUTTON', 'INPUT', 'SELECT', 'TEXTAREA', 'SUMMARY']);
  const interactiveRoles = new Set([
    'button', 'checkbox', 'combobox', 'link', 'menuitem', 'menuitemcheckbox',
    'menuitemradio', 'option', 'radio',
    'searchbox', 'slider', 'spinbutton', 'switch', 'tab', 'textbox'
  ]);
  const compact = value => String(value || '').replace(/\s+/g, ' ').trim().slice(0, 500);
  const referencedText = (element, attribute) => {
    const root = element.getRootNode();
    return compact((element.getAttribute(attribute) || '').split(/\s+/).filter(Boolean)
      .map(id => root.getElementById?.(id) || document.getElementById(id))
      .filter(Boolean).map(node => node.innerText || node.textContent).join(' '));
  };
  const range = document.createRange(), visibleTextNodes = new Map();
  const textIsVisible = node => {
    if (!visibleTextNodes.has(node)) {
      range.selectNodeContents(node);
      const parent = node.parentElement;
      const clip = parent && childClip(parent);
      visibleTextNodes.set(node, parent && Array.from(range.getClientRects()).some(rect => {
        const area = visibleRect(parent, rect);
        return area && (!clip || hasArea(intersect(area, clip)));
      }));
    }
    return visibleTextNodes.get(node);
  };
  const renderedControlText = element => {
    const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
    const visible = [];
    let omitted = false;
    while (walker.nextNode()) {
      if (!walker.currentNode.textContent.trim()) continue;
      if (textIsVisible(walker.currentNode)) visible.push(walker.currentNode.textContent);
      else omitted = true;
    }
    // Preserve native whitespace and punctuation whenever all the label is visible.
    return compact(omitted ? visible.join(' ') : element.innerText || visible.join(' '));
  };
  const all = [];
  const walk = root => {
    for (const child of root.children || []) {
      all.push(child);
      if (child.shadowRoot) walk(child.shadowRoot);
      walk(child);
    }
  };
  walk(document.documentElement);

  const defaultTarget = document.querySelector('base[target]')?.target;
  const navigationBlocked = element => {
    const control = element.closest('button,input,[aria-pressed],label[for],[download]');
    if (control && ((control.form && ['submit','reset','image'].includes(control.type)) ||
        control.hasAttribute('aria-pressed') || control.hasAttribute('download') ||
        (control.tagName === 'LABEL' && control.control))) return true;
    const link = element.closest('a[href],area[href]');
    if (!link) return false;
    const target = link.getAttribute('target') || defaultTarget || '_self';
    if (target.toLowerCase() !== '_self' || link.hasAttribute('download') ||
        link.hasAttribute('ping') || link.origin !== location.origin ||
        !['http:', 'https:'].includes(link.protocol) || link.username || link.password) return true;
    // Keep destinations private. Send only the refusal bit to the action binder.
    try {
      const path = decodeURIComponent(link.pathname + link.search + link.hash);
      return /(?:^|[^a-z0-9])(?:log[-_ ]?out|sign[-_ ]?out|delete|remove|revoke|unsubscribe|confirm|checkout|pay|purchase|reset|submit|send|publish|accept|approve|download)(?:$|[^a-z0-9])/i.test(path);
    } catch { return true }
  };
  const rawCandidates = [];
  for (const element of all) {
    if (skipped.has(element.tagName) || !inSurface(element)) continue;
    const box = element.getBoundingClientRect();
    const rect = visibleRect(element, box);
    if (!rect) continue;
    const style = styleOf(element);

    const tag = element.tagName.toLowerCase();
    const role = compact(element.getAttribute('role')).toLowerCase();
    const inputType = tag === 'input' ? compact(element.getAttribute('type') || 'text').toLowerCase() : '';
    const labels = element.labels ? Array.from(element.labels).map(label => compact(label.innerText)).filter(Boolean) : [];
    const accessibleName = compact(element.getAttribute('aria-label') ||
      referencedText(element, 'aria-labelledby') || labels.join(' ') ||
      element.getAttribute('alt') || element.getAttribute('title') || '');
    const describedBy = referencedText(element, 'aria-describedby');
    const ownText = compact(Array.from(element.childNodes)
      .filter(node => node.nodeType === Node.TEXT_NODE && node.textContent.trim() && textIsVisible(node))
      .map(node => node.textContent).join(' '));
    const nativeChoice = inputType === 'checkbox' || inputType === 'radio';
    let text = ownText;
    if (nativeChoice) {
      // The form submission value (often "on") is neither visible text nor a state.
      text = '';
    } else if (tag === 'input') {
      text = inputType === 'file' ? '' : inputType === 'password' ? compact(element.getAttribute('placeholder')) :
        compact(element.value || element.getAttribute('placeholder'));
    } else if (tag === 'textarea') {
      text = compact(element.value || element.getAttribute('placeholder'));
    } else if (tag === 'select') {
      text = compact(element.selectedOptions?.[0]?.textContent || '');
    } else if (interactiveTags.has(element.tagName) || interactiveRoles.has(role)) {
      text = renderedControlText(element);
    }
    const resourceId = compact(element.getAttribute('data-testid') ||
      element.getAttribute('data-test-id') || element.getAttribute('data-test') || element.id || '');
    const overflowY = style.overflowY;
    const overflowX = style.overflowX;
    const scrollsY = (overflowY === 'auto' || overflowY === 'scroll') && element.scrollHeight > element.clientHeight;
    const scrollsX = (overflowX === 'auto' || overflowX === 'scroll') && element.scrollWidth > element.clientWidth;
    const scrollable = scrollsY || scrollsX;
    // `cursor` is inherited: only the element the pointer starts on is the control, not the
    // icon and label inside it that show the same cursor.
    const parent = parentOf(element);
    const ownPointer = style.cursor === 'pointer' &&
      !(parent && getComputedStyle(parent).cursor === 'pointer');
    // A native dialog can be focusable by default. A focusable modal
    // surface is not an extra choice beside the controls it contains.
    const dialog = tag === 'dialog' || role === 'dialog' || role === 'alertdialog';
    const clickable = !dialog && (interactiveTags.has(element.tagName) || interactiveRoles.has(role) ||
      typeof element.onclick === 'function' || element.tabIndex >= 0 || ownPointer);
    const busy = element.getAttribute('aria-busy') === 'true';
    if (element !== modal && !clickable && !scrollable && !busy && !text &&
        !accessibleName && !describedBy && !resourceId) continue;
    const checkable = nativeChoice || role === 'checkbox' || role === 'radio' ||
      role === 'switch' || role === 'menuitemcheckbox' || role === 'menuitemradio';
    const ariaChecked = element.getAttribute('aria-checked')?.toLowerCase();
    const mixed = nativeChoice ? (inputType === 'checkbox' && element.indeterminate) :
      ((role === 'checkbox' || role === 'menuitemcheckbox') && ariaChecked === 'mixed');
    const checked = !checkable || mixed ? null : nativeChoice ? element.checked :
      ariaChecked === 'true' ? true : ariaChecked === 'false' ? false : null;
    const ariaSelected = element.getAttribute('aria-selected');
    const selected = tag === 'option' || ariaSelected !== null ?
      (typeof element.selected === 'boolean' ? element.selected : ariaSelected === 'true') : null;
    const blockedNavigation = clickable && navigationBlocked(element);
    rawCandidates.push({
      ...(blockedNavigation ? {navigation_blocked: true} : {}),
      element, tag, role, input_type: inputType || null, text: text || null,
      description: compact([
        accessibleName !== text ? accessibleName : '', describedBy,
      ].filter(Boolean).join(' — ')) || null,
      resource_id: resourceId || null,
      bounds: [rect.left, rect.top, rect.right, rect.bottom], clickable,
      ...(busy ? {busy: true} : {}),
      ...(rect.right - rect.left < box.width - 1 || rect.bottom - rect.top < box.height - 1
        ? {clipped: true} : {}),
      enabled: !element.disabled && element.getAttribute('aria-disabled') !== 'true',
      focused: focused === element, checkable: checkable ? true : null,
      ...(mixed ? {indeterminate: true} : {}),
      checked, selected, scrollable: scrollable ? true : null,
      scroll_axis: scrollsX === scrollsY ? null : (scrollsX ? 'x' : 'y'),
      ...(scrollable ? {scroll_offset: [
        Math.round(element.scrollLeft), Math.round(element.scrollTop),
        (element.scrollWidth - element.clientWidth) * (style.direction === 'rtl' ? -1 : 1),
        (element.scrollHeight - element.clientHeight) * (style.flexDirection === 'column-reverse' ? -1 : 1)
      ]} : {}),
      password: tag === 'input' ? inputType === 'password' : null,
    });
  }
  const candidates = (""" + BUTTON_SURFACES + r""")(rawCandidates, parentOf);
  if (select) return select(candidates);
  const pick = (""" + POINTER_HIT_TEST + r""")(candidates);
  const indexes = new Map(candidates.map((candidate, index) => [candidate.element, index]));
  const nodes = candidates.map(candidate => {
    let parent = parentOf(candidate.element);
    while (parent && !indexes.has(parent)) parent = parentOf(parent);
    const {element, ...node} = candidate;
    if (node.clickable && !pick(candidate)) {
      node.clickable = false;
      node.pointer_blocked = true;
    }
    node.parent = parent ? indexes.get(parent) : null;
    return node;
  });
  const page = document.scrollingElement;
  return {
    ...(page && window === top ? {page_offset: [
      Math.round(page.scrollLeft), Math.round(page.scrollTop),
      page.scrollWidth - page.clientWidth, page.scrollHeight - page.clientHeight,
    ]} : {}),
    format: 'aua-web-dom/1', url: location.href, title: document.title,
    viewport: {width: innerWidth, height: innerHeight}, nodes, modal: Boolean(modal),
  };
}
"""

@dataclass(frozen=True)
class _FrameViewport:
    """Map this frame's CSS pixels into the top page and retain its local visible area."""

    x: float = 0
    y: float = 0
    sx: float = 1
    sy: float = 1
    clip: dict[str, float] | None = None

    def project(self, bounds: list[float]) -> list[float]:
        left, top, right, bottom = bounds
        return [left * self.sx + self.x, top * self.sy + self.y,
                right * self.sx + self.x, bottom * self.sy + self.y]

    def child(self, geometry: dict[str, Any]) -> _FrameViewport:
        return _FrameViewport(
            self.x + geometry["left"] * self.sx, self.y + geometry["top"] * self.sy,
            self.sx * geometry["sx"], self.sy * geometry["sy"], geometry["clip"],
        )


_STORAGE_DETAILS_SCRIPT = r"""
async () => {
  const local = Object.fromEntries(Array.from({length: localStorage.length}, (_, index) => {
    const key = localStorage.key(index); return [key, localStorage.getItem(key)];
  }));
  const session = Object.fromEntries(Array.from({length: sessionStorage.length}, (_, index) => {
    const key = sessionStorage.key(index); return [key, sessionStorage.getItem(key)];
  }));
  const databases = indexedDB.databases ? (await indexedDB.databases()).map(db => db.name).filter(Boolean) : [];
  const cacheNames = self.caches ? await caches.keys() : [];
  const registrations = navigator.serviceWorker ? await navigator.serviceWorker.getRegistrations() : [];
  return {
    origin: location.origin,
    local_storage: local,
    session_storage: session,
    indexed_db: databases,
    cache_storage: cacheNames,
    service_workers: registrations.map(item => item.scope),
  };
}
"""

_CLEAR_STORAGE_SCRIPT = r"""
async kinds => {
  const done = [];
  if (kinds.includes('local')) { localStorage.clear(); done.push('local'); }
  if (kinds.includes('session')) { sessionStorage.clear(); done.push('session'); }
  if (kinds.includes('indexeddb') && indexedDB.databases) {
    for (const db of await indexedDB.databases()) {
      if (db.name) await new Promise(resolve => {
        const request = indexedDB.deleteDatabase(db.name);
        request.onsuccess = request.onerror = request.onblocked = () => resolve();
      });
    }
    done.push('indexeddb');
  }
  if (kinds.includes('cache') && self.caches) {
    for (const name of await caches.keys()) await caches.delete(name);
    done.push('cache');
  }
  if (kinds.includes('service-workers') && navigator.serviceWorker) {
    for (const registration of await navigator.serviceWorker.getRegistrations()) {
      await registration.unregister();
    }
    done.push('service-workers');
  }
  return done;
}
"""


_T = TypeVar("_T")
_SLIDER_STEPS = 200
# A browser empties or rounds a value that does not fit. So it is tried on a copy first.
_WOULD_TAKE = r"""(element, value) => {
  const copy = element.cloneNode();
  copy.value = value;
  const same = element.type === 'range' ? Number(copy.value) === Number(value)
    : copy.value.toLowerCase() === value.toLowerCase();
  return same && copy.checkValidity();
}"""
_PICKERS = {
    "date": "2027-03-04", "time": "09:30", "datetime-local": "2027-03-04T09:30", "month": "2027-03",
    "week": "2027-W09", "color": "#1a2b3c",
}


class UnconfirmedClick(InterruptedInputError):
    """No safe inference about delivery after losing the driver's response."""

    code = "web_click_unconfirmed"
    retry_safe = False


class PlaywrightConnection:
    """One Playwright context plus browser-lab state, owned by a single worker thread."""

    def __init__(
        self,
        executor: ThreadPoolExecutor,
        playwright: Any,
        browser: Any,
        browser_type: Any,
        options: WebLaunchOptions,
        home_url: str,
    ) -> None:
        self._executor = executor
        self._playwright = playwright
        self._browser = browser
        self._browser_type = browser_type
        self._options = options
        self._tap_bindings: list[TapBinding] = []
        self._modal_visible = False
        self._opening = True
        self._home_url = home_url
        self._context: Any = None
        self._page: Any = None
        self._closed = False
        self._page_ids: dict[int, str] = {}
        self._next_page_id = 1
        self._events: deque[dict[str, Any]] = deque(maxlen=2000)
        self._last_evicted_event_ms: int | None = None
        self._marks: dict[str, int] = {}
        self._cors_rules: list[dict[str, Any]] = []
        self._mock_rules: list[dict[str, Any]] = []
        self._offline = False
        self._throttle = {"latency_ms": 0, "download_kbps": 0, "upload_kbps": 0}
        self._proxy: dict[str, str] | None = self._configured_proxy(options)
        self._har_record_path: str | None = None
        self._har_replay: dict[str, str | None] | None = None
        self._trace_active = False
        self._session_baselines: dict[str, dict[str, Any]] = {}
        self._route_handler = lambda route, request: self._dispatch_route(route, request)

    @staticmethod
    def _configured_proxy(options: WebLaunchOptions) -> dict[str, str] | None:
        if not options.proxy_server:
            return None
        out = {"server": options.proxy_server}
        for key, value in (
            ("bypass", options.proxy_bypass),
            ("username", options.proxy_username),
            ("password", options.proxy_password),
        ):
            if value:
                out[key] = value
        return out

    def initialize(self) -> None:
        self._call(self._open_initial_context)

    def _closed_page_error(self, message: str) -> DeviceError:
        return TargetClosedError(
            message, code="web_target_closed",
            hint="Check the last action before reconnecting. Do not replay it automatically.",
        )

    def _call(self, operation: Callable[[], _T]) -> _T:
        if self._closed:
            raise TargetClosedError("the web target is closed", code="web_target_closed")

        def run() -> _T:
            budget = read_budget.current()
            if budget is not None:
                budget.check()
            self._ensure_active_page()
            page = self._page
            try:
                result = operation()
            except (AuaError, read_budget.ReadDeadlineExceeded):
                raise
            except Exception:
                # The sync driver can deliver a pending close during the first protocol call.
                if page is not None and self._page_retired(page):
                    raise self._closed_page_error(
                        "the browser page closed during the operation"
                    ) from None
                raise
            if budget is not None:
                budget.check()
            return result

        try:
            # ContextVars do not cross ThreadPoolExecutor boundaries automatically.
            budget = read_budget.current()
            timeout = budget.remaining() if budget is not None else None
            future = self._executor.submit(copy_context().run, run)
            try:
                return future.result(timeout=timeout)
            except FutureTimeoutError:
                if future.cancel():
                    raise read_budget.ReadDeadlineExceeded("queued UI-read deadline reached") from None
                # An executing read drains its protocol cancellation on the owner thread.
                # Join it rather than abandoning in-flight work after a caller timeout.
                return future.result()
        except (AuaError, read_budget.ReadDeadlineExceeded):
            raise
        except Exception as exc:
            raise DeviceError(
                f"browser operation failed: {exc}",
                code="web_operation_failed",
            ) from None

    def _page_retired(self, page: Any) -> bool:
        return bool(page.is_closed())

    def _read_page(self, operation: Callable[[], _T]) -> _T:
        """A passive observation that can be restarted with fresh page handles."""
        return self._call(operation)

    def _read_screenshot(self, capture: Callable[[], bytes]) -> bytes:
        """Only a live browser connection can supply pixels."""
        return self._read_page(capture)

    def _send_input(self, operation: Callable[[], _T]) -> _T:
        """Dispatch a gesture once, even if the driver loses its reply."""
        return self._call(operation)

    def _ensure_active_page(self) -> None:
        """Recover after a page closes itself, on the Playwright owner thread."""
        if self._context is None:
            return
        if self._page is not None and not self._page.is_closed():
            return
        pages = [page for page in self._context.pages if not page.is_closed()]
        if pages:
            self._page = pages[-1]
        else:
            if read_budget.current() is not None:
                raise TargetClosedError("no live browser page for a passive read", code="web_page_closed")
            self._page = self._context.new_page()
            self._page.goto(self._home_url, wait_until="domcontentloaded")

    def _on_page_closed(self, page: Any, opener: Any) -> None:
        if self._page is not page:
            return
        # Do not create pages or navigate inside a close callback: the whole context
        # may be shutting down. The next operation handles an empty context lazily.
        pages = [item for item in self._context.pages if item is not page and not item.is_closed()]
        self._page = opener if opener in pages else (pages[-1] if pages else None)

    def _open_initial_context(self) -> None:
        if not self._options.storage_state:
            self._replace_context(target_url=self._home_url)
            return
        source = Path(self._options.storage_state).expanduser()
        if not source.is_file():
            raise ConfigError(f"web storage_state does not exist: {source}")
        state, session, target = load_state(source, self._home_url, startup=True)
        self._replace_context(storage_state=state, session_storage=session, target_url=target)

    def _require_ephemeral_context(self, operation: str) -> None:
        if self._options.extension_paths:
            raise ConfigError(
                f"{operation} is unavailable with web extension_paths",
                hint=(
                    "This operation recreates the context and cannot preserve chrome.storage. "
                    "Use browser reset to explicitly discard extension state, or configure "
                    "startup storage/proxy before starting the extension session."
                ),
            )

    def _context_kwargs(self, storage_state: Any = None) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "viewport": {
                "width": self._options.viewport_width,
                "height": self._options.viewport_height,
            },
            "device_scale_factor": 1,
            "ignore_https_errors": self._options.ignore_https_errors,
            "bypass_csp": self._options.bypass_csp,
            "service_workers": self._options.service_workers,
        }
        if storage_state is not None:
            kwargs["storage_state"] = storage_state
        if self._proxy:
            kwargs["proxy"] = dict(self._proxy)
        if self._har_record_path:
            kwargs.update(
                record_har_path=self._har_record_path,
                record_har_mode="full",
                record_har_content="embed",
            )
        return kwargs

    def _storage_state(self) -> dict[str, Any]:
        try:
            return dict(
                self._context.storage_state(
                    indexed_db=True,
                    # Playwright's ephemeral WebKit contexts cannot access OPFS. Asking
                    # to serialize it fails even on an ordinary page with no stored files.
                    opfs=self._options.browser != "webkit",
                    credentials=False,
                )
            )
        except TypeError:
            try:
                return dict(self._context.storage_state(indexed_db=True))
            except TypeError:
                return dict(self._context.storage_state())

    def _session_storage(self) -> dict[str, str]:
        try:
            values = self._page.evaluate(
                "() => Object.fromEntries(Array.from({length: sessionStorage.length}, "
                "(_, i) => { const key = sessionStorage.key(i); "
                "return [key, sessionStorage.getItem(key)]; }))"
            )
            return {str(key): str(value) for key, value in dict(values or {}).items()}
        except Exception:
            return {}

    def _replace_context(
        self,
        *,
        storage_state: Any = None,
        session_storage: Mapping[str, str] | None = None,
        target_url: str | None = None,
    ) -> None:
        if self._trace_active and self._context is not None:
            self._context.tracing.stop()
            self._trace_active = False
            self._add_event("trace", "warning", "trace discarded because the context reset")
        old = self._context
        if old is not None:
            old.close()
        self._page_ids.clear()
        self._tap_bindings.clear()
        self._context = None
        self._page = None
        if self._options.extension_paths:
            # Empty user_data_dir asks the Playwright driver to own a unique temporary
            # profile and remove it when this browser closes (also on client disconnect).
            # Never accept a caller profile or fall back to the user's installed Chrome.
            paths = ",".join(self._options.extension_paths)
            self._context = self._browser_type.launch_persistent_context(
                "",
                channel="chromium",
                headless=self._options.headless,
                args=[
                    f"--disable-extensions-except={paths}",
                    f"--load-extension={paths}",
                    *_window_args(self._options),
                ],
                **self._context_kwargs(),
            )
            if storage_state is not None:
                self._context.set_storage_state(storage_state)
        else:
            self._context = self._browser.new_context(**self._context_kwargs(storage_state))
        self._context.set_default_timeout(self._options.action_timeout_ms)
        self._context.set_default_navigation_timeout(self._options.navigation_timeout_ms)
        self._context.on("page", self._on_page)
        for existing_page in self._context.pages:
            self._on_page(existing_page)
        if self._har_replay:
            self._context.route_from_har(
                str(self._har_replay["path"]),
                url=self._har_replay.get("url"),
                not_found=str(self._har_replay.get("not_found") or "abort"),
            )
        self._context.route("**/*", self._route_handler)
        self._context.set_offline(self._offline)
        page = self._context.pages[0] if self._context.pages else self._context.new_page()
        self._page = page
        destination = target_url or self._home_url
        if destination and session_storage:
            open_with_session(page, destination, session_storage)
        elif destination:
            page.goto(destination, wait_until="domcontentloaded")

    @staticmethod
    def _safe_url(value: str | None) -> str | None:
        if not value:
            return None
        try:
            parsed = urlsplit(value)
            host = parsed.hostname or ""
            if parsed.port:
                host = f"{host}:{parsed.port}"
            return urlunsplit((parsed.scheme, host, parsed.path, "", ""))
        except Exception:
            return None

    def _add_event(
        self,
        kind: str,
        level: str,
        message: str,
        *,
        url: str | None = None,
        **fields: Any,
    ) -> None:
        if len(self._events) == self._events.maxlen:
            self._last_evicted_event_ms = int(self._events[0]["timestamp_ms"])
        self._events.append(
            {
                "timestamp_ms": int(time.time() * 1000),
                "kind": kind,
                "level": level,
                "message": str(message)[:2000],
                "url": self._safe_url(url),
                **{key: value for key, value in fields.items() if value is not None},
            }
        )

    def _page_id(self, page: Any) -> str:
        key = id(page)
        value = self._page_ids.get(key)
        if value is None:
            value = f"page-{self._next_page_id}"
            self._next_page_id += 1
            self._page_ids[key] = value
        return value

    def _request_finished(self, request: Any, page_id: str) -> None:
        # A response event only means headers arrived. This callback runs
        # after the body has completed, without reading that body or making
        # a second protocol request for headers.
        response = request.existing_response
        if response is None:
            return
        started = request.timing.get("startTime")
        self._add_event(
            "request_finished", "debug", "HTTP exchange completed",
            url=request.url, status=response.status, method=request.method,
            started_ms=int(started) if started and started > 0 else None, page_id=page_id,
        )

    def _on_page(self, page: Any) -> None:
        page_id = self._page_id(page)
        self._page = page
        self._opening = True
        opener = page.opener()
        page.on("close", lambda: self._on_page_closed(page, opener))
        page.on(
            "console",
            lambda message: self._add_event(
                "console",
                str(getattr(message, "type", "info")),
                str(getattr(message, "text", message)),
                url=getattr(page, "url", None),
                page_id=page_id,
            ),
        )
        page.on(
            "pageerror",
            lambda error: self._add_event(
                "page_error", "error", str(error), url=getattr(page, "url", None), page_id=page_id
            ),
        )
        page.on(
            "request",
            lambda request: self._add_event(
                "request",
                "debug",
                f"{request.method} {self._safe_url(request.url)}",
                url=request.url,
                method=request.method,
                resource_type=request.resource_type,
            ),
        )
        page.on(
            "response",
            lambda response: self._add_event(
                "response",
                "error" if response.status >= 500 else "warning" if response.status >= 400 else "debug",
                f"{response.status} {self._safe_url(response.url)}",
                url=response.url,
                status=response.status,
                method=response.request.method,
                resource_type=response.request.resource_type,
            ),
        )
        page.on("requestfinished", lambda request: self._request_finished(request, page_id))
        page.on(
            "requestfailed",
            lambda request: self._add_event(
                "request_failed",
                "error",
                str(request.failure or "request failed"),
                url=request.url,
                page_id=page_id,
                method=request.method,
                resource_type=request.resource_type,
            ),
        )
        page.on(
            "websocket",
            lambda socket: self._add_event(
                "websocket", "info", "websocket opened", url=socket.url
            ),
        )
        try:
            self._apply_throttle_to_page(page)
        except Exception as exc:
            # A page that closed while it was set up has no network left to shape.
            if type(exc).__name__ != "TargetClosedError" and not page.is_closed():
                raise

    def _apply_throttle_to_page(self, page: Any) -> None:
        if self._options.browser != "chromium":
            return
        throttle = self._throttle
        session = self._context.new_cdp_session(page)
        session.send("Network.enable")
        session.send(
            "Network.emulateNetworkConditions",
            {
                "offline": self._offline,
                "latency": int(throttle["latency_ms"]),
                "downloadThroughput": (
                    int(throttle["download_kbps"]) * 1024 // 8
                    if throttle["download_kbps"]
                    else -1
                ),
                "uploadThroughput": (
                    int(throttle["upload_kbps"]) * 1024 // 8
                    if throttle["upload_kbps"]
                    else -1
                ),
            },
        )

    def _matching_cors_rule(self, request: Any) -> dict[str, Any] | None:
        origin = request.headers.get("origin")
        host = urlsplit(request.url).hostname or ""
        for rule in reversed(self._cors_rules):
            if not any(fnmatch(host, pattern) for pattern in rule["hosts"]):
                continue
            if origin and rule["origin"] not in {"*", origin}:
                continue
            return rule
        return None

    def _dispatch_route(self, route: Any, request: Any) -> None:
        for rule in reversed(self._mock_rules):
            if fnmatch(request.url, rule["url"]):
                if rule["abort"]:
                    route.abort()
                else:
                    route.fulfill(
                        status=rule["status"],
                        body=rule["body"],
                        headers=rule["headers"],
                    )
                return
        cors = self._matching_cors_rule(request)
        if self._options.browser != "chromium" and self._throttle["latency_ms"]:
            time.sleep(self._throttle["latency_ms"] / 1000.0)
        if cors is None:
            route.fallback()
            return
        origin = request.headers.get("origin") or cors["origin"]
        allow_origin = origin if cors["credentials"] and origin != "*" else cors["origin"]
        allow_headers = ", ".join(cors["headers"]) or request.headers.get(
            "access-control-request-headers", "*"
        )
        response_headers = {
            "access-control-allow-origin": allow_origin,
            "access-control-allow-methods": ", ".join(cors["methods"]),
            "access-control-allow-headers": allow_headers,
            "vary": "Origin",
        }
        if cors["credentials"]:
            response_headers["access-control-allow-credentials"] = "true"
        if request.method.upper() == "OPTIONS":
            route.fulfill(status=204, body="", headers=response_headers)
            return
        response = route.fetch()
        headers = dict(response.headers)
        headers.update(response_headers)
        route.fulfill(response=response, headers=headers)

    @property
    def url(self) -> str:
        return self._call(lambda: str(self._page.url))

    def viewport_size(self) -> tuple[int, int]:
        def read() -> tuple[int, int]:
            value = self._page.viewport_size
            if not isinstance(value, dict):
                value = _read(self._page, "evaluate", "() => ({width: innerWidth, height: innerHeight})")
            return int(value["width"]), int(value["height"])

        return self._read_page(read)

    def _main_frame_observed(self, page: Any, payload: dict[str, Any]) -> None:
        """Hook for an attached browser before inspecting embedded documents."""

    def snapshot(self) -> str:
        loading = False
        hydrating = False
        was_modal = self._modal_visible
        partial_dialog = False

        def capture() -> str:
            nonlocal loading, hydrating, partial_dialog
            merged: list[dict[str, Any]] = []
            bindings: list[TapBinding] = []
            top = self._page
            # Sync Playwright dispatches route/response callbacks while an API call is active.
            # Give a just-completed intercepted response one event-loop turn before reading DOM
            # text, otherwise the hierarchy can capture the pre-promise "loading" value.
            _read(top, "wait_for_timeout", 0)
            self._ensure_active_page()
            top = self._page
            viewports: dict[int, _FrameViewport | None] = {id(top.main_frame): _FrameViewport()}
            main: dict[str, Any] = {}

            for frame in list(top.frames):
                try:
                    view = self._frame_viewport(frame, viewports)
                    if view is None:
                        continue
                    payload = dict(_read(frame, "evaluate", _DOM_SNAPSHOT_SCRIPT, view.clip))
                    if frame is top.main_frame:
                        main = payload
                        self._main_frame_observed(top, main)
                    frame_url = self._safe_url(str(frame.url))
                    base = len(merged)
                    for node in payload.get("nodes") or []:
                        item = dict(node)
                        bounds = item.get("bounds")
                        if isinstance(bounds, list) and len(bounds) == 4:
                            item["bounds"] = view.project(bounds)
                        parent = item.get("parent")
                        item["parent"] = base + int(parent) if isinstance(parent, int) else None
                        item["frame_url"] = frame_url
                        merged.append(item)
                        if isinstance(bounds, list) and len(bounds) == 4:
                            bindings.append(TapBinding(node, item["bounds"], frame, view.clip))
                except (read_budget.ReadDeadlineExceeded, JobCancelledError):
                    raise
                except Exception as exc:
                    self._add_event(
                        "frame_error",
                        "warning",
                        f"could not inspect frame: {exc}",
                        url=getattr(frame, "url", None),
                    )
            # The main frame reports both fields with the nodes. A second pair of
            # protocol calls can mix a new document's title or size into this tree.
            title = main.get("title")
            viewport = main.get("viewport")
            payload = {
                "format": "aua-web-dom/1",
                "url": str(top.url),
                "title": title if isinstance(title, str) else _read(top, "title"),
                "viewport": viewport if isinstance(viewport, dict) else self._snapshot_viewport(),
                "nodes": merged,
                **({"page_offset": main["page_offset"]} if "page_offset" in main else {}),
            }
            self._tap_bindings = bindings
            self._modal_visible = bool(main.get("modal"))
            partial_dialog = False
            if self._modal_visible:
                # Both the DOM and embedding-frame filters exclude the page
                # underneath. Tell the settle loop a smaller tree is expected.
                payload["modal"] = True
                # The dismissal button often renders before any choices.
                # Coalesce that first partial paint once. A populated dialog
                # and subsequent reads never wait for the full page to idle.
                partial_dialog = not was_modal and sum(
                    1 for node in merged
                    if node.get("clickable") and node.get("enabled", True)
                    and not node.get("pointer_blocked") and not node.get("clipped")
                ) <= 1
            # A same-document route change can arrive while the driver is
            # collecting nodes. Check here so a new render isn't lost.
            if getattr(self, "_opening", False) and not self._modal_visible:
                loading = _opening_shell(merged)
                hydrating = len(merged) > 50 and any(
                    "-" in str(item.get("tag", "")) for item in merged
                )
            return json.dumps(payload, ensure_ascii=False)

        result = self._read_page(capture)
        if partial_dialog:
            # A change in the dialog can supply the missing controls. Wake
            # on a mutation, then read the live tree. Unrelated mutations
            # cannot restart the grace period or force unbounded rereads.
            deadline = time.monotonic() + min(self._options.action_timeout_ms, 450) / 1000
            if budget := read_budget.current():
                deadline = min(deadline, time.monotonic() + budget.remaining() - 0.15)
            for attempt in range(4):
                left = int((deadline - time.monotonic()) * 1000)
                if left < 20:
                    break
                # If a noisy page woke all three probes, spend only the
                # remainder on one final sample instead of returning early.
                self._wait_for_activity(left, quiet=left if attempt == 3 else 0)
                result = self._read_page(capture)
                if not partial_dialog:
                    break
        # Custom elements can publish temporary labels while data arrives.
        # Coalesce the initial render in the page, then take one fresh snapshot.
        if loading or hydrating:
            left = min(self._options.action_timeout_ms, 1650 if loading else 900)
            budget = read_budget.current()
            if budget is not None:
                left = min(left, int(budget.remaining() * 1000) - 150)
            if left >= 40:
                self._opening = False
                self._wait_for_activity(left, quiet=450, shell=loading)
                result = self._read_page(capture)
        else:
            self._opening = False
        return result

    def navigation_checkpoint(self, targets: Sequence[Element]) -> NavigationCheckpoint:
        """Bind short navigation to this origin, tab set and actual history entry."""
        def check() -> NavigationCheckpoint:
            page = self._page
            viewport = self._snapshot_viewport()
            for target in targets:
                binding = binding_for(
                    self._tap_bindings, target, (viewport["width"], viewport["height"]),
                )
                if binding.node.get("navigation_blocked") or binding.frame != page.main_frame:
                    return NavigationCheckpoint(unsafe=True)
            state = _read(page, "evaluate", _NAVIGATION_STATE)
            url = urlsplit(page.url)
            return NavigationCheckpoint(
                scope=(id(page), tuple(id(p) for p in self._context.pages), url.scheme, url.netloc),
                location=page.url, entry=state["entry"], previous=state["previous"],
                depth=state["depth"], modal=state["modal"], unsafe=state["editing"],
            )

        return self._read_page(check)

    def wait_for_tree_activity(self, timeout_ms: int) -> None:
        """Wake early on a change and bound the read even on a throttled background tab."""
        self._wait_for_activity(timeout_ms)

    def _wait_for_activity(self, timeout_ms: int, *, quiet: int = 0, shell: bool = False) -> None:
        parent = read_budget.current()
        seconds = timeout_ms / 1000
        if parent is not None:
            seconds = min(seconds, parent.remaining())
        budget = read_budget.ReadBudget(time.monotonic() + seconds, time.monotonic)
        if parent is not None:
            budget.cancelled = parent.cancelled
        with read_budget.activate(budget), suppress(read_budget.ReadDeadlineExceeded):
            self._read_page(lambda: _read(
                self._page, "evaluate", _WAIT_FOR_TREE_ACTIVITY,
                {"ms": max(1, timeout_ms - 12), "quiet": quiet, "shell": shell},
            ))
        if parent is not None:
            parent.check()

    def _frame_viewport(
        self, frame: Any, viewports: dict[int, _FrameViewport | None]
    ) -> _FrameViewport | None:
        key = id(frame)
        if key in viewports:
            return viewports[key]
        parent = frame.parent_frame
        outer = self._frame_viewport(parent, viewports) if parent is not None else None
        child = None
        if outer is not None:
            # A swapped Electron guest may have no live execution context. Inspect
            # its embedding element before reading the child document.
            handle = _read(frame, "frame_element")
            try:
                if self._include_frame_element(handle):
                    geometry = _read(handle, "evaluate", _FRAME_GEOMETRY_SCRIPT, outer.clip)
                    if geometry:
                        child = outer.child(geometry)
            finally:
                _read(handle, "dispose")
        viewports[key] = child
        return child

    def _include_frame_element(self, handle: Any) -> bool:
        return True

    def _snapshot_viewport(self) -> dict[str, int]:
        return {"width": self._options.viewport_width, "height": self._options.viewport_height}

    def _page_png(self) -> bytes:
        # Page.screenshot waits for web fonts, even when the DOM already answers
        # the caller's question. Keep the semantic frame when pixels are late.
        # Leave the live page alone. Hiding the caret writes inline styles
        # on every editor. Disabling animations can fire transition events.
        try:
            data = _read(
                self._page, "screenshot", type="png",
                timeout=min(600, self._options.action_timeout_ms),
                scale="device", caret="initial", animations="allow",
            )
        except (AuaError, read_budget.ReadDeadlineExceeded):
            raise
        except Exception as exc:
            from playwright.sync_api import TimeoutError as DriverTimeout

            if not isinstance(exc, DriverTimeout):
                raise
            raise ScreenNotDrawnError(
                "Browser screenshot timed out. Use the returned elements if available."
            ) from None
        if not isinstance(data, bytes):
            raise DeviceError("browser returned no PNG screenshot", code="screencap_failed")
        return data

    def screenshot_png(self) -> bytes:
        return self._call(self._page_png)

    def set_files(
        self,
        files: list[str],
        *,
        element: Element | None = None,
        point: tuple[int, int] | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Set files on an input, or click an upload button once and answer its file request."""
        from . import web_files

        timeout = self._options.action_timeout_ms

        def give() -> dict[str, Any]:
            with ExitStack() as handles:
                asked = False
                if element is None and point is None:
                    control = web_files.find_input(handles, list(self._page.frames), name)
                else:
                    found = (
                        self._locate_observed(element) if element is not None
                        else self._locate_point(handles, *(point or (0, 0)))
                    )
                    handles.callback(found.dispose)
                    target, control, position = web_files.file_input(handles, found)
                    if control is None:
                        asked = True
                        control = web_files.ask_for_files(
                            handles, self._page, target,
                            lambda: self._click_target(target, position), timeout,
                        )
                return {**web_files.give_files(handles, control, files, timeout), "asked": asked}

        return self._send_input(
            lambda: web_files.private_errors(give, lambda: self._page_retired(self._page))
        )

    def _locate_observed(self, element: Element) -> Any:
        from .web_files import FIND_OBSERVED

        viewport = self._snapshot_viewport()
        binding = binding_for(self._tap_bindings, element, (viewport["width"], viewport["height"]))
        if binding.frame.page != self._page or binding.frame.is_detached():
            raise refused()
        script = f"req => ({_DOM_SNAPSHOT_SCRIPT})(req.clip, cs => ({FIND_OBSERVED})(cs, req))"
        found = binding.frame.evaluate_handle(script, binding.request(element, *element.center))
        if not found.evaluate("f => Boolean(f)"):
            found.dispose()
            raise refused()
        return found

    def _locate_point(self, handles: ExitStack[bool | None], x: float, y: float) -> Any:
        from .web_files import FIND_AT_POINT

        frame, clip = self._page.main_frame, None
        while True:
            found = frame.evaluate_handle(FIND_AT_POINT, [x, y])
            item = found.get_property("element")
            handles.callback(item.dispose)
            embed = item.as_element()
            child = embed.content_frame() if embed is not None else None
            if child is None:
                return found
            found.dispose()
            geometry = embed.evaluate(_FRAME_GEOMETRY_SCRIPT, clip)
            if not geometry:
                raise refused()
            x, y = (x - geometry["left"]) / geometry["sx"], (y - geometry["top"]) / geometry["sy"]
            frame, clip = child, geometry["clip"]

    def select_option(
        self, element: Element, *, value: str | None = None, label: str | None = None
    ) -> str:
        """Bind the observed control, validate one option, then use native selection events."""
        if (value is None) == (label is None):
            raise UsageError("select-option requires exactly one value or label")

        def select() -> str:
            handles: list[Any] = []
            try:
                targets = []
                viewport = self._snapshot_viewport()
                width, height = viewport["width"], viewport["height"]
                viewports: dict[int, _FrameViewport | None] = {id(self._page.main_frame): _FrameViewport()}
                for frame in list(self._page.frames):
                    view = self._frame_viewport(frame, viewports)
                    if view is None:
                        continue
                    for control in frame.query_selector_all("select"):
                        handles.append(control)
                        facts = control.evaluate("(element, visibleViewport) => {" + _DOM_GEOMETRY_SCRIPT + r"""
                            const rect = visibleRect(element);
                            if (!rect) return null;
                            return {
                                bounds: [rect.left, rect.top, rect.right, rect.bottom],
                                rid: String(element.getAttribute('data-testid') || element.getAttribute('data-test-id') ||
                                  element.getAttribute('data-test') || element.id || '').replace(/\s+/g, ' ').trim().slice(0, 500),
                                text: String(element.selectedOptions[0]?.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 500),
                                disabled: element.matches(':disabled') || element.getAttribute('aria-disabled') === 'true',
                                multiple: element.multiple
                            };
                        }""", view.clip)
                        if not facts:
                            continue
                        bounds = _snapshot_bounds({"bounds": view.project(facts["bounds"])}, (width, height))
                        if bounds is None:
                            continue
                        if element.resource_id:
                            matches = facts["rid"] == element.resource_id
                        else:
                            matches = bounds == element.bounds and facts["text"] == (element.text or "")
                        if matches and element.type == "ComboBox":
                            targets.append((control, facts))
                if len(targets) != 1:
                    raise UsageError(
                        "native select target is missing, ambiguous, or not a select",
                        code="usage" if targets else "not_a_native_select",
                    )
                control, facts = targets[0]
                if facts["disabled"] or facts["multiple"]:
                    raise UsageError("native select must be enabled and single-choice")
                options = control.query_selector_all("option")
                handles.extend(options)
                matches = []
                for option in options:
                    choice = option.evaluate("""element => ({value: element.value, label: element.label,
                        disabled: element.disabled || Boolean(element.closest('optgroup')?.disabled)})""")
                    if choice["value" if value is not None else "label"] == (value if value is not None else label):
                        matches.append((option, choice))
                if len(matches) != 1 or matches[0][1]["disabled"]:
                    raise UsageError("native select option is missing, ambiguous, or disabled")
                option, choice = matches[0]
                # Pin this option handle: do not re-resolve an index after checking its identity.
                selected = control.select_option(element=option, timeout=self._options.action_timeout_ms)
                if selected != [choice["value"]]:
                    raise DeviceError("native select did not confirm the requested choice")
                return str(selected[0])
            finally:
                for handle in handles:
                    with suppress(Exception):
                        handle.dispose()

        return self._call(select)

    def _click_target(self, target: Any, position: dict[str, float]) -> None:
        target.click(position=position, timeout=self._options.click_timeout_ms)

    def _lost_during_resolution(self, error: TargetClosedError) -> DeviceError:
        return error

    def click_element(self, element: Element, x: int, y: int) -> tuple[int, int]:
        attempted = False

        def dispatch() -> tuple[int, int]:
            nonlocal attempted
            viewport = self._snapshot_viewport()
            binding = binding_for(self._tap_bindings, element, (viewport["width"], viewport["height"]))
            if binding.frame.page != self._page or binding.frame.is_detached():
                raise refused()
            request = binding.request(element, x, y)
            script = f"req => ({_DOM_SNAPSHOT_SCRIPT})(req.clip, cs => ({PICK_TARGET})(cs, req))"
            with ExitStack() as handles:
                hit = binding.frame.evaluate_handle(script, request)
                handles.callback(hit.dispose)
                if not hit.evaluate("h => Boolean(h)"):
                    raise refused()
                handle = hit.get_property("element")
                handles.callback(handle.dispose)
                target = handle.as_element()
                if target is None:
                    raise refused()
                position, fraction = hit.evaluate("h => [h.position, h.fraction]")
                # ElementHandle.click rechecks actionability, including interception in
                # parent frames. Its input interceptor guards the actual pointer events.
                try:
                    attempted = True
                    self._click_target(target, position)
                except Exception as exc:
                    from playwright.sync_api import TimeoutError as DriverTimeout

                    if not isinstance(exc, DriverTimeout):
                        raise
                    # A click can time out *after* input was delivered. Keep the
                    # interceptor enabled, never fall back to another pointer event.
                    raise UnconfirmedClick(
                        f"Click unconfirmed after {self._options.click_timeout_ms} ms. "
                        "The page may already have received the click.",
                        hint="Do not repeat the click. Check the destination with a read-only "
                        "wait or inspect browser logs before continuing.",
                    ) from None
            left, top, right, bottom = binding.bounds
            return round(left + fraction[0] * (right - left)), round(top + fraction[1] * (bottom - top))

        try:
            return self._call(dispatch)
        except TargetClosedError as error:
            if attempted:
                raise
            raise self._lost_during_resolution(error) from None

    def click(self, x: int, y: int) -> None:
        def dispatch() -> None:
            page = self._page
            # A sandboxed child can publish its geometry before the compositor
            # routes pointer events to it. Only raw clicks need this barrier.
            # Semantic taps already wait for actionability on the bound element.
            for binding in reversed(self._tap_bindings):
                frame = binding.frame
                if frame is None or frame is page.main_frame:
                    continue
                left, top, right, bottom = binding.bounds
                if not (left <= x < right and top <= y < bottom) or frame.page is not page:
                    continue
                if frame.is_detached():
                    raise refused()
                frame.wait_for_function(
                    "() => new Promise(done => requestAnimationFrame(() => "
                    "requestAnimationFrame(() => done(true))))",
                    timeout=self._options.action_timeout_ms,
                ).dispose()
                if self._options.browser == "chromium":
                    # An out-of-process child can paint while input still routes
                    # to the parent. Verify live routing before pressing a button.
                    # Only mouse movement is safe to repeat here, never the click.
                    deadline = time.monotonic() + min(self._options.click_timeout_ms, 500) / 1000
                    while True:
                        page.mouse.move(x, y)
                        remaining = int((deadline - time.monotonic()) * 1000)
                        if frame.is_detached() or remaining <= 0:
                            raise refused()
                        try:
                            frame.wait_for_function(
                                "() => Boolean(document.querySelector(':hover'))",
                                timeout=min(remaining, 80),
                            ).dispose()
                            break
                        except Exception as exc:
                            from playwright.sync_api import TimeoutError as DriverTimeout

                            if not isinstance(exc, DriverTimeout):
                                raise
                            if time.monotonic() >= deadline:
                                raise refused() from None
                break
            page.mouse.click(x, y)

        self._send_input(dispatch)

    def long_click(self, x: int, y: int, duration_ms: int) -> None:
        def hold() -> None:
            self._page.mouse.move(x, y)
            self._page.mouse.down()
            self._page.wait_for_timeout(max(1, duration_ms))
            self._page.mouse.up()

        self._send_input(hold)

    def drag(
        self, x1: int, y1: int, x2: int, y2: int, duration_ms: int, hold_ms: int
    ) -> None:
        points, pause = drag_path(x1, y1, x2, y2, duration_ms)

        def press_move_release() -> None:
            mouse = self._page.mouse
            mouse.move(x1, y1)
            mouse.down()
            try:
                if hold_ms > 0:
                    self._page.wait_for_timeout(hold_ms)
                for x, y in points:
                    mouse.move(x, y)
                    self._page.wait_for_timeout(pause * 1000)
            finally:
                mouse.up()

        self._send_input(press_move_release)

    def type_text(self, text: str) -> None:
        self._send_input(lambda: self._page.keyboard.insert_text(text))

    def type_whole(self, text: str) -> bool:
        """Fill a date, time or color field. False when the focus is in another kind of field."""
        def fill() -> bool:
            picker = self._focused_picker()
            if picker is None:
                return False
            handle, kind = picker
            try:
                if not handle.evaluate(_WOULD_TAKE, text.strip()):
                    raise UsageError(
                        f"this is a {kind} field and does not take {text.strip()!r}",
                        hint=f"Nothing was changed. Write it as {_PICKERS[kind]}, within the limits of the page.",
                    )
                handle.fill(text.strip(), timeout=self._options.action_timeout_ms)
                return True
            finally:
                with suppress(Exception):
                    handle.dispose()

        return self._send_input(fill)

    def _focused_picker(self) -> tuple[Any, str] | None:
        """The date, time or color field with the focus. It takes a whole value, and no letters."""
        frame: Any = self._page.main_frame
        for _ in range(6):
            handle = frame.evaluate_handle("document.activeElement").as_element()
            if handle is None:
                return None
            inner = handle.content_frame()
            if inner is None:
                kind = handle.evaluate("e => e.tagName === 'INPUT' ? e.type : ''")
                if kind in _PICKERS:
                    return handle, kind
            with suppress(Exception):
                handle.dispose()
            if inner is None:
                return None
            frame = inner
        return None

    def adjust(self, element: Element, value: float) -> None:
        """Set a slider: a native one as a whole, a drawn one with its arrow keys."""
        def plain(number: float) -> str:
            return str(int(number)) if float(number).is_integer() else repr(float(number))

        wanted = plain(value)

        def read(handle: Any) -> float | None:
            raw = handle.evaluate("e => e.tagName === 'INPUT' ? e.value : e.getAttribute('aria-valuenow')")
            try:
                return float(raw)
            except (TypeError, ValueError):
                return None

        def change() -> None:
            handles: list[Any] = []
            try:
                found = []
                viewport = self._snapshot_viewport()
                size = viewport["width"], viewport["height"]
                viewports: dict[int, _FrameViewport | None] = {id(self._page.main_frame): _FrameViewport()}
                for frame in list(self._page.frames):
                    view = self._frame_viewport(frame, viewports)
                    if view is None:
                        continue
                    for control in frame.query_selector_all("input[type=range],[role=slider]"):
                        handles.append(control)
                        rect = control.evaluate(
                            "(element, visibleViewport) => {" + _DOM_GEOMETRY_SCRIPT
                            + "const r = visibleRect(element); return r && [r.left, r.top, r.right, r.bottom]; }",
                            view.clip,
                        )
                        if rect and _snapshot_bounds({"bounds": view.project(rect)}, size) == element.bounds:
                            found.append(control)
                if len(found) != 1:
                    raise UsageError("this control is not a slider that can be set")
                control = found[0]
                if control.evaluate("e => e.matches(':disabled') || e.getAttribute('aria-disabled') === 'true'"):
                    raise UsageError("this slider is switched off")
                if control.evaluate("e => e.tagName === 'INPUT'"):
                    if not control.evaluate(_WOULD_TAKE, wanted):
                        limits = control.evaluate("e => `${e.min || 0} to ${e.max || 100}, step ${e.step || 1}`")
                        raise UsageError(
                            f"the slider does not take {wanted}",
                            hint=f"Nothing was changed. It goes from {limits}.",
                        )
                    control.fill(wanted, timeout=self._options.action_timeout_ms)
                else:
                    control.focus()
                    if not control.evaluate("e => e.getRootNode().activeElement === e"):
                        raise UsageError("this slider does not take the keyboard", hint="Nothing was changed.")
                    now = read(control)
                    more, less = "ArrowRight", "ArrowLeft"
                    for turn in range(_SLIDER_STEPS):
                        if now is None or now == value:
                            break
                        self._page.keyboard.press(more if now < value else less)
                        after = read(control)
                        passed = after is not None and after != value and (after > value) != (now > value)
                        if after is None or after == now or passed:
                            break  # at its limit, or the value lies between two of its steps
                        if abs(after - value) > abs(now - value):
                            if turn:
                                break  # it runs away from the value
                            more, less = less, more  # it reads from right to left
                        now = after
                shown = read(control)
                if shown != value:
                    raise UsageError(f"the slider stands at {plain(shown)}" if shown is not None else "no value to read",
                                     code="no_change", hint="Look at the slider before you set it again.")
            finally:
                for handle in handles:
                    with suppress(Exception):
                        handle.dispose()

        self._send_input(change)

    def clear_text(self) -> None:
        def clear() -> None:
            modifier = "Meta" if sys.platform == "darwin" else "Control"
            self._page.keyboard.press(f"{modifier}+A")
            self._page.keyboard.press("Backspace")

        self._send_input(clear)

    def press(self, key: str) -> None:
        self._send_input(lambda: self._page.keyboard.press(key))

    def go_back(self) -> None:
        self._call(lambda: self._page.go_back(wait_until="domcontentloaded"))

    def reload(self) -> None:
        self._call(lambda: self._page.reload(wait_until="domcontentloaded"))

    def scroll(self, x: int, y: int, delta_x: int, delta_y: int) -> None:
        def wheel() -> None:
            self._page.mouse.move(x, y)
            self._page.mouse.wheel(delta_x, delta_y)

        self._send_input(wheel)

    def goto(self, url: str) -> None:
        self._call(lambda: self._page.goto(url, wait_until="domcontentloaded"))
        self._opening = True

    def wait_idle(self, timeout_ms: int) -> None:
        def wait() -> None:
            try:
                _read(self._page, "wait_for_load_state", "domcontentloaded", timeout=max(1, timeout_ms))
            except Exception as exc:
                if "Timeout" not in type(exc).__name__:
                    raise

        self._call(wait)

    def _storage_details(self) -> dict[str, Any]:
        try:
            return dict(self._page.evaluate(_STORAGE_DETAILS_SCRIPT) or {})
        except Exception:
            return {
                "origin": None,
                "local_storage": {},
                "session_storage": {},
                "indexed_db": [],
                "cache_storage": [],
                "service_workers": [],
            }

    def storage(self, *, include_values: bool = False) -> dict[str, Any]:
        def read() -> dict[str, Any]:
            state = self._storage_state()
            details = self._storage_details()
            cookies = list(state.get("cookies") or [])
            origins = list(state.get("origins") or [])
            if not include_values:
                cookies = [
                    {
                        key: cookie.get(key)
                        for key in (
                            "name",
                            "domain",
                            "path",
                            "expires",
                            "httpOnly",
                            "secure",
                            "sameSite",
                        )
                        if key in cookie
                    }
                    for cookie in cookies
                ]
                origins = [
                    {
                        "origin": origin.get("origin"),
                        "localStorage": [
                            item.get("name") for item in origin.get("localStorage") or []
                        ],
                        "indexedDB": [
                            item.get("name") for item in origin.get("indexedDB") or []
                        ],
                    }
                    for origin in origins
                ]
                details["local_storage"] = sorted(details.get("local_storage") or {})
                details["session_storage"] = sorted(details.get("session_storage") or {})
            return {
                "ok": True,
                "action": "browser-storage",
                "include_values": include_values,
                "cookies": cookies,
                "origins": origins,
                "active_origin": details,
            }

        return self._call(read)

    def storage_export(self, path: str) -> dict[str, Any]:
        def export() -> dict[str, Any]:
            destination = Path(path).expanduser().absolute()
            if destination.exists():
                raise ConfigError(f"browser storage export already exists: {destination}")
            payload = {
                "format": "aua-web-storage/1",
                "url": str(self._page.url),
                "storage_state": self._storage_state(),
                "session_storage": self._session_storage(),
            }
            save_state(destination, payload)
            return {
                "ok": True,
                "action": "browser-storage-export",
                "path": str(destination),
            }

        return self._call(export)

    def storage_import(self, path: str) -> dict[str, Any]:
        self._require_ephemeral_context("browser storage-import")
        def restore() -> dict[str, Any]:
            source = Path(path).expanduser().resolve()
            if not source.is_file():
                raise ConfigError(f"browser storage import does not exist: {source}")
            state, session, target = load_state(source, str(self._page.url), startup=False)
            self._replace_context(
                storage_state=state,
                session_storage=session,
                target_url=target,
            )
            return {
                "ok": True,
                "action": "browser-storage-import",
                "path": str(source),
                "url": self._safe_url(str(self._page.url)),
            }

        return self._call(restore)

    def storage_clear(self, kinds: Sequence[str]) -> dict[str, Any]:
        def clear() -> dict[str, Any]:
            requested = {str(kind).strip().casefold() for kind in kinds if str(kind).strip()}
            if not requested or "all" in requested:
                requested = {
                    "cookies",
                    "local",
                    "session",
                    "indexeddb",
                    "cache",
                    "service-workers",
                }
            known = {
                "cookies",
                "local",
                "session",
                "indexeddb",
                "cache",
                "service-workers",
            }
            unknown = sorted(requested - known)
            if unknown:
                raise ConfigError(f"unknown browser storage kinds: {', '.join(unknown)}")
            if requested == known:
                target = str(self._page.url)
                self._replace_context(storage_state=None, target_url=target)
            else:
                if "cookies" in requested:
                    self._context.clear_cookies()
                script_kinds = sorted(requested - {"cookies"})
                if script_kinds:
                    self._page.evaluate(_CLEAR_STORAGE_SCRIPT, script_kinds)
            return {
                "ok": True,
                "action": "browser-storage-clear",
                "cleared": sorted(requested),
            }

        return self._call(clear)

    def cache_clear(self) -> dict[str, Any]:
        self._require_ephemeral_context("browser cache-clear")
        def clear() -> dict[str, Any]:
            state = self._storage_state()
            session = self._session_storage()
            target = str(self._page.url)
            self._replace_context(
                storage_state=state,
                session_storage=session,
                target_url=target,
            )
            return {"ok": True, "action": "browser-cache-clear", "url": self._safe_url(target)}

        return self._call(clear)

    def reset(self) -> dict[str, Any]:
        def reset_context() -> dict[str, Any]:
            self._offline = False
            self._throttle = {"latency_ms": 0, "download_kbps": 0, "upload_kbps": 0}
            self._cors_rules.clear()
            self._mock_rules.clear()
            self._proxy = self._configured_proxy(self._options)
            self._har_record_path = None
            self._har_replay = None
            self._open_initial_context()
            return {"ok": True, "action": "browser-reset", "url": self._safe_url(self._home_url)}

        return self._call(reset_context)

    def network_status(self) -> dict[str, Any]:
        def status() -> dict[str, Any]:
            proxy = None
            if self._proxy:
                proxy = {
                    "server": self._proxy.get("server"),
                    "bypass": self._proxy.get("bypass"),
                    "username_configured": bool(self._proxy.get("username")),
                    "password_configured": bool(self._proxy.get("password")),
                }
            return {
                "ok": True,
                "action": "browser-network-status",
                "offline": self._offline,
                "throttle": dict(self._throttle),
                "cors_rules": [
                    {key: value for key, value in rule.items() if key != "id"} | {"id": rule["id"]}
                    for rule in self._cors_rules
                ],
                "proxy": proxy,
                "har_recording": self._har_record_path,
                "har_replay": dict(self._har_replay) if self._har_replay else None,
                "mock_rules": [
                    {
                        "id": rule["id"],
                        "url": rule["url"],
                        "status": rule["status"],
                        "abort": rule["abort"],
                        "body_chars": len(rule["body"]),
                        "header_names": sorted(rule["headers"]),
                    }
                    for rule in self._mock_rules
                ],
            }

        return self._call(status)

    def set_offline(self, offline: bool) -> dict[str, Any]:
        def apply() -> dict[str, Any]:
            self._context.set_offline(bool(offline))
            self._offline = bool(offline)
            if self._options.browser == "chromium":
                for page in self._context.pages:
                    self._apply_throttle_to_page(page)
            return {"ok": True, "action": "browser-offline", "offline": self._offline}

        return self._call(apply)

    def set_throttle(
        self, *, latency_ms: int, download_kbps: int, upload_kbps: int
    ) -> dict[str, Any]:
        def apply() -> dict[str, Any]:
            values = (latency_ms, download_kbps, upload_kbps)
            if any(isinstance(value, bool) or int(value) < 0 for value in values):
                raise ConfigError("browser throttle values must be non-negative integers")
            if self._options.browser != "chromium" and (download_kbps or upload_kbps):
                raise DeviceError(
                    "bandwidth throttling needs a Chromium browser",
                    code="web_bandwidth_throttle_unsupported",
                    hint="Firefox and WebKit support offline and latency controls; choose chromium for bandwidth limits.",
                )
            self._throttle = {
                "latency_ms": int(latency_ms),
                "download_kbps": int(download_kbps),
                "upload_kbps": int(upload_kbps),
            }
            if self._options.browser == "chromium":
                for page in self._context.pages:
                    self._apply_throttle_to_page(page)
            return {"ok": True, "action": "browser-throttle", **self._throttle}

        return self._call(apply)

    def set_cors(
        self,
        *,
        origin: str,
        hosts: Sequence[str],
        methods: Sequence[str],
        headers: Sequence[str],
        credentials: bool,
    ) -> dict[str, Any]:
        def apply() -> dict[str, Any]:
            allowed_origin = str(origin).strip()
            parsed = urlsplit(allowed_origin) if allowed_origin != "*" else None
            if allowed_origin != "*" and (parsed is None or parsed.scheme not in {"http", "https"} or not parsed.hostname):
                raise ConfigError("CORS origin must be '*' or an absolute http(s) origin")
            if allowed_origin == "*" and credentials:
                raise ConfigError("credentialed CORS cannot use wildcard origin '*'")
            patterns = [str(item).strip().casefold() for item in hosts if str(item).strip()]
            if not patterns:
                raise ConfigError("CORS control needs at least one target host pattern")
            rule = {
                "id": f"cors-{uuid.uuid4().hex[:10]}",
                "origin": allowed_origin,
                "hosts": patterns,
                "methods": [str(item).strip().upper() for item in methods if str(item).strip()]
                or ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                "headers": [str(item).strip() for item in headers if str(item).strip()],
                "credentials": bool(credentials),
            }
            self._cors_rules.append(rule)
            return {"ok": True, "action": "browser-cors-add", "rule": dict(rule)}

        return self._call(apply)

    def clear_cors(self) -> dict[str, Any]:
        def clear() -> dict[str, Any]:
            count = len(self._cors_rules)
            self._cors_rules.clear()
            return {"ok": True, "action": "browser-cors-clear", "cleared": count}

        return self._call(clear)

    @staticmethod
    def _validate_proxy(server: str) -> str:
        candidate = str(server).strip()
        parsed = urlsplit(candidate)
        if parsed.scheme not in {"http", "https", "socks4", "socks5"} or not parsed.hostname:
            raise ConfigError("browser proxy server must be an absolute http(s), socks4, or socks5 URL")
        if parsed.username or parsed.password:
            raise ConfigError("browser proxy credentials must not be embedded in the server URL")
        return candidate

    def set_proxy(
        self,
        server: str,
        *,
        bypass: str | None,
        username: str | None,
        password: str | None,
    ) -> dict[str, Any]:
        self._require_ephemeral_context("browser proxy-set")
        def apply() -> dict[str, Any]:
            state = self._storage_state()
            session = self._session_storage()
            target = str(self._page.url)
            self._proxy = {"server": self._validate_proxy(server)}
            for key, value in (("bypass", bypass), ("username", username), ("password", password)):
                if value:
                    self._proxy[key] = str(value)
            self._replace_context(storage_state=state, session_storage=session, target_url=target)
            return {
                "ok": True,
                "action": "browser-proxy-set",
                "server": self._proxy["server"],
                "bypass": self._proxy.get("bypass"),
                "username_configured": bool(self._proxy.get("username")),
                "password_configured": bool(self._proxy.get("password")),
            }

        return self._call(apply)

    def clear_proxy(self) -> dict[str, Any]:
        self._require_ephemeral_context("browser proxy-clear")
        def clear() -> dict[str, Any]:
            state = self._storage_state()
            session = self._session_storage()
            target = str(self._page.url)
            self._proxy = None
            self._replace_context(storage_state=state, session_storage=session, target_url=target)
            return {"ok": True, "action": "browser-proxy-clear"}

        return self._call(clear)

    def har_start(self, path: str) -> dict[str, Any]:
        self._require_ephemeral_context("browser har-start")
        def start() -> dict[str, Any]:
            if self._har_record_path:
                raise ConfigError(f"HAR recording is already active: {self._har_record_path}")
            destination = Path(path).expanduser().resolve()
            if destination.exists():
                raise ConfigError(f"HAR destination already exists: {destination}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            state = self._storage_state()
            session = self._session_storage()
            target = str(self._page.url)
            self._har_record_path = str(destination)
            self._replace_context(storage_state=state, session_storage=session, target_url=target)
            return {"ok": True, "action": "browser-har-start", "path": str(destination)}

        return self._call(start)

    def har_stop(self) -> dict[str, Any]:
        self._require_ephemeral_context("browser har-stop")
        def stop() -> dict[str, Any]:
            if not self._har_record_path:
                raise ConfigError("HAR recording is not active")
            path = self._har_record_path
            state = self._storage_state()
            session = self._session_storage()
            target = str(self._page.url)
            self._har_record_path = None
            self._replace_context(storage_state=state, session_storage=session, target_url=target)
            return {
                "ok": Path(path).is_file(),
                "action": "browser-har-stop",
                "path": path,
            }

        return self._call(stop)

    def har_replay(self, path: str, *, url: str | None, not_found: str) -> dict[str, Any]:
        self._require_ephemeral_context("browser har-replay")
        def replay() -> dict[str, Any]:
            source = Path(path).expanduser().resolve()
            if not source.is_file():
                raise ConfigError(f"HAR replay file does not exist: {source}")
            if not_found not in {"abort", "fallback"}:
                raise ConfigError("HAR not_found must be 'abort' or 'fallback'")
            state = self._storage_state()
            session = self._session_storage()
            target = str(self._page.url)
            self._har_replay = {"path": str(source), "url": url, "not_found": not_found}
            self._replace_context(storage_state=state, session_storage=session, target_url=target)
            return {"ok": True, "action": "browser-har-replay", **self._har_replay}

        return self._call(replay)

    def har_clear(self) -> dict[str, Any]:
        self._require_ephemeral_context("browser har-clear")
        def clear() -> dict[str, Any]:
            state = self._storage_state()
            session = self._session_storage()
            target = str(self._page.url)
            active = self._har_replay
            self._har_replay = None
            self._replace_context(storage_state=state, session_storage=session, target_url=target)
            return {"ok": True, "action": "browser-har-clear", "cleared": bool(active)}

        return self._call(clear)

    def mock_add(
        self,
        url: str,
        *,
        status: int,
        body: str,
        headers: Mapping[str, str] | None,
        abort: bool,
    ) -> dict[str, Any]:
        def add() -> dict[str, Any]:
            if not str(url).strip():
                raise ConfigError("browser mock needs a non-empty URL glob")
            if not abort and not 100 <= int(status) <= 599:
                raise ConfigError("browser mock status must be between 100 and 599")
            rule = {
                "id": f"mock-{uuid.uuid4().hex[:10]}",
                "url": str(url),
                "status": int(status),
                "body": str(body),
                "headers": {str(key): str(value) for key, value in (headers or {}).items()},
                "abort": bool(abort),
            }
            self._mock_rules.append(rule)
            return {"ok": True, "action": "browser-mock-add", "rule": dict(rule)}

        return self._call(add)

    def mock_clear(self, rule_id: str | None = None) -> dict[str, Any]:
        def clear() -> dict[str, Any]:
            before = len(self._mock_rules)
            if rule_id:
                self._mock_rules = [rule for rule in self._mock_rules if rule["id"] != rule_id]
            else:
                self._mock_rules.clear()
            removed = before - len(self._mock_rules)
            return {
                "ok": bool(removed) or rule_id is None,
                "action": "browser-mock-clear",
                "removed": removed,
                "rule_id": rule_id,
            }

        return self._call(clear)

    def diagnostics(
        self, *, limit: int, kinds: Sequence[str], since_ms: int | None
    ) -> dict[str, Any]:
        def read() -> dict[str, Any]:
            selected = {str(kind).strip().casefold() for kind in kinds if str(kind).strip()}
            if ("request_finished" in selected and read_budget.current() is not None
                    and not self._page.is_closed()):
                # The sync driver dispatches callbacks only while a call is
                # in progress. Pump it once for event-only waits with no DOM
                # probe. The same cancellation and deadline still apply.
                _read(self._page, "wait_for_timeout", 0)
            events = [
                dict(event)
                for event in self._events
                if (since_ms is None or int(event["timestamp_ms"]) >= since_ms)
                and (event["kind"] != "request_finished" or "request_finished" in selected)
                and (not selected or str(event["kind"]).casefold() in selected)
            ]
            bounded = events[-max(1, int(limit)) :]
            return {
                "ok": True,
                "action": "browser-diagnostics",
                "page_id": self._page_id(self._page),
                "count": len(bounded),
                "total_count": len(events),
                "truncated": len(bounded) < len(events),
                "buffer_overflow": self._last_evicted_event_ms is not None and (
                    since_ms is None or self._last_evicted_event_ms >= since_ms
                ),
                "events": bounded,
            }

        return self._read_diagnostic_events(read)

    def _read_diagnostic_events(self, read: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        return self._read_page(read)

    def diagnostics_clear(self) -> dict[str, Any]:
        def clear() -> dict[str, Any]:
            count = len(self._events)
            self._events.clear()
            self._last_evicted_event_ms = None
            self._marks.clear()
            return {"ok": True, "action": "browser-diagnostics-clear", "cleared": count}

        return self._read_diagnostic_events(clear)

    def mark_diagnostics(self, name: str, *, clear: bool = False) -> dict[str, Any]:
        def mark() -> dict[str, Any]:
            if clear:
                self._events.clear()
                self._last_evicted_event_ms = None
            timestamp = int(time.time() * 1000)
            self._marks[str(name)] = timestamp
            return {
                "ok": True,
                "action": "browser-diagnostics-mark",
                "name": str(name),
                "timestamp_ms": timestamp,
            }

        return self._read_diagnostic_events(mark)

    def pages(self) -> dict[str, Any]:
        def list_pages() -> dict[str, Any]:
            rows = []
            for index, page in enumerate(self._context.pages):
                if page.is_closed():
                    continue
                frames = [
                    {
                        "name": str(frame.name or ""),
                        "url": self._safe_url(str(frame.url)),
                        "main": frame is page.main_frame,
                    }
                    for frame in page.frames
                ]
                rows.append(
                    {
                        "id": self._page_id(page),
                        "index": index,
                        "active": page is self._page,
                        "url": self._safe_url(str(page.url)),
                        "title": page.title(),
                        "frames": frames,
                    }
                )
            result: dict[str, Any] = {"ok": True, "action": "browser-pages", "pages": rows}
            if self._options.extension_paths:
                result["service_workers"] = [
                    {"url": self._safe_url(str(worker.url))}
                    for worker in self._context.service_workers
                ]
            return result

        return self._call(list_pages)

    def _lookup_page(self, page_id: str) -> Any:
        pages = [page for page in self._context.pages if not page.is_closed()]
        if str(page_id).isdigit():
            index = int(page_id)
            if 0 <= index < len(pages):
                return pages[index]
        for page in pages:
            if self._page_id(page) == page_id:
                return page
        raise ConfigError(f"unknown browser page {page_id!r}")

    def page_select(self, page_id: str) -> dict[str, Any]:
        def select() -> dict[str, Any]:
            page = self._lookup_page(page_id)
            page.bring_to_front()
            self._tap_bindings.clear()
            self._page = page
            return {
                "ok": True,
                "action": "browser-page-select",
                "page_id": self._page_id(page),
                "url": self._safe_url(str(page.url)),
            }

        return self._call(select)

    def page_close(self, page_id: str) -> dict[str, Any]:
        def close_page() -> dict[str, Any]:
            page = self._lookup_page(page_id)
            closed_id = self._page_id(page)
            page.close()
            self._tap_bindings.clear()
            self._ensure_active_page()
            self._page.bring_to_front()
            return {
                "ok": True,
                "action": "browser-page-close",
                "closed": closed_id,
                "active": self._page_id(self._page),
            }

        return self._call(close_page)

    def trace_start(self) -> dict[str, Any]:
        def start() -> dict[str, Any]:
            if self._trace_active:
                raise ConfigError("browser tracing is already active")
            self._context.tracing.start(screenshots=True, snapshots=True, sources=True)
            self._trace_active = True
            return {"ok": True, "action": "browser-trace-start"}

        return self._call(start)

    def trace_stop(self, path: str) -> dict[str, Any]:
        def stop() -> dict[str, Any]:
            if not self._trace_active:
                raise ConfigError("browser tracing is not active")
            destination = Path(path).expanduser().resolve()
            if destination.exists():
                raise ConfigError(f"browser trace destination already exists: {destination}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            self._context.tracing.stop(path=str(destination))
            self._trace_active = False
            return {"ok": destination.is_file(), "action": "browser-trace-stop", "path": str(destination)}

        return self._call(stop)

    def _control_state(self) -> dict[str, Any]:
        return {
            "offline": self._offline,
            "throttle": dict(self._throttle),
            "cors": [dict(rule) for rule in self._cors_rules],
            "mocks": [dict(rule) for rule in self._mock_rules],
            "proxy": dict(self._proxy) if self._proxy else None,
            "har_record": self._har_record_path,
            "har_replay": dict(self._har_replay) if self._har_replay else None,
        }

    def session_begin(self, session_id: str) -> dict[str, Any]:
        def begin() -> dict[str, Any]:
            if session_id not in self._session_baselines:
                self._session_baselines[session_id] = {
                    "storage_state": self._storage_state(),
                    "session_storage": self._session_storage(),
                    "url": str(self._page.url),
                    "controls": self._control_state(),
                }
            return {"ok": True, "action": "browser-session-begin", "session_id": session_id}

        return self._call(begin)

    def session_finish(self, session_id: str) -> dict[str, Any]:
        def finish() -> dict[str, Any]:
            baseline = self._session_baselines.pop(session_id, None)
            if baseline is None:
                return {
                    "ok": True,
                    "action": "browser-session-restore",
                    "session_id": session_id,
                    "restored": False,
                }
            controls = baseline["controls"]
            self._offline = bool(controls["offline"])
            self._throttle = dict(controls["throttle"])
            self._cors_rules = [dict(rule) for rule in controls["cors"]]
            self._mock_rules = [dict(rule) for rule in controls["mocks"]]
            self._proxy = dict(controls["proxy"]) if controls["proxy"] else None
            self._har_record_path = controls["har_record"]
            self._har_replay = (
                dict(controls["har_replay"]) if controls["har_replay"] else None
            )
            self._replace_context(
                storage_state=baseline["storage_state"],
                session_storage=baseline["session_storage"],
                target_url=baseline["url"],
            )
            result: dict[str, Any] = {
                "ok": True,
                "action": "browser-session-restore",
                "session_id": session_id,
                "restored": True,
            }
            if self._options.extension_paths:
                result["extension_state"] = "discarded"
            return result

        return self._call(finish)

    def close(self) -> None:
        if self._closed:
            return

        def shutdown() -> None:
            try:
                if self._trace_active and self._context is not None:
                    self._context.tracing.stop()
                if self._context is not None:
                    self._context.close()
            finally:
                try:
                    if self._browser is not None:
                        self._browser.close()
                finally:
                    self._playwright.stop()

        try:
            # Cleanup must not create a replacement page or depend on a live one.
            self._executor.submit(shutdown).result()
        finally:
            self._closed = True
            self._executor.shutdown(wait=True, cancel_futures=True)


class PlaywrightLauncher:
    def launch(self, url: str, options: WebLaunchOptions) -> WebConnection:
        if options.extension_paths and (
            options.browser != "chromium"
            or options.channel not in {None, "chromium"}
            or options.executable_path
            or options.service_workers != "allow"
        ):
            raise ConfigError("unpacked extensions require bundled Chromium and service_workers: allow")
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise DeviceError(
                "web support needs the optional Playwright dependency",
                code="web_driver_missing",
                hint="Install `android-ui-analyser[web]`, then run `playwright install chromium`.",
            ) from None

        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="aua-web-playwright")

        def start() -> tuple[Any, Any, Any]:
            playwright = sync_playwright().start()
            browser = None
            try:
                require_cancellable_driver()
                browser_type = getattr(playwright, options.browser, None)
                if browser_type is None:
                    raise ConfigError(
                        f"unknown web browser {options.browser!r}",
                        hint="Choose chromium, firefox, or webkit.",
                    )
                if options.extension_paths:
                    return playwright, browser_type, None
                launch_kwargs: dict[str, Any] = {
                    "headless": options.headless,
                    "args": _window_args(options),
                }
                if options.channel:
                    launch_kwargs["channel"] = options.channel
                if options.executable_path:
                    launch_kwargs["executable_path"] = options.executable_path
                try:
                    browser = browser_type.launch(**launch_kwargs)
                except Exception:
                    if options.browser != "chromium" or options.channel or options.executable_path:
                        raise
                    browser = browser_type.launch(
                        headless=options.headless, channel="chrome", args=_window_args(options)
                    )
                return playwright, browser_type, browser
            except BaseException:
                if browser is not None:
                    browser.close()
                playwright.stop()
                raise

        connection: PlaywrightConnection | None = None
        try:
            playwright, browser_type, browser = executor.submit(start).result()
            connection = PlaywrightConnection(
                executor,
                playwright,
                browser,
                browser_type,
                options,
                url,
            )
            connection.initialize()
            return connection
        except (ConfigError, DeviceError):
            if connection is not None:
                connection.close()
            else:
                executor.shutdown(wait=True, cancel_futures=True)
            raise
        except Exception as exc:
            if connection is not None:
                connection.close()
            else:
                executor.shutdown(wait=True, cancel_futures=True)
            raise DeviceError(
                f"could not start the web target: {exc}",
                code="web_target_unavailable",
                hint=(
                    "Run `playwright install chromium` (or configure channel: chrome), "
                    "check the URL, and retry."
                ),
            ) from None


__all__ = [
    "PlaywrightLauncher",
    "WebConnection",
    "WebLaunchOptions",
    "WebLauncher",
]
