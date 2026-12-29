# Changelog

All notable, user-facing changes to `aua` (android-ui-analyser) are recorded in this file.

The format follows [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/), and the
project follows [Semantic Versioning 2.0.0](https://semver.org/spec/v2.0.0.html).

Every release is a git tag `vX.Y.Z` with a matching GitHub Release carrying that version's
notes, so you can check for a newer version — and read what changed — without pulling `main`.
`aua --version` prints the version you have installed.

## [Unreleased]

## [0.74.0] - 2026-12-29

### Changed

- `session start --avd NAME` (MCP `avd`, or `virtual_target`) uses that virtual device and no other.
  AuA starts it when it is not running, where it used to take any free device.
- `install` also compares the build when the versions match. A rebuild with the same version is
  installed (`reason: build-differs`); before, it was skipped and the old build was tested.

### Fixed

- A second `session_start` on one MCP connection now follows `avd` and `avoid_targets`. They were
  ignored once the connection had a device. An open session has to be finished first.
- `screen_record_start` with a `path` works over `aua mcp --http`. The path was read as a folder on
  the server and then created on the device, so it always failed.

## [0.73.0] - 2026-12-28

### Changed

- `--format text` answers `journey start`, `journey check`, `journey status` and `journey finish` in a few
  lines: what is proven, what to do now and which call comes next.

### Fixed

- Mac: a folder shown as an icon in Finder can be double-clicked. AuA refused it, because Finder calls the
  list around its icons disabled.
- Mac: when a mouse click makes an app come forward, as Finder does for a folder, the front goes back to the
  app you were in.
- Mac: `key close-window` closes a window that AuA has just used in front. It did nothing.
- Mac: `key cmd+down` and `key cmd+up` move the cursor to the end or the start of a long text.
- Mac: a key that does not exist is refused with the names of the keys, and `menu-and-analyze --find` says
  that "off now" can be out of date for an app behind other windows.
- A failed `aua do` step no longer says that the action was dispatched.
- iOS simulator: `aua do "tap Search" "type battery"` types into the field that was tapped, and checks that
  it shows the text. It asked for the name of the field, because the simulator never says where the cursor is.
- Mac: the commands after `aua journey start` work in the app of the journey.
- Chrome: a page opened with `--format text` keeps the names of its fields.
- A failed `aua do` step keeps its own advice in `hint`. A general note replaced it.

## [0.72.0] - 2026-12-28

### Changed

- `--format text` (and the Mac tools over MCP) now also answers in a few words for `session start`,
  `session finish`, `has` and commands that are refused, such as `goto`. On a small page `session start`
  takes 800 letters, not 6,800, and `has` says "yes" or "no".

### Fixed

- Mac: `aua session start --package NAME` takes a loose name such as `calculator`, and the commands after
  it work in that app. They said that no app was named, or worked in the app used before.
- A web page that closes while AuA is still setting it up no longer writes an error dump to the log.

## [0.71.1] - 2026-12-28

### Fixed

- `aua --platform macos --format text app list` lists the apps and their windows. It printed only
  "ok app-list".
- `--format text` shows the whole answer of commands that return no screen, such as `teardown status`,
  `db query` and `shell`. It printed only "ok" and the name. A failed step also shows its advice.
- On a Mac, `aua do` without an app says that no app was named. It said that the action may have run.

## [0.71.0] - 2026-12-28

### Added

- Open a file in the Mac app you name: `open-and-analyze ~/plan.txt --in textedit`, or the step
  `open ~/plan.txt in textedit`. AuA waits for the window of that file. Terminals and apps that would
  run the file are refused.
- Go anywhere on a Mac with one command: `aua --platform macos open-and-analyze` takes an
  app by loose name, a file or folder, a web address or `settings:displays`, and stays in the
  background.
- Run Mac menu commands with `menu-and-analyze "File > Export…"`, search them with `--find`,
  and use shortcuts by meaning with `key-and-analyze new-tab`. AuA reads the real command from
  the app's own menus, in any language. Quitting, deleting, sending and paying need
  `--allow-destructive`.
- List Mac apps and windows with `app list` and work in one window with `app window TITLE`.
- Flows accept `menu` and `window` steps, and can start by opening their app.
- Save under an exact path with `aua --platform macos save-as /abs/plan.txt` in an app's Save
  window. AuA checks the file on disk and replaces an existing one only with
  `--allow-destructive`.

- Read a screen as plain text with `--format text`, or MCP `configure(text=true)`. It goes from top
  to bottom, names the kind and state of each control and gives it a short id that actions accept.
  A small web form took 342 letters instead of 4,770, and no screenshot is needed.
- Do several steps in one call with `aua do "tap Edit" "type Ada into Name" "tap Save" "wait Saved"` or
  MCP `do_and_analyze`. All steps are checked first, it stops at the first failure and says what is
  left, and typed text is never logged. Deleting, sending, paying and quitting need
  `--allow-destructive`, judged by what the control itself says, in several languages. Works on every platform. Steps can also `turn on Loud`,
  `pick Green in Color` and `set Level to 7`, and each of these is checked afterwards.
- A small MCP tool set for Mac apps: `aua --platform macos mcp --tool-profile mac`. It has 28 tools
  instead of about 190 and answers in plain text.
- Read the page in Chrome, Edge, Brave and other Chromium browsers on a Mac without the extension.
  AuA asks the browser for it, and takes that back when the lease ends. Pages scroll in the
  background, and `read-list` returns a whole page, also what is off screen.
- Open a web address under a browser profile with `open-and-analyze example.com --in "Work"`, MCP
  `profile`, or `aua do "open example.com in Work"`. AuA uses a new window of its own, so it never
  shares tabs with you, and it waits while you are typing in that browser.

### Changed

- A Mac nobody has used for 20 minutes is free for the next agent, even while the agent that held it
  still runs. If nobody took it, that agent carries on without an error.
  `teardown.virtual_target_idle_stop_s` changes the time and `0` turns it off.
- Commands start faster on every platform. AuA builds only the command you run and no longer
  starts `ps` some twenty times on a Mac to find its caller. A warm read of a web page fell
  from 0.36 s to 0.19 s.
- Mac reads and presses now run inside AuA instead of starting a helper each time. On one Mac a
  read fell from 0.8 s to 0.45 s and a tap from 2.9 s to 0.75 s, including the CLI's own
  start. Reads no longer save a picture unless you pass `--with-image`.
- Mac reads no longer take a picture and run text recognition when the tree explains the window. A
  read fell from 200 ms to about 20 ms inside AuA, and `analyze` from 0.8 s to 0.25 s.
- Typing in a Mac app takes about 35 ms instead of 700 ms. AuA types only when the cursor is really in the
  field it clicked, reads the text back, and never sends a line break as a key.
- Scrolling a Mac list or page sets its scroll bar directly. A page moves 70% of the visible part,
  skips no row and takes about 0.7 s instead of 5 s.

### Fixed

- Words that were already in the picture are no longer called new after an action. When the picture was
  read on one side of the action only, the answer goes by what the app itself says, or says that the
  change is not known.
- A Mac shortcut waits until an app that just came to the front says where its cursor is. When nothing
  has the keyboard focus, the answer says so in plain words and what to tap first.
- `aua do "type TEXT"` works on Android in an empty field that shows a hint, and with the cursor in the
  middle of a text. The text arrived, but AuA said it could not be verified.
- Opening an address that no Android app takes is now an error that says so. It used to answer `ok`.
- `aua do "tap Search" "type TEXT"` waits for the field to take the cursor.
- A flow stops at the `open_link` step when no app opens the address, and says so. Its `package:` is used
  now; it was read but ignored.
- A label of two lines no longer makes every action look like it changed the screen.
- When Apple's picture reader fails, AuA reads the picture in a new process. It used to say
  that the picture had no words, and stayed that way until its daemon was restarted.
- `aua do` without a target now says that there is none and how to name one. It used to say that the
  action may have run. `session start --url` on the web platform says to use `--serial URL`.
- A tap into a rich text box works again in a Mac browser that has been behind other windows for a while.
  The page reports its cursor late, so AuA took every such tap for a miss.
- A tap that puts the cursor in a text field now says so. It used to say `no-change` and suggest a
  mouse click when no words on the screen changed.
- When a Mac shortcut changes nothing and no text field has the cursor, the hint now names a field to
  tap first.
- When a Mac window closes after a command, the answer says that the window has closed and what to do
  next. It used to say that the command "may have run".
- A click into a Mac field never goes to a box or button over it, and lands beside a link in the field.
  It also works while a password field has the cursor.
- When a Mac app comes forward by itself, the front goes back to the app the user is in now. Opening an
  app on purpose and a long press keep the front they need.
- "Nothing changed" after the first Mac command now looks at every word, also in long lists and texts.
- Shortcuts written as `command+f` or `control+f` work like `cmd+f` in a Mac app behind other windows.
- The three round buttons of a Mac window are no longer listed as the text "o00".
- A tap on a text field works in Mac apps that do not take the cursor when asked, such as Qt apps.
  AuA clicks the field itself and checks that the cursor is there.
- The first shortcut or menu command in a Mac app also says so when nothing changed.
- The first command in a Mac app no longer reports changes against the last screen of another app.
- After a tap on a word that AuA only sees in the picture of a Mac app, the answer no longer lists every
  control as new when nothing changed.
- `aua do` waits a moment when something still lies over the field it needs.
- A tap on a word that AuA only sees in the picture no longer presses a Mac control hidden under it.
  AuA asks the app what is on top there, and clicks that spot when the app names something else.
- Typing into a Mac field that lies under another control no longer presses that control. AuA refuses
  and says why.
- A Mac shortcut that is in no menu, such as cmd+f in some chat apps, now reaches the app. It comes to
  the front for a moment, and the answer says so.
- The time limit for reading text from a picture is now real. A slow first start of the reader could
  hold a command for 25 seconds or more, only to say that a word is not there.
- A Mac app that comes forward by itself after a menu command gives the front back.
- An MCP or daemon agent gets the Mac again after another agent used it and gave it back. It had kept
  answering `device_leased` with nobody holding the Mac.
- `aua do "key e"` outside a text field needs `--allow-destructive`, because one letter can delete or
  send in a web app. Digits and signs for sums do not. `open` may follow a step that opened System Settings.
- A single key on the Mac waits while the user is typing in the same app.
- A step of `aua do` that only looked for something and did not find it no longer warns that the
  screen may be old.
- The first command on a Mac app now says what changed. It used to say "no confirmed change",
  because nobody had looked at the screen before.
- `aua --platform macos daemon stop`, `start` and `status` now find the Mac helper process without `--serial mac`.
- A wait longer than the idle limit no longer loses its browser or Mac to another agent. Waiting
  now counts as using it.
- A key or menu command that changes nothing in a Mac window now says so, with what to try next, also
  at the end of `aua do`. Copy and save stay quiet.
- `escape` and `tab` reach a covered Mac browser whose cursor is outside the page, as in its find bar.
- `--format text` starts with the Mac window's own title, also as `meta.window_title`. A window's green
  button no longer names a screen.
- Date and time fields that allow only some days, months or hours can be filled in on a Mac too.
- Two number boxes, sliders or lists with the same value in a Mac window are told apart by their names, and
  keep their ids when the value changes.
- Sliders on web pages take large numbers exactly, work when they run from right to left, and never send
  their arrow keys to another control.
- A slider at 0.2 on a web page in a Mac browser reads `0.2`, not `0.20000000298023224`.
- A Mac button that opens a search field, but does not answer AuA, no longer counts as uncertain when
  the cursor has moved to that field.
- After a tap on a name that is not there, the next command could be given the words read off the
  picture instead of the controls. It now always gets the controls.
- `--format text` keeps a grade, a size or a minus sign that was read from the picture.
- `aua do` asks for permission for every risky word in the id of a control without a label, and for
  keys that press what has the focus.
- Web: `aua do` sets sliders, types dates and times, and picks from lists that the page draws itself. A
  large text field is reported as a field and no longer as a button.
- `lease release` says when nobody holds the lease, instead of "held by another agent".
- Scrolling a web page into an empty part no longer answers `already-at-end`. The browser reports
  where the page stands, so the distance and the end are exact.
- macOS: a browser page behind other windows is read as it is now. Such a page reports a change only
  when it is asked something next, so a tap or text could look as if it had not worked.
- macOS: typing, scrolling and choosing from a list work in a covered browser page. Text goes in as a
  value, without keys. Only a list of choices, a single key and a field that refuses values borrow the
  front for a moment.
- macOS: a text that also has a name shows both, such as `42 (Result)`. Before, only the name was there
  and the number was lost.
- macOS: a single letter, digit or sign can be pressed as a key in every app, also in the background.
- `aua do` says when a step opened a place that is left to the user, such as System Settings, and stops
  there. Before, the next step went to the app from before.
- When the screen cannot be read after an action, such as quitting the app, the answer says why.
- macOS: AuA no longer takes its own key presses for the user's. Steps that borrow the front could wait
  up to three seconds for nothing, or stop because "the user started typing".
- macOS: a locked Mac is named as the reason (`macos_locked`). Before, AuA said that the app had no
  window or that a browser profile did not come up.
- macOS: a rich text box of a page, as chats and mail editors use, is typed into with real keys while
  the browser is in front for a moment. Given as a value the text was shown, but the page was never told
  and could send nothing. Line breaks go in as Shift+Return, and `clear` there no longer reports a
  failure after it worked.
- macOS: the grey hint inside a rich text box, such as "Type a message", counts as an empty box. Before,
  some editors took no text or `clear` said that text was left.
- macOS: typing and clearing aim at the text box itself, never at a link or another part in its middle.
- macOS: typing several lines into a page stops when the cursor leaves the box, when a line break sent
  the message, also after a line of only emoji, and says so when the page dropped the line breaks. AuA
  also waits when the user is typing in that same browser window.
- macOS: sliders, number boxes, dates, times and lists that a page draws itself work in a covered
  browser page. A date is typed part by part in the page's own order and read back. `type 5 into Crew`
  and `type 2027-03-04 into Leaves on` are enough.
- macOS: an address opened with `--in PROFILE` never lands under another profile, and also works in a
  browser that has a single profile. A page that a covered window keeps back is reported as missing.
- `aua do` says so when its last tap was accepted but changed nothing on the screen.
- macOS: driving another app is no longer refused while an undo for the first one waits.
- macOS: `clear` empties only the field that was named.
- macOS: `scroll-to`, `--to-end` and `--to-start` jump straight there in a long browser page instead of
  paging through it.
- `--format text` leaves out a line read from the picture when it only repeats the controls beside it.
- `scroll-to` no longer gives up when a list's visible part changes size at its end.
- A window that holds more than one read can take says so with `meta.read_was_cut`.
- Ids of Mac controls no longer change when a text elsewhere in the window does, and a field shows
  both its name and what is in it.
- The picture of a Mac dialog no longer contains the window behind it.
- `read-list` returns every row of a long Mac table, and says `partial: true` when it cannot.
- Mac commands no longer fail at random with `internal_error: AXIsProcessTrusted` right after the
  helper started.
- A Mac app without a bundle id can be pinned with `PID:1234`.
- `pick-file` can bring an app to the front again on recent macOS versions, for the moment its Go to
  Folder box needs.
- Before AuA borrows the front it waits for three quiet seconds, and it gives the front back as soon
  as you press a key or move the mouse.

## [0.70.0] - 2026-12-24

### Added

- Read the text of a long list in a Mac app with `aua read-list` or MCP `read_list`. Rows come from
  the accessibility tree, off-screen ones included, without OCR. `--pages N` also scrolls and
  joins the pages without repeats.
- `tap-and-analyze <id> --mouse` or MCP `mouse: true` clicks a plain button in a Mac window as a mouse
  would, for one that ignores its accessibility press. The real pointer does not move.
- Choose the languages Apple Vision reads with `models.apple_vision.languages`. The default,
  `auto`, finds the language of each line.

### Changed

- When the Mac is leased, the error says who holds it, for how long and when it was last used. It
  explains how to wait or be handed the lease and no longer suggests starting an emulator.
- A Mac list that reports the frame of its whole content is published with its visible part and
  `clipped: true`.

### Fixed

- `scroll-and-analyze` works in the background in Mac apps that refuse accessibility scrolling. AuA
  then sends a wheel gesture to that window, or Page Up and Page Down when the keyboard focus makes
  that safe. Movement is measured from rows seen before and after, and a list that did not move is
  reported as `movement-unverified`, not as its end.
- A long page of text in a Mac app reports how far it scrolled and whether it is at its end.
- `read-list` reads tables that show their text in fields, with each row once.
- Element ids of Mac apps work in the next command. Before, each command started a new set, so
  `--from el:…` failed right after `session start` returned the id. A named list now keeps its id
  while it scrolls.
- `key-and-analyze` with Page Up, Page Down, Home or End tries again, at most three times in all,
  when the focus changed before the key was sent. Other keys keep one attempt.
- The same four keys work while the focus is on a list taller than the window. Before, they failed
  with "focused element frame is outside the exact target window bounds".
- A tap that a Mac app accepted and ignored says `detail: no-change` and no longer claims
  `action_succeeded: true`.
- Controls that a Mac app keeps in its accessibility tree but does not draw, such as the call bar of
  a chat app, are no longer listed or used to name the screen.
- Persian and Arabic text is read as such instead of coming out as junk letters, and Mac windows are
  no longer shrunk before OCR. Readings that are mostly guessed symbols are dropped on every
  platform.
- Screens with many identical rows and long texts are analyzed much faster. One recorded chat
  window went from 4.2 s to 0.6 s of AuA's own time.
- `--text` no longer answers `selector_ambiguous` when all matches are one button and the boxes
  inside it. Taps and uploads use that button. Separate controls with the same label still ask.

## [0.69.0] - 2026-12-24

### Added

- Upload files on the web with `aua upload-and-analyze --text "Add photo" /abs/a.png`
  or MCP `upload_and_analyze`. It sets visible or hidden file inputs and answers a
  button's file request without opening the system's file window. Works in isolated,
  CDP and signed-in Chrome sessions, also with files over 50 MB.
- Pick files in a Mac app's Open window with `aua --platform macos pick-file /abs/a.png`.
  AuA selects them in the background when it can and presses Open only for exactly
  those files.
- Pin one process of a Mac app with `platforms.macos.app: "PID:1234"`.

### Fixed

- Two running copies of a Mac app now give `macos_app_ambiguous`, which lists each process
  and marks copies that an automation tool started.
- Taps on sidebar and file rows in a Mac Open window now select the row.
- When signed-in Chrome loses its tab, such as on a sign-in page with a password
  manager's frame, the error now says why and how to continue.

## [0.68.0] - 2026-12-21

### Added

- Preview physical iPhone and iPad tap setup with `aua ios-device setup --app com.example.app`
  or local MCP `ios_device_setup`. AuA includes the unsigned Xcode project, detects
  signing teams and reuses an existing runner. With explicit approval, it can sign,
  install or renew AuATap and save a private profile. Screenshots remain available
  without setup. See the [iPhone and iPad setup guide](https://github.com/The-Wordlab/Android-UI-Analyser/blob/v0.68.0/docs/ios.md#enable-physical-device-taps).

## [0.67.1] - 2026-12-21

### Added

- Tap a point on a physical iPhone or iPad with `tap-and-analyze --point X,Y`
  or MCP `tap_and_analyze` with `point`. The optional AuATap XCUITest runner
  requires a one-time Xcode setup. Screenshots still work without it.
  See [iOS setup](https://github.com/The-Wordlab/Android-UI-Analyser/blob/v0.67.1/docs/ios.md#enable-physical-device-taps).

### Fixed

- The training example validator now accepts the same coordinate argument as MCP.
  This release includes the iOS changes from the unpublished 0.67.0 tag.

## [0.67.0] - 2026-12-21

### Added

- Physical iPhones and iPads now support opt-in screenshot-coordinate taps through
  an already installed AuATap XCUITest runner. The default stays screenshot-only.
  Use `tap-and-analyze --point X,Y` or MCP `tap_and_analyze` with `point` to get a
  fresh PNG after each confirmed tap. See [iOS setup](https://github.com/The-Wordlab/Android-UI-Analyser/blob/v0.67.0/docs/ios.md#enable-physical-device-taps).

## [0.66.6] - 2026-12-19

### Fixed

- When a click opens a dialog, keep checking for the requested control
  while choices load. Fast polling no longer treats a search field and a
  close button as proof that the requested choice is missing.

## [0.66.5] - 2026-12-19

This release includes the Chrome recovery work from the unpublished 0.66.4 tag.

### Fixed

- Stop counting a focusable dialog itself as a choice. On the first partial
  view, read again as soon as the choices appear, within a single bounded
  wait. Background page updates can no longer exhaust the wait early.
- In signed-in Chrome, verify the original document earlier and try again after
  the first successful render. A lost debugger can return on the same tab without
  another click. Browser logs distinguish a return from a replacement tab.
- Preserve evidence that a dialog appeared if Chrome disconnects before the next
  live read. AuA marks the current state unverified and keeps the action unsafe
  to repeat. The local Mac fallback tolerates a briefly blank accessibility tree.
- Avoid taking a second screenshot of an unchanged hierarchy to identify
  unnamed controls.
- Release a newly acquired lease after a read or finish finds no target or
  session. Existing leases and newer owners keep their claims.

## [0.66.4] - 2026-12-19

The Firefox dialog check stopped publication. The tag is retained for comparison.

## [0.66.3] - 2026-12-19

### Fixed

- When Chrome loses an AuA tab during navigation, ask the extension to clean it up
  before opening a replacement. AuA still tries the original document first and
  never repeats the click.
- Keep Chrome's background flag on macOS. Use `--background` at session start
  (MCP `desktop_fallback=false`) to request an inactive tab in a running signed-in
  browser with an extension token. Browser recovery stays enabled.

## [0.66.2] - 2026-12-19

### Fixed

- Start an approved local Chrome session with `aua --platform chrome open-and-analyze URL`
  or MCP `session_start(platform="chrome", url=..., goal=...)`.
  This release includes the Chrome shortcut and automatic Mac recovery from
  the two earlier tags, which did not publish to the package indexes.
- After a debugger disconnect, AuA first tries to recover the original document.
  Token-assisted sessions can reopen a confirmed same-origin navigation in a fresh
  AuA tab. An unchanged address keeps dialogs in place. On Macs with Accessibility
  permission, AuA can read the original page and dismiss a verified dialog on
  request. It never repeats the original click.
- Notice selection changes below long navigation menus and wait for dynamic
  pages to render their first controls. Keep the local MCP argument list in sync.

## [0.66.1] - 2026-12-19

### Changed

- Local Chrome sessions now use existing Mac Accessibility permission automatically
  to recover the same tab after debugger loss. No extra flag or permission prompt
  is needed. Use `--no-desktop-fallback` or MCP `desktop_fallback=false` to opt out.
  Isolated browsers and remote sessions stay unchanged.

## [0.66.0] - 2026-12-19

### Added

- Open an approved Chrome session with `aua --platform chrome open-and-analyze URL`
  or local MCP `session_start(platform="chrome", url=..., goal=...)`. The first
  observation can wait for an explicit result without navigating twice.
- With separate Mac permission, `--desktop-fallback` (MCP `desktop_fallback=true`)
  can read the original tab after a debugger disconnect and dismiss a verified
  dialog on request. AuA never replays the original click.

### Fixed

- Recover the original document after a temporary debugger detach, including
  same-document route changes. Reject ambiguous targets and unrelated tabs.
- Allow the first dynamic web screen to fill in its controls before returning
  their labels and handles. This also applies to isolated browsers.

## [0.65.0] - 2026-12-19

### Added

- MCP `session_walk` and CLI `aua session walk` follow up to four navigation
  steps in one request. Compare two approved reversible routes and check
  each return before continuing. Get per-step changes, optional screenshots,
  a side-by-side overview and an MP4 when the existing recorder has samples.
  Exact targets work without a model. An explicit intent can ask the configured
  local policy to pick a guarded tap with a required arrival check.

- Local AuA sessions discover installed agent CLIs in the background and refresh
  their model recommendations hourly. Inspect them with `aua companions` or MCP
  `companion_status()`. Discovery never sends a prompt or screen. Set
  `AUA_AGENT_DISCOVERY=off` to disable it.

- MCP `with_icons: true` includes small numbered previews of unnamed controls with
  their current element IDs when the observation already has verified pixels.
  The caller can interpret them without a second model or another screen read.

- Attach to an approved, already-running Mac app with
  `session_start(platform="macos", package=..., launch_app=false, goal=...)`.
  Name the app explicitly to prevent changing targets when focus moves.

- Local MCP profiles now offer `desktop_access()` to check Mac permissions while a
  browser session stays open. With user consent, `desktop_access(request=true)`
  or `aua --platform macos doctor --fix` offers a cancellable setup dialog.
  Opening Settings leaves permission decisions to the user.

### Changed

- The plugins, skills, MCP profiles, Chrome tab groups and CLI now use the
  display name **AuA**. Existing commands, package names, plugin IDs and
  configuration paths still work.

### Fixed

- Existing Chrome sessions now let the initial attachment resize settle in
  the new blank tab before loading the requested site. This check is bounded
  to 300 ms and runs once. It leaves zoom and viewport settings untouched.

- Browser actions with no immediate feedback can now wait up to 500 ms for
  the page to change within the action budget. A delayed picker or save error
  can arrive with the original click. AuA never repeats that click. A stable,
  smaller destination can finish the wait without waiting for the old page
  to fill back in.

- Opt-in icon naming now spends its budget on distinct icons. Warm cache hits
  skip model setup and a zero budget uses only the cache. AuA skips protected
  regions, rejects conflicting cache matches and excludes model labels from automatic taps.

- Isolated Mac sheets use their own window identity. Two matching reads can
  supply the action response without another capture. Ambiguous sheets stop safely.
- A local workspace can still use its usual files. Desktop access stays unavailable
  to remote MCP workers.
- Mac taps from an element handle now follow the exact Accessibility control,
  even on overlapping buttons. AuA checks the active window and snapshot,
  returns the resulting sheet in the same action and stops on uncertain input.
- Mac observations mask identified secure fields before capture output and OCR.
  Authentication prompts stay with the user. AuA blocks input to System Settings.

## [0.64.0] - 2026-12-19

### Changed

- Continuous background screenshots in an existing Chrome or CDP tab
  now require `capture.attached_browser: true` alongside `capture.enabled`.
  Explicit screenshots and isolated browser recording remain available.
  Private checks of a live element no longer save a duplicate before image.

### Added

- Web `--until` and MCP `until` can verify completed HTTP requests with
  `net:POST /drafts=201` and catch `log:` messages during a click. The
  checks share one event window per poll and require no proxy. They use
  the same quick first checks as UI waits unless you set a custom interval.
- Chrome extension cleanup reports `tab_close_confirmed` separately from
  detaching the driver, including in compact session summaries.
- Native dropdowns accept an arrival condition through MCP `select_option`,
  CLI and `aua-fast select-option`. Select by exact label or value, including
  the empty value, and get the updated page in the same response.
- `aua-fast` now sends `tap`, `click`, `input`, `key` and `scroll` with
  `--until` and optional wait bounds in one request. A previous daemon
  rejects these commands before dispatch. Set `AUA_FAST_REQUIRE_DAEMON=1`
  to prevent starting a replacement session when the socket is gone.
- Use `page-down` to see later items and `page-up` for earlier ones. Existing
  finger directions still work. Target a panel with `--from el:…` or MCP `id`
  on scroll and scroll-to. Scoped searches ignore labels in other panels.
- Action observations include scrollable panels, focus and blocked controls.
  AUA measures browser panel movement even when every row has the same label
  and distinguishes an intercepted scroll from reaching the end.

### Fixed

- Web observations focus on the active modal, including its embedded frames.
  Existing Chrome checks the opening layout once more before returning
  button positions. An interrupted click can return a fresh screen with
  `retry_safe: false` so the agent can inspect the result in the same call.
- Opening a smaller dialog with usable controls skips repeated screenshot
  comparisons once the layout settles. Ordinary actions now honor an
  explicit `with_image: false` even when images are enabled for the session.
- Existing Chrome can continue after a brief debugger disconnect when
  the extension presents the same document again. AUA resumes passive
  reads without repeating input. If the disconnect interrupted a button
  click, AUA checks that the intended control received it before proceeding.
- Verified web keys and scrolls skip the unused pre-action screenshot.
  MCP `until` honors `with_image` on the verified result, including
  `false` and an explicit file path.
- The Codex and Claude plugin launchers now include the web driver and
  use a Python version supported by RapidOCR. `install.sh --with-web`
  downloads Chromium from the Playwright environment that runs AUA.
- Remote MCP closes the worker and removes its workspace when the client
  disconnects with a reply in flight, without reporting a crashed session.
- Nested buttons with the same label, identity and bounds now expose one
  target. AUA rechecks the live target before clicking. Independent controls,
  disabled wrappers and overlays retain their protections.
- Web checkboxes and radio buttons no longer expose hidden form values as
  text. A mixed checkbox reports `indeterminate: true`. An unknown or mixed
  state cannot pass an unchecked assertion. Action replies identify changed
  selections in `change.state_changed` even when no label changed.
- Browser context changes discard stale controls and images, even after
  failed navigation. Compact MCP returns the new page immediately after
  a storage reset, import, clear or HAR change.
- A dedicated browser can start from its own saved test state. Tab storage
  is ready before the first page script and scoped to the saved origin.
  New exports use owner-only permissions on POSIX.
- Existing Chrome now captures native pixels and resizes the image locally
  to avoid shrinking the live tab on high-resolution displays. Web captures
  leave editor styles, text cursors and animation timing alone.
- A web click no longer treats an unchanged confirmation that already
  matched before dispatch as proof of a new result. Check
  `observation_contract.readiness` or include a request in `until`.
- Action change counts compare the result with the page before the action,
  even if a private readiness check already saw the final page.
- An ordinary web click now checks visible progress before relying on
  still pixels. A background snapshot taken during the click can no
  longer replace a newer confirmed result. A closed tab ends the wait.
- Web flows with a new positive arrival after their final targeted click
  wait directly for that result. A confirmation already on the source
  page keeps normal settling. Compact results put arrival evidence first
  and avoid suggesting unchanged navigation controls after route changes.
- Recorded flows preserve a freshly verified action condition even on a
  named page. A duplicate-only OCR read now matches a fresh hierarchy
  preview. New visual content still changes the page fingerprint.
- Compact replies lead with verification, changed text and unique new controls,
  even for buttons with nested labels. They omit routine coaching on success
  and preserve the full ordered page, warnings and evidence references.
- Combined web clicks and checks use one tree per poll, without writing
  intermediate screenshots or exposing temporary handles. Mismatch advice
  skips fields from the original form. MCP page and proxy changes report
  diagnostics for the new action only.
- Busy regions and in-progress saves keep a wait open. A confirmation
  arriving on the final read replaces an earlier mismatch verdict within
  the wait budget, without repeating the action.
- A disconnected target during readback is reported as unsafe to retry
  across CLI, daemon and MCP. A failed observation after dispatch reports
  unconfirmed readiness with a sanitized error code.
- Web observations flag partially clipped controls. OCR deduplication
  recognizes garbled letters on the edge of a labelled control and preserves
  distinct item numbers when comparing similar labels.
- Direct web actions continue through same-site route changes and recheck
  their condition on the returned frame before saving it in flow memory.
  The first bounded visual check can use the configured Apple Vision provider.
  Only fresh, byte-identical frames share recognition within one wait.
- Capped action waits no longer advise repeating an already dispatched action.
- The warm daemon honors explicit capture, screenshot, OCR, logging, memory
  and timing settings from `--config` and profiles. A different configuration
  can no longer silently inherit a previous session's observation settings.
- `click-and-analyze` now takes the same verified path as `tap-and-analyze`.
  Web actions check for their result sooner and evaluate combined UI conditions
  against one browser snapshot per poll, including absence checks.

## [0.63.0] - 2026-12-19

### Added

- Compact web MCP now includes all browser controls. Tab changes and dynamic
  proxy changes return the active page in the same response. Action replies
  highlight browser errors, HTTP status codes and new unambiguous controls.
- `platforms.web.click_timeout_ms` bounds target clicks separately from the
  arrival check. A timeout returns `web_click_unconfirmed` and `retry_safe: false`.
  The default is 1800 ms unless an action timeout was explicitly configured.

### Fixed

- Slow web fonts no longer discard a usable DOM observation. Page screenshot
  timeouts leave a missing-image explanation. Chromium coordinate clicks in
  child frames verify pointer routing before pressing once.
- Action replies put the verification result and changes before long element lists.
  Unconfirmed clicks invalidate cached ids. Timeout guidance uses published handles
  and avoids inviting a second click.

## [0.62.0] - 2026-12-19

### Added

- The opt-in `web-compact` MCP profile offers smaller tool and observation payloads
  while retaining stable ids, duplicate controls, evidence, maps and saved flows.
  Use `full_result=true` on a read for the standard response.
- The C client accepts stable element ids for taps and text entry. Set
  `AUA_FAST_COMPACT=1` to request compact replies from the warm daemon.
- Both web profiles expose scrolling and saved flow inspection.

### Fixed

- Flow arrival evidence and the final screen use the same stable element ids.
- AUA withholds ambiguous next actions and avoids recommending covered controls.
- The native client preserves CLI flags, reads large replies in chunks and
  reports a lost reply without dispatching the same action a second time.
- Coordinate clicks inside an observed child frame wait for the frame to paint
  before sending a single click. Main-page clicks skip this wait.
- Web taps and simple text entry with an explicit arrival condition now wait for
  that condition directly. Ordinary web taps can confirm a stable change with
  two matching trees. AUA still checks the target before clicking, captures fresh
  evidence, and falls back to pixel checks for ambiguous transitions.
- Web reads use the viewport and title from the same DOM snapshot. Screenshots
  report their own dimensions even if the window resizes during capture.
- The CLI builds its command list once per invocation. Linux agents use procfs
  for lease ownership checks, including on minimal images without `ps`.

## [0.61.0] - 2026-12-19

### Fixed

- Chrome extension sessions wait for the initial DOM and keep track of their original
  tab even if navigation fails. Token-assisted sessions request cleanup on disconnect
  without grouping personal tabs. AUA reports lost connections and unconfirmed tab
  closure so callers can check the previous action before retrying.
- Automatic OCR on labelled screens now waits up to 500 ms by default. A stalled
  recognizer no longer starts another background job on every read, reuses old
  pixel text, or trains the screen map to ignore OCR. Use `timeouts.hierarchy_ocr_ms`
  to adjust the wait. Explicit and opaque-screen OCR retain the vision budget.

## [0.60.1] - 2026-12-18

### Fixed

- Files fetched through `download_url` and frame links are sent with `Cache-Control: no-store`.
  Behind a caching proxy such as Cloudflare, a `.png`, `.mp4` or `.zip` link used to keep
  working from the cache for hours after its one use.

## [0.60.0] - 2026-12-18

### Changed

- MCP results no longer attach the frame of an analyze or action result as an inline image.
  The path stays in `meta.raw_image` (on actions `observation.meta.raw_image`), as on the CLI,
  so a call no longer costs about 1,500 image tokens the agent did not ask for. `screenshot`,
  `capture_sheet` and `preview_render` still return their picture inline.

### Added

- Over `aua mcp --http`, a result that names a frame in `meta.raw_image` or
  `meta.annotated_image` also carries `raw_image_url` / `annotated_image_url`: a link the
  agent fetches with `curl` on its own machine when it wants to see the frame. Like a
  `download_url` link it works once and expires after 15 minutes. `download_url` itself still
  serves the connection's workspace only.

## [0.59.0] - 2026-12-18

### Added

- `aua mcp-token add NAME --ttl 24h` makes a token that stops working after that time, for
  handing out short-lived access to an `aua mcp --http` server. `aua mcp-token list` shows when
  each such token expires. Expired tokens are refused at once and dropped from the token file the
  next time a token is added. Tokens made without `--ttl` work until revoked, as before.

## [0.58.0] - 2026-12-18

### Added

- `device.reserved` lists targets AUA never picks by itself, by id or name: an iOS simulator's
  name or UDID, an Android emulator's AVD name or serial. On a host shared with CI, the runners'
  own simulators and emulator stay theirs. A target named explicitly with `serial` is still used.
- `session_start` over MCP takes `url` for platform `web`: the page the browser opens. A web
  session without one, and none in the server's config, is refused with that hint instead of
  `platform 'web' does not support capability 'virtual_targets'`.

### Security

- On `aua mcp --http`, a `file:` link (also behind `view-source:`) opens only inside the
  connection's own folder. The browser or simulator runs on the server, so a link to any other
  file showed the server's files to the agent.

## [0.57.1] - 2026-12-18

### Fixed

- After a `session_start` that failed and stopped the emulator it had booted, the next
  `session_start` on the same connection boots or selects a target again. It used to try the
  stopped emulator and fail with `device 'emulator-5554' is not attached`.
- Connecting to an Android device tries again, up to three times a second apart, when the adb
  server refuses to copy AUA's on-device server with a bare `FAIL`. On a machine whose adb
  server CI jobs also use, `session_start` failed with `could not connect to device …: FAIL`
  although the same copy worked a moment later.
- `aua mcp --http` keeps idle connections open for 120 s, longer than a reverse proxy such as
  cloudflared keeps its own (90 s). A call sent about 5 s after the previous one could get a 502
  when the proxy reused a connection the server was closing, which ended the agent's session.

## [0.57.0] - 2026-12-18

### Added

- `virtual_target_create` (and `aua virtual-target create`) on Android takes
  `options: {profile: "medium-phone"}`: a rootable Google APIs AVD on Android Studio's Medium
  Phone (or the Pixel 7) with its full 1080-pixel screen, so a remote agent can get a device
  that satisfies `needs: ["medium-phone"]` for evidence recordings.
- MCP tools for features only the CLI had: `flow_show` returns a saved flow's YAML and
  `flow_save` takes `yaml` (with `force`) to save an edited flow; `mock_list` lists the armed
  HTTP mock rules and `mock_clear` removes one by `rule_id` or all of them;
  `flags_apply_and_analyze` takes `flags` inline with `package`, like
  `aua flags set-and-analyze`. Over `aua mcp --http`, `mock_record` stop also copies the
  cassette into the workspace (`workspace_path`) so `download_url` can fetch it.
- `session_finish` returns `resources`: how long the session ran, its tool calls, the CPU time
  and memory of the target's process (AUA-started emulators), the host's free memory and disk
  at start and finish, the files left in a remote connection's workspace, and whether the
  target was stopped or kept warm (and until about when). Values AUA cannot read are null.
- MCP `session_start` takes `platform` (`android`, `ios`, `web`, `macos`, ...), so one `aua mcp`
  or `aua mcp --http` address serves every platform. The connection stays on the platform it
  chose for its later sessions; switching needs the previous session finished.
- Over `aua mcp --http`, the new `download_url` tool returns a one-time `curl` link that brings
  a file from the server back to the agent's machine, such as a screen recording or a scenario
  run's evidence. Each connection now works in its own folder on the server: relative paths
  land there, `session_start` names it under `remote_files`, and only files in it can be
  downloaded. Files stay until the connection's next `session_start` or until it closes, so
  fetch them after `session_finish`; folders a crashed server left behind go after 24 hours.
  Recordings and runs no longer pile up on a shared machine.
- Over `aua mcp --http`, `report_player` returns a download link to the player script for
  pages on the agent's machine, with where to inline it, and `report_publish` refuses with a
  hint to publish from the agent's machine, so no Drophere key is needed on the shared server.

### Changed

- Over `aua mcp --http`, `prepare_answer` and a caller-driven `prepare_run` hand back MCP
  calls (`session_start` with the contract YAML, `screen_record_start`/`stop`,
  `session_finish`, `prepare_run`) instead of `aua` commands the remote agent cannot run.
- Over `aua mcp --http`, `upload_url` puts the file in the connection's workspace, in the
  folder `path` names, and with `unzip: true` extracts a `.zip` next to it, so an iOS `.app`,
  a report or a project folder can come over. `download_url` takes a folder and serves it as a
  `.zip`, leaving out links inside it. `session_start` deletes only what the previous session
  left, so files uploaded after it finished stay.
- Over `aua mcp --http`, the web tool profile also gets `upload_url` and `download_url`, tools
  left out of the catalogue (`credential_request`) are refused, and the server instructions
  describe the workspace and `download_url` instead of the desktop credential dialog and
  `aua config exec`. `capture_sheet` returns its PNG inline like `screenshot`.

### Fixed

- A scenario run through `aua mcp --http` on a server started by launchd no longer tries to
  write its evidence to `/.aua-runs`, which nobody can write to. It goes to the connection's
  own folder.

### Security

- `aua mcp --http` keeps a remote agent's paths on its connection's files: tools write only
  inside the workspace and read only from the workspace, the uploads folder or a folder listed
  in the new `remote.input_roots` config. It also refuses what would open on the server's
  desktop: `session_start` with `headed`, emulators and virtual targets that are not headless,
  a headed web browser, the `existing-chrome`/`existing-cdp` web connections and the `macos`
  platform.
- A cassette file given to `mock_replay` over `aua mcp --http` must be inside those folders too, and
  an uploaded zip that would unpack to more than 8 GiB is refused, so one upload cannot fill the disk.

## [0.56.1] - 2026-12-18

### Fixed

- The release's Android Settings smoke waits for the home screen again. Starting Settings once
  before the session, as 0.56.0 tried, failed it every time, so 0.56.0 was never published.

## [0.56.0] - 2026-12-18

### Removed

- `build_start`, `build_status`, `aua build` and the `builds:` config. Build the app in the
  project's own CI on the server instead and call `install_app` with the file's path there.
  Remove a `builds:` block from a config that has one.

### Fixed

- Two CI checks that failed now and then: the nested-frame web test now waits for the click to
  land in Chromium's separate frame process, and the Android Settings smoke starts Settings once
  before the session, so a cold start no longer outlasts the 20 s foreground window.

## [0.55.1] - 2026-12-18

### Removed

- The `max_virtual_targets` host limit. It counted every emulator and simulator on the machine,
  CI's included, so it blocked AUA while memory was plentiful; memory and disk decide alone.
  Remove `max_virtual_targets` from a `host:` block that sets it.

### Fixed

- A build project's `env_file` now reaches `git` as well as the build command, so a private
  repository can be cloned and fetched with a token from that file (`GIT_CONFIG_*` variables).
- A scroll AUA reports as `already-at-end steps=0` counts as a step that did nothing, like a
  selector that matched nothing, so the flow export omits the flow instead of voiding the verdict.
  A run replaying a saved route scrolled up a chat that was already at its top, and a run both
  judges had passed on every criterion was reported as QA_ERROR.

## [0.55.0] - 2026-12-18

### Added

- Host limits keep a shared machine healthy. `aua host limits` sets how much memory and disk
  must stay free and how many emulators and simulators may run; before every boot AUA checks
  them, boots one at a time, and queues the sessions that do not fit in arrival order, answering
  `host_busy` with their place in line when a call has waited long enough. `host_status` and
  `aua host status` show free memory and disk, the room left and the queue. Off by default.
- `build_start` and `build_status` (`aua build start|status`) build a project the machine's
  owner configured under `builds:` at a pushed branch, tag or commit, in the background, and
  return the artifact path for `install_app`. Each project keeps one checkout so builds stay
  incremental; builds run one at a time behind the host limits.

### Fixed

- Sessions of one `aua mcp --http` server now lease devices as separate agents. They all ran
  under the same server process, so leases took them for one agent and one session could take
  another's emulator.

## [0.54.0] - 2026-12-17

### Added

- `aua mcp --http` serves AUA's MCP tools over HTTP, so a team can share one machine's
  emulators and browsers. Each MCP session runs its own `aua mcp`, so a remote agent gets what a
  local one gets, cleanup included. People sign in with Google, limited to the Workspace domains
  given with `--allow-domain`; scripts use tokens from `aua mcp-token add`. Over HTTP the
  `upload_url` tool returns a one-time `curl` link that brings a file, such as an APK, onto the
  server. Setup, Cloudflare Tunnel and a launchd service: `docs/remote-mcp.md`. Needs `mcp`
  1.29 or later.

### Fixed

- A scroll on a list that fills the screen now moves it. An edge-to-edge app draws its list under
  the whole screen and floats a top bar and a message field over it, and a swipe over 70% of the
  list started on one of them, which took the touch: on a chat screen both directions answered
  `already-at-end`. Vertical swipes on such a list now stay within its middle 40%.
- An app that refuses because a daily allowance is used up now makes the judges answer `blocked`,
  not `fail`, unless a criterion is about that limit. A run whose earlier runs had spent the
  device's image edits was failed by both judges, and its retry met the same spent allowance, so
  a working app was reported as a confirmed failure.

## [0.53.0] - 2026-12-13

### Added

- `--needs medium-phone` (MCP `needs: ["medium-phone"]`) puts an Android session on a standard
  phone screen: 1080 px wide and at most 2400 px tall, like Android Studio's Medium Phone or a
  Pixel 7. AUA reuses a free emulator of that size or boots a matching AVD. The report guide now
  records evidence on it, because the small 720x1280 emulators that keep test runs fast make a
  report look cramped.
- `session start --avoid-target SERIAL` (MCP `avoid_targets`) keeps a session off a device,
  such as the emulator a failed run just broke on. AUA picks another free compatible device, or
  provisions a new one when it may. The real-app controller passes it through as
  `--avoid-target`.
- The real-app controller can replay a cached route. A run that passes writes
  `cached-route.json`, and `--cached-route` replays it on the next run of the same goal before
  any model is asked, through the controller's own tool path. Each step finds its target again
  by resource id, text or description. At the first step that no longer fits the screen, the
  navigator and chat model take over, and the next passing run saves the repaired route.

### Changed

- `existing-chrome` now drives your Chrome through Microsoft's
  [Playwright Extension](https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm)
  instead of AUA's own extension. It runs full Playwright against the page and keeps AUA's tab
  in its own **AUA** tab group, closing it at finish. Install the extension
  (`aua browser extension install` opens its Web Store page) in the profile named by the new
  `platforms.web.chrome_profile` option (default `Default`; see chrome://version), and export
  `PLAYWRIGHT_MCP_EXTENSION_TOKEN` to skip Chrome's approval page. Needs the `web` extra. A
  failed attach says how to install it.
- The real-app judges see up to ten screenshots, one per distinct screen, instead of four, and
  `--judge-images` accepts 1 to 10 (default 10). With four, a ten-step chat run sent the
  permission prompt and two carousel cards but not the opened chat two bullets were about, because
  the opened chat and the home screen shared one map family. Re-asked twenty times, the two votes
  refused "name and avatar in the header" 14 and 16 times with the four screenshots and 5 and 11
  times with every screen.
- The decision navigator treats press and type on a text field as one move. When the target
  answer is sure of a text field and the operation splits between pressing it and typing into it,
  their probabilities add up: it types the quoted text when typing scored higher and the text is
  sure, and otherwise presses the field. A run had press 0.32 and type 0.66 on a field picked at
  0.98, and every such step went to the chat model. The decisions API's per-option probabilities
  are now kept with each answer.

- The real-app controller finishes with `not_achievable`, not `blocked`, when a control does
  nothing after two taps. A dead icebreaker chip was finished `blocked`, and a harness that never
  lets a blocked claim confirm a failure reported QA_ERROR for a reproducible product defect.

- The real-app controller carries on when it sends feature flags to a release build. Android's
  `run-as` refuses a non-debuggable build, so the flags cannot be read back; the run now records
  that as a warning instead of stopping. Any other failed read-back still stops the run.
- The real-app judge asks its neutral and skeptical votes at the same time. A two-vote verdict
  now waits for one model request instead of two, which saved 1.5-3.5s on every judged run.

### Fixed

- A judge that goes straight to OpenAI now reasons at its profile's effort. The judge swapped the
  effort for a token budget, which OpenAI does not take, so the request fell back to low: a
  medium profile ran at low.
- The real-app judges no longer see the controller's finish among the steps no screen showed.
  Listed after the last screen, it read as an app action, and votes took it for the menu tap that
  screen did show: the menu bullet was refused 4 times in 20 with it and once without.
- The real-app judges see the contract's bullets numbered (`- [0] ...`), the index they must
  cite. Left to count, a vote read eight bullets as seven and answered the last one
  `not_applicable`, which no verdict blocks: in 1 to 8 of every 20 votes, and in none of 40 once
  numbered.
- A description the icon namer guessed from an unlabelled icon's pixels no longer marks a screen
  as loading. The dimmed thumbs-up behind an open side menu was named "loading indicator", and
  the menu a run had reached was recorded as still loading.
- The real-app judge is told that a criterion asking a screen to show a name needs no title or
  header for it, unless the criterion says so. The skeptical vote read "opens a chat that shows
  that character's name" as "shows it as the chat's title" and refused "Ask Teacher": on a
  correct run it passed 8 of 20 votes before and 20 of 20 after. Reworded to a name that chat
  never shows, the same bullet failed 20 of 20 either way.
- The decision navigator's journey now says what the run really did. A swipe on a card was
  written "press 'Teacher'", a tap by visible text "press a control", and a cached route's
  steps were left out because they ran before its first question. On one run twelve swipes
  read as twelve presses with no menu ever opened, so on the Teacher chat the navigator pressed
  Menu to start the route again. Swipes and scrolls now name their direction and element, a
  tap by text names that text, and every step enters the journey.
- The real-app controller is told once when its moves go back and forth between the same two
  screens, each undoing the one before, and is asked to take the goal's next step instead. Two
  runs swiped a deck between its first and second cards until the step budget ran out: the
  existing no-progress stop only noticed one screen repeating. It is also told that in a deck
  the card in front is the chosen one, and that page dots are not tapped: told to "choose the
  second character", a third run tapped the "2 of 6" dot instead of the card's own button.
- The real-app judges no longer see what the controller concluded. Its finishing claim used to
  reach them labelled untrusted, and it still swayed them: a controller that took an empty
  Teacher chat for the start screen finished "not_achievable", and re-asked twenty times on that
  run's evidence the neutral judge failed the chat bullet 18 times with the claim and 3 without
  it, the skeptical 16 and 6. A dead icebreaker chip still failed 19 and 20 of 20 without its
  claim. The controller is also told that a new, empty conversation can look like the start
  screen, and that one naming what it chose, such as "Ask Teacher", has opened.
- `record start` no longer stays blocked forever by a recording undo that has no boot identity.
  One written while the target was going offline carries none, so the check that retires an undo
  from an earlier boot could never match it, and `recording_cleanup_pending` refused every later
  recording on that serial: six runs over eight days on emulator-5558. When such an undo's owner
  process is gone and no recorder is live, it is archived, as `aua teardown discard` would do. It
  still blocks while its owner lives.
- A swipe aimed at an element drags across that element when no scroll container holds it. It
  used to cross the whole screen when the screen had no scroll container, or move 2 pixels at the
  element's centre when one existed elsewhere. MCP `swipe` now takes the element (`id`, or
  `rid`/`text`/`desc`), and the real-app controller may pass its `id`. The Characters deck moves
  only for a drag on its card, and the screen-wide swipe started 26 px to the right of it, so two
  runs never reached the second character.
- The real-app controller and judge read a contract's words for what the user sees, not for a
  kind of widget: a carousel that shows one card at a time is a list, "the second" is the card
  reached by moving on once, and a name inside a label such as "Ask Teacher" is shown. Only a
  bullet about the layout itself is judged by the layout. Re-asked on a correct run's evidence
  worded "a list of characters", the neutral judge passed 9 of 20 votes before and 20 of 20
  after, the skeptical 16 and 19 of 20. A bullet the carousel does not meet stayed refused in
  20 of 20, and a dead icebreaker chip still failed 20 of 20.
- `flow run` no longer refuses a flow because the screen showed only the status bar at the moment
  it started. Between two of an app's windows, a splash handing over to its first screen, the
  hierarchy can hold nothing but system chrome, and a guest entry flow started right after a cold
  launch was refused as "the foreground package is com.android.systemui" while the app's landing
  was up a moment later. Such a screen is now read again for up to 3 seconds before the flow is
  refused; a screen that stays system chrome is still refused.
- The real-app controller is told when a setup flow did not start at all. A refused flow returns
  an error with no step and no remaining steps, and the note handed to the controller said the
  flow "still owed: nothing", as if the precondition were done.
- The real-app judge accepts a complete settled screen as proof that something is not shown,
  and treats a permission prompt over the app as the platform's, not the screen the app opened
  on. A skeptical vote used to wait for an entry that "explicitly establishes absence", which no
  screen can, and ended correct runs QA_ERROR. Re-asked on one correct run's saved evidence it
  left such bullets unverified in 31 of 80 votes before and 0 of 40 after. It also marked "the app
  opens on the chat" failed over the notification prompt in up to 9 of 20 votes, and in none
  after. On a dead chip's run it still failed 28 of 30 votes, and a reply that never arrived
  passed none of 20.
- The real-app judge can check how soon something appeared. Each journey entry now carries
  `at_s`, when its screen came back on the harness clock, and the journey note explains it.
  Without it a reply on the very screen its send produced was held not_verified for "within
  about 30 seconds". Re-judged on that run's evidence, the skeptical vote verified the bullet in
  4 of 4 votes with the clock and 0 of 4 without.
- The decision navigator takes a refused target or text answer as no choice. When the operation
  is "finished" there is no control to name, and the model may refuse; the run report then said
  the request failed (ValueError, HTTP 200). A refused operation still counts as a failed request.
- The real-app controller now sees how much of a capped wait is left. AUA ends every wait
  within a few seconds, and the controller adds a note saying how much of the wait it asked for
  remains. The note was only added to dict results, and the MCP client returns JSON text, so no
  real run ever showed it: a run asked to wait 30 s for a reply gave up after about 12 s while
  the app still showed "Thinking...". The controller is also told to wait out a reply rather than
  wait for words it guesses.
- The outcome judge no longer calls a press that changed nothing a loading capture. Such a
  frame is now `unconfirmed: true`, and a loading screen stays `loading: true`. A dead chip's taps
  were labelled loading, so both judges set them aside as "loading captures" although nothing was
  loading.

- A screen reached from a side-menu or drawer item is named after the item, not the menu.
  Tapping `sideMenuReports` used to record the screen it opened as `side_menu_reports`. In
  one case the chat was learned as a `side_menu_…` screen, and a controller then thought the
  menu was still open and stopped. Maps learned before this fix keep their old names.

- `app launch` closes another process's crash dialog that covers the app. A freshly booted
  emulator can crash one of its own services, and "Bluetooth keeps stopping" then covered the app
  on every launch, so the launch failed with `launch_observation_mismatch`. AUA now taps Close
  once, waits again for the app, and says so in the launch note. When the newest entry in the
  crash log is the launched app, the log cannot be read, or the dialog says an app is not
  responding, the dialog stays as evidence.
- Web taps by element ID or selector check which control will receive the pointer. A partially
  covered control can be tapped on an exposed part. A fully covered control returns a failed
  tap, and explicit point taps still use the requested coordinates.
- Web visibility checks account for clipping and transparent ancestors. Isolated browsers and
  CDP sessions now locate controls inside bordered and nested frames in page coordinates.
- CDP reports when its selected tab closes during an operation.

- A real-app judge vote that answers `fail` while marking no contract criterion failed is asked
  again, the same way as a vote that duplicates a criterion. One such vote, with every criterion
  verified, turned a passing row into QA_ERROR.
- The real-app judge is told when AUA reported an action failed, such as a swipe lost to a
  device reconnect. It used to read the failed action as done and the unchanged screen after it
  as the app's answer, so one vote refused a criterion that the retried action had proved.
- Android session startup checks connected targets once when sweeping old cleanup records.
  Disconnected emulators keep their pending device changes for their next connection.
- Cleanup preserves newer changes made by a subsequent lease holder. The watchdog backs off
  when device identity is unavailable and retires when only records from a different boot remain.
- Proxy startup rolls back partially applied settings and port mappings. Failed shutdowns keep
  their recovery records, and Android verifies that the system proxy setting was restored.
- CLI and MCP actions with an arrival condition report what was dispatched, what the last
  observation established, and how long the check waited. A failed readback gives a read-only
  next step.
- Apple Vision OCR on macOS now passes native options when recognizing screenshot text.
- An Android install that fails without a reason is tried once more after 10 s. Right after a
  cold boot the device can drop a streamed install, and adb then prints only
  `failed to install <apk>:`; the session used to give up there. An install the package manager
  refuses with a code (no storage, wrong ABI, signature mismatch) still fails at once. If the
  retry fails too, the error says the device gave no reason twice instead of ending on a colon.

### Removed

- AUA's own Chrome extension, its native messaging host and the `aua browser extension status`
  command. Remove "AUA" from chrome://extensions; the Playwright Extension replaces it.

## [0.52.1] - 2026-12-01

### Changed

- `existing-chrome` reuses the tab it opened when the next session is on the same site, instead
  of opening a new tab every time. A tab you took to another site is left alone. The extension
  gains the `storage` permission to remember that one tab id until Chrome closes.

### Fixed

- `existing-chrome`: a failed attach now reports its reason within 45 s, inside the CLI's 60 s
  budget for a call. An `attach_timeout_ms` set high (agents used 180000, from when a person had
  to click Attach) made AUA wait that long twice, and the caller saw `daemon_outcome_unknown`
  instead of the reason. The error no longer talks about approving a tab.

## [0.52.0] - 2026-12-01

### Added

- `--platform macos` drives any Mac app's window through Peekaboo, in the background, with the
  usual commands: `analyze`, taps by text or `--rid`, typing, key chords such as `cmd+o`, scrolling,
  and `app launch`/`app stop`. An open sheet or a macOS permission prompt replaces the window in
  `analyze`. Agents decline prompts on their own and press Allow only with
  `platforms.macos.allow_os_prompts: true`; they never type into password prompts, never answer a
  prompt about a terminal or agent app, and never drive terminals or agent apps.
  `aua --platform macos doctor` checks Peekaboo, Screen Recording and Accessibility, and
  `doctor --fix` opens the missing Settings pane. See `docs/macos.md`.

### Changed

- When the Chrome extension cannot attach a page, the error now points at `--platform macos` if
  Peekaboo is installed: it reaches Chrome's own pages, file pickers and system prompts.
- `aua doctor` now prints every platform check, such as `xcrun` and `axe` on iOS, instead of only
  the Android ones.

## [0.51.0] - 2026-12-01

### Changed

- A web lease (isolated, `existing-chrome` or `existing-cdp`) its agent has not used for
  `teardown.emulator_idle_stop_s` (20 minutes by default) now frees by itself, even while that
  agent's process is still running, so a forgotten session no longer blocks the next agent until
  someone runs `aua lease release --force`. Set `teardown.virtual_target_idle_stop_s: 0` to keep
  web leases for as long as their agent lives. Android and iOS leases are unchanged.

### Fixed

- Every other attached-Chrome run timed out with `chrome_extension_not_attached`. The native host
  stayed alive after its AUA process ended, so the extension handed the next run that dead
  connection. The host now exits as soon as AUA closes, and each run gets a fresh one.
- Attached Chrome (`existing-chrome`) keeps working while its window is covered or minimized.
  Chrome does not draw such a tab, and every command used to fail with
  `chrome_extension_timeout` after five seconds, even reads that need no pixels. Reads, `has`, text
  waits and actions now return the DOM without an image and say why in `meta.image_unavailable`;
  `screenshot` fails after at most two seconds with `screen_not_drawn` and a hint to uncover the
  window.

## [0.50.0] - 2026-11-28

### Added

- AUA is listed in the official MCP Registry as `io.github.The-Wordlab/aua`, so MCP clients and
  directories that read the registry can find it and start it with `uvx aua mcp`. Every release
  from this one on is listed by the release workflow.
- `llms-install.md` gives an AI agent the steps to set AUA up as an MCP server: what must be on
  the computer, the client configuration, and how to check that it works.

### Changed

- `LICENSE` is now the plain MIT text, so GitHub labels the repository MIT. The statement that the
  bundled FunctionGemma adapter has its own terms moved to a new `NOTICE` file, which ships next
  to `LICENSE` in the wheel and the sdist. The package's license field is now
  `MIT AND LicenseRef-Gemma-Terms-of-Use`. Nothing about the terms themselves changed.

### Fixed

- `analyze --annotate [PATH]` wrote no file when the screen had not changed since the last
  observation, which is the usual case right after `session start` or an action. It exited 0
  with no `meta.annotated_image`. The marked screenshot is now written on an unchanged screen
  too, on every platform. A later `analyze` without `--annotate` no longer repeats the path of an
  earlier call's annotated screenshot.
- On the web, an up or down `scroll-to`, `scroll` or `swipe` was aimed at any block on screen
  that scrolls sideways only, such as a `<pre>` with lines wider than the viewport. The page
  moved a few pixels per call, and `scroll-to`, `scroll` and `swipe --verify` failed with
  `movement-unverified ... evidence=container-unverified`. Such a block is no longer a target for
  a vertical scroll, which now moves the page; a sideways swipe still scrolls the block.
  Platform adapters report the axis through the optional `NormalizedTree.scroll_axis`; Android
  and iOS report none and behave as before.

## [0.49.0] - 2026-11-27

### Added

- `aua` is now a package name on PyPI too, so `uvx aua mcp`, `uvx aua --version` and
  `pip install aua` work. It holds no code: every release of `aua` installs the same version of
  `android-ui-analyser`, and extras pass through, as in `aua[web]`. Both names are on PyPI from
  0.48.0.

## [0.48.0] - 2026-11-27

### Added

- AUA is published on PyPI as `android-ui-analyser`, so `uvx android-ui-analyser --version` runs
  the latest release with no Git URL, and an MCP client can start the server with
  `uvx android-ui-analyser mcp`. Every release from this one on is uploaded by the release
  workflow; earlier versions still install from their Git tag. The wheel is the one already
  attached to each GitHub Release, including the bundled FunctionGemma adapter under the Gemma
  Terms of Use.
- The package installs a second command, `android-ui-analyser`, identical to `aua`. A runner that
  starts the executable named after the package it was given, such as `uvx`, therefore needs no
  `--from`. The package metadata now carries the project, changelog and issue links, and its
  summary names all three platforms.

## [0.47.0] - 2026-11-27

### Changed

- Attached Chrome mode has one flow: AUA opens `platforms.web.url` in a new tab of your Chrome and
  drives that tab. The extension's **Attach this tab** button and its `activeTab` permission are
  gone; the popup shows what AUA is using and keeps **Detach**. Without a `url`, attached mode now
  fails at once with `no_target` instead of waiting for a click.

### Fixed

- The first attached run after Chrome had put the extension to sleep timed out. The extension now
  opens the page in a new tab beside its opening page, and closes that page once it is attached;
  if opening fails, the page stays and shows why.

## [0.46.1] - 2026-11-27

### Added

- The attached-Chrome extension is in review on the Chrome Web Store (unlisted). AUA's native host
  accepts the store copy as well as a copy loaded unpacked, and opens tabs through the store copy
  when Chrome has it. Run `aua browser extension install` once more after updating.

## [0.46.0] - 2026-11-27

### Added

- Attached Chrome mode opens its own tab: with `platforms.web.url` set, AUA opens that page in a
  new background tab of your Chrome and attaches to it, with no **Attach this tab** click. An
  extension loaded from AUA 0.45 or older updates itself on that first run; retry it once.

### Changed

- `aua browser extension install` opens `chrome://extensions` and the extension folder on macOS
  and copies its path, so loading it once is a paste. After that the extension updates itself:
  a newer AUA refreshes the installed copy and the extension reloads when it is idle.

## [0.45.0] - 2026-11-27

### Added

- `aua journal stats [--days N] [--only web]` summarises this host's command journal: calls,
  failure rate, error codes, failing and slow commands, help lookups and command-line mistakes
  per surface, with web split into dedicated Chrome, extension and CDP.

### Changed

- Web `key` accepts the browser's own names (`PageDown`, `PageUp`, `End`, `ArrowDown`, …) as
  well as AUA's. `home` still opens the start URL.
- A scroll that moved nothing, and the MCP scroll tool, say that directions follow the finger:
  `up` shows what is further down. Most logged web scroll failures were `down` meant as the
  browser's down.
- The journal records why a command line was refused (`no such option; closest: --fields`,
  `missing …`), using AUA's own option names only.

### Fixed

- Changing the web URL or attachment no longer leaves the agent stuck on
  `leased_target_unavailable`: a held web lease the current config cannot list is released
  (after the same cleanup as `aua lease release`) instead of refused forever.
- A one- to three-letter typed value is hidden in the journal only where it stands alone.
  Before, typing `a` cut every `a` out of the record, error codes and element ids included.
- `aua report player --help` says pages with only images are handled too.

## [0.44.0] - 2026-11-27

### Added

- Attached Chrome tabs (`connection: existing-chrome`) can now change native dropdowns
  (`select-option`, MCP `select_option`) and drag (`drag-and-analyze`), like the isolated
  browser. Dropdowns work with an already loaded extension; drag needs the updated one.
- The Chrome extension has an AUA logo. Its toolbar icon is grey while no tab is attached and
  switches to colour while one is. Reinstall it with `aua browser extension install` and reload
  it in `chrome://extensions`.

## [0.43.1] - 2026-11-27

### Fixed

- A visible Chromium window (`platforms.web.headless: false`) no longer flickers on HiDPI
  screens. Pages render at device scale factor 1, so every screenshot, including the rolling
  capture's, redrew the window at a quarter of its size. Headed Chromium now starts with its own
  scale forced to 1 too; screenshots are unchanged.

## [0.43.0] - 2026-11-27

### Added

- `aua report player` (MCP `report_player`) now also adds an image viewer: clicking a screenshot
  on the page opens it fitted to the screen, with click, wheel or pinch zoom, drag to pan, ←/→
  through the page's images and Esc to close. Pages with screenshots but no video get it too.

### Changed

- The report guide records with animations on (`aua session start --animations`). AUA-started
  emulators run with them off, which turned recordings into one still per second once the waits
  were cut. It also asks for chapter times to a tenth of a second, read at several frames a second,
  and for screenshots at the device's resolution.

## [0.42.0] - 2026-11-26

### Added

- Evidence pages for people. `aua report guide` (MCP `report_guide`) explains how to turn a run's
  recording and screenshots into a page; how the page looks stays up to the agent. `aua report
  player` (MCP `report_player`) adds a video player to that page: it seeks from memory, frames
  portrait clips in a phone, and turns steps marked `data-seek` into chapters. `aua report
  publish` (MCP `report_publish`) uploads the folder to Drophere, optionally limited to email
  domains or addresses with an expiry, sets access before anything is uploaded, then checks the
  link, expiry, anonymous access and every file. The plugin ships the same guide as the
  `aua-report` skill.

## [0.41.2] - 2026-11-23

### Fixed

- CLI `inspect` and `resolve` reuse the browser session that produced the observation instead
  of opening temporary empty browser windows. `inspect` accepts published `el:` handles as well
  as legacy numeric IDs. If the session daemon is unavailable, these helpers report the missing
  daemon rather than silently opening an unrelated page.
- Visible web browsers allow 30 minutes for human sign-in and verification before idle shutdown.
  Headless browsers keep their five-minute limit, explicit idle settings still take precedence,
  and finishing a session still closes its owned browser.

## [0.41.1] - 2026-11-15

### Fixed

- Playwright 1.65.2 no longer fails web or CDP startup with `web_driver_outdated` merely
  because its internal `_abort` method moved. Deadline reads use the generated public
  wrappers, retaining current argument defaults and iframe handle conversion. Cancellation
  drains outstanding abort replies on both the 1.63 and 1.65 transports.

## [0.41.0] - 2026-11-15

### Added

- Android CLI **1.1.16919734** support: Compose composition/recomposition tracing through
  `profile start --enable`, smaller Perfetto heap captures through `profile heap --type perfetto`,
  ZIP trace artifacts, native delta-install improvements and their troubleshooting override.
  Status reports feature availability; new options check the installed version before claiming
  a target. HPROF remains the default and existing October CLI workflows remain supported.
- November input JSON is checked per action: missing, ambiguous, unsuccessful or malformed
  results cannot become false success when the native process exits zero. Original diagnostics
  and uncertain-delivery information survive CLI/MCP/daemon transport and helper cleanup.

- `select-option` / MCP `select_option` chooses a native single-select option by exact value or
  label through the optional `ui.select` runtime capability. Isolated web and CDP dispatch normal
  frontend input/change events on the observed control; missing/ambiguous/disabled choices,
  multiple-select controls and unsupported adapters fail explicitly without typing or keyboard
  fallback. Submitted choice values/labels are redacted in journals.

## [0.40.0] - 2026-10-29

### Added

- Optional Google Android CLI integration through AUA's platform adapter, with explicit user-local
  installation, operation discovery, structured results, shared CLI/MCP access, and leased device
  operations. Adds project/SDK tools, artifact analysis, official documentation, Studio and field
  diagnostics alongside existing AUA automation.
- Compose preview discovery/rendering and component-tree inspection/checks without an emulator.
  Previews compile the target and expose bounds, semantics and source locations as saved evidence.
- System tracing and JVM heap capture with caller-owned profiling sessions and write-ahead device
  cleanup; ordinary AUA interactions can run between trace start and stop.
- Authored agent journeys with ordered instructions, deterministic assertions and explicitly
  separate visual assessments, using existing goal-session evidence and cleanup.
- `--platform ios-device` captures screenshots from connected physical iPhones and iPads
  using Xcode's CoreDevice command, through the existing CLI/MCP screenshot and session
  interfaces. Sessions return PNG evidence without claiming hierarchy or input support;
  locked, disconnected and unsupported-device failures are explicit.

### Fixed

- Waits that expire before their first usable read report unknown visibility, never false
  absence. Failed batched reads publish unknown terms before deadline handling, including
  when an earlier poll had returned evidence.
- iOS simulator taps use AXe's physical down/up style to avoid acknowledged-but-undelivered taps
  on Xcode 27.

### Changed

- Compound iOS simulator waits evaluate their accessibility conditions from one fresh
  AXe tree per poll, reducing native calls and avoiding mixed frames during transitions.
  The optional `ui.query_batch` runtime capability preserves the existing selector path
  on other adapters; failed reads never establish that an element is absent.

## [0.39.0] - 2026-10-15

### Added

- An API cartridge step `- flow: sign-in.yaml` runs that cartridge's steps in its place, with
  its own headers, inputs and secrets, so a sign-in every flow starts with is written once in a
  file beside them. That file still runs on its own, e.g. to sign a `--session` in and do
  nothing else, and a session keeps a copy of it so a handed-over flow still finds it.

## [0.38.0] - 2026-10-14

### Fixed

- `run_realapp`'s first look after setup flows or flags now keeps a screenshot. The decision
  model answers from a screenshot, so it never saw the first step of such a run (a Simplification
  row always has setup), and the review had no "before" frame for it.

### Added

- `aua api run --session NAME` keeps one user across runs: what the steps saved (the sign-in
  token, a chat id) and the `{{install.NAME}}` ids (a device id), so the next run is the same
  user on the same install. A step marked `once: true`, the sign-in, is skipped when the session
  holds every value it saves, and a step can save what it sent (`request.json.<field>`). Every
  call is logged in full, secrets and tokens hidden, with a copy of the flow and its map version.
  `aua api session export NAME` zips a session, sign-in included, for someone else to
  `aua api session import` and continue; `list` and `delete` manage them, and a session unused
  for 14 days is removed.
- A `host-decisions.jsonl` row records `navigator_declined` when the navigator handed the step on,
  including a step it never asked about (`screenshot_unavailable`, `too_few_controls`, ...).
- `experiments.aua_controller.replay_question_shapes` replays saved QA screens through the
  decision model with the split questions and with one flat list, scored against what each
  passing run did. On 643 screens, split acted correctly on 198 and flat on 134, with 10 and 9
  wrong, so the navigator keeps the split questions. `--variants split,bounds` adds each
  element's pixel bounds and the screen size, as the chat model gets them. On 641 screens bounds
  acted correctly on 189 and wrongly on 9 to split's 194 and 11, inside split's own rerun spread
  (198 and 10), for 11% more cost, so the decision model still gets no bounds.

## [0.37.0] - 2026-10-14

### Added

- `run_realapp --nav-engine decisions` puts GPT-6 Luna's decision endpoint in front of the
  controller model. Each step it sees sends the step's screenshot and the controls on screen as
  typed choices; it takes the move only above the confidence gate and hands every other step to the
  controller model in the same conversation. Its requests and answers go to
  `controller/system-one-turns.jsonl`, and each `host-decisions.jsonl` row now names the navigator
  and the request it made (`navigator_call`, `navigator_attempt`), so a reader can pair a step with
  its decision request. Needs `OPENAI_API_KEY`. Jev (`typesafe`) shares the same bounded navigator.

- `{{now}}` in an `aua api run` flow is the current UTC time (`2026-01-31T09:30:00Z`). A backend
  that rejects a client timestamp far from its own clock made a fixed input fail days later.

### Changed

- With `OPENAI_API_KEY` set, an OpenAI model request that combines function tools with reasoning
  (every hosted judge vote: a forced verdict tool with reasoning on) now goes to OpenAI's
  Responses API instead of OpenRouter, and its answer comes back in chat-completions shape with
  its price in `usage.cost`. OpenAI's chat completions refuse that combination, so these requests
  used to depend on OpenRouter even with a company key, and an exhausted OpenRouter balance
  stopped every judgement. Without the key nothing changes.

### Fixed

- `aua api run` checks a step against its version's schema when the flow calls a constant path:
  `GET /notes/inbox` is now checked as the schema's `GET /notes/{}` instead of being reported
  under `not_in_schema`. An exact entry still wins.
- A step that expects an error reply (`status: 404`) is no longer held to the endpoint's schema.
  The schema describes what the version decodes on success, so the error body produced false
  `optional_absent` entries, or `decode_fails` when a field was required.
- A `save:` that reads a null stops the run there, as a missing value does. It used to be passed
  on as the text `null`, so the next step called `/notes/null` and failed somewhere else.
- A 204 or 205 reply is no longer checked against the endpoint's schema: there is no body to
  decode, so a required field read as missing.

## [0.36.1] - 2026-10-08

### Fixed

- `aua api map` and `aua api map new` expand a home-relative cache directory. The default
  `~/.cache/…` was used as written, leaving a literal `~` folder in the directory the command ran
  from.

## [0.36.0] - 2026-10-07

### Added

- `aua api map` keeps a versioned map of what each client version sends its backend and needs
  back, so a backend developer can check a specific app version without an emulator. Each
  version folder holds a `schema.yaml`, written by the calling agent from that version's data
  models at its release tag, and the `flows/` it runs. `aua api map new <client> <version>
  [--from <version>]` finds the tag and commit, lists the calls to map with their source lines at
  the tag, and, from an earlier map, which calls and API files changed between the two tags.
  `aua api map` reports each version's unmapped calls and the releases not mapped yet, and
  `aua api map freeze` records every schema endpoint and flow of a release so a later edit is
  reported, while new entries can still be added. AUA runs no model; the agent reads the code.
- A cartridge flow inside a map version is checked against that version's schema: a required
  field that is missing, null, retyped or an unknown `enum(…)` value is a `decode_fails` break,
  optional fields (`name?`) the backend left out are listed as `optional_absent`, `name: type?`
  must be present but may be null, and a stream's events are required (`done:`) or decoded only
  when sent (`tool?:`).
- A stream step reports `event_ms`, when each kind of server-sent event first arrived, so the
  time to the first reply text is visible apart from the stream merely starting. Steps take a
  `screen:` label that the result repeats.

## [0.35.0] - 2026-10-07

### Added

- `aua update --install` installs the latest release over the running `aua`, and
  `--install --version 0.33.0` installs a chosen one. A `uv tool` install of a release is
  reinstalled at that tag with the extras and `--with` packages its uv receipt recorded, and the
  user-level skill files that already exist are rewritten by the new version. A git clone, a
  `uvx` run, the plugins and any other environment are left alone: the result names the exact
  command for that install. Exit `0` means the target is installed or already current, `10` that
  the printed commands still have to run, `2` that the version is not a published release.

## [0.34.0] - 2026-10-06

### Added

- `aua api run CARTRIDGE` sends a backend the requests a client app makes, with no device. A
  cartridge is a short YAML file an agent writes from the app's networking code: the steps in
  order, values one response hands to the next request (`save: {token: body.access_token}`,
  then `{{token}}`), inputs a caller can change with `--input`, fresh per-run ids, and secrets
  read from the environment and never stored. Server-sent event streams are read to the end.
  `--save-expect` records each response's shape at the end of the file; a later run against a
  changed backend reports a missing or retyped field as a break and exits 8. The file holds no
  secrets or recorded values, so a backend developer can run the app's flow without the app.
  `aua api sample` prints an annotated example to start from.

## [0.33.0] - 2026-10-04

### Added

- Isolated web sessions can load unpacked Manifest V3 extensions with
  `platforms.web.extension_paths`. AUA uses bundled Chromium and a driver-owned temporary
  profile, reports service-worker URLs in `browser pages`, and discards extension state on
  session finish/reset. Context-recreating lab controls refuse to silently erase extension login.

### Fixed

- `aua back-gesture-and-analyze` (MCP `back_gesture_and_analyze`) refuses with
  `gesture_navigation_off` on an Android target using button navigation (`secure
  navigation_mode` 0 or 1). There the left-edge swipe is an ordinary drag the app receives, not
  the system back gesture, and it used to be reported ok, so a run comparing Back with the
  gesture saw two different outcomes from a working app. Use `key back` there; an unknown mode
  still swipes.

## [0.32.0] - 2026-09-30

### Added

- `aua drag-and-analyze` (MCP `drag_and_analyze`) drags on web, Android and iOS simulators:
  press at the start, optionally hold still (`--hold-ms`), move smoothly to the end over
  `--duration-ms`, release there without a fling, and return the resulting screen. Start and
  end are elements (`[ID]`, `--rid`, `--text`, `--desc`; `--to`, `--to-rid`, `--to-text`,
  `--to-desc`) or coordinates (`--coords x1 y1 x2 y2`, `--from-coords`, `--to-coords`). Use it
  for games, sliders, pull-to-aim, drag-and-drop and reordering. On the web a swipe is still a
  wheel scroll; a drag is a real mouse press-move-release that pointer handlers and canvases
  receive. iOS simulators drag with AXe's continuous swipe and refuse `--hold-ms`, since AXe
  cannot hold before moving. Adapters declare the new `device.drag` capability.
- `aua api check` reports what a backend change touches in the apps that call it, with no
  device. It exports the backend's OpenAPI spec before and after the change, reads every
  configured client repository through git at each release tag, and lists each change an
  already-shipped client can feel — a removed operation; a response field removed, retyped, now
  optional or now nullable; a new value in a response enum; a request parameter or field that is
  newly required, narrower in type or enum, or no longer nullable — once per changed schema,
  beside every client version that calls it and that version's own source lines. `coverage`
  says what the check could not see: untyped responses, versions left out, and what no OpenAPI
  spec describes. Each run scans only file versions it has not seen, so it brings itself up to
  date whenever it is used. `aua api usage` answers "which versions call this endpoint". The
  result tells the calling agent to classify each finding per version as decode fails, data
  silently missing, unaffected or unknown.

### Changed

- A web session closes its headless browser when it finishes. The daemon kept that browser
  running until its idle limit, 30 minutes later, although the next session's lease discards it
  anyway. Android and iOS keep their connection warm across sessions as before.
- A web daemon exits after 5 minutes without a request instead of 30, since it keeps a whole
  browser running. An agent silent that long mid-session gets a fresh browser on its next
  command. `daemon.idle_ttl_s` now defaults to unset, meaning the platform's own limit (30
  minutes on Android and iOS); an explicit value still applies to every platform.

### Fixed

- The platform conformance kit's wait check allows 2 seconds instead of 100 ms. The timeout is
  also the read budget, so a cold process spent it on first-call imports and failed a conforming
  adapter at `wait`. The prepared text is already on screen, so a fast adapter still answers on
  the first read.

## [0.31.1] - 2026-09-30

### Fixed

- Teardown closes the target connection it opens to replay an undo. The watchdog retries a
  failing undo every 15 seconds, and each retry left its connection open: on the web a Playwright
  driver and a headless browser, on Android the uiautomator2 server holding UiAutomation. One
  stuck web undo grew to 276 drivers and ~1,100 Chrome processes in an hour and pinned the CPU.
- A web or iOS session whose goal mentions an animation, transition or motion starts normally
  and leaves no undo behind. The goal's wording turned on Android animation scales on every
  platform, so the session failed on developer settings web and iOS do not have, after it had
  already journalled an undo that no reaper could ever replay. An explicit `--animations` on such
  a platform still fails, now before anything is recorded.

## [0.31.0] - 2026-09-30

### Added

- Jev types a text the brief quotes after "type exactly", as written and with `submit=false`.
  Every typing step used to go back to the chat model, although the string was the author's and
  needed no model at all. Jev picks which quote comes next; it never writes text of its own.
- Every frame the controller judge reads carries `rendered`: the mean luminance of its screenshot
  and whether it reads as dark or light. Element text cannot say whether a screen is dark, and a
  judge sees at most five images, so a theme run left its dark-mode bullets unverified.
- Claude Code and Codex user skills now discover Android, iOS simulator and web UI testing,
  with platform selection, agent-owned browser sessions and inline diagnostic guidance.
- Installation covers Codex's current `~/.agents/skills` path and its legacy skill directory;
  `doctor` checks both for stale guidance.
- Web observations now include bounded console, JavaScript error and network summaries in
  `meta.browser_diagnostics`, including action-bound waits. Error events survive noisy windows;
  counts report omitted events. The existing `logs.enabled` setting controls inclusion.
- `platforms.web.connection: existing-cdp` attaches to one existing local Chromium/Electron
  window, including packaged `file://` pages, and detaches without closing it or resetting its
  profile. The web extra is required; no additional browser download is needed for attachment.
- Isolated web configurations using `platforms.web.url` offer four independently leased context
  slots by default (`context_slots`). Concurrent agents receive separate targets and warm daemons;
  subsequent calls retain the assigned target. Explicit URL targets and attached windows stay
  exclusive. Finished attached sessions reconnect cleanly on the next session.

### Fixed

- On the web, a button is one clickable element, not one per icon and label inside it. CSS
  passes `cursor: pointer` down to every child, so a button's `<span>`, `<svg>` and `<path>` were
  each listed as clickable at the same point with no text to choose between them; on one mobile
  page half the clickable elements were such repeats. Only the element the pointer cursor starts
  on is clickable now, and a child with text of its own is still listed, as text.
- A `--rid` that misses but is exactly an element's desc or text, ignoring case, is answered
  with the flag that matches it, e.g. ``Use `--desc 'Open settings'` ``, instead of a
  nearest-element list. `--rid` matches resource-ids only, and a screen without them shows its
  controls by desc and text, so passing one of those strings is the wrong flag, not a typo.
- Jev reads the brief only up to the first step that names a tool Jev cannot issue, such as
  `app_force_stop`, until the run has called that tool. Reading the whole brief, Jev did a
  cold-start row's post-restart taps before the restart, and the row could not be judged.
- A judged frame whose raw capture the run cache already pruned is paired with the evidence copy
  of that same capture, which the manifest records, before falling back to its fingerprint. The
  light and the dark Chats home share one fingerprint, so the light home after Light Mode reached
  the judge with the first, dark image of that tree, and both judges failed a theme that switched.
- The real-app controller is told that a check showing something other than what the goal expects
  is a result to report with `achieved`, and that `blocked` is only for a step it cannot do. A
  persistence row saw its pin gone after a relaunch and finished `blocked`, and a blocked claim
  cannot establish a failure, so a reproduced product defect could not be confirmed.
- A wait the controller asked to last longer than AUA's ceiling now tells it, in `warnings`, how
  much of the requested wait is left and that calling again continues the same wait. AUA's own
  note saying the wait was capped never reached the model, so a run told to "wait once, at most
  60 seconds" for a reply gave up after a wait that ended at once, while the reply was still
  being written.
- A success claim made straight after a step the goal names by its tool is sent back once when
  the goal still asks for an action after that step, quoting what it asks. A cold-start row did
  its post-restart checks before the restart, was sent back for the missing relaunch, relaunched,
  and claimed success at once, so nothing was checked after the restart.
- The judge's screenshots keep the before and after of a tap that retitles its own screen. Choosing
  Spanish translated the language screen's title, so the English and Spanish lists read as two
  screens and the changed pair was never formed; whether the judge saw which language was marked
  depended on where the even spread happened to land. Frames with the same set of control ids now
  count as one screen for that pair.
- The judge reads an app relaunch's screen when the launch reports its arrival as unconfirmed.
  A launch puts that state beside its observation rather than in the observation's meta, so the
  frame was dropped: a thread list showing the renamed title after a cold restart reached the
  judge as a step it could not see, and the rename's persistence went unverified.
- A handle that matched nothing names the one on-screen handle it differs from only in its last
  characters, as a likely mis-copy, and presses nothing. A model repeated its own garbled copy of a
  text field's handle five times while every observation showed the real one.
- The judge credits a `wait` or `look again` that follows an action, with nothing pressed between
  them, as that action's settled result. A back arrow whose own frame caught a splash was failed
  though the wait after it showed Home; a recovery tap is still a different action.
- The judge's journey reports a force-stop under `app_force_stopped` on the entry after it, as
  evidence, instead of among `steps_not_shown`. A force-stop never has a screen, and the judge is
  told to refuse any criterion bound to a step not shown, so a real cold restart was refused.
- A bounded UI read that fails with uiautomator's `StaleObjectException` is read again while the
  wait's budget lasts, instead of once. The exception reports only that the tree changed under the
  dump, which a streaming chat reply does for seconds, and two such reads in a row used to fail a
  whole 60 s wait.
- A gesture AUA declined as `unsafe_action_target` ("No gesture was sent") also counts as a no-action
  miss. It carries no screen, so the classifier refused it, and one declined long-press voided a pass
  both judges had given.
- A text or resource-id selector that matched nothing (`selector_not_found`, raised before any
  press, with the screen it read) counts as a no-action miss, like a stale target. Counted as a failed
  action, one tap on a prompt that had not appeared turned a run both judges passed into QA_ERROR at
  flow export.
- The real-app runner sends an `achieved` claim back once when the goal names a tool for a step
  ("force-close with app_force_stop") that the run never called. A cold-start row claimed success
  without force-stopping or relaunching, and its restart could not be judged. The agent loop takes
  a `refuse` hook for it; a refused call is not executed and not counted as a claim.
- The judge's story names an icon control that has no text by its developer id (`[bookingsFab]`).
  Dropped, a floating action button a contract asserted was absent from every entry, and the judges
  could not verify it on the screen that showed it.
- The real-app runner sets feature flags once more when the first readback comes back with keys
  ignored. Right after a fresh install the set-flags link can reach an app that never stores it; one
  row of a 42-row sweep lost its whole run to one such read. A key the build no longer knows is
  ignored again and still fails the run.

- A goal's steps are no longer cut inside a parenthesis or a backtick-quoted label. "Tap the menu
  (`buttonNavBack`; not `User avatar`, …)" became a half step and a junk step, so Jev and the
  session's goal progress counted steps the author never wrote.
- A bounded Android UI read retries one failed reply while its budget allows, and the error now
  names the server's reason. A wait lost its whole 60 s budget to a single bad read twice in one
  evening, while the next read would have worked.
- The controller judge pairs each frame with its own screenshot (`meta.raw_image`) before falling
  back to the fingerprint index. A theme change leaves the element tree, and so the fingerprint,
  identical, so the light Chats home was shown to the judges as the dark one.
- The controller's durable UI wait treats a status poll that misses its 15 s budget as no news and
  keeps polling to the wait's own deadline. On a loaded host one slow read ended a 120 s image-edit
  wait after 20 s, and the row lost its verdict.
- Attached Electron screenshots preserve embedded guest previews on Retina displays. Native
  captures are resized to CSS pixels without asking Chromium to rescale guest surfaces.
- `proxy start`'s relaunch after the CA install brings the app back on the Activity that was in
  front, falling back to the default launcher only when Android refuses it. On a dev build with a
  second launcher it reopened the product instead, and that launch's splash covered the next
  explicit launch of the tools screen.
- A session that needs `audio` or `headed` only through `--needs` now boots a target with it.
  The flag became a need, but not the need a flag, so AUA booted a `-no-audio` emulator that
  could never satisfy the session asking for it.
- Flag read-back retries a `run-as` call once when the transport fails. One empty `adb shell`
  reply had reported a landed write as unverified; a `run-as` refusal is still returned at once.
- The controller judge is told when AUA reported a force-stop. The step leaves no screen, so a
  skeptical vote read a real cold restart as unproven; the journey note now also explains
  `app_restarted`.
- Android recording inspection reads each process's command line with one bounded read. Toybox
  `tr` spun forever on a process that exited mid-read, leaving an orphan that used most of a CPU,
  and a shell exiting mid-check could fail `record stop` as "ambiguous", which left cleanup
  pending and blocked every later recording on that emulator.
- `flags set` and `flags apply` no longer lose every flag when the set-flags deeplink is the
  app's first launch after a fresh install. The read-back now waits up to 15 s instead of 2 s
  before the restart, so a slow first cold start can write first; it still returns as soon as
  every key is present.
- Electron navigation no longer waits on a swapped guest frame's missing execution context;
  attached hierarchy reads skip unsupported webview frames while retaining normal iframes.
- Concurrent workers sharing an agent process now have separate target-selection locks,
  matching their scoped leases, so a blocked worker does not stall its siblings.
- Reconnecting a reclaimed browser or Electron attachment through a warm daemon reuses its
  validated target instead of failing with a device-use lock upgrade error.
- Session startup on a warm web daemon no longer attempts to upgrade its device-use lock while
  selecting the target. Failed startup releases a newly claimed lease, including errors during
  the initial storage snapshot, while retaining a lease already held before startup.
- WebKit goal sessions no longer fail while snapshotting storage on ordinary pages. Ephemeral
  WebKit contexts omit unsupported OPFS capture; cookies, local/session storage and IndexedDB
  remain included. Chromium and Firefox retain OPFS capture.
- Reassigned browser slots discard the previous agent's runtime and diagnostics after validating
  the new lease. Attached sessions detach their old transport while leaving the user's app open.
- Existing Chrome attachment includes structured network status/method metadata and sanitizes
  network URLs before returning inline diagnostics, matching isolated browser observations.

- Release verification reads the plugin's pinned version from `AUA_SPEC`, matching the new
  MCP launcher.
- CI resolves again. The `typesafe` extra was added without a relock, and it cannot share an
  environment with the `proxy` extra (`typesafe-sdk` pins pydantic to a `typing-extensions` and
  `h11` newer than `mitmproxy` accepts), so `uv sync --frozen` failed on every run since. The two
  extras are now declared conflicting for uv and the lockfile is regenerated; nothing installs
  both. CI and release test jobs now install `typesafe`, which the System One judge and navigator
  suites import — 80 of their tests had been failing on a missing module.

### Added

- The generated agent skill and `aua guide` now prompt agents after a completed manual feature
  check to prepare repeatable contract proof for a later build, with accurate controller-key and
  speed/cost boundaries.
- `aua doctor --fix` installs the host tooling doctor found missing when the platform knows
  how: on iOS, AXe through Homebrew — tap, `brew trust` (a current Homebrew refuses an
  untrusted tap, which is where a by-hand `brew install axe` used to stop) and install.
  `./install.sh --with-ios` does the same at setup. Nothing on a target is touched.
- `aua app launch <bundle> --arg ARG` (repeatable) hands an iOS simulator app its process
  arguments — how a test build reads launch flags — and MCP `app_launch_and_analyze` takes
  `arguments`. Android has no process arguments and refuses them rather than dropping them.
- The plugins' MCP server starts through a small shell launcher that looks for `uvx` in the
  directories Homebrew and the uv installer use before giving up, and names what to install
  when it is nowhere. An MCP host's PATH may not list those directories, and the plugin then
  reported only the host's bare "command not found".

- Model calls take the cheapest route they have a key for. Every hosted model request (controller,
  judge, icon names, grounding) goes through `llm_route`: an OpenAI model is called on OpenAI
  directly when `OPENAI_API_KEY` is set, and through OpenRouter otherwise. A direct answer is priced
  into `usage.cost`, so spend stops and totals keep working. See `docs/models.md`, which also lists
  the one setting that switches each model role.
- `aua config exec --optional NAME` passes a credential when it is set or in the .env file, and
  never asks for it.

- `icon_names` (off by default): a clickable control the app never named gets a short name read
  off its pixels by a hosted vision model, once per distinct icon, kept in one SQLite
  database shared by every AUA run on the machine (`icon_names.db`, default
  `~/.android-ui-analyser/icon-names.db`, never a per-run cache). It lands in `content_desc`
  marked `named_by`, so every reader sees
  "hamburger menu button, opens the side drawer" instead of "unlabelled control, top left".
  Measured on one app: 26% of offered controls were unnamed; the default model named a
  hamburger correctly three times out of three in 0.6-2.6 s for about $0.00005, so the whole
  app costs a few thousandths of a dollar once. A crop the model sees nothing drawn in is
  remembered too, so no screen read waits on the same question twice. Needs
  `OPEN_ROUTER_API_KEY`.
- The app map now remembers each screen's layout tree: what is where, top to bottom, with
  tap/scroll/input/selected marks, repeated rows collapsed and system chrome dropped.
  `aua map --screen <name>` prints it (and `--json` carries it as `layout`); a logical name
  prints one tree per feature-flag context. The dashboard's App map shows the same tree per
  screen.

- Opt-in `connection: existing-chrome` drives one explicitly approved, already-open Chrome tab
  through AUA's semantic UI, screenshot, diagnostics, map and flow surfaces. A bundled Manifest
  V3 extension/native host detaches on disconnect and cannot read browser cookies, history, or
  unapproved tabs; isolated Playwright remains the default.

- Opt-in `aua mcp --tool-profile web` (or `AUA_MCP_TOOL_PROFILE=web`) exposes a focused web
  session/UI/map/flow/browser catalogue and matching agent instructions. The default `full`
  catalogue and shared engine dispatch are unchanged.

- `run_realapp.py --judge-engine typesafe` judges a finished run against its authored contract
  with a TypeSafe System One model (`jev-latest`) instead of the chat-model judge ladder.
  Each contract bullet is scored on a four-level evidence ladder and two
  yes/no questions ask whether something outside the feature stopped the run and whether the
  run ever arrived; the five-way verdict is then composed in ordinary code from those numbers,
  against thresholds a caller can read and change. One run costs one request. Install with the
  new `typesafe` extra and set `TYPESAFE_API_KEY`.

  This judge returns no written justification: a System One model generates no text, so its
  per-criterion evidence names the level a criterion landed on rather than quoting a screen.
  Runs that need a written rationale still want the chat-model judge.

- The System One navigator's journey now records every step the run took, not only the steps the
  navigator itself won. In the default configuration it wins a minority of them, so the model was
  being told it was on step 6 of a run that was on step 12 — and the measurement that justified
  sending a journey at all had been taken on a journey built from every step, which is not what
  shipped. Turns also close before any early return, so a step the navigator could not read no
  longer closes the previous turn against a screen it never saw.

- What an action did is now reported as counts rather than as a guess about their meaning. The
  previous wording asserted a screen was "still working on the last action", which is wrong on a
  toggled switch, where one control changing is the completed action, and wrong on a relabel,
  which AUA reports as `changed` with nothing added or removed — a field that was not being read.

- Element digests, screen fingerprints and pixel bounds no longer reach the model: the numbered
  menu kept them out of the questions while the state body carried them on every element.

- `wait` is now an action the System One navigator can actually take, mapped to
  `wait_and_analyze`. It was offered as an answer and never honoured: choosing it handed the step
  to the controller model, which was then paid to answer the same question about the same screen.
  The repeat guard bounds it without a counter — a wait that leaves the screen identical is the
  same (fingerprint, action) pair, so the second one escalates. `blocked` stays refused, because
  acting on it means ending the run.

- Controls the app never named are described by where they sit ("unlabelled control, top right of
  the screen") instead of falling back to their own 32-character id. Measured over two recorded
  runs, 19 of 176 options handed over — 11% — were raw digests, the exact opaque value the
  numbered menu exists to keep out of the request. Dropping them is not safe: this class of app
  leaves many genuinely pressable controls unnamed.

- Scrolling is now two actions, `scroll_down` and `scroll_up`, instead of one `scroll` action
  plus a separate direction question — the shape the public Jev browser harnesses use. "Which way
  should this screen be scrolled" was a hop of indirection, and gating on the minimum of two
  separate questions' confidences is exactly what jev-1.13's notes warn against. Replayed over 11
  saved screens the merged form chose the same action 11 times out of 11 and asked 2% fewer
  tokens, so the extra question was buying nothing.

- Every System One call's transcript entry now carries the harness's verdict on it: whether the
  proposal was taken, and when it was not, which rule refused it and what the gate needed. A step
  handed to the controller model used to appear in the log as the controller model simply acting,
  with no trace of the refusal that put it there.

- The System One navigator's journey now says what an action actually did instead of whether the
  screen fingerprint moved. "screen changed" was a boolean, so a button losing its label while a
  login was in flight read exactly like arriving somewhere new — and the navigator, told only
  that, pressed the same button again. The frame already carried the difference (same activity,
  2 of 32 controls redrawn, against a wholesale replacement) and compaction was dropping it before
  anyone read it. Replayed on the real step, confidence fell from 0.86 to 0.63 — below the default
  gate, so the step goes to the controller model — while the steps that were genuine progress
  stayed at 0.96 and 0.99.

- Finishing is one of the System One navigator's moves (`achieved`, `already_satisfied`)
  beside the presses, scrolls and `wait`, instead of a separate `outcome` question answered on
  every step. The separate question had no true answer mid-run, so the model was made to pick one
  regardless and its `in_progress` veto then blocked correct finishes; one question, one answer,
  and a finish carries its own outcome and is gated on its own confidence.

- A System One navigator run now writes `controller/system-one-turns.jsonl` beside the chat
  model's own `model-turns.jsonl`: one object per call holding the state sent, the questions
  asked, the raw answers with their probability distributions, the latency, the input tokens and
  the dollar cost. The navigator report gains `usd` alongside `input_tokens`. Without this a run
  could be summarised but never audited.

- `run_realapp.py --nav-action-space full` widens what the System One navigator may answer from
  presses alone to presses, scrolls, back and finishing with an outcome — the shape the public
  Jev browser harnesses use. One request returns the action and every operand it might need
  (which control, which direction, which outcome), so the operands belonging to actions that
  lose cost nothing: a System One request prices its state once and answers in parallel.
  Typing still goes to the controller model in both spaces, because a System One model returns
  a choice and never a string. The default stays `taps`.

  Finishing carries the outcome only and never a note: the note is free text, and a fabricated
  one would reach the judge as evidence of something no screen showed.

- `run_realapp.py --nav-engine typesafe` lets a TypeSafe System One model answer the narrow
  "which control moves toward the goal" steps while the controller model keeps the rest. It is
  gated on the model's own confidence (`--nav-min-confidence`, default 0.80) and proposes taps
  only: stopping, going back, scrolling and typing all stay with the controller model, because
  a wrong stop corrupts a verdict where a wrong tap costs a step. `--nav-shadow` records what it
  would have chosen without letting it act. It also never repeats a tap on a screen that has
  not changed, because a System One model reads each screen from scratch and would otherwise
  loop. Navigation is where a run spends its requests — tens per run against the judge's
  two — so this is the half worth making cheap.

- An observation names what the app asked its own backend since the last one, and what came
  back: `meta.network_calls` carries
  them as `["PUT /v1/profile -> 200", "POST /v1/send -> no answer yet"]`. A
  screen mid-load, a screen whose tap failed, and a screen whose tap did nothing at all are the
  same hierarchy; this says which. Reporting only the *unanswered* calls measured to nothing on a
  real run — that backend answers in 55 ms and AUA settles the screen before handing an
  observation back, so 25 calls happened and none were in the air when anyone looked, while those
  same windows held a `401` and its retry and the `PUT /v1/profile -> 200` that was the change
  under test. Needs
  `aua proxy start` and `network.app_hosts` naming the app's own backend; the key is absent when
  nothing is in the air, when no backend is named, and when no proxy is running, so a quiet
  response pays nothing for it. Only calls started in the last few seconds count, because a chat
  app holds a streamed connection open by design and a signal that is always on is not a signal.

  Naming the backend is not optional tidying. With the proxy running against a real app, every
  call it caught belonged to a vendor SDK — push registration, a Firebase config stream that
  stayed open across three screens, RevenueCat, Facebook, an analytics beacon — and none of them
  hold a screen up. Replayed through a navigator they raised no false wait, but cost confidence
  on every screen that carried one, enough to push two ready screens back to the expensive model
  for nothing. Nothing in a URL tells a backend from a vendor, so the caller says which.

- The run judge is shown what the app asked its backend, and told what it is worth. A frame's
  `meta.network_calls` is the only evidence in a judgement that did not come off the screen, so
  it arrives with a note: host-observed at the proxy, scoped to the app's own backend, and proof
  that a request was sent and answered — never proof that anything rendered. A criterion about
  what a screen shows still needs a frame that shows it. The note is attached only when some
  frame carries the field.

- The System One navigator asks one question instead of two. A press is no longer an action plus
  a separate "which control" answer — each pressable control *is* an action, listed beside the
  actions that operate on nothing. The old shape made the model name a control even when it chose
  to wait, and gated the step on the minimum of two confidences about different things. Measured
  over 60 real screens three times, the merged form is steadier (median confidence 0.54–0.55
  against 0.47–0.48) and acts on the same taps at the same accuracy; it is one question with one
  answer and nothing discarded. Finishing still reads `outcome`, and is still held back by it.

- A System One navigator's journey now quotes each screen instead of counting its controls, and
  names each step in the words the model itself answers in. A turn used to read
  `tap_and_analyze on 'X'` / `7 controls appeared, 2 went away, out of 32`; it now reads
  `press 'X'` / `the screen did not change: Welcome back · [Sign in] · [Browse as a guest]`.
  Counts are facts about a screen the model never sees — they cannot tell a login page from a
  settings list, which is exactly how a model knows it is going in circles — and `tap_and_analyze`
  is AUA's function name for a move the model described as pressing a control. Measured over 200
  saved steps, three times: at the 0.85 gate this went from 19 steps at 74% fidelity to 26 at 83%,
  more coverage *and* more accuracy. It is the largest measured change to this navigator.

- Every judgement now records the request that produced it — the instructions, the question, the
  evidence and the schema — beside the verdict, in `judge/judgements.jsonl`. The log held only
  what came back, so a criterion marked unevidenced could not be told apart from a criterion whose
  evidence never arrived; on a real run it was the second, and the frame that proved the clause
  had been dropped before the judge ever saw it. Screenshots are counted, not stored.

- The System One navigator takes one more look before handing a near miss to the chat model: a
  move scored between 0.60 and the gate waits for the screen once and asks again. The same
  request replayed eight times scored 0.66–0.78 and never crossed 0.80; read again after a wait
  it scored 0.85 every time, because the first frame was a login page still finishing.

- A host action AUA refuses as stale (the screen moved between the read and the press, so
  nothing was sent) is marked `ignored` instead of counted as a tool error and a step: the
  navigator forgets it, the screen is read again, and the same navigator is asked about the
  screen as it is now. The run summary reports `host_ignored_actions`.

### Changed

- Jev reads the whole brief and answers three narrow questions in one request: what kind of move
  comes next, which control a press would land on, and which quoted text a typing move would
  type. It used to answer one merged question about a single step of the brief, tracked by a
  pointer. Replayed over 378 saved QA screens, that pointer was on the wrong step for most
  hand-overs, and "this step is done" or "back" took the probability whenever a step's words
  missed the screen. On held-out scenarios Jev now acts on 58% of screens instead of 21%. The step
  pointer and its extra "is this step done?" ask are gone, and stopping a run is always the chat
  model's call.

- Jev hands a near miss straight to the chat model instead of spending a wait on a second look,
  and a pick under the gate is no longer rescued by its own probability. Over 51 QA runs the
  second look cleared the gate 9 times in 33, and every one of them added a device step and a
  frame the judge had to read; the rescue was a second threshold on the same judgement.

- `docs/ios.md` says that element bounds are accessibility frames, which a rim or artwork
  running past the view's edge widens by a few points, and what to measure instead for a
  pixel-exact layout check.

- Every model role now defaults to GPT-6 Luna: the controller (reasoning off, so it can use an
  OpenAI key directly), the judge (reasoning on; 96% pass/not-pass agreement with DeepSeek V4.1 over
  27 saved rows, no passing row judged failed) and grounding. DeepSeek V4.1 remains the judge's
  first fallback. Icon names stay on DeepSeek V4.1 Flash: Luna named an empty radio button a
  loading indicator every time, which made a settings screen read as stuck.

- The System One navigator reads a scripted goal one step at a time. A brief like "open the
  menu and look, then close it. Send a message and wait for the reply, then open the menu
  again" is cut at its own sequence words with AUA's `goal_phases`; the model is asked about
  the current step, told what is done and what comes after, and a finish answered while steps
  remain means "this step is done" and moves the pointer (one extra question, never a device
  step). Measured on one row: the picks that had to know which phase the run was in sat at
  0.21-0.51 and were all declined; the two that did not were 0.96 and 0.85. A screen with one
  text field now offers one typing line naming that field instead of a tap line and a type
  line that split the vote 0.54/0.46 between two doors to the same room.
- The System One gate now also takes a pick whose own probability clears the gate while its
  confidence sits between 0.60 and the gate. Jev reports both numbers and the confidence runs a
  median 0.03 under the top probability (never more than 0.07 over 399 saved answers); measured
  on 112 aligned steps the picks this admits were three for three right, each of which had cost
  a wait, a re-ask and a chat-model call for the very press it named.
- Maps learned by an older AUA (map schema below 5) retire themselves on first load, on every
  install: screens, routes, contexts and research questions are archived beside the map as
  `index.v4.json` and rebuilt from scratch, while taught knowledge, deeplinks, recipes, notes,
  launch activity and vocabulary are kept. Bump `MEMORY_SCHEMA_VERSION` for any map field
  change; raise `MEMORY_LEARNING_FLOOR` only when old learned data would mislead.

- `run_realapp.py` judges with one neutral vote by default; `--judge-votes 2` still asks the
  neutral and skeptical stances to agree. Over 44 judged rows the second vote agreed 34 times,
  turned two confident fails into `unverified`, and caught one made-up proof frame, for 5–7
  seconds and double the judge cost per row.

### Fixed

- Stopping one emulator no longer shuts down the others. AUA signalled the emulator's whole
  process group, which also holds `netsimd`, the network simulator the host's first emulator
  starts and every later one shares; the other emulators then lost it and exited. Only the
  emulator process is signalled now.

- Harness run totals now include Jev navigation and judgement alongside chat-model spend,
  including known Jev usage when a later step fails or is cancelled. The cost table shows
  Jev separately and labels its input-token pricing as an estimate, not reported billing.
- The System One menu now offers a text field as "Tap the text field 'Ask me anything' so text
  can be typed into it" instead of "Press 'Ask me anything'", and the state carries its `editable` flag, so a goal that says "tap the composer and type" can tell
  the field from the button beside it. Live, every option read "Press '…'" and the only
  "composer" on screen was the attachments button's resource id, which the model pressed
  twice at 0.96 and 0.93; the chat model then paid to close the sheet each time.
- OCR readings that are not text no longer join a hierarchy observation: a single glyph read
  off an icon ("+", "2", ">"), pixels inside the status bar or the keyboard ("| g",
  "ASDFGH"), and a misread of a label the tree already has with an icon glued to its front
  or a moved space ("if. Plana trip" for "Plan a trip"). Measured on one real session,
  every landing screen carried three or four of these and a keyboard screen ten. Text the
  tree cannot see still comes through; that is what the OCR pass is for.
- MCP `session_start` now describes and schema-validates artifact prerequisites: `evidence=all`
  and `junit=true` require a non-empty `artifacts_dir`; default/`failures` and `none` do not.

- MCP action schemas distinguish returned element `id` values such as `el:...` from the app's
  resource/test `rid`, preventing agents from confusing these selector fields.

- Web actions with `until` and bounded waits now use the browser's passive read deadline
  capability, preserving one action and its arrival check instead of failing after mutation.
  Web support requires Playwright 1.63 or later to cancel and drain timed-out reads.

- Session start accepts explicit `evidence: "none"` / `--evidence none` without an artifact
  directory, matching the no-evidence intent across Engine, CLI and MCP.

- Browser CLI controls now use the same warm browser context as semantic UI actions, so
  storage, mocks, offline mode, logs, pages and traces persist across commands. Unavailable
  daemons fail explicitly instead of changing a disposable context.

- Goal-session start and finish keep the browser baseline in that same warm context so
  finishing a CLI session restores the storage and browser controls it started with.

- Long web target URLs use short deterministic daemon socket names within macOS limits,
  retaining per-target isolation and daemon discovery.

- Closing the active popup restores its live opener or another remaining page; closing the
  last page recovers a page on the next operation.

- The controller harness no longer hides an off switch from the model. Frame compaction drops
  flags whose false is merely a default, and `checked` had been swept up with them, so a
  switch that was off looked identical to an element that was no switch at all and a contract
  bullet like "the X switch is off" could never be verified. A `checked` of false is now kept
  (a `checked` of null, meaning no switch, is still dropped), matching what `aua` itself
  reports. Everything else the projection trims is unchanged.

- Frame compaction no longer reads a raw hierarchy dump's `checked: false` on every node as a
  switch, and drops Android's own status bar (`com.android.systemui`) from the model's view of a
  screen. On a real first frame 22 status-bar nodes had become thirteen junk options such as
  "Press '11:28 [switch is OFF]'" beside the one real control.

- The judge's frame sampler keeps a screen that appeared twice when seats are free, ranking
  repeats above blank frames, so a criterion proven on a repeated screen is not left unevidenced.

- A fresh emulator that session start booted itself is no longer refused because of a lease
  record left by a dead run on the same serial. Process-bound leases do not age out while their
  owner lives, and an agent process outlives every emulator it starts, so a record from a run
  whose emulator was stopped 23 hours earlier still read as live; the new boot was refused as
  "leased by <owner>", rolled back, and the caller fell back to waiting. A record acquired
  before a boot on a serial that had no live device is dropped before the claim; one acquired
  after the boot, or on a serial that was online, is still a real holder.

- A boot that session start rolls back no longer stays the session's target: the caller's
  retry used to wait its whole budget for the rolled-back, offline serial while the device it
  wanted had long been free.

## [0.30.0] - 2026-09-19

### Added

- A built-in Playwright-backed `web` platform reuses AUA's semantic `analyze`, stable selectors,
  actions, screenshots, waits, flows, maps and sessions for HTTP(S) pages. DOM test ids and HTML
  ids become `resource_id`; only viewport-intersecting nodes satisfy presence checks.
- `aua browser` and matching MCP tools add browser diagnostics, cookies/web storage and cache
  controls, offline/throttling, scoped CORS, context proxy, HAR record/replay, request mocks,
  session reset, popup/tab/frame inspection, and Playwright traces. URL path/query is now the
  shared map surface, and goal cleanup restores the browser session baseline.

## [0.29.0] - 2026-09-18

### Added

- `aua app uninstall <app-id> --yes` and MCP `app` with `action=uninstall, confirmed=true`
  remove an installed app through the selected platform adapter on Android and iOS.
- iOS simulator app data: SQLite discovery, read-only WAL-aware queries, schema inspection,
  confirmed data mutations and backup/restore; configured feature-flag deeplinks with UserDefaults
  verification; `.plist` preference setup flows with journalled restoration at session cleanup.

### Fixed

- Outcome judges now bind delayed-result criteria to the action that completes the contract,
  such as returning after background work, without accepting unrelated later actions as proof.
- iOS presence checks and `scroll-to` now exclude off-screen accessibility nodes retained by
  SwiftUI, matching the viewport used by `analyze`.
- iOS restart now launches an already-stopped app instead of aborting on simctl's multiline
  "found nothing to terminate" response.
- Automatic cleanup no longer warns about a different platform on every command or reports
  failed cleanup as a successful reset. Pending cleanup remains visible in `teardown status`.

## [0.28.0] - 2026-09-17

### Added

- The experimental real-app controller can opt into `voice-input`, exposing a
  `speak_into_microphone` action that injects synthetic speech while holding or toggling the
  app's record control. Voice scenarios no longer record emulator silence and misreport the
  app's correct "nothing heard" response as a product failure.

- Real-app controller results now warn when the current screen belongs to another package,
  helping the controller return to the app under test without blocking legitimate system flows
  such as document pickers.

### Fixed

- Outcome judges now verify action-result criteria only from the frame produced by that action.
  A later recovery action reaching the expected screen can no longer hide the original failure.

- `aua record stop` no longer fails a recording whose screen never changed at all. A wholly
  static window makes `screenrecord` emit a single frame, so its media length is exactly 0.0s,
  and the aggregate "captured nothing at all" guard fired underneath the per-segment rule that
  already excuses stillness: an 8.02s idle recording exited 3 with `recording_coverage_failed`
  while holding a valid 37 KB MP4. A partly idle window passed and a wholly idle one did not.
  Zero media now fails only where no `static_screen_no_frames` gap accounts for it. No segments,
  a missing supervisor completion, an unreadable or unfinished segment, a non-zero recorder exit,
  and stretches where the encoder was not running all still fail.

## [0.27.5] - 2026-09-16

### Fixed

- Release validation no longer assumes a second passive-read retry can be scheduled inside a
  150 ms wall deadline on a loaded macOS runner; deterministic coverage still verifies retries,
  strict deadline reuse, and that read failures never prove UI absence.

## [0.27.4] - 2026-09-16

### Fixed

- Judge packets group host-observed before/change/return row-order checkpoints with their named
  action steps, retaining recurrent states rather than deduplicating away the return. Callers may
  explicitly request five native screenshots for multi-state contracts; the default remains four.

- Judge evidence retains relative positions for labeled controls and prioritizes captured
  form-validation outcomes. Image selection spreads across the journey even without screen names,
  rather than omitting later observed states; raw handles and pixel bounds remain excluded.

- Predicate waits treat a failed bounded passive UI read as an unconfirmed poll and retry within
  the original deadline. They never reconnect the automation server or infer absence from a read
  failure; cancellation and unsupported-capability errors remain immediate.

- Controller action evidence resolves opaque UI handles against the immediately preceding fresh
  observation. Independent judges receive the observed target labels and evidence reference in
  action order, so named menu actions remain distinguishable after element handles are removed.

## [0.27.3] - 2026-09-16

### Fixed

- Android text-clear recovery no longer multiplies AdbKeyboard clear-broadcast retries through
  reconnects. It allows one semantic refocus of a verified editable field and one accessibility
  clear retry, then requires empty-field proof. Replace-input fallback never clears a second time
  through IME send; changed/unknown focus or an unverified clear fails without fallback typing.

- Public MCP long-press exposes its existing fresh semantic selector path. Real-app compact tap
  and long-press retain ID-first guidance but also allow one observed text/resource-ID/description
  selector and a bounded occurrence index for duplicate rows. Ambiguous selections remain refused;
  coordinates, first-match guessing and selector/ID combinations are not exposed by the controller.

- Finishing an unattended session now retires its registered teardown watchdog after the
  exact owned virtual-target boot stops and before lease release. An old boot's unreplayable
  undo records remain available for deliberate recovery without an orphan polling process;
  unverified watchdog termination remains a cleanup failure. Child watchdogs are also reaped.

## [0.27.2] - 2026-09-16

### Fixed

- Release qualification uses deterministic judge-budget clocks and only announces signal-test
  readiness after cleanup protection is active, removing macOS CI races without changing runtime
  deadlines, cancellation, signal forwarding or cost accounting.

## [0.27.1] - 2026-09-16

### Fixed

- Compact controllers retain target bounds to distinguish small unlabeled controls from enclosing
  headers. Real-app callers can explicitly preserve the authored end state for continuous runs;
  default return-home guidance is unchanged. Captured loading observations remain judge evidence
  without authorizing actions, settled-state claims or checkpoint completion from unsafe selectors.

## [0.27.0] - 2026-09-16

### Fixed

- Compact real-app controllers retain editable-field, resource-ID and window semantics across
  post-action observations, plus input verification/submission status. Sending guidance now
  distinguishes an IME submit action or actual app Send control from keyboard Enter and
  text-selection controls, avoiding draft/retype loops without automatically sending content.

- A confirmed pre-dispatch selector miss can recover without invalidating an evidence-valid
  scenario: it requires AUA's no-action refusal with a fresh observation, zero unknown outcomes
  and a later matching host terminal claim. Such journals never produce a replay candidate.
  Caller-owned terminal claims are not mistaken for failed cleanup; uncertain actions, missing
  claims and actual cleanup failures remain blocking.
- Judge evidence selection now preserves observed screen families, selection/checkpoint
  changes and post-restart provenance instead of silently truncating to eight text frames.
  Four bounded images prioritize a same-screen state pair and omit redundant final captures;
  host-owned image/ref/action mappings make lifecycle evidence attributable.
- Added a price-capped, data-collection-denied open GPT-5.6 Luna vision/tool fallback profile
  with reasoning disabled. A saved-evidence audit validated two consistent structured votes
  while preserving an unavailable independent-system fact as unverified; no device acceptance
  is implied by this audit and vote timeouts remain unchanged.
- Judge replies with oversized optional `satisfied`/`unsatisfied` summaries now retain only
  the schema-bounded prefix, with content-free normalization diagnostics. Every item must
  already be valid; required fields, verdicts and criterion identities/results/evidence
  remain strict and unchanged.
- Optional primary-flow preview/export failures now produce a sanitized QA warning and no
  replay candidate, without rewriting product evidence or falsely marking cleanup failed.
  Corrupt/incomplete execution journals and actual lifecycle cleanup failures remain blocking.
- An explicit forced-tool capability rejection no longer consumes the relaxed answer's time
  allowance. The relaxed request receives up to 45 seconds, still capped by the unchanged
  absolute vote deadline, with renewed-budget diagnostics and normal cancellation handling.
- After a provider forces relaxed tool choice, judges may recover a single strict JSON object
  from message content (optionally one JSON fence), under the same compact schema and evidence
  validation. Prose/ambiguous output is rejected, native calls take precedence, and sanitized
  schema-repair diagnostics explain failures without retaining private model text.
- Judge tool replies identify contract bullets by compact zero-based indexes instead of
  repeating long criterion strings. The host validates identities and restores exact authored
  labels in source order; duplicates/out-of-range values require repair, and omissions stay unverified.
- Reasoning-only judge responses advance immediately even when providers label them normal
  completions. Remaining routes share the vote deadline fairly, and judges request a separate
  2048-token reasoning budget without changing controller profiles. Reported upstream charges
  count toward spend limits and totals when the provider's top-level cost is zero.
- Judge requests now share a 45-second route deadline across transport retries/backoff and schema
  repairs, with a 90-second deadline per vote. Stalled routes advance promptly; cancellation
  preserves cleanup and result artifacts, and requests without usage mark reported cost incomplete.
- Real-app judging keeps routing retries separate from each model's schema-repair budget,
  escalates reasoning-only exhaustion, and normalizes unambiguous criterion formatting while
  leaving missing evidence unverified. Failed judgement spend remains in report totals. Safe
  primary-flow previews may accompany an unverified evidence gap without promoting the verdict.
- The real-app harness supports opt-in private database setup proof through its existing
  read-only database API. A device-clock boundary and SQL-level expected-label allowlist keep
  stale evidence and private fields out of reports; final revalidation revokes obsolete proof.
- A failed provision claim retains its exact boot identity for a same-worker retry. When the
  fallback acquires that same target, unattended session cleanup retires the original boot;
  replacement boots and different worker, owner, or cache scopes are never adopted.
- Explicit teardown discard can archive a lost target's undo records while its own process-bound
  lease is still alive, allowing cleanup and release without reconnecting to the missing target.
  Other owners and sibling worker scopes remain protected.
- The real-app harness can prove setup from a current-run log mark with whitespace-tolerant
  regular expressions and latest-value comparison, without exposing captured log fields. It
  rechecks before cleanup so later state changes cannot inherit an earlier positive proof.
- Opt-in primary-flow export previews the exact clean controller action suffix into the run's
  output directory. Incomplete or unsaveable journals cannot produce a passing export, and
  observation-only runs never borrow setup actions or write global flow memory.
- The real-app harness offers a separate forbidden-foreground-package guard: installed sibling
  apps are allowed, but setup, controller, and final evidence entering a forbidden app aborts the
  run independently of model judgment. The existing installed-package exclusion remains available.

## [0.26.1] - 2026-09-14

### Fixed

- The cross-process lock-order regression test now flushes child-process queue events before it
  signals completion, avoiding a Linux CI race that could block an otherwise valid release.

## [0.26.0] - 2026-09-14

### Added

- `session_finish` can now stop only the exact virtual-target boot created by its session via
  CLI `--stop-started-target` or MCP `retain_started_target=false`. Reused and pre-existing
  targets are never stopped, and an unconfirmed stop keeps cleanup unsuccessful.
- The experimental real-app controller exposes the same opt-in cleanup policy so unattended QA
  harnesses can guarantee that a run does not leave its AUA-started emulator open.

## [0.25.0] - 2026-09-14

### Added

- The experimental real-app controller has an opt-in `async-ui-wait` capability. Its bounded
  `wait_for_ui_condition` tool starts one durable AUA predicate job, polls it in the harness with
  no paid model turns, returns the completed observation and cancels the job if supervision ends.

### Fixed

- Ordered controller fallbacks now reject abnormal or malformed model-response envelopes before
  any device dispatch, and continue on the next model after one rung exhausts protocol/schema
  repairs. Rejected assistant/tool feedback stays in the shared conversation and uncertain device
  actions are never replayed.

## [0.24.1] - 2026-09-14

### Fixed

- `back-gesture-and-analyze` now dispatches through a warm AUA daemon instead of returning
  `unknown_command`; `v0.24.0` did not publish because release CI caught the missing branch.

## [0.24.0] - 2026-09-14

### Added

- `back-gesture-and-analyze` / `back_gesture_and_analyze` performs Android's left-edge back
  gesture through a platform-owned semantic operation; agents never supply swipe coordinates.

### Fixed

- The experimental real-app controller now exposes ID-only `long_press_and_analyze` for context
  menus and the coordinate-free back gesture, while keeping the fixed compact-v1 comparison
  profile unchanged.
- The experimental real-app controller gives only its explicit detached wall-clock wait a longer
  tool deadline, so a 620-second inactivity proof is no longer cancelled by the ordinary
  90-second model/tool request timeout.
- The experimental controller accepts an ordered model fallback ladder for inference failures;
  escalation continues from the existing live evidence and never retries a device call whose
  outcome is unknown.
- `aua config exec` forwards SIGINT, SIGTERM, SIGHUP and SIGQUIT to its configured command and
  waits for orderly cleanup before escalating, preventing an interrupted harness from being
  terminated while it is releasing its session, emulator and lease.

## [0.23.0] - 2026-09-14

### Added

- `aua helper model-run GOAL --checks FILE` runs the experimental DeepSeek V4.1 Flash control
  loop inside the on-device helper with one host handoff, deterministic checks and an ephemeral
  runtime credential.
- `aua job start idle-duration --timeout-ms N` detaches a durable no-device-touch interval. It
  keeps that leased target exclusively guarded, persists reconnectable timing evidence and leaves
  other devices free for parallel work.
- The real-app controller harness can reuse an existing AUA session across related rows, separate
  the session goal from the current row, request headed mode and narrow network, app-lifecycle or
  wall-clock capabilities, and reject forbidden packages before navigation.

### Fixed

- Controller byte and step budgets now preserve the frames already collected for independent
  judgement instead of turning an otherwise usable run into an infrastructure error.
- Visual judges retain the final frame while sampling the whole journey, can fall back when an
  OpenRouter route cannot honor forced tool choice, and receive exact authored criteria without
  treating safe route detours as product failures.
- Best-effort recording failures no longer overwrite a valid product verdict; transient recording
  stop timeouts are retried once, and bare opaque element UUIDs are repaired without rewriting
  labels or stable selectors.

## [0.22.1] - 2026-09-14

### Fixed

- The macOS release suite no longer depends on a low process id being free on the runner. The
  emulator stop tests record a pid above any host's pid_max, so the exit probe a stop performs
  answers "gone" everywhere; v0.22.0's release run failed on this alone and published nothing.

## [0.22.0] - 2026-09-14

### Fixed

- `aua emulator stop` drops the lease of every device it stops - `--mine`, `--owner`, `--avd` and
  `--all` included; only the serial-scoped rollback did before. A lease is bound to the calling
  agent's process, which is an IDE, an agent harness or a reused CI worker and outlives every
  emulator it starts, so the file a clean stop left behind never expired, and the next
  `emulator start --port` on that console port was refused as already in use (#12). A stop now also
  waits for the process to exit before reporting it `stopped`; one that survives the signal is
  listed under `still_running` and keeps its record and lease for the next stop to find.
- A lease holds its emulator's console port only while that console still answers. The
  registry is in the port allocator so a live emulator's port stays safe when adb blinks - but a
  live lease is not a live emulator: bound to a long-lived agent process, a lease for an emulator
  that had died 27 hours earlier still read as live, and `emulator start --port` was refused on a
  port nothing listened on (#12). A running emulator always answers on `127.0.0.1:<port>`; a dead
  one never does. A lease whose record cannot be read still holds its port, and the refusal now
  names the holder and says its emulator is running, so nobody has to open the registry to find
  out why.
- When PATH resolves `emulator` to the SDK's removed `tools/emulator`, the `emulator/emulator`
  beside it is used instead. The legacy launcher hard-codes an Intel QEMU path that no longer
  exists, so an Apple Silicon host whose PATH listed only `tools/` failed to boot any AVD with an
  error about `darwin-x86_64` that AUA never composed (#11). `aua doctor` shows the launcher it
  chose under `emulator bin=`.

## [0.21.1] - 2026-09-14

### Fixed

- The Linux release suite no longer assumes delivery order between messages written to one
  multiprocessing queue by different worker processes. The lock-order regression still proves
  recovery completes without deadlocking before the ordinary worker is released.

## [0.21.0] - 2026-09-14

### Added

- `aua prepare` — the conversation between AUA and the agent that wrote the feature, before any
  device is touched. `prepare start` returns only what AUA cannot work out for itself (the build,
  how to sign in, what the pre-condition is in terms the app stores, how to reach it, UI-only or
  end-to-end, and what must be on screen); questions the app map already answers are not asked.
  `prepare answer` records answers across processes, and the last one writes a proof contract,
  saves the scenario, and returns the run command. `prepare show`, `prepare list`, and
  `prepare run` complete the surface, with matching MCP tools. Every operation except the run is
  lease-free because a conversation about an app should not queue behind a device it does not use
  yet.
- Every generated checkpoint is a literal translation of exactly one answer, and the `provenance`
  beside it quotes what was said. `success`/`repeat` are AUA predicate terms (`rid:hubBadge`,
  `!text:New`), never prose: a generated oracle that looks right and asserts the wrong thing is
  worse than no contract. The emitted YAML is re-parsed by the authored contract schema before it
  is returned, so a generator mistake fails before a device is leased.
- AUA suggests how to reach a pre-condition and shows its arithmetic — datastore, database, flags,
  mock, reinstall or driving the UI, each ranked by reversibility and cost, each carrying what it
  does not prove. `scope=e2e` pushes mocking down the list. Only `seeding=reinstall` wipes an app.
- `aua prepare run <scenario>` runs a prepared scenario. With `controller.enabled` and its API key
  set, AUA drives the whole loop on its own model and the calling agent pays for one question and
  one answer instead of one round trip per tap; otherwise the same contract comes back as commands
  to run yourself. The result always says which, and why the other was unavailable. A controller
  that dies before judging returns `blocked`, never `failed`.
- Every run hands back an `evidence` block: screenshots, video, report and raw call log grouped by
  kind with paths and sizes, so a bundle can be published without re-walking the directory. Device
  and network records are flagged for review rather than dropped, and the payload says plainly
  that AUA has not read them for you.
- New `controller` configuration section (disabled by default) naming the model, judge ladder,
  budget and recording for driven runs.
- `aua prepare discard <id>` and MCP `prepare_discard` drop an interview that was never finished;
  saved scenarios are untouched.
- New-feature preparation is now visible in the generated Claude/Codex skill, brief guide, root
  CLI orientation, and MCP initialization instructions. Goal discovery recognizes natural variants
  such as "newly implemented feature", "appears once", and "stops appearing" instead of requiring
  one exact trigger phrase.

### Fixed

Everything here was found by running `aua prepare` end to end against a real app, and every one of
them cost a complete device run.

- A predicate value containing a comma is one assertion again. `desc:"Create, New"` was split on
  the comma, and the second half asserted a bare word anywhere on screen - a contract that passes
  on the wrong evidence. Quote the value; an unclosed quote is refused.
- Only an answer a previous interview saved may skip a question. Matching every question against
  the goal, at a threshold that accepted one shared word, let a note about theme stand as the
  answer to *where is the build* - which does not add a wrong answer, it removes the question, and
  the run starts with no APK. Merely related knowledge is now shown beside the question as
  `related_knowledge` and never substituted for it.
- The controller's verdict is an object, not a string. Reading it as one raised
  `unhashable type: 'dict'` after a successful install, sign-in, drive and recording had all
  completed - losing a finished result at the last step. Both shapes are read, and the reasons
  come through.
- The controller no longer calls `flags_apply`, which was renamed to `flags_apply_and_analyze`.
  Its usage error arrived as "feature flags not applied and verified", a precondition failure
  wearing a product failure's clothes. A test now checks every tool name the controller mentions
  against what AUA publishes, so the next rename fails in CI rather than on a leased device.
- Each `prepare run` gets its own cache. The cache holds the in-flight screen-recording marker,
  keyed by serial, so a run that died mid-recording blocked the next run on a recycled serial with
  "a screen recording is already in progress". Leases stay host-wide, which is what stops two
  workers driving one device.
- `seeding=reinstall` grants runtime permissions. A fresh install has none, and the system dialog
  that follows looks exactly like a product failure to anything judging the screen.
- A flow's `wait_for` failure now says whether the budget or the app ended it. Every observation
  wait is capped by `perf.max_wait_ms`, so a flow that writes `timeout_ms: 60000` gets ~5s and
  reports `wait_timeout` whether the screen was late or absent - two opposite remedies behind one
  code. The clamp was already on the wait; it now rides out to the failure, beside the
  `resume_from_step` that acts on it.
- A setup flow that ran out of wait budget is re-issued from the step it stopped on, up to four
  times, instead of ending the run. A guest-entry flow whose cold start needed seven seconds
  produced `unverified` and spent a whole device on a healthy app. Any other divergence still
  reports once: repeating a missing element only buys the same answer.
- A setup flow that diverges for any other reason now hands the controller the screen it reached
  instead of ending the run, with a note saying which part of the precondition is still owed. A
  committed flow whose arrival marker had moved returned `unverified` on an app that was plainly
  running. The adaptation comes back on the handback as `adapted` and stands in the verdict, so a
  run that worked around a stale flow is never mistaken for one that did not.
- The contract `prepare` writes is now AUA's own oracle, not just the judge's reading material. It
  was passed as acceptance criteria only, so the session fell back to one phase derived from the
  goal sentence carrying no assertions - `session_finish` could never be accepted, and a passing
  run came back `model_judgement_v1` / `verified: false` with the stronger answer sitting unused in
  the same file. `run_realapp --session-contract` hands it to `session_start`, and `prepare run`
  passes it every time.
- A contract run that proved nothing now says which checkpoint stayed open, and that an assertion
  whose selector the app never publishes can never match. An unsatisfiable contract and a broken
  feature are the same `unverified` otherwise; finding out which took two device runs.
- A setup flow the app has outgrown is now a question rather than a silent workaround. `prepare run`
  returns `flow_repair`: the step that stopped, the screen the app reached instead, the markers that
  screen does publish, and what to do under each answer - AUA asks whether the change was intended,
  because a stale flow and a broken feature look identical from here and only the caller knows.
  It writes nothing: a flow is replayed by every later run, and one rewritten on a guess is worse
  than one that diverges loudly.

## [0.20.0] - 2026-09-14

### Added

- The controller harness can route a hosted model through any provider instead of one pinned
  endpoint. Manifest entries may now set `provider.allow_fallbacks: true` with an optional
  `sort` of `throughput`, `latency` or `price`; the single-provider pin stays valid and stays
  required for benchmark runs, where a number is only attributable to the endpoint that produced
  it. `max_price` is required on both shapes. Two open QA routes ship with the manifest.
- Hosted model requests retry a provider that asks for the request later - 429, 5xx, 408/409/425
  and transport failures - with jittered backoff and the provider's own `Retry-After` when it
  sends a usable one. A 400 or 402 is a real refusal and still fails on the first try. Retries
  are printed and recorded under `provider_retries`.
- `run_realapp --judge-fallback <candidate>` builds a ladder of judge models. Each rung spends
  its full repair budget, then the next model reads the same thread and answers, so a judge that
  cannot produce its own schema no longer ends the run. Repeatable; the ladder, the escalation
  count and the model that actually answered are all recorded.

- `aua session start` returns `relevant_knowledge`: accepted knowledge items whose aliases,
  name or text match the goal, best first, with a warning line pointing at them. Knowledge
  items gain `aliases` (goal phrasings), settable with `aua knowledge add --alias` and the MCP
  `knowledge_add` `aliases` field; `aua knowledge list --query "<goal>"` and MCP
  `knowledge_list` `query` return the same ranked view mid-run. Facts recorded for an app used
  to be pull-only through `aua about`; nothing surfaced them for the goal at hand.
- MCP `session_start` now exposes the existing APK install/fresh bootstrap, optional runtime
  permission grant, and deferred app launch. The CLI exposes the same permission and launch
  controls, so harnesses can acquire or provision a leased target, install the app, and prepare
  recording before the first product launch without agent orchestration.
- Built-in `ios` platform: `aua --platform ios` (or `AUA_PLATFORM=ios`) drives iOS simulators
  through Apple's `simctl` and the AXe accessibility CLI. `analyze`, id-based actions, waits,
  flows and maps work unchanged; elements carry accessibility identifiers as `resource_id`,
  bounds are screenshot pixels, and `key-and-analyze back` performs the iOS back gesture.
  Covers the attached-target profile plus app install/launch/stop/clear/grant, links,
  clipboard and location. Logs, recording and simulator provisioning stay Android-only for
  now. See `docs/ios.md`.

### Changed

- Recording coverage no longer fails a run because the media is shorter than the wall clock.
  `screenrecord` emits a frame when the screen *changes*, so an idle stretch costs duration
  without costing footage: one run recorded 126 frames over 168s with its largest inter-frame
  gaps landing exactly where the controller was waiting on the model. `duration_check` now fails
  only on the two results stillness cannot explain - capturing nothing at all, and stretches
  where the encoder was not running. The shortfall is reported as `coverage_shortfall_s`, a
  `static_screen_no_frames` gap, and `encoder_idle_gaps`.
- Controller and judge token caps are no longer set below what the models use. The controller
  default moves from 4096 to 32768 and the judge from 1024 to 8192, after a run lost nine steps
  of device work to `model completion truncated` and the judge was measured answering at exactly
  its ceiling on nearly every request. `CostGuard` is the real money stop and takes matching
  headroom: `cost_limit_usd` 0.05 to 0.15, `judge_cost_limit_usd` 0.02 to 0.10.

- The real-app controller owns the complete deterministic lifecycle: reuse or provision a target,
  fall back to waiting when provisioning cannot start, bootstrap the app through `session_start`,
  run prelaunch environment setup and verified flags before the pinned product launch, record from
  first launch through judgement, and release the session. MCP transport timeouts now
  cover both sequential lease waits, and authored contract bullets receive independent evidence
  results from both judges with an output budget that scales to the criterion count.

### Fixed

- `.venv` is no longer tracked. It had been committed as a symlink, and `.gitignore` listed
  `.venv/`, which matches a directory - in a linked worktree `.venv` is a symlink, so the rule
  never applied. Pulling it replaced a real virtualenv with a link to its own path. If you
  pulled `main` between those commits, re-run `uv sync --all-extras`.
- An AUA run cache written to `.run/` inside the checkout is ignored. It was enumerated as
  untracked and tripped the app-specific-reference guard on its lane name.

- Recording starts recover same-session failed-start metadata after the target proves no recording
  owner is live, and quarantine legacy host-local recording paths without weakening target cleanup
  identity checks.
- Failed bootstrap on a reused device releases the lease acquired by that attempt. A controller's
  `session_finish` call is now only an untrusted completion claim, so it cannot release the target
  before fresh evidence, judgement, and recording finalization. Recording or session cleanup
  failures invalidate otherwise successful harness verdicts.
- `aua doctor` names discovered targets by their neutral `target_id` when a platform reports no
  Android serial, instead of `?`.

## [0.19.1] - 2026-09-13

### Fixed

- Emulator startup honors an explicitly configured Android SDK ahead of PATH. A launcher that
  exits before connecting now fails promptly with its executable, exit code, and only the
  current attempt's log tail, instead of waiting for the full boot timeout.
- Emulator startup reclaims reservations left by dead starters immediately, including across
  isolated lane caches. Live starters and their booting emulator children stay protected;
  port-conflict hints identify the shared reservation directory.

## [0.19.0] - 2026-09-13

### Breaking

- Default TSV observations append `id_reusable` and `selector` recovery columns. Scripts that
  require the original three columns should request `--fields id,text,clickable` explicitly.

### Fixed

- Explicit running timer/progress labels and native clock widgets no longer invalidate an
  otherwise unchanged sibling control handle. Dialog subjects and item identities stay strict.
- Indistinguishable controls expose `id_reusable: false` and an explicit current-screen selector,
  including an index where needed. Missing-handle observations also offer selectors, so agents
  can recover without repeatedly requesting unusable IDs.
- Failed emulator startup waits for its owned process to exit and escalates when it ignores
  termination. Ownership records and the console-port reservation remain until exit is confirmed.

## [0.18.0] - 2026-09-13

- `aua config exec --env-file PATH --require NAME -- COMMAND ARGS...` resolves required
  credentials and launches the selected command once, continuing automatically after the
  private dialog's Save. Existing process values take precedence; only named dotenv values
  are passed to the child. Cancellation or missing credentials with `--no-prompt` prevents
  launch. Child output and exit status pass through with literal required values redacted.
  A descendant holding output pipes after the direct child exits returns an explicit
  `credential_output_incomplete` error instead of hanging or rerunning the command.

- Credential saves use an OS-held lock that releases on process exit or crash. The persistent
  sibling lock file is reused, including leftovers from older versions, so interrupted saves
  no longer require deleting a stale lock. Finish older-version saves before upgrading.

## [0.17.0] - 2026-09-12

- `aua config secret NAME --env-file PATH` and MCP `credential_request` open a private masked
  Save/Cancel dialog to save an API key or other environment variable. Values stay out of command
  arguments and tool results; existing nonempty values are preserved unless replacement is
  requested. The host-only operation needs no device or session. The generated skills and new
  `docs/credentials.md` tutorial cover setup and loading the resulting dotenv file as data.

- Opt-in shared agent responses normalize CLI and MCP results into one error, observation and
  context envelope, preserving recovery evidence and existing image references. `aua run init`
  saves host configuration for one caller and goal; `aua run exec PATH -- ...` keeps that context
  across commands. MCP enables the same response shape with `configure(agent_response=true)`.
  Legacy output remains unchanged; the wrapper adds no capture, previous-screen substitution or retry.

- Android key validation accepts the existing `paste` and `backspace` runtime aliases through both CLI and MCP; unknown key names still fail before input.

- Missing-target errors preserve explicitly requested full observations, including default state flags, element sources and parent handles, without another UI read. Compact defaults remain unchanged.

- Recording cleanup and recovery verify encoder/supervisor roles as well as owned paths, so processes reading the same footage are neither signalled nor mistaken for active recorders.
- Recording export supports output filesystems without hardlinks by copying to exclusively created destinations; existing files remain protected and failed publication retains remote evidence.

- Multi-segment MP4 export copies video and optional audio while retaining Android non-media tracks in the original segment files, avoiding unsupported metadata-stream export failures.

- Native recording protects the child from hangup before launch, detaches its session, and requires a bounded supervisor readiness acknowledgement before checking capture startup. Targets without `setsid` fail explicitly.

- Recover prior-boot recording metadata under the normal command fence, avoiding a forbidden shared-to-exclusive lock upgrade while retaining old evidence and undo identity.

### Breaking

- External adapters need `ui.read_deadline` for bounded UI waits and the attached-target
  conformance profile. Verified list movement requires real parent links between rows and their
  scroll container; flat trees remain valid for analysis but cannot prove movement or an end.
- Explicit action-and-analyze commands (including microphone commands) reject contradictory
  `--no-observe` before their action callback. Observation flags do not disable screenshot,
  rolling capture, or journal persistence.

### Fixed

- Missing selectors return the observation already read during resolution, allowing recovery
  without a separate analyze call. Text fallback uses its latest complete vision frame.
  MCP preserves existing observation metadata for other errors, including missing handles.
- Detached daemons preserve explicitly unset local policy settings, preventing discovered model
  paths from causing repeated configuration mismatches for saved agent runs or explicit configs.
- Verified scrolling can use two distinct resource-addressed leaf controls translating together
  when clipped text stays fixed. The evidence requires unchanged control sizes and proven list
  ownership; duplicate controls, resizing, and movement on the other axis do not qualify.
- Emulator startup retries a timed-out readiness read while its existing overall boot budget
  remains. It does not restart the emulator or ADB; terminal failure still cleans up only the
  newly started instance.
- Verified scrolling no longer treats a popup or replaced scroll container as successful movement
  merely because its labels changed. Movement remains unverified when the original container
  cannot be identified, including requests to reach the end; the gesture is not repeated.
- UI waits share one deadline across predicate checks and the final observation. Android reads
  stop at that deadline without reconnecting or restarting automation; an unavailable final
  observation is explicit instead of extending an expired wait with more captures. A zero timeout
  keeps its single-probe meaning, with its effective read budget reported as `wait_budget_ms`.
- Microphone injection accepts the emulator's empty successful gRPC response instead of turning
  it into a false uncertain-delivery error. Genuine uncertain delivery still never triggers a replay.
- Microphone injection waits for an active recording input before opening the emulator audio
  stream. Missing readiness returns a typed refusal with an observation and releases an acquired
  hold. Late readiness and foreground changes during the wait cannot authorize injection.
- Microphone MCP calls accept published element handles through `id` or `stable_key` and reject
  conflicting targets or orphan selector modifiers before preparing audio.
- The offline release evaluator counts failed calls and post-finish cleanup from complete session
  journals, checks saved evidence files, and keeps incomplete attempts in the denominator.
  Missing manifests, accounting, or independent verification remain explicit instead of appearing
  as a pass.

- Native recording launches remain valid when the transport appends an exit-status suffix.
  Empty process command lines are ignored only with matching zombie/dead stat evidence;
  ambiguous or live processes still block cleanup. Legacy pending recordings retain their
  actionable cleanup hint.

- Failed bootstrap releases its own lease only after exact-instance cleanup confirms the target
  stopped. Failed or skipped cleanup preserves ownership; foreign leases remain protected.
- Android recording rotates native encoders beyond the 180-second process limit, bounded to
  30 minutes by default. Original segments preserve their timestamps and pauses. Lifecycle,
  rotation gaps, duration shortfalls and unverified coverage are explicit; gapless recording is
  not guaranteed. `record stop PATH` still writes a playable MP4 at PATH and returns it in
  `detail`, using direct copy for one segment or optional host ffmpeg bitstream-copy concat
  for multiple segments. Original segments and a gap/coverage sidecar are retained; the
  export omits uncaptured gaps. Missing ffmpeg or export failure preserves remote evidence
  for retry. Incomplete coverage returns `ok=false` after collecting evidence.
- Recording cleanup verifies directory ownership; failed directory allocation cannot authorize
  deletion of an existing directory. An absent allocation can be safely undone.
- A verified new recording boot quarantines stale metadata and retains its original undo and
  footage, allowing fresh recording without deleting earlier evidence. Ambiguous identity or
  process inspection fails closed; process discovery uses wide output and batched full cmdlines.
- Encoder failure salvages finalized segments into the requested MP4 with failed coverage;
  partial originals and missing/unexported segment metadata remain available. No playable
  segments produces a structured error with retained diagnostics and originals. The bounded
  recording default can use several GB; export retains both originals and concatenated media.
- Missing microphone endpoints point callers to the existing `session start --audio` preflight
  without assuming that missing opt-in was the cause.

## [0.16.2] - 2026-09-08

### Fixed

- Includes the automatic MCP capture, capture-call accounting, and microphone error-evidence
  fixes from the v0.16.1 tag, whose release publication was blocked by a timing-sensitive test.
- Partial-render verification uses a controlled test clock so host scheduling delays cannot
  change the expected settle path. Production polling, settling, and timeout behavior are unchanged.

## [0.16.1] - 2026-09-08

### Fixed

- MCP now starts the same optional rolling capture service as the CLI daemon. Actions expose
  durable capture evidence windows without a separate daemon or screen read. Initialization
  waits for foreground target selection, honors capture configuration and adapter support,
  preserves existing buffers, and completes before the engine closes its device.
- MCP capture status and exports now correlate to the active goal session in the journal;
  their separate capture-buffer session IDs remain intact in results. Session review counts
  these calls instead of silently filtering them out of the goal's totals.

- Microphone errors that carry an observation now publish the same opaque element IDs as
  successful actions. MCP applies the requested observation projection and preserves the
  returned fingerprint and existing image while retaining the uncertain-delivery error;
  it does not repeat the action or run its success-bound wait.

## [0.16.0] - 2026-09-08

### Breaking

- Published element IDs now use persisted `el:` handles instead of frame-local integers or
  selector keys. Treat returned IDs as opaque and pass them back unchanged; do not parse them,
  infer list positions, or keep them across a target reboot. Refresh saved observations when
  upgrading, and finish active sessions before returning to an older runtime. Reusable selectors
  remain available through resource IDs, text and descriptions;
  legacy selector and numeric input compatibility does not make those values durable identities.

### Fixed

- Concurrent emulator provisioning rechecks port occupancy after claiming a reservation, so a
  boot that becomes live during allocation cannot have its port assigned again. Explicit port
  requests also refuse when another process wins the reservation.
- CLI, MCP and session review share one observation contract, separating action execution,
  fresh evidence, returned controls and destination readiness. Empty/transitional reads no
  longer claim settled arrival; local capture exports preserve the prior observation's validity.
  Existing observation screenshots are reused for artifacts and visual inspection.
- Analyzed actions and waits accept consistent `--with-image [PATH]` options and exact command
  corrections reduce CLI discovery retries. Final phase facts can be attached directly to
  `session finish`; generated agent guidance consumes returned evidence before recovery.
- App launch verifies readiness before reporting success, audio setup checks an authenticated
  microphone endpoint before app installation, and device-clock writes require matching readback.
- Invocation accounting includes CLI discovery and parser failures, folds restart sub-operations
  beneath their parent call, and separates confirmed redundant reads from possible navigation
  optimizations. Expected typed-error probes can be declared without poisoning the run verdict.
- Session bootstrap now returns persisted element handles before trimming its observation, matching
  analysis and action responses. Labelled list rows retain handles when an English relative-age
  suffix changes; same-title rows with different ages remain ambiguous and refuse actions.
- Published element IDs are now persisted `el:` handles, separate from reusable selector keys.
  Identified rows and their child controls keep their handles when reordered or scrolled;
  recycled items cannot inherit a previous item's handle. Matching uses full resource names,
  labels and semantic ancestry, excluding input values and interaction flags. Ambiguous or
  unavailable identities are refused with a fresh observation. Records are platform, target,
  boot and adapter-configuration scoped, shared across CLI/MCP/dashboard processes, and bounded.
  Without boot evidence handles remain local to the connected runtime. Legacy selectors and
  numeric scripts remain supported; selector keys with ordinal suffixes still describe positions.

### Added

- Session records and artifact manifests include the starting AUA version. Journal events record
  the producing runtime version, and session reviews identify mixed-version or unversioned events
  so usage comparisons do not attribute older processes to a newly installed release.
- Actions and background wait jobs expose durable `capture_evidence.ref` windows. All capture
  readers accept `--evidence REF` / MCP `evidence_ref`; delayed contact-sheet and GIF exports use
  exactly the same recorded frames without another device read or guessed relative time window.
  Evidence survives rolling-frame pruning and process turnover for up to one hour, within the
  existing per-target byte budget and a 128-window limit. Missing/expired references refuse
  explicitly instead of substituting another action, session or target.

## [0.15.0] - 2026-09-07

### Fixed

- `aua dashboard` no longer opens a uiautomator2 session to draw a tile. The grid used to
  connect to every device for its foreground app every 5 s and for its picture almost every poll,
  each time a fresh session inside the host-wide adb lock - a cold server launch on a freshly
  booted emulator, so the new tile appeared late and everything else waited behind it. It also
  refused to picture a device another agent held, which with no capture frame on disk was a 1x1
  black tile for the whole run - the "one agent works, the rest are black" grid. Tiles now read
  through the new read-only `ui.peek` platform capability (plain `dumpsys window` and
  `screencap` on Android), so a held device shows its real screen and the agent driving it is
  never disturbed. The page also polls one request at a time, and a held tile names its holder.
- Scroll verification now recognizes coherent movement in rows and grids whose unlabelled items all
  fall back to the same Android class name. Repeated items are paired along the requested axis, with
  jitter and cross-axis motion excluded, so a real thumbnail-strip or icon-grid swipe no longer
  reports `already-at-end` solely because every visible item has the same fallback label.
- Recovery retains undos when boot identity or backup evidence is missing, and refuses to overwrite
  unreadable ledgers. One unavailable platform plugin no longer prevents other targets' cleanup.
  MCP exit cleanup stops only its exact owned boot, preserving replacements and handoffs.
- `aua teardown discard` and matching MCP recovery operations provide explicit, audited archival
  of stale undo keys when the original target/configuration is gone. They do not restore device
  state. Corrupt ledger files are reported individually without blocking other targets' cleanup.

### Added

- Platform adapters can declare the read-only `ui.peek` capability (`peek_foreground_app`,
  `peek_screenshot`): a watcher's view of a target that connects no runtime and never disturbs
  an agent's automation session. Android implements it with `dumpsys window` and `screencap`.
- Platform adapter API v1 now exposes a stable `android_ui_analyser.platforms` facade, lazy
  `aua.platforms` entry-point discovery, neutral target/app/geometry/diagnostic contracts, typed
  capability failures, and an executable attached-target conformance profile. The repository gate
  also installs a strict fixture wheel in a fresh process with Android imports blocked.
- Platform plugins can now implement the typed `virtual_targets` service for reusable target
  definitions, provisioning, exact-instance rollback, status, stop, reclaim, create, and delete.
  The new `aua virtual-target ...` and `virtual_target_*` MCP transports share one Engine path;
  existing Android `emulator` commands and payloads remain compatibility aliases.
- Leases, sessions, memory, flows, journals, captures, daemons, dashboards, and teardown records
  are platform/target scoped. Detached workers receive selected plugin options through anonymous
  file descriptors and verify a keyed, non-secret configuration identity before reuse or recovery.
- Persistent target changes now have write-ahead neutral undo registration (or a documented reason
  no truthful undo exists), including orientation, runtime permissions, media, recordings,
  developer settings, helper state, touch capture, automatic helper installation, and temporary
  Android root escalation.

## [0.14.2] - 2026-09-04

### Fixed

- A goal phase that says something is *labelled* missing no longer asks for it to be off the screen.
  "Cook Assistant excludes ingredients the user marked as missing" parsed as
  `expected: "absent"` over its own subject terms, so no fact about the feature working could
  acknowledge the phase — `session finish` refused a run that was finished and validated, and the
  only exit recorded it as `incomplete`. `marked/flagged/labelled as missing` is a label something
  carries, not a claim that it is gone. Real absence claims ("the banner is absent", "the spinner
  is not visible", "no error banner is shown") are unchanged.
- `--by id` now accepts the element id AUA published. A Compose/Flutter input with no resource-id is
  offered as `px:EditText:0005…` or `geo:EditText:q51:…`, and pasting that back under `--by id`
  became a lookup for a resource-id of that name, which cannot exist — while the identical string as
  a bare positional worked. `--by id` still means resource-id for everything else, bare tail
  included.

- A device refused because a *sibling worker* holds it now says so. Per-worker lease scoping made
  the old message read as a contradiction — "emulator-5556 is leased by rec-probe … You are
  `rec-probe`: pass `--owner rec-probe`" — advice that cannot work, leaving `--force` as the only
  route the message offered, against a worker that may still be alive. It now names the run cache
  (`AUA_CACHE__DIR` / `AUA_WORKER_SCOPE`) as the thing that differs. A genuinely different owner
  still gets the old advice.

- `aua record stop` now returns a playable MP4 instead of failing with "the moov box is missing".
  It sent the on-device SIGINT and then immediately signalled its own `adb shell` client, which tore
  the shell session down and killed `screenrecord` while the muxer was still writing the file's index
  — so every recording froze at a 3 KB header, for a four-second clip and a two-minute one alike, and
  a whole QA sweep shipped screenshots in place of video. `record stop` now waits for the device
  process to finish before touching the local client. A second `record start` in the same session
  also works again, and each `record stop` names its own `--remote` path rather than the first one's.

- `aua drive` and `aua helper drive` now answer a goal that only asks what is on screen — "is the
  banner showing", "confirm the row is here", "can you see the badge" — by reporting it found,
  instead of pressing the thing being asked about. Acting on a screen destroys the state the
  question was about, which made the driver unusable for assertions. Measured on 5,741 held-out
  decisions, that class went from 7.6% correct to 100%, and the driver overall from 82.8% to 89.5%.
- `aua drive` and `aua helper drive` now recognise a host capability named by two ordinary words —
  "copy a photo into the gallery", "record a video of the screen", "list the connected devices",
  "check the app logs for errors" — and hand back immediately instead of hunting the screen for a
  button that cannot exist. Neither word of such a pair can be refused on its own without breaking
  navigation to a real destination that uses it. Measured on the same 5,741 decisions, that class
  went from 68.1% to 89.8% and the driver overall from 89.5% to 92.3%, with no other class affected.
  Goals naming the device clock stay unrefusable on purpose: Date & time is a real destination.
- `aua shell dumpsys audio` and `aua shell dumpsys media.audio_flinger` are now allowed. Both are
  read-only state dumps, and they are the only way to prove from the host that a device is actually
  producing sound — the check a "does Pause really stop the audio" test rests on. Refusing them
  pushed that test back to raw `adb`, outside the lease that keeps two agents off one device.
- Two agents running inside one process — parallel subagents of the same coding assistant — no
  longer collapse into a single lease holder. Ownership was derived from the process alone, so
  `aua lease list` told both siblings the same device was `mine:true` and both drove it at once,
  interleaving taps on one screen. Each worker's lease now records the cache it was given, and a
  worker only recognises a lease as its own. A warm daemon holds the lease as the caller that
  started it rather than deriving its own identity, so a caller is never refused its own device.
  A lease written before this shipped carries no such mark and is treated as foreign, so it ages
  out with its process instead of being adopted.
- Naming a device is no longer refused by a lease on a device that no longer exists. A lease
  outlives its emulator — it is bound to the owning process, which for a long-running agent stays
  alive — so once an emulator was stopped, every later `--serial` failed with
  `lease_switch_required` naming a device that was not attached, and pointed at a cleanup for
  state that had gone. Such a lease is now dropped when another device is asked for. Nothing is
  lost: pending undos live in the device ledger, and teardown declines to run them while a live
  holder still owns them, so releasing unblocks that cleanup rather than discarding it. Asking for
  a device that is *also* offline changes nothing, and an unpinned call still keeps its own
  vanished target rather than being rerouted to a stranger's screen.
- A flow whose first step is `stop_app` now runs from wherever the device is sitting, instead of
  being refused because its own app is not already in the foreground. `stop_app` kills the app and
  leaves the launcher, exactly as `clear_data` does — and `clear_data` was already allowed to
  establish a flow's own origin for that reason. Such a flow used to pass only when a previous run
  happened to leave the app in front, and fail from a cold start; one suite has 27 of 54 flows in
  that shape.
- `aua logcat` no longer loses an entire dump to a single byte an app logged that is not valid
  UTF-8. A window that was clean at 60 seconds failed at 300, 900 and 1800 with `can't decode byte
  0xc0`, and `--tag` could not narrow past it because filtering happens after the decode. Undecodable
  bytes are replaced, as `aua shell` already did, so one bad line costs one character rather than
  every other line.

## [0.14.1] - 2026-08-28

### Changed

- The README now collects prerequisites, Claude Code and Codex plugin setup, no-install `uvx`
  usage, permanent CLI setup, verification, and updates into one copy-paste installation guide.
- Version bumps now update and verify the release tags in the README's copy-paste install commands,
  preventing installation help from silently pointing users at an older release.

## [0.14.0] - 2026-08-28

### Added

- Claude Code and Codex plugins now start the AUA MCP server from the matching GitHub release
  through `uvx`. Plugin users need `uv`, `adb`, and a device/emulator, but no clone or permanent
  AUA installation; the generated skill now teaches the MCP-first operating path.
- Any released AUA CLI can be run without installation by passing its Git tag to `uvx`, and the
  repository ships a Codex plugin manifest alongside its existing Claude marketplace.

## [0.13.0] - 2026-08-28

First tagged release. AUA has been developed in the open since 2026-08-20 with no tags, no
releases and no changelog, so this entry is one honest summary of everything the tool does as
of the first tag rather than a reconstruction of the untagged versions it passed through.

### Breaking

- **`elements[].id` is now the stable element identity, and `stable_elements` is gone.** `id`
  used to be a frame-local reading-order ordinal, renumbered on every analyze, with the durable
  id sitting beside it in a second array. The stable id is now published as `id` on every
  surface — elements, `parent`, `next_actions`, `meta.element_diff`, and the `acting` element an
  action reports — so a published id pastes straight back into any command
  (`aua tap-and-analyze rid:continue_btn`); MCP accepts either kind. The shipped agent guidance
  was regenerated to match. **If you read `stable_elements`, or joined two lists to address one
  element, that code must change.**
- **`aua dashboard start` now publishes an mDNS name, binds every interface, and serves with no
  access token.** It used to bind loopback only and require a 43-character token on every network
  path, and it drives the device, streams logcat and queries app databases. The start result
  prints a warning naming exactly what is exposed. Restore the old shape with `--auth` (re-arm the
  token), `--local` (loopback only), `--name ""` (publish nothing) or `--port N`, or move the
  default itself in the new `dashboard` config block. Port 80 is a preference, not a requirement:
  where the kernel refuses it the dashboard falls back to 48765 and says so, while a `--port` you
  pinned is never moved.

### Added

- Versioned releases: every `vX.Y.Z` tag is tested and published as a GitHub Release with wheel,
  source archive, helper APK, and notes from this changelog. `aua update --check` compares the
  installed version with the latest release without pulling `main`; `--json` and exit code 10 make
  the same check usable from automation.
- `aua drive "<goal>"` — hand AUA a goal in plain words and it picks and taps each step itself,
  one host round trip per step (~1500 ms/step). It needs no root, no sideloaded service and no
  permission grant, so it works on retail phones and Play-image emulators. It also stops instead
  of looping: a control that was tapped and changed nothing is remembered per element, and the run
  ends with `no_progress` rather than pressing the same row until the budget runs out.
- `aua helper drive "<goal>"` — the same goal-driving rule running entirely on the device via the
  optional helper APK: observe, choose, act, observe, with no host round trip at all.
- `aua app exists|status|foreground|launch|launch-and-analyze|restart|restart-and-analyze|stop|kill|clear|grant <pkg>`
  for package presence, version and lifecycle, and `aua shell <argv…>` for leased, argv-quoted,
  read-only device diagnostics (each output stream capped at 256 KiB) — neither drops to raw adb,
  and `aua emulator start` plus the app lifecycle calls stream real progress instead of blocking
  silently.
- `aua dashboard start|status|open|qr|stop|run` — the browser dashboard is a persistent service you
  start once, ask the status of, reopen, hand to a phone as a QR code, and stop. With
  `--name aua` it publishes an mDNS record and answers at a typeable `http://aua.local/` from the
  host and from any device on the network, with no privilege and no `/etc/hosts` edit.
- The dashboard opens on a live grid of every device, discovers emulators that appear later, and
  shows each one's lease holder, the owner that started it, the idle-watchdog state and the
  remaining auto-stop time. A device detail view adds the agent I/O journal, logcat, the screen
  map, a database workspace, a proxy panel and local-model control — syntax-coloured and
  filterable, with a fails-only toggle on the journal — and the Lease chip gains an Unlease button
  that runs the same clean-then-release the CLI escape hatch does, so the next agent never inherits
  somebody else's proxy, clock or radio change.
- `aua mock rewrite` — patch a real response (status, headers, whole body, JSON field set/delete,
  literal substitution) instead of only stubbing it away, from the CLI, MCP or the dashboard's
  click-a-request panel, with `--host` and `--times` scoping.
- Every observed action now carries `app_logs`: what the app under test itself logged during that
  action's own window, scoped to its process, priority-filtered and line-budgeted. A crash still
  supersedes it with the fuller `crash_evidence` block.
- `aua logcat prefs show|set|reset --app <pkg>` — say once which log tags matter for an app and
  every later action in every later session honours it: `--ignore-tag`, `--keep-tag` (rescue a tag
  the built-in noise list hides), `--only-tag`, levels, line and per-tag caps. No filter can ever
  drop an `F` line.
- Locale awareness: every analyze reports `meta.device_locale`, `aua devices` lists each device's
  locale, and `aua has` / `wait-and-analyze --for` / `scroll-to-and-analyze` match a query written
  in one language against a device rendering another — reporting which string key and rendering
  matched, and naming the expected rendering on a miss.
- `input-and-analyze --send rid:<control>` types and taps the app's own semantic send control in
  one call, and every input result now reports `submitted` plus a `recommended_call`, so "the text
  was typed" is no longer mistaken for "the app accepted it".
- `aua capture sheet <path> --since last-action --max-frames N --timestamps` — a bounded,
  timestamped PNG contact sheet of the rolling frame buffer, with no ffmpeg on the host.
- `aua session start --animations` (or `--needs animations`, or animation words in the goal)
  enables the device's animation scales for motion and easing checks, and restores their exact
  prior values at `session finish`.
- `aua lease transfer <serial>` / `aua lease accept <token>` / `aua lease cancel-transfer` — hand a
  running device to a child agent without resetting it, via a one-time five-minute token.
- `aua session start` owns device selection: `--needs root,play,proxy,animations` picks a capable
  free target or boots a matching AVD, and when every compatible target is leased by a live agent
  it leaves them alone and provisions a unique read-only instance.
- AUA no longer reports a confident wrong screen. `meta.screen_moved` plus a `WARNING:` note say
  when an overlay, interstitial or dialog arrived between your last observation and this call, with
  `capture_hint` pointing at the frames that show it arriving; and when a tap lands on an activity
  that has started but not rendered, AUA waits for content and returns the real destination — or
  says `stale_risk` with an `arrival` verdict when it cannot.
- Coaching for runs that cannot succeed: a target that is not on screen hands back the screen AUA
  already looked at instead of telling you to go and analyze; a positive `rid:` no mapped screen has
  ever carried is named as impossible with the nearest real ids; three relaunches or the same call
  three times on one target earns a hint; and `session start` warns when the screen a goal is about
  was last seen empty, quoting its own words, and names device changes another run left behind.
- Every action accepts `stable_key` (`--key` on the CLI, `stable_key` on MCP, with optional bounds
  to pick between list rows sharing one key) — the safe way to act on an observation another process
  produced.

### Changed

- `aua db query` no longer stops the app: it copies the database plus WAL through `run-as` and reads
  it host-side, so the screen you were looking at is still there afterwards. **Script-breaking** —
  pass `--coherent` for the old stop-and-relaunch behaviour when you need transactional coherence.
- `aua session finish` returns a compact verdict by default (`--full`, or the returned
  `full_review_call`, for the whole timeline). **Script-breaking** — incomplete closure now exits
  nonzero, but keeps the session and the lease alive and returns the missing checkpoints plus one
  exact next call; `--allow-incomplete` now explicitly means "abandon the goal".
- One leased device is implicit: omit `--serial` from ordinary commands. Switching targets needs the
  warned `aua lease acquire <new> --replace`, which cleans and releases the old device, and a dead
  owner's lease is released immediately.
- The frame is kept by default (`with_image` is on), so `meta.raw_image` always points at a picture
  you can look at when the element tree does not explain itself. **Script-breaking** — `runs/` now
  accumulates frames, pruned to the newest N auto-named frames per device.
- An action result leads with the screen you asked for: `observation` is rendered in its declared
  position rather than appended behind a dozen diagnostics, and `note` sits above it.
- A stable key names exactly one element — colliding keys on a reusable row layout take an ordinal
  suffix, so `rid:row#2` is the second such row down the screen, while a bare key still returns the
  whole group — and selectors now accept the spelling AUA published, so `--rid rid:continue_btn` no
  longer misses, and the same holds for `text:` with `--text` and `desc:` with `--desc`.
- `goto` and arrival proof now treat context variants of one screen as the same screen family when
  the mapped `logical_name`, `state` and `surface` agree; loading shells and modals stay distinct.
- The on-device driver shows 28 actionable nodes per screen instead of 14. 14 truncated 13.2% of 638
  real harvested screens — including fixed bottom navigation bars, which are last in tree order,
  first in importance, and can never be scrolled into view. 28 truncates 2.0%.
- `aua --help` page 1 now lists every command instead of ~55 lines of global options, and an unknown
  command is answered with the real vocabulary instead of a hint naming nothing.
- Helper protocol 1 → 2 on both sides: an older helper APK left on a device is refused with a hint
  rather than answering without the stall fields, where a caller cannot tell "never stalled" from
  "does not report stalls".

### Removed

- `stable_elements` — its content is now `elements[].id`.
- `next_actions` from action responses by default (re-enable with `output.next_actions`); the learned
  per-control cost it carried moved onto the element itself as `Element.cost`.
- `meta.element_diff` from the default action observation — `--observe-meta all` or naming it brings
  it back, and `--format delta` keeps it unconditionally.
- `tier_used`, `via`, `path` and `duration_ms` from the action observation's `meta`, and `rid` from
  the default columns. None of the first four changes the next call and `analyze` still reports all
  of them; `rid` was a restatement of `id` on well over half the rows, `--fields id,rid` returns it,
  and `--where-rid` never depended on it.

### Fixed

- Two agents driving two emulators through the proxy at once no longer read each other's traffic:
  every piece of proxy state — rules, cassette record, flow log, bodies — is keyed by device serial,
  so one agent's rewrite rule cannot fire on the other's device and `mock clear` cannot wipe rules
  its owner never armed.
- The proxy panel no longer serves the app's bearer token, API key, device key or stream token into
  a page people paste into bug reports. Header and field names survive; the values do not.
- A session start can no longer kill or hijack another worker's emulator: port allocation consults
  the host-wide lease registry, a boot detects a serial collision before touching any device, every
  stop path refuses a serial whose live lease belongs to someone else and reports `skipped_leased`,
  and a device-bound warm daemon claims exactly its own device instead of acquiring a different free
  emulator and then refusing to use it — which used to strand a lease for its full TTL on a device
  the caller never touched.
- Parallel session startup, transport recovery and stale Android UiAutomation are fenced and
  recovered once rather than cascading into a failed run.
- The dashboard was broken outright and silently: a stray newline in the page script blanked the
  whole page behind a working header, and clicks coerced the element id to a number — never valid
  for a stable id — so a click on an element the page had just drawn came back as "needs a
  non-negative AUA element id". The ids the page drew are now recorded too, so clicking a box no
  longer validates against whichever screen last wrote the cache.
- Stable ids are published on all four boundaries, not one: the CLI's `--fields` / `--format tsv`
  path, MCP and the daemon used to hand back frame ordinals while the same payload carried stable ids
  elsewhere — one response, two id spaces, naming the same controls.
- `aua input-and-analyze rid:searchField "some text"` was refused with "with --rid/--desc, pass only
  the text to type" — typing by a published id, the whole point of publishing them, did not work.
- `meta.element_diff.changed` crashed the response with an unhashable-dict `TypeError` whenever
  something actually changed between two frames, which is why it surfaced as an intermittent
  `internal_error` on real taps.
- Dashboard grid tiles were pinned to the first frame they ever drew, and a dead capture served its
  last file forever; tiles now key on a frame token that moves with the bytes, fall through to a live
  screencap, and never take the UiAutomation slot from the agent that is driving.
- The dashboard's evidence panels are readable: a scrolled-away journal reader is no longer dragged
  down one row per event (a pill counts what you have not seen and clicking it returns you), the live
  frame column hugs the device instead of taking the wide column, logcat gets a full-width row and
  stops chopping identifiers mid-token, and the copy buttons work on `http://aua.local/` — not a
  browser secure context, so `navigator.clipboard` is simply absent.
- A dashboard-armed proxy rule left no undo record at all — the one mutation the device ledger exists
  to retract was the one it never saw — and `mock map` silently dropped the host and `--times` budget
  it was given, arming a stub against every host, forever.
- Clicking an older proxy exchange showed a newer one's headers and body, because rows were matched
  on a sequence number that restarts with every mitmdump process.
- A malformed `--set` / `--header` / `--replace` printed a Python traceback and exited 1 instead of
  one line of JSON and exit 2.
- Soft lints, screenshots and screen recording no longer bypass the session daemon or connect to the
  device on their own, and a headed session never lands on a physical device.

### Performance

- The screen returned by every action costs 68% less: 919 → 292 tokens on one real settings screen.
  `meta` dropped 16 empty keys and three hints no action asks for, and element rows stopped restating
  `clickable: false`, `enabled: true`, `checked: false` and `selected: false` on every row. `analyze`
  itself is untouched byte for byte, and a switch's `checked: false` — the one flag whose off state is
  the whole reading — always survives.
- A change is reported once rather than three times. On one real tap, change reporting was 473 of 921
  tokens (51%), of which `element_diff.removed` alone was 91% — ids of elements that are gone from the
  screen and cannot be tapped, read or asserted on. What remains answers the same question for a tenth
  of the price, and names the added and removed *text* rather than ids you would have to look up.
- Responses are ~350 tokens lighter with the derived `next_actions` list off by default: it re-listed
  the actionable subset of `elements` and cost more than the whole list it was filtering, while
  silently capping at 12 when 15 controls were clickable. The dashboard now trims what it serves the
  same way — one inspection 3365 B → 817 B, one tap 3498 B → 919 B, `meta` 29 keys → 14 — and what is
  stored is untouched, so every drawn box stays clickable.
- A miss is no longer the most expensive payload the tool emits: on one measured miss, the screen
  attached to "your target is not here" went from 147 rows / ~9200 tokens to 7 rows / ~277, in the row
  shape you already know. A healthy action is also 98 bytes cheaper, because `capture_hint` is attached
  only when something is actually wrong.
- The new evidence is close to free, each measured on one specific action: keeping the frame was
  247.2 ms against 254.7 ms without it (median of five on an emulator, because the screenshot was
  already captured and decoded and `false` only threw it away), `app_logs` costs +16 ms on a ~1050 ms
  action, and waiting for a real destination costs only the calls that were previously returning a
  wrong answer — a settled same-screen tap is 427 ms against 426 ms.

### Notes

- The optional on-device helper APK is **off by default** (`helper.enabled: false`). Turning that one
  switch on does everything: AUA probes rootability, installs the APK and enables the service itself.
  It needs `adb root`, so it cannot be used on retail phones or Play-image emulators — that is what
  `aua drive` is for.
- The published dashboard is unauthenticated on your network by default, and it drives the device,
  streams logcat and queries app databases. `--auth`, `--local`, or `auth: true` in config restores the
  guarded shape.
- The on-device and host driving lanes share one scoring rule (word overlap with a first-token bonus,
  not a language model), measured at 82.2% on 5,741 held-out rows and 17 of 19 reachable destinations
  on a live device. `done` and `no_progress`-style "is X on screen" goals are deliberately unsupported:
  a false "done" is a silent claim of success.
- Time travel (`clock set`) still invalidates auth; always `clock restore`. Use `network_offline`
  (never airplane mode) to prove offline behaviour, and `network_restore` or `session finish` to put it
  back.

[0.13.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.13.0

[0.14.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.14.0

[0.14.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.14.1

[0.14.2]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.14.2

[0.15.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.15.0

[0.16.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.16.0

[0.16.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.16.1

[0.16.2]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.16.2

[0.17.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.17.0

[0.18.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.18.0

[0.19.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.19.0

[0.19.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.19.1

[0.20.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.20.0

[0.21.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.21.0

[0.21.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.21.1

[0.22.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.22.0

[0.22.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.22.1

[0.23.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.23.0

[0.24.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.24.0

[0.24.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.24.1

[0.25.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.25.0

[0.26.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.26.0

[0.26.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.26.1

[0.27.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.27.0

[0.27.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.27.1

[0.27.2]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.27.2
[0.27.3]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.27.3

[0.27.4]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.27.4

[0.27.5]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.27.5

[0.28.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.28.0

[0.29.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.29.0

[0.30.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.30.0

[0.31.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.31.0

[0.31.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.31.1

[0.32.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.32.0

[0.33.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.33.0

[0.34.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.34.0

[0.35.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.35.0

[0.36.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.36.0

[0.36.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.36.1

[0.37.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.37.0

[0.38.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.38.0

[0.39.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.39.0

[0.40.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.40.0

[0.41.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.41.0

[0.41.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.41.1

[0.41.2]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.41.2

[0.42.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.42.0

[0.43.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.43.0

[0.43.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.43.1

[0.44.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.44.0

[0.45.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.45.0

[0.46.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.46.0

[0.46.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.46.1

[0.47.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.47.0

[0.48.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.48.0

[0.49.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.49.0

[0.50.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.50.0

[0.51.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.51.0

[0.52.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.52.0

[0.52.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.52.1

[0.53.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.53.0

[0.54.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.54.0

[0.55.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.55.0

[0.55.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.55.1

[0.56.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.56.0

[0.56.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.56.1

[0.57.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.57.0

[0.57.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.57.1

[0.58.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.58.0

[0.59.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.59.0

[0.60.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.60.0

[0.60.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.60.1

[0.61.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.61.0

[0.62.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.62.0

[0.63.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.63.0

[0.64.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.64.0

[0.65.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.65.0

[0.66.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.66.0

[0.66.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.66.1

[0.66.2]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.66.2

[0.66.3]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.66.3

[0.66.4]: https://github.com/The-Wordlab/Android-UI-Analyser/tree/v0.66.4

[0.66.5]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.66.5

[0.66.6]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.66.6

[0.67.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.67.0

[0.67.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.67.1

[0.68.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.68.0

[0.69.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.69.0

[0.70.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.70.0

[0.71.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.71.0

[0.71.1]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.71.1

[0.72.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.72.0

[0.73.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.73.0

[Unreleased]: https://github.com/The-Wordlab/Android-UI-Analyser/compare/v0.74.0...HEAD
[0.74.0]: https://github.com/The-Wordlab/Android-UI-Analyser/releases/tag/v0.74.0
