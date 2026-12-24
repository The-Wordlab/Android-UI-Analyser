# Web app testing

The `web` platform tests websites, web apps and supported browser-based desktop surfaces through
the same semantic interface as Android and iOS: `analyze`, `has`, waits, stable-id actions,
screenshots, flows, maps and goal sessions. It uses the rendered DOM and accessibility semantics,
so application frameworks do not need a dedicated AuA integration. Console/network diagnostics
and agent-owned sessions belong to this shared web platform.

Choose a connection for the surface under test:

| Surface | Connection | Session behavior |
|---|---|---|
| HTTP(S) websites, local development apps, SPAs and PWA pages | `isolated`, with `browser: chromium`, `firefox` or `webkit` | Separate leased contexts for concurrent agents; storage/network controls and traces |
| Your own logged-in Chrome | `existing-chrome` | A tab AuA opens in your Chrome profile |
| An existing Chromium browser or Electron window exposing local CDP | `existing-cdp` | One exact HTTP(S)/file page, preserving the running app |

All three paths return the same AuA elements and action observations. CDP attachment is one
transport within web support. Other desktop wrappers and embedded WebViews need a compatible
automation adapter; rendering HTML alone does not make them attachable. Native dialogs, custom
app URL schemes and guest WebView targets are outside the current CDP contract. On a Mac,
check `desktop_access()` for native pickers in a visible app. Ask before opening setup or
driving the [named Mac window](macos.md). Never repeat an uncertain web click on the desktop.

## Install and start

Run `./install.sh --with-web` to install the global CLI and its Chromium build.
The Claude and Codex plugin launchers include the web driver. An attached Chrome
tab needs no browser download. To add dedicated Chromium to a pinned plugin,
use that plugin's `AUA_SPEC` and `UV_PYTHON` from `.mcp.json` with
`uvx --python "$UV_PYTHON" --from "$AUA_SPEC" playwright install chromium`.

For a development environment, install the optional Python transport and use
the same interpreter for its browser download.

```bash
uv pip install -e '.[web]'
python -m playwright install chromium
```

The `web` extra installs Playwright 1.66 or later, which `existing-chrome` needs; cancellable
reads alone work from 1.63. AuA supports the reorganized 1.65.2
transport without requiring the older private `Connection._abort` method. The public sync
wrappers retain version-specific defaults and handle conversion; deadline cancellation drains
the corresponding protocol replies before returning.

The 1.65.2 compatibility repair was checked with an isolated local fixture through AuA:
session start, stable-ID increment with confirmed arrival, iframe discovery and bounded wait,
an absent-predicate timeout, subsequent uncached read, and session cleanup. Screenshots were
inspected. Regression coverage includes older-version rejection and cancelled reply draining;
the local full suite passed 7,383 tests (19 skipped, five expected failures).

If Google Chrome is already installed, `channel: chrome` uses it and the separate browser
download is unnecessary. Select a URL as the target:

```bash
aua --platform web --serial https://example.test/app doctor
aua --platform web --serial https://example.test/app --format compact analyze
aua --platform web --serial https://example.test/app tap-and-analyze --rid continue
```

As with every AuA global option, `--platform` and `--serial` go before the subcommand. For a
project, configuration is less repetitive:

```yaml
device:
  platform: web
  serial: https://example.test/app

platforms:
  web:
    browser: chromium          # chromium | firefox | webkit
    headless: true             # false opens a visible browser window
    viewport_width: 1280
    viewport_height: 800
    # channel: chrome          # use an installed Chrome build
    # storage_state: ~/.config/aua/test-state.json  # dedicated browser only, keep private
    # ignore_https_errors: false
    # bypass_csp: false
    # service_workers: allow       # allow | block
    # proxy_server: http://127.0.0.1:8080
    # proxy_bypass: localhost,127.0.0.1
    # proxy_username: fixture
    # proxy_password_env: AUA_WEB_PROXY_PASSWORD
```

`platforms.web.url` is an alternative to `device.serial`. AuA accepts only absolute HTTP(S)
URLs and refuses credentials embedded in a URL. Do not put secret query parameters in the target
URL: target identities appear in local lease and journal metadata. Use a private Playwright
`storage_state` file for authentication.

## Verify a web action in one call

Start with `aua --platform web --config /absolute/path/to/qa.yaml mcp --tool-profile web-compact`.
Use `session_start` once with the goal and page URL. Choose a verified route or a
saved flow when it matches the current page. For an individual save, send a
`tap_and_analyze` call with the button ID from the latest observation.

```json
{"id":"el:<returned-id>","until":"text:Saved,!text:Saving"}
```

Choose a **new, specific** success label. A label that was already present can
satisfy a wait before the page changes. Use `rid:` for a test ID or `text:` for
visible text. The terms are combined with AND. Escape a literal comma as `\,`
(`\\,` in JSON). A negative condition alone cannot confirm a destination.

