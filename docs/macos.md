# Mac apps (`--platform macos`)

AuA uses [Peekaboo](https://github.com/openclaw/Peekaboo) locally to read a window through
macOS Accessibility. Named taps use an exact control and a fresh window snapshot. AuA
stops on missing, ambiguous or disabled controls and does not replay uncertain input.

## Set up

```bash
brew install openclaw/tap/peekaboo      # or unpack peekaboo-macos-arm64.tar.gz onto PATH
aua --platform macos doctor             # Peekaboo, Screen Recording, Accessibility
aua --platform macos doctor --fix       # let the user choose a missing permission to review
```

All local MCP profiles expose `desktop_access()`. This quiet check reads permission status
without reading a window or changing the active browser session. With user approval,
`desktop_access(request=true)` or `doctor --fix` offers a Mac dialog. Accessibility can read
and operate controls across apps. Screen Recording can capture private window contents.
Only enable access for the trusted host you use to run AuA.

The dialog defaults to Cancel and expires after 45 seconds. Each choice opens one missing
pane in Privacy & Security. Only the user can enable a permission. Stop on cancellation,
restart the host if macOS asks and check again. Only `ready` confirms both permissions.
If the helper cannot verify a permission, the check returns `unknown` and skips the dialog.
AuA HTTP clients cannot inspect permissions or operate the server desktop.

## Use

There is one target, `mac`. Pin an approved app by bundle ID. To attach without launching or
activating it, use `session_start(platform="macos", package="com.apple.TextEdit", launch_app=false, goal="Check the document window")`
in a local MCP session. A missing target fails before reading the frontmost app.
For separate CLI calls, set the app once in your shell or configuration.

```bash
export AUA_PLATFORMS__MACOS__APP=com.apple.TextEdit
aua --platform macos app launch com.apple.TextEdit     # only if you intend to launch the app
aua --platform macos analyze
aua --platform macos tap-and-analyze --rid NewDocumentButton
aua --platform macos input-and-analyze --rid "First Text View" "Hello"
aua --platform macos key-and-analyze cmd+o
aua --platform macos scroll-and-analyze up             # directions follow the finger
aua --platform macos app stop com.apple.TextEdit
```

```yaml
# ~/.config/android-ui-analyser/config.yaml
platforms:
  macos:
    app: com.apple.TextEdit         # the app under test, or "PID:1234" for one process
    allow_os_prompts: false         # true lets agents press Allow on macOS permission prompts
    peekaboo_path: /opt/bin/peekaboo   # optional, when it is not on PATH
```

`resource_id` is the element's accessibility identifier; AppKit's generated `_NS:` identifiers are
left out. Bounds use the captured window's pixels, including Retina scaling.

### Two copies of one app

When two running apps share a bundle ID, AuA stops with `macos_app_ambiguous`. The error
lists each process and marks the ones an automation tool started. Pin one process instead:

```bash
AUA_PLATFORMS__MACOS__APP=PID:2965 aua --platform macos analyze
```

`platforms.macos.app: "PID:2965"` and `session_start(platform="macos", package="PID:2965", launch_app=false, goal=...)`
work the same way. The number changes each time the app starts. Terminals and agent apps stay
off limits by process too.

## Pick files in an Open window

Press the app's own Open or Upload button first. Then name the files:

```bash
aua --platform macos pick-file /Users/me/Pictures/a.png /Users/me/Pictures/b.png
```

MCP `upload_and_analyze` with `files` does the same. `pick-file` is another name for
`upload-and-analyze`. All files must be in one folder.

- AuA selects the folder and files through Accessibility, in list or column view. The app
  stays in the background.
- If the window cannot be taken there that way, such as for a hidden folder or in icon view,
  AuA waits until the user has not typed or moved the mouse for a second. It then brings the
  app to the front for about a second, enters the path in **Go to Folder** and gives the
  front back. The result says so and for how long.
- AuA compares the selection with the requested files by full path. It presses Open only when
  they match exactly. `macos_file_refused` means the app wants another type or a single file.
- Save windows are not supported.

A tap on a sidebar or file row in an Open window selects that row through Accessibility.

## Sheets and macOS prompts

When the window has a sheet open, `analyze` shows the sheet with `window: sheet`.
A missing or ambiguous sheet stops the operation before AuA can touch the underlying window.

When macOS shows a permission prompt (`UserNotificationCenter`, `SecurityAgent`), `analyze` shows
the prompt instead of the app, with `window: system` on its elements. The rules:

- Declining (Don't Allow, Cancel, Not Now, Close) needs nothing.
- Allow, OK and any other button need `platforms.macos.allow_os_prompts: true`. Each one pressed
  is logged.
- A prompt that names a terminal or an agent app (Claude, Codex, ChatGPT, Terminal, iTerm,
  Ghostty, cmux, Warp) always goes to the user, so one agent cannot widen its own access.
- AuA masks identified secure fields in the hierarchy and screenshot before OCR. An
  authentication prompt hides the whole picture. Custom controls that do not mark
  sensitive content may still expose it. Leave passwords and authentication to the user.
- System Settings, terminals, agent apps and approval of AuA's own permissions stay off limits.

## Fallback for the web platform

Keep page controls on web. To upload a file to a page, use `upload-and-analyze` in the web
session, which opens no native window. For another native picker outside a visible Chrome tab, ask before
using the Mac window. Leave the web session open and pin the approved app in a separate
local CLI. Never resend an uncertain web click on the desktop. A headless browser has no
visible picker on the user's Mac.

```bash
AUA_PLATFORMS__MACOS__APP=com.google.Chrome aua --platform macos analyze
```

## What it does not do

| Capability | macOS |
| --- | --- |
| Tree, screenshot, taps, typing, keys, scrolling, clipboard, links | yes |
| Pick files in an Open window | yes |
| Launch and quit apps | yes |
| Install apps, clear app data, grant privacy permissions | no: macOS allows none of these from a script |
| Logs, screen recording, network control, location, virtual targets | no |

Known limits:

- One scroll step moves the app's own scroll unit: a page in some apps, a tenth of the list in
  others. Check what arrived rather than counting steps.
- Some apps ignore keyboard shortcuts while they are in the background (TextEdit ignores `cmd+w`).
  Press the on-screen control instead, such as the window's close button.
- Agents never drive terminals or agent apps: Claude, Codex, ChatGPT, Terminal, iTerm, Ghostty,
  cmux and Warp.
