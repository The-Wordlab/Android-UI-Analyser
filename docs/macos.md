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
aua --platform macos scroll-and-analyze page-down      # or page-up for earlier rows
aua --platform macos read-list --pages 5               # the text of a long list, no OCR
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
left out. Bounds use the captured window's pixels, including Retina scaling. A list that reports
the frame of its whole content is published with its visible part and `clipped: true`.

Element ids (`el:…`) work in later commands until the Mac restarts. A list keeps its id while it
scrolls and new rows arrive, as long as the app gives it a name no other list in the window has.
With `id_reusable: false` the app does not tell two elements apart: use the returned `selector`.

### Two copies of one app

When two running apps share a bundle ID, AuA stops with `macos_app_ambiguous`. The error
lists each process and marks the ones an automation tool started. Pin one process instead:

```bash
AUA_PLATFORMS__MACOS__APP=PID:2965 aua --platform macos analyze
```

`platforms.macos.app: "PID:2965"` and `session_start(platform="macos", package="PID:2965", launch_app=false, goal=...)`
work the same way. The number changes each time the app starts. Terminals and agent apps stay
off limits by process too.

## Scroll and read lists

`scroll-and-analyze` works in the background: the pointer, the front app and the keyboard focus
stay as they are. Apps differ in what they accept, so AuA tries these in order and remembers
what worked for each list:

1. the list's own accessibility scrolling, then its scroll bar;
2. a wheel gesture addressed to that window of that process, on a spot without a slider, menu or
   other control a wheel could change;
3. Page Up or Page Down, only when the keyboard focus is in the list or in a text field in its
   column. AuA sends no other key to scroll.

The next way is tried only after a fresh window read shows that the last one did nothing. If an
input may have arrived, AuA stops there. Movement is measured from rows that are in both reads,
so it is still right when older rows load meanwhile.

| `detail` starts with | Meaning |
| --- | --- |
| `moved` | it scrolled; `dy` is the distance in pixels |
| `reached-end` | it scrolled and the list then showed its end |
| `already-at-end` | nothing more that way |
| `movement-unverified` | it did not move, or that could not be told. Not an end |

`via` names the way that worked: `accessibility`, `scroll-bar`, `wheel` or `page-key`.
`skipped=true` means one step went further than the visible part, so some rows were never shown.

`read-list` returns the text of a list as rows from top to bottom. It reads the accessibility
tree only, off-screen rows included, so one read is often many screens of a chat. `--pages N`
also scrolls N screenfuls and joins the rows without repeats. Rows carry the parts the app names,
such as `sender` and `message`, or else `text`. `breaks` counts places where two pages shared no
row, so something may be missing between them. MCP has the same tool as `read_list`.

## Navigation keys

`key-and-analyze pageup` (also `pagedown`, `home`, `end`) is prepared again, at most three times
in all, when macOS proves the focus changed before the key was sent. This happens when someone
uses the app at the same moment. Every other key keeps its single attempt, and a key that may
have arrived is never repeated.

Peekaboo refuses every key when the middle of the focused element is outside the window, which is
usual for a list that reports the frame of its whole content. For the four navigation keys AuA
then looks at the visible part instead. It reads the focus once more and sends the key only if a
list that shows in this window still has it. Other keys stay refused: focus a text field first.

## A tap that changed nothing

An id tap uses the control's accessibility press. Some controls accept it and ignore it. When the
window is the same after the wait, the result says `detail: no-change`, leaves
`action_succeeded` out and explains the next step. AuA does not press again by itself, because the
first press may only be slow.

If a second press would do no harm, `tap-and-analyze <id> --mouse` (MCP `mouse: true`) clicks the
middle of the same button the way a mouse would. The real pointer does not move. It works only for
an enabled, plain button whose middle is in the window and not under another control.

## What counts as on the screen

Some apps leave a folded panel in the accessibility tree at its old place, for example a call bar
over a chat header. AuA leaves such controls out when three things hold: they lie across other
controls, they have a caption, and the caption is not in the window picture. When the picture
cannot tell, the control stays.

## Text recognition

Apple Vision finds the language of each line by itself. Name languages to override that:

```yaml
models:
  apple_vision: { languages: [fa, en] }   # auto by default
```

Vision has no Persian model. Its Arabic one reads Persian, but writes گ چ پ ژ as their Arabic
neighbours, so treat a reading as a hint and prefer text from the tree. Mac windows are read at
full size. Readings that are mostly guessed symbols are dropped. The first Arabic-script reading
after a macOS update can take several seconds while macOS prepares the model.

## One Mac, many agents

All agents on this Mac share the one `mac` target, and one holds it at a time. A refusal says who
has it and when it was last used. Wait with `session start --goal … --wait-for-lease 60`, or ask
for it: the holder runs `aua --platform macos lease transfer mac` and passes on the one-time token
for `aua --platform macos lease accept <token>`. AuA never takes a lease from a running holder.
The lease covers the whole Mac, so naming another app or pinning one process does not get around it.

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

- With accessibility scrolling, one step moves the app's own unit: a page in some apps, a tenth
  of the list in others. Read `dy` and `skipped` rather than counting steps.
- A list whose app takes none of the ways above cannot be scrolled in the background. The result
  is `movement-unverified`.
- Peekaboo lists about the first 250 rows of a table. `read-list` cannot see rows after those yet.
- Peekaboo keeps its window pictures in `~/.peekaboo/snapshots`. After reading private
  windows, remove them with `peekaboo clean --all-snapshots` when no other agent uses the Mac.
- Some apps ignore keyboard shortcuts while they are in the background (TextEdit ignores `cmd+w`).
  Press the on-screen control instead, such as the window's close button.
- Agents never drive terminals or agent apps: Claude, Codex, ChatGPT, Terminal, iTerm, Ghostty,
  cmux and Warp.