1. Check `observation_contract.readiness`. Only `ready` confirms the expected outcome.
   `not_checked` means you gave no destination test. AuA listens for up to 500 ms
   for late feedback on quiet clicks, within the action budget. Use the returned
   changes and reusable controls directly when they answer your question.
   The action's `ok` field describes dispatch. For `unmet` or `unconfirmed`, inspect
   the returned status, `change`, `await_terms` and `browser_issues`. Use `browser_logs`
   for details. Verify a disconnected action before attempting another submission.
2. Use `new_controls` or the full ordered `observation.elements` when `reusable` is
   true. A nested text label and its owning button can describe the same control.
   Ambiguous labels, busy rows and clipped controls stay out of the suggestions.
3. Use `scroll_and_analyze(direction="page-down",id="<panel-id>")` for later
   rows or `page-up` for earlier rows. A visible child ID can anchor its panel.
   Use `scroll_to_and_analyze` when you know the target label. The original
   `up` and `down` arguments still describe finger movement.
4. Include `phase_done` with the next call and `session_finish` at the end.
   `full_result=true` on a supported tool requests its regular response.

The CLI equivalent is `aua --platform web --config /absolute/path/to/qa.yaml
click-and-analyze "$button_id" --until 'text:Saved,!text:Saving'`. For repeated
shell actions, the [native client](../native/aua-fast/README.md) can send the
gesture and its check in a single request to a warm daemon. Set a private
per-worker `AUA_DAEMON_SOCKET` before starting the session and keep it throughout.
For attached work, `AUA_FAST_REQUIRE_DAEMON=1` prevents falling back to a
second client. `AUA_FAST_COMPACT=1` requests the compact response.

### Upload local files

```sh
aua upload-and-analyze --text "Add photo" /Users/me/a.png /Users/me/clip.mp4
aua upload-and-analyze --rid hidden-input-id /Users/me/a.png
aua upload-and-analyze --point 412,733 /Users/me/a.png --until "text:Uploaded"
aua upload-and-analyze --rid hidden-input-id --clear
```

MCP `upload_and_analyze` takes `files` and the same targets. AuA never leaves a native
file window open, because it takes the page's file request before the browser shows one.

- A file input, its label, or an element holding exactly one file input is set directly.
- Any other control is clicked once. If the page asks for no file, the error
  `web_no_file_chooser` carries the current screen and is not safe to repeat.
- `--rid` also finds an input the page hides, by id, test id or form name. Without a
  target, the page must have exactly one file input.
- Folder inputs are refused. Pages that call `showOpenFilePicker()` or accept only
  dropped files are not supported.

AuA first checks, outside the page, that the browser can read the paths. If it can, only
the paths are passed. If not, AuA copies the contents into the page in small pieces, up to
256 MB in total. Microsoft's extension needs this copy unless you turn on **Allow access
to file URLs** for it in `chrome://extensions`.

The result lists names and sizes and says whether the page received them. It does not prove
that a server stored them. Paths and the resulting screen are redacted in the journal and
left out of recorded flows. A remote MCP client can only use files inside its workspace,
its uploads and `remote.input_roots`.

### Unnamed buttons

If you expect icon-only controls, add `"with_icons":true` to the same MCP call.
The optional PNG maps to `icon_sheet.tiles` (under `result` in agent-response mode).
Use the corresponding element ID. Tile numbers are local to the picture. The preview
reuses the final observation and skips unconfirmed, protected, blank or ambiguous
controls. It makes no separate request to a vision provider. The calling agent can
see those pixels, so leave this option off for sensitive pages.

## Compare two links or follow a short path

In an active browser session, send one MCP `session_walk` request for two
known, reversible destinations or a sequence of up to four steps. For example,
use `{"steps":["News","Books"],"compare":true,"with_image":true}` to compare
the destinations side by side. Do this only when both links are safe to visit.
Back cannot undo a server change. See [short navigation](short-navigation.md)
for menu selection, local model assistance, video and stop conditions.

## Connections and sessions

On a page with labelled controls, automatic text recognition waits up to 500 ms by
default after capturing the image. Adjust `timeouts.hierarchy_ocr_ms` in the top-level
configuration for slower machines. The vision timeout and any shorter read deadline
still apply. If recognition stalls, AuA returns the DOM and skips additional hierarchy
OCR jobs until the worker finishes. It discards late text. When the DOM has no labels
or you explicitly request OCR, recognition can use the full vision timeout.

The warm daemon owns the browser, its signed-in state, and its published element handles.
`inspect` and `resolve` read that same context; they refuse rather than launch an empty browser
when the session daemon is unavailable. `inspect` accepts both published `el:` handles and legacy
numeric IDs.

An idle visible browser stays open for 30 minutes to allow human sign-in and verification;
headless browsers retain the five-minute idle limit. `daemon.idle_ttl_s` overrides either limit
(seconds, `0` disables expiry). `session finish` still cleans up the owned browser immediately;
extend the timeout for a long handoff rather than repeatedly reloading a login form.

