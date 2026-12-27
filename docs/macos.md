# Mac apps (`--platform macos`)

AuA reads windows, presses controls, types and runs menu commands through macOS Accessibility. It
uses [Peekaboo](https://github.com/openclaw/Peekaboo) locally for permission prompts, for some keys
and wherever the direct way is missing. Named taps use an exact control and a fresh window snapshot. AuA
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
alias mac='aua --platform macos --format text'   # the screen as text, no screenshot needed
mac open-and-analyze tele                      # an app, by any part of its name
mac open-and-analyze ~/Downloads               # a folder in Finder, or in an open file window
mac open-and-analyze ~/Downloads/a.png         # shows the file in Finder, does not open it
mac open-and-analyze ~/plan.txt --in textedit  # opens the file in that app
mac open-and-analyze example.com               # a web address in the browser
mac open-and-analyze example.com --in "Work"   # in a new window of that browser profile
mac do "open example.com in Work" "tap Sign in" "wait Welcome"   # several steps, one answer
mac open-and-analyze settings:displays         # opens the pane, and AuA stops there
mac menu-and-analyze "File > Export…"          # a menu command, by path or one unique name
mac menu-and-analyze --find export             # search the menus and run nothing
mac key-and-analyze new-tab                    # a shortcut by meaning
mac app list                                   # running apps and their windows
mac app window "Budget"                        # work in that window from now on
mac tap-and-analyze --text Continue
mac input-and-analyze --rid "First Text View" "Hello"
mac scroll-and-analyze page-down               # or page-up for earlier rows
mac read-list --pages 5                        # the text of a long list, no OCR
```

MCP has the same as `do_and_analyze`, `open_link_and_analyze`, `menu_and_analyze`, `menu_find`, `key_and_analyze`,
`app_list` and `app_window_and_analyze`.

For an agent that works in Mac apps, start the server with the small tool set:

```bash
aua --platform macos mcp --tool-profile mac      # or AUA_MCP_TOOL_PROFILE=mac
```

It offers 28 tools instead of about 190 and answers with the screen as text from the start.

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

`do` takes the steps you already know, in plain words, and returns the last screen:

```bash
mac do "open calculator" "tap 7" "tap Multiply" "tap 6" "tap Equals" "see 42"
mac do "type Ada into Name" "turn on Loud" "pick Green in Color" "set Level to 7" "tap Save" "wait Saved"
```

| Step | What it does |
| --- | --- |
| `open X`, `open ADDRESS in PROFILE` | an app, file, folder, address or settings pane |
| `tap X`, `double-click X`, `right-click X`, `hold X` | press an item; `right-click` leaves its menu open |
| `type TEXT into FIELD`, `clear FIELD` | replace or empty what is in a field |
| `turn on X`, `turn off X` | press a switch only if it stands the other way |
| `pick CHOICE in X`, `set X to VALUE` | a menu of choices; a slider, stepper or field |
| `menu A > B`, `key K`, `back`, `window T` | menu commands, shortcuts and windows |
| `wait X`, `wait gone X`, `see X` | up to 15 s for X, or a quick check |
| `scroll up`, `down`, `top`, `bottom`, `scroll to X` | the largest list or page |

X is a label, `rid:ID` or an `el:` id. All steps are read before the first one runs, and steps that
delete, send or pay need `--allow-destructive`. So does a single letter outside
a text field. It stops at the first step that fails, says why and names what was not run.

A saved or longer journey is a flow:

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
those AuA waits until nobody has typed or moved the mouse for three seconds, brings the app forward
for about a tenth of a second, checks that the right window is active, runs the command and gives
the front back. The result says so. If the user keeps working, or starts to type or moves the mouse
during that moment, AuA gives the front back at once and stops with `macos_user_busy`.
On a locked Mac apps show no windows. AuA then stops with `macos_locked` and never unlocks it.

Text goes only into the field that was clicked: the cursor must be there, and the text is read back
afterwards. AuA never types into a password field and never sends a plain Return as a line break, because
that can send a message. A rich text box of a page gets Shift+Return, which only breaks the line.

Quitting, deleting, sending, paying, emptying the trash and undo in Finder return
`destructive_step_refused` until you pass `--allow-destructive` (MCP `allow_destructive`). The
Apple menu is off limits. If an app does not confirm a press, AuA reports `input_unconfirmed`
and does not repeat it. While a file window is open, shortcuts that would reach the page behind
it are refused.

### Speed

Reads, presses and typing run inside the warm helper. A read takes about 20 ms there, typing about
35 ms, and a tap or menu command about a third of a second with its check. Each CLI call adds about
0.2 s to start. A picture and text recognition are used only when a large part of the window is not
explained by its tree, as in a drawing or a map. Ask for them with `analyze --with-ocr`.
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

1. the list's scroll bar, set to an exact place so that no row is skipped, then its own
   accessibility scrolling;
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
row, so something may be missing between them. MCP has the same tool as `read_list`. Given the id of
a browser page, it returns the words of the whole page.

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

A key or a menu command that leaves the window as it was gets a `hint` that says so. AuA can only tell
when it read the window before. Copy and save get none, because they show nothing when they work.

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
for `aua --platform macos lease accept <token>`. AuA never takes a lease that is in use.
A lease its agent has not used for `teardown.emulator_idle_stop_s` (20 minutes by default,
`teardown.virtual_target_idle_stop_s` overrides it, `0` turns it off) frees by itself, so a forgotten
one does not block the others. If nobody took the Mac meanwhile, the first agent simply carries on.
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
  AuA waits until the user has not typed or moved the mouse for three seconds. It then brings the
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
  `--allow-destructive`. AuA then confirms "Replace" only for that exact file, after it has seen the
  folder's real path. It unfolds a small Save window for that and folds it again.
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
| Page text in a Chromium browser without the extension | yes, about 2 s for the first read |
| Install apps, clear app data, grant privacy permissions | no: macOS allows none of these from a script |
| Logs, screen recording, network control, location, virtual targets | no |

Known limits:

- With accessibility scrolling, one step moves the app's own unit: a page in some apps, a tenth
  of the list in others. Read `dy` and `skipped` rather than counting steps.
- A list whose app takes none of the ways above cannot be scrolled in the background. The result
  is `movement-unverified`.
- Without the `apple` or `web` extra, AuA reads lists through Peekaboo, which stops at about 250
  rows of a table. `read-list` then says `partial: true`.
- Peekaboo keeps its window pictures in `~/.peekaboo/snapshots`. After reading private
  windows, remove them with `peekaboo clean --all-snapshots` when no other agent uses the Mac.
- Some apps ignore keyboard shortcuts while they are in the background (TextEdit ignores `cmd+w`).
  Press the on-screen control instead, such as the window's close button.
- Chromium browsers show their page to Accessibility only on request. AuA asks when it first reads
  one, and undoes that when the lease ends. A browser that a screen reader has asked already is
  left as it is. For long forms `--platform chrome` or `--platform web` is still the better tool.
- A browser page behind other windows can be read, tapped, scrolled and filled in. Text goes in as a
  value, and sliders and number boxes take their number. Dates and times are written as `2027-03-04` and
  `09:45`. A date, a list of choices, a single key, a rich text box (chat, mail) and a field that refuses values need the front for a moment;
  AuA waits for a pause in typing and gives it back.
- With two copies of one browser running, a plain `open-and-analyze ADDRESS` stops, because macOS
  would pick the copy. `--in PROFILE` works: it uses the copy that a person started.
- An address under a profile opens in a new window of AuA's own, never in one of the user's tabs.
- Agents never drive terminals or agent apps: Claude, Codex, ChatGPT, Terminal, iTerm, Ghostty,
  cmux and Warp.
