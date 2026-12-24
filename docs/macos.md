# Mac apps (`--platform macos`)

AuA reads windows, presses controls and runs menu commands through macOS Accessibility. It uses
[Peekaboo](https://github.com/openclaw/Peekaboo) locally for typed text, raw keys and scrolling.
Named taps use an exact control and a fresh window snapshot. AuA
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

One short command per intent. AuA picks the way, checks the result and returns the settled
screen in the same call.

```bash
alias mac='aua --platform macos'
mac open-and-analyze tele                      # an app, by any part of its name
mac open-and-analyze ~/Downloads               # a folder in Finder, or in an open file window
mac open-and-analyze ~/Downloads/a.png         # shows the file in Finder, does not open it
mac open-and-analyze example.com               # a web address in the browser
mac open-and-analyze settings:displays         # opens the pane, and AuA stops there
mac menu-and-analyze "File > Export…"          # a menu command, by path or one unique name
mac menu-and-analyze --find export             # search the menus and run nothing
mac key-and-analyze new-tab                    # a shortcut by meaning
mac app list                                   # running apps and their windows
mac app window "Budget"                        # work in that window from now on
mac tap-and-analyze --text Continue
mac input-and-analyze --rid "First Text View" "Hello"
```

MCP has the same as `open_link_and_analyze`, `menu_and_analyze`, `menu_find`, `key_and_analyze`,
`app_list` and `app_window_and_analyze`.

The app you open stays the target while the warm helper runs. To pin one for every call, set
`AUA_PLATFORMS__MACOS__APP` or the configuration below, or attach with
`session_start(platform="macos", package="com.apple.TextEdit", launch_app=false, goal="Check the document window")`.
AuA never follows whichever app is in front.

### Shortcuts by meaning

`copy`, `cut`, `paste`, `select-all`, `undo`, `redo`, `find`, `find-next`, `new-tab`, `close-tab`,
`next-tab`, `previous-tab`, `reopen-tab`, `new-window`, `close-window`, `minimize`, `full-screen`,
`open`, `save`, `print`, `settings`, `go-back`, `go-forward`, `reload`, `zoom-in`, `zoom-out`.

AuA finds the command in the app's own menus, using the names macOS ships in every language, and
runs that item. It does not send a fixed key: in TextEdit, Cmd+T opens the fonts window, so
`new-tab` says that the app has no such command. A chord such as `cmd+shift+n` runs the menu item
that owns it. `back` goes back where the app has a Back command, and presses Escape elsewhere.

### Several steps in one call

```bash
aua --platform macos flow run --yaml '
name: new note
steps:
  - open_link: textedit
  - menu: File > New
  - key: select-all
  - window: Untitled
  - assert_visible: Untitled'
```

The flow stops at the first step that fails, names it and lists what is left.

### Background, front and uncertainty

Presses, menu commands and window changes go through Accessibility and leave the front app alone.
An app switches off commands that act on its text or window while it is in the background. For
those AuA waits until nobody has typed or moved the mouse for a second, brings the app forward
for about a tenth of a second, checks that the right window is active, runs the command and gives
the front back. The result says so. If the user keeps working, AuA stops with `macos_user_busy`.

Quitting, deleting, sending, paying, emptying the trash and undo in Finder return
`destructive_step_refused` until you pass `--allow-destructive` (MCP `allow_destructive`). The
Apple menu is off limits. If an app does not confirm a press, AuA reports `input_unconfirmed`
and does not repeat it. While a file window is open, shortcuts that would reach the page behind
it are refused.

### Speed

Reads and presses run inside the warm helper. A read takes about 25 ms there and a tap or menu
command about a third of a second with its check. Each CLI call adds about 0.3 s to start.
MCP does not, and neither does the native client: `aua-fast open textedit`, `aua-fast menu
"File > New"` and `aua-fast window "Budget"` talk to the warm helper directly. Reads take no picture unless you pass `--with-image`. Without the `apple` or `web`
extra, AuA falls back to Peekaboo for everything, which is several times slower.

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
- Save windows take `save-as` instead.

A tap on a sidebar or file row in an Open window selects that row through Accessibility.

## Save under an exact path

Run the app's own command first, then name the file:

```bash
aua --platform macos menu-and-analyze "File > Save As"
aua --platform macos save-as /Users/me/Documents/plan.txt      # MCP save_as_and_analyze
```

AuA brings the Save window to that folder, sets the name, proves both and presses Save once.
Then it checks the file on disk. The result says so if the app picked another name, for example
by adding its own extension.

- An existing file is refused before the window is touched. With the user's approval pass
  `--allow-destructive`. AuA then confirms "Replace" only for that exact file, and only when the
  Save window shows the folder's files. Expand a small Save window with the arrow beside the name.
- Any other question from the app returns `macos_save_question` with the screen. Answer it with
  one tap. Nothing is saved until then.
- `macos_save_unproven` means that AuA could not confirm the folder and did not save.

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
| Find, open, launch and quit apps, choose windows | yes |
| Menu commands and shortcuts by meaning | yes |
| Save under an exact path in a Save window | yes |
| Page text in a browser without the extension | not yet |
| Install apps, clear app data, grant privacy permissions | no: macOS allows none of these from a script |
| Logs, screen recording, network control, location, virtual targets | no |

Known limits:

- One scroll step moves the app's own scroll unit: a page in some apps, a tenth of the list in
  others. Check what arrived rather than counting steps.
- A browser hides the text of its page from Accessibility. AuA sees tabs, the address and the
  buttons of the window. Read and fill pages with `--platform chrome` or `--platform web`.
- With two copies of one browser running, AuA does not open an address, because macOS would pick
  the copy.
- Agents never drive terminals or agent apps: Claude, Codex, ChatGPT, Terminal, iTerm, Ghostty,
  cmux and Warp.