### Parallel isolated sessions

For concurrent agents, configure the destination with `platforms.web.url` and omit
`device.serial` / `--serial`:

```yaml
device:
  platform: web
platforms:
  web:
    url: https://example.test/app
    headless: false
    context_slots: 4
```

Run `aua --config /absolute/path/web.yaml session start --goal "Check the catalog" --headed`.
Each slot is a separate browser context in its own warm daemon. AuA's normal lease registry
assigns a free slot to the calling agent and keeps later commands on that target. The session
records its owner and target; finish releases only that lease. Start each agent with a distinct
agent process, or the usual per-worker `AUA_CACHE__DIR` when workers share an ancestor process.
Keep the default shared lease registry. Do not impersonate an owner or force another agent's lease.
A web lease its agent has not used for `teardown.emulator_idle_stop_s` (20 minutes by default,
`teardown.virtual_target_idle_stop_s` overrides it, `0` turns it off) frees by itself, even while
that agent's process still runs; the next `session start` takes it, and the idle agent's next
command fails with `device_leased` until it starts a session again.

Increase `context_slots` if the pool is full, or wait for a session to finish. Slot identities are
stable for a configured URL, even when the page navigates. A URL passed as `--serial` remains an
explicit, exclusive target for backward compatibility. Attached modes below are also exclusive;
they never create a replacement window when the configured target is leased.

When an isolated slot is reclaimed after an abandoned session, AuA creates a fresh runtime before
the new agent's first observation. The previous agent's storage, network controls and diagnostic
buffer do not carry over. Attached modes reconnect their transport while preserving the user's
existing app or browser profile.

### Unpacked Chromium extensions

To test a locally built Manifest V3 extension, add one or more unpacked directories to a
task-specific isolated config:

```yaml
device:
  platform: web
platforms:
  web:
    url: https://example.test/app
    extension_paths:
      - /absolute/path/to/extension/dist
    headless: true
```

Each directory must contain `manifest.json`. Relative paths resolve from AuA's working
directory; absolute paths make daemon launches repeatable. Paths containing commas are refused.
Run `playwright install chromium`: extensions use Playwright's bundled Chromium with its
`chromium` channel, which supports extensions in headless mode. Installed Chrome/Edge, custom
executables, Firefox/WebKit, `existing-chrome`/`existing-cdp`, and `service_workers: block` are refused.
The launch mechanism follows [Playwright's extension support](https://playwright.dev/python/docs/chrome-extensions).

Start with `aua --config /absolute/path/aua-extension.yaml --platform web session start --goal
"Verify the fixture extension"`. Use ordinary stable-ID actions, assertions and capture evidence.
`browser pages` also reports `service_workers` URLs for running extension workers. Copy the
extension ID from `chrome-extension://<id>/worker.js` and use `open-and-analyze
chrome-extension://<id>/popup.html` (with the actual popup path from the manifest) to inspect
the popup as a page. This tests its document, not the browser toolbar button. An extension
without a background worker has no worker row; its content scripts and any tabs it opens are
still usable through the normal AuA surface.

AuA asks the Playwright driver to create and own a unique temporary persistent profile. No
profile-path option is accepted, and the user's browser profile is never opened. Closing the
context, stopping the daemon, or disconnecting the client removes the owned profile. Normal
actions retain the extension's login/storage for the warm daemon's lifetime.

`session finish` restores the starting **web** storage/URL/controls in a fresh profile and
reports `extension_state: discarded`; it does not snapshot `chrome.storage`. `browser reset`
and `browser storage-clear --kind all` also discard extension state. To prevent surprising
logout, storage import, cache clear, dynamic proxy changes, and HAR controls are refused in
extension mode because they recreate the context. Configure startup `storage_state` or proxy
before starting the session. Screenshots, traces, logs, offline/throttling, CORS, and request
mocks remain available; service-worker requests can bypass page routing.

### Extension attachment

Use the extension mode when a task needs a login or browser state that already exists in your
normal Chrome profile. Isolated Playwright remains the default and is still the right mode for
repeatable QA, storage/network controls, and untrusted automation.

AuA attaches through Microsoft's [Playwright Extension](https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm)
and needs `android-ui-analyser[web]` (Playwright 1.66 or later; no browser download). Install the
extension in the Chrome profile AuA should use; `aua browser extension install` opens its Web
Store page. With permission to attach, start a local session directly.

```bash
aua --platform chrome open-and-analyze https://example.com/ --until 'text:Example Domain'
aua --platform chrome session finish
```

In local MCP use `session_start(platform="chrome", url="https://example.com/", goal="Check the heading")`.
The shortcut keeps the default isolated web mode for other sessions. To configure a profile explicitly, use

```yaml
device:
  platform: web
  serial: existing-chrome

platforms:
  web:
    connection: existing-chrome
    url: https://example.com/
    chrome_profile: Default      # the folder chrome://version shows at the end of Profile Path
    attach_timeout_ms: 30000
    action_timeout_ms: 5000
    click_timeout_ms: 1800
```

On session start AuA opens `url` in a fresh tab. When prompted to approve the connection,
leave every existing tab and group unselected so the extension supplies one blank tab in an
**AuA** group. AuA stops if the extension supplies zero tabs, multiple tabs or a nonblank tab.
Chrome may resize the page area when it shows the debugger notice. AuA watches the
blank tab for up to 300 ms so that change can finish before the site loads. It checks
tab ownership again before navigation. This runs once per attachment and leaves the
browser's zoom and display settings alone.
Keep the same session and use `aua open-and-analyze <url>` to visit other pages. Initial navigation waits
for DOMContentLoaded. Check the observation contract or assert a visible result before acting.
`attach_timeout_ms` is capped at 45 s.

Chrome asks you to approve every new connection. To skip that, export the token the extension
shows as `PLAYWRIGHT_MCP_EXTENSION_TOKEN` in the environment AuA runs in (for example your shell
profile). AuA then connects without asking. Never put the
token in AuA's config. On macOS AuA hands the connect page to Chrome through Launch Services
(`open -a "Google Chrome"`), because a Chrome that a terminal starts cannot read its own profile.

To keep working in your selected tab, start with
`aua --platform chrome open-and-analyze URL --background` (local MCP
`session_start(platform="chrome", url=..., goal=..., desktop_fallback=false)`).
Use an already running Chrome 158.0.8127.2 or newer, Playwright Extension 0.5.0
or newer and an extension token. Otherwise Chrome can take focus or ask for approval.
The [background mode](https://github.com/microsoft/playwright/blob/main/packages/extension/README.md#working-in-the-background)
uses the same signed-in profile. The tab remains in the tab strip and Chrome can
slow down its animations. AuA keeps browser recovery enabled and skips Mac desktop
control, which requires a selected tab. Set this option only at session start.

`session finish` and daemon shutdown try to close the original tab. Token-assisted sessions
also request extension cleanup on disconnect, including popups opened from that tab. They use
an ungrouped tab so dragging a personal tab into a group cannot enroll it in cleanup. Keep
personal work in independent tabs. Interactive approval leaves group cleanup disabled because
the picker can include existing tabs. If the driver loses the target, finish reports when
closure is unconfirmed. Check `cleanup[].result.tab_close_confirmed` on the
`browser_session_restore` entry. Verify the last action before starting another session. AuA never
replays the action or picks another tab based on its address.

Chrome can briefly report a closed target while the tab remains open. On the
same connection, AuA allows up to 1,200 ms of the remaining read budget for
the extension to return a single matching page. One later passive read can
accept a delayed return for up to 200 ms. AuA checks the origin, a navigation
entry for the original document and its time origin in Playwright's isolated script world.
An identical URL by itself is insufficient. AuA discards old element handles
and can repeat a passive read on the recovered page.

Use `aua --platform chrome browser logs --kind browser_detached` before
finishing the session. The event history remains readable if the debugger
loses the page. A `browser_reattached` event means AuA verified the same
document. A `browser_reconnecting` event records a cleanup request before
a replacement attempt. Only `browser_recovered` confirms a new tab reached
the expected destination. Check `truncated` and `buffer_overflow` before
drawing conclusions from missing events.

If a frame interrupts a completed navigation and the original document stays
unavailable, a token-assisted session can open the observed destination in a new
AuA tab. AuA requires a main-frame route change on its own page, a same-origin
display path, and no competing tab. AuA disconnects its old extension client to
request tab cleanup **before** connecting again. It accepts a single fresh blank
tab and makes a new page request.
It never repeats the click. It skips unchanged URLs, form and dialog controls,
non-GET navigations and ambiguous targets. In-memory state such as scroll position
may be lost. Prefer the new observation and its handles. Chrome handles removal
asynchronously, so AuA reports the old tab's closure as unconfirmed.

Local Chrome sessions on macOS automatically use existing Accessibility permission.
AuA keeps its tab visible in this mode. It never prompts for or changes OS permissions.
Without that permission, Chrome still works through the extension. To keep the
session browser-only, use `--background` or its alias `--no-desktop-fallback`.
Use `--desktop-fallback` (`desktop_fallback=true`) only to require the permission at startup.
If a new frame coincides with debugger loss after a click, AuA can return controls
from the original Chrome window and web area. It checks their identity and address
again before each read. A new, explicit click can press a verified Close, Cancel or
Dismiss button in one dialog. No screen pixels, typing or general desktop controls
are available through this path. If identity changes, stop and verify the last
action. Finish before attaching again.

If a semantic click loses its reply, AuA also checks for a trusted click on
the intended control and point. This check is temporary and records no page
content. Delivery alone cannot confirm a save. Use `until` to verify the result.
For `web_click_unconfirmed`, inspect `error.observation` when available.
AuA keeps `retry_safe: false` even when the new screen looks correct. It can
look up an `el:` handle once more if the driver confirms that the connection
was restored before any input was attempted.
For `web_target_closed` or `web_extension_disconnected`, check the original
tab before starting a new session.

An [embedded frame from another extension](https://github.com/microsoft/playwright/blob/main/packages/extension/README.md#troubleshooting)
can disconnect the debugger even when a click succeeds. A frame event alone
cannot identify the cause. If AuA saw a dialog before losing the live view,
`dialog_observed` records that fact without retaining its text or controls.
Check the current state in the original tab. Never repeat the click to
reconstruct the dialog. With the user's permission, a separate browser profile
can help isolate a conflict without changing their everyday settings.

Password managers add such frames to many sign-in pages. The Playwright Extension does not
offer that tab again, even after it moves on, so AuA cannot re-attach. To continue, let the
user finish the page in the tab. Then finish the session, which closes the tab when a token
is set, and start a new one at the page that follows. Chrome keeps the sign-in.

For an action with `--until`, `ok: true` alone confirms dispatch. A timeout
with `observation_present: false` leaves arrival unverified. Look for
`await_outcome: satisfied` and a fresh observation containing a control unique
to the destination. Use a single uncached read if the action returned no
screen. A modal can open without changing the address. When a dialog already
has controls and `--until` asks for a choice that loads later, AuA returns
as soon as the choice appears. It needs one second of stable dialog content
before declaring a mismatch. A shorter caller deadline still takes priority.

When a native modal or a focused ARIA modal opens, the observation includes
its controls and embedded frames. Background controls return when the modal
closes. Focusable dialog containers are never offered as choices. When a
new modal has at most one usable control, AuA watches for late choices for
up to 450 ms, returning early once it sees more controls. This check occurs
only on the first observation. Modeless panels keep surrounding controls
visible. In existing Chrome,
AuA allows up to 200 ms on the first observation of a new modal for embedded
content to move its controls, then reads the positions again. This check
respects the caller's deadline.

**Background recording** is off by default for both attached modes. AuA still
checks the live DOM before a click, reads pixels for visual evidence when needed
and can return a screenshot of the resulting page. To opt in to the rolling
recorder, set both `capture.enabled: true` and `capture.attached_browser: true`.
The isolated browser keeps its usual recording defaults. The session evidence
setting controls exported artifacts separately from the recorder.

On high-resolution displays, AuA captures native pixels from the Chrome
extension and resizes the result locally to the coordinates of the visible
page. A capture during a window resize can be unavailable. Browser screenshots
preserve the current caret and animation state, so two screenshots may differ
while an animation is running.

Attached mode intentionally has a narrower authority boundary:

- AuA drives only the tab it opened. Your other tabs are never touched, and `browser pages`
  reports only that tab.
- AuA cannot export/clear storage or cache, read cookies, reset the profile, change
  offline/throttle/proxy/CORS rules, mock traffic, record HAR, or start a Playwright trace. Those
  calls return `platform_capability_unsupported`. The extension itself also refuses cookie writes
  and permission grants.
- Goal sessions do not snapshot or restore the personal profile. Maps retain AuA's existing
  redacted structural skeleton; dynamic page content and form values are not made durable.
- Page actions are real user actions. Review any operation that posts, sends, buys, deletes,
  follows, or otherwise changes external state just as you would when driving the UI yourself.
- Chrome's own pages (`chrome://`), the Chrome Web Store and other extensions' pages are out of
  reach of every extension; use `aua --platform macos` for those.

### Existing Electron or Chromium window

Enable a loopback remote-debugging port when starting the app, for example
`electron . --remote-debugging-port=9222`, then configure:

```yaml
device:
  platform: web
platforms:
  web:
    connection: existing-cdp
    cdp_endpoint: http://127.0.0.1:9222
    # Required if several eligible windows are open; an exact URL, not a navigation request:
    page_url: file:///absolute/path/to/example-app/index.html
```

Use the same `session start`, semantic actions and `session finish` commands. AuA reuses the
running app's window, preload bridge, login and workspace. It does not launch or restart the app,
open pages, change its viewport, restore storage, or close it at finish. Exactly one matching
HTTP(S)/file page is required; ambiguous or missing windows return a typed error. Once attached,
the connection stays on that page even when other windows open; closing it fails subsequent
actions instead of switching to another window. `browser pages` reports only the selected page.
Screenshots use CSS pixels to match DOM bounds on Retina displays.

The endpoint identifies one exclusive lease, regardless of the selected page. This avoids agents
changing different windows backed by the same app state concurrently. Network/storage mutation,
traces, native dialogs, recording and Electron guest `<webview>` targeting are not provided by this
attachment mode. Console and network diagnostics cover renderer browser activity; main-process
logs, Node requests and child-process output need separate instrumentation.

## Perception stack

In isolated mode, Playwright owns browser launch, navigation, input, and the native viewport
screenshot. Extension and CDP attachment use Playwright against the attached page. Both provide navigation, trusted input, a DOM snapshot and the native
viewport screenshot. AuA then uses the same layered perception stack as
its device adapters:

1. A DOM/ARIA snapshot supplies roles, accessible names and descriptions, visible text, state,
   stable test ids, parent relationships, and viewport-clipped bounds.
2. AuA normalizes those nodes into its existing response model and stable selector history.
3. `analyze --source auto` can reuse AuA's configured OCR, detector, and grounding providers on
   the Playwright screenshot for canvas, WebGL, image text, or incomplete accessibility markup.
4. The merged observation feeds the same memory, maps, flows, waits, and session evidence used by
   Android and iOS.

This split is deliberate: browser-native semantics stay the cheap primary source, while pixel
vision remains a fallback rather than replacing exact DOM evidence. Chromium-specific DevTools
features are not required, so the core contract also works with Firefox and WebKit.

## What AuA sees

- AuA intersects each element with the viewport and its clipping containers. Fully clipped
  descendants and transparent subtrees are omitted from the hierarchy used by `has` and waits.
- A semantic tap checks which control can receive the pointer. If the center is covered, AuA
  looks for an exposed point. The hierarchy marks a blocked control with `pointer_blocked`.
  Tapping it returns a failed action so the caller can inspect or dismiss the obstruction. Explicit `--point` taps use the supplied coordinates.
- `data-testid`, `data-test-id`, `data-test`, then HTML `id` become `resource_id`, so `--rid`
  produces the same stable `rid:…` identities used on Android and iOS.
- Visible text, form values/placeholders, associated labels, `aria-label`, roles, enabled/focused,
  checked/selected, password, and scrollable state map into the canonical element schema.
- A container that overflows along one axis only is a scroll target for that axis only. A wide
  `<pre>` or table that scrolls sideways does not catch a `scroll`, `scroll-to` or `swipe` going
  up or down the page; a sideways swipe still scrolls it.
- AuA traverses open shadow roots. Isolated and CDP sessions also traverse visible iframe
  documents and map their controls through each frame’s content box into page coordinates.
  `browser pages` reports the frame URL/name alongside each tab.
- Screenshots use the browser viewport at device scale factor 1, so DOM bounds and screenshot
  pixels share one coordinate space.
- `screen.package` is the page hostname and `screen.activity` is its path/query, preserving the
  existing output contract without exposing the complete URL as app identity.

AuA intentionally keeps its semantic selector contract rather than exposing CSS/XPath. Test ids,
accessible names, and visible text make flows portable and force the tested page to remain usable
through its accessibility surface.

## Browser lifetime and authentication

The default warm AuA daemon owns the browser context, so successive commands in one session share
page state, cookies, session storage, and local storage. The context is isolated and discarded when
the daemon/runtime closes. If daemon mode is disabled, each standalone CLI invocation starts at the
configured URL; use one `flow run` call for a multi-step journey.

In an isolated browser, `platforms.web.storage_state` accepts a plain Playwright
state file or an AuA test browser export. An AuA export also restores the tab's
session storage before the first page script. The configured start URL must
match the saved scheme, host and port. Its path may differ. The restore runs
once per new context. Reloading after sign-out leaves cleared tab values alone.
An explicit `browser storage-import` of an AuA file opens its saved address.

For manual sign-in, use a dedicated visible browser with a test account.
Disable recording and avoid traces and HAR capture while entering credentials.
After signing in, use the same session or explicitly save its state before
`session finish` to seed a separate headless test. Keep state files outside
source control and logs. They may grant access to the entire test account.
Delete them after use. Some sites require a fresh sign-in in a new browser.
Attached Chrome and CDP tabs do not support storage export.

AuA does not update the seed file. A goal session snapshots cookies, local
and IndexedDB state, session storage, the current URL and AuA browser controls.
`session finish` recreates the context from that baseline and clears the HTTP
cache. A reset also reuses the configured seed. Remove the setting to start
with a clean context.

Snapshots also preserve the origin-private file system (OPFS) in Chromium and Firefox. Playwright's
ephemeral WebKit contexts do not support OPFS; AuA omits it there while preserving cookies,
local/session storage and IndexedDB. Tests that require OPFS need a browser that provides it.

## Browser lab controls

### Diagnostics included with observations

Every browser `analyze` response includes `meta.browser_diagnostics`; actions such as
`tap-and-analyze` include it in `observation.meta`. It carries ordinary console messages,
JavaScript errors, requests, HTTP statuses and failed requests, including cross-origin calls.
It survives compact/delta output and the default action projection. No separate `browser logs`
call is needed for this summary.

Standalone reads cover the preceding 30 seconds; actions cover their own window, including an
adopted `--until` wait. Windows can overlap so intermediate polls cannot consume evidence needed
by the final response. Only events observed after attachment are available. The default limit is
20 events (`logs.limit`, bounded to 100), prioritizing failures, with 500-character string fields.
`total_count`, `omitted_count` and `truncated` describe the retained window; `buffer_overflow`, when
available, signals older events lost from the transport buffer. Empty summaries confirm a
successful read; `unavailable` or `omitted` indicates missing diagnostics, not a silent app.

`logs.enabled: false` / `--no-app-logs` disables this enrichment. Request bodies and headers are
excluded, URL queries/fragments are stripped by the browser transport, and session evidence
bundles retain counts rather than raw console/network text. Existing native `app_logs` behavior
is unchanged.

### Waiting for browser events

Use `until="text:Saved,net:POST /drafts=201"` to require both the updated
page and a completed exchange. The path is a substring. Method and status
are optional. The browser checks the request after its body finishes and
needs no external proxy. `log:Draft submitted` checks console messages,
page errors and request failures. Use `browser_logs` with kind
`request_finished` to inspect completion metadata.

An action can see events from the moment of dispatch, even if a console
message preceded the driver's return. Requests already in flight cannot
confirm a new click. A standalone wait can watch an earlier request finish.

For repeated clicks, an old "Saved" label can stay visible during a new
request. AuA waits through a busy indicator and allows briefly for a disabled
submit control. If the condition already held and the page stays unchanged,
`await_outcome` reports the literal match while `observation_contract.readiness`
is `unconfirmed`. Check the actual request path and expected HTTP status in
the original action whenever the text alone cannot establish a new result.
Use a specific path and visible result because other activity in the same
tab can match broad terms. Incomplete history cannot prove an event was absent.

### Explicit inspection and controls

`aua browser --help` exposes the browser-specific layer while ordinary UI commands retain the
same Android/iOS response model:

```bash
aua browser status
aua browser logs --kind console --kind page_error
aua browser storage                         # names/metadata only
aua browser storage --include-values        # explicit sensitive-value opt-in
aua browser storage-export ~/.config/aua/test-state.json  # use your own private directory
aua browser storage-clear --kind local --kind indexeddb
aua browser cache-clear

aua browser offline                         # `online` restores connectivity
aua browser throttle --latency-ms 200 --download-kbps 750 --upload-kbps 250
aua browser cors-add --origin https://app.example.test --host api.example.test
aua browser proxy-set http://127.0.0.1:8080 --password-env AUA_WEB_PROXY_PASSWORD

aua browser har-start .aua/checkout.har     # stop writes the HAR
aua browser har-replay .aua/checkout.har --not-found abort
aua browser mock-add '**/api/orders' --status 201 --body '{"id":"fixture"}'
aua browser pages                           # page-1, page-2, frames…
aua browser page-select page-2
aua browser trace-start                     # stop into a Playwright trace.zip
```

The equivalent MCP surface is grouped into `browser_status`, `browser_logs`, `browser_storage`,
`browser_network`, `browser_cors`, `browser_proxy`, `browser_har`, `browser_mock`, `browser_pages`,
and `browser_trace`. Both interfaces call the same Engine operations.

For agents working on web apps, start a focused MCP server:

```bash
aua --platform web --config /absolute/path/aua-web.yaml mcp --tool-profile web
```

For agents that repeatedly read and interact with a page, select `--tool-profile web-compact`
or set `AUA_MCP_TOOL_PROFILE=web-compact`. This profile keeps the session, actions, checks,
map lookup, saved flows and all browser tools. It retains every element row,
stable ids, control states, duplicate-label bounds, OCR confidence and failed checks.
Default flags and nulls are omitted. Use `analyze_screen(full_result=true)` for the
regular view with coordinates and extra metadata.

Start once and reuse the returned observation. If a reviewed flow fits, call
`flow_run(name=...)` and inspect its step and arrival evidence. A flow with no
declared arrival can finish successfully without proving a particular destination.
Otherwise use `tap_and_analyze(id=..., until="text:Saved")` or an equivalent action.
Read the resulting observation and readiness before continuing. Pass `phase_done`
with the next call when a checkpoint is satisfied. End with `session_finish`.

### Reading one action result

- `ok` describes dispatch. Check `await_outcome` for a requested effect and
  `observation_contract.reusable` before using ids. A fresh frame can show a failed save.
  `not_checked` makes no claim that the destination matches your goal.
- The compact response lists up to four newly visible controls under `new_controls`.
  These are shortcuts into the full ordered observation. Check their context before acting.
  Ambiguous labels, disabled or covered controls, and uncertain frames get no shortcut.
- `browser_issues` summarizes warning and error events and HTTP error codes in the
  observed window. Events can be unrelated to the action. An incomplete window can
  miss earlier failures. Review `observation.meta.browser_diagnostics` or request
  `browser_logs` with a time or kind filter when more detail is needed.
- Compact MCP includes a new DOM read after a tab selection, tab close or proxy change.
  Discard ids from the previous page. Dynamic proxy changes recreate the isolated context
  and reload its URL. Keep proxy secrets in the server environment and use `password_env`.
  Attached Chrome does not allow context replacement.

Targeted clicks use `platforms.web.click_timeout_ms` (1800 ms by default). An explicit
`action_timeout_ms` also sets the click budget unless you override both. A click timeout
returns `web_click_unconfirmed` with `retry_safe: false`. Check the expected result or logs
before acting again. The timeout covers the driver click. Arrival, application response
and evidence collection have separate budgets. Browser and extension page screenshots
wait up to 600 ms, or the shorter configured action timeout. If pixels are late the
semantic read can still succeed, with `meta.image_unavailable` explaining the missing image.
Check browser state after an interrupted action before considering a retry.

The `web` tool profile advertises session lifecycle, semantic UI actions and assertions,
screenshots, map/flow navigation and browser controls. It omits native device administration,
Android accessibility actions, app databases, helpers and other unrelated tool schemas. The
smaller catalogue reduces the context an agent processes each turn. Actions still return their
post-action observation; use it instead of calling `analyze_screen` again.

In an MCP client, append `"--tool-profile", "web"` to the server's `args`, or set
`AUA_MCP_TOOL_PROFILE=web` in its environment. The CLI option wins over the environment. The
default remains `full`, including when `--platform web` is selected, so existing clients keep
their complete catalogue. Restart the server/client session after changing profiles; a cached
call to a tool omitted from the active profile returns `tool_profile_unavailable` without
dispatching. The profile does not select the platform or grant capabilities: use `--platform web`
or a web config, and unsupported adapter operations retain their explicit capability errors.

- Logs include console records, page exceptions, requests, responses, failed requests, and
  WebSocket opens. They also feed AuA's existing `device.logs`/per-action diagnostic path.
- Storage inspection covers cookies, local/session storage, IndexedDB, CacheStorage, and service
  worker registrations. Values are withheld unless explicitly requested. Exports refuse to
  overwrite a file.
- CORS handling is scoped to target host globs and an allowed origin. It rewrites only matching
  responses/preflights; AuA never launches Chrome with global web-security disabled.
- Proxy changes recreate only this isolated browser context and preserve its storage/session
  state. Passwords are accepted through an environment-variable name, never printed in status.
- Bandwidth limits use Chromium DevTools. Firefox/WebKit support offline and latency controls but
  return an explicit unsupported-capability error for bandwidth limits.
- HAR replay and request mocks are deterministic context routes. Network status reports rule
  metadata but omits mock bodies and proxy secrets. HAR/storage exports may contain credentials
  or private response data; keep them outside git and publish only after sanitizing.
- `browser reset` returns storage and every control to configured startup state. `session finish`
  restores the state captured at session start instead.

## Capabilities and current boundary

| Works | Explicitly unsupported |
|---|---|
| `ui.tree`, `ui.input`, `ui.screenshot`, `device.logs` | app install/uninstall/lifecycle and private app files |
| `app.links` for HTTP(S), URL-aware maps/flows, iframe DOMs, popups/tabs | device shell, recording, clipboard and location |
| cookies, local/session storage, IndexedDB, CacheStorage, service workers | native database/datastore and feature-flag services |
| offline, throttle, scoped CORS, context proxy, HAR and request mocks in isolated mode | profile-wide storage/network controls in attached mode |
| browser traces and shared AuA screenshots/OCR/detection/grounding | physical-device controls and native radio profiles |
| Chromium, Firefox, WebKit isolated; existing Chrome/Chromium tab on macOS/Linux | Chromium-only bandwidth shaping when using Firefox/WebKit |

Unsupported operations return `platform_capability_unsupported`; web never imports or falls back to
Android tooling. Browser-only operations are declared named runtime capabilities and fail clearly
when another adapter does not provide them.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `web support needs the optional Playwright dependency` | Install `android-ui-analyser[web]` in the environment that owns the `aua` executable. |
| `Executable doesn't exist` or browser launch fails | Run `playwright install chromium`, or configure `browser: chromium` and `channel: chrome` for installed Google Chrome. |
| Every command starts from the initial URL | Keep the default daemon enabled, start a goal session, or put the journey in one `flow run`. |
| A control has no stable `rid:` | Add `data-testid` or an HTML `id`; text/ARIA labels still receive semantic stable keys. |
| A service worker bypasses a mock/HAR rule | Configure `service_workers: block` for deterministic request interception. |
| Bandwidth throttling is rejected | Use Chromium, or keep only `--latency-ms` on Firefox/WebKit. |
| `web_extension_unavailable` | Install the Playwright Extension in the configured `chrome_profile` and approve AuA when Chrome asks, or export `PLAYWRIGHT_MCP_EXTENSION_TOKEN`. |
| `web_extension_tab_missing` | When approving AuA, leave existing tabs and groups unselected. The extension must supply one blank tab. |
| `web_extension_disconnected` or `web_target_closed` with existing Chrome | A debugger disconnect can leave the tab visible. Finish the current session, check the last action and any remaining tab before starting another. |
