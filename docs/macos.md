# Mac apps (`--platform macos`)

AUA drives the apps on this Mac through [Peekaboo](https://github.com/openclaw/Peekaboo), the way
it drives Android through adb and iOS simulators through AXe. Peekaboo reads each window through
the macOS Accessibility API and acts in the background: it presses elements directly and sends
events to the app's process, so the cursor does not move and your front app stays in front.

## Set up

```bash
brew install openclaw/tap/peekaboo      # or unpack peekaboo-macos-arm64.tar.gz onto PATH
aua --platform macos doctor             # Peekaboo, Screen Recording, Accessibility
aua --platform macos doctor --fix       # opens the Settings pane of each missing permission
```

macOS grants Screen Recording and Accessibility to the app that runs AUA: your terminal or agent
host, not AUA itself. Turn both on there, then restart that app. macOS asks again for Screen
Recording about once a month.

## Use

There is one target, `mac`. The app under test is the one you launch, or `platforms.macos.app`
(a bundle id or name). AUA never falls back to whatever app is in front.

```bash
aua --platform macos app launch com.apple.TextEdit     # it stays the app under test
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
    app: com.apple.TextEdit         # optional: the app under test
    allow_os_prompts: false         # true lets agents press Allow on macOS permission prompts
    peekaboo_path: /opt/bin/peekaboo   # optional, when it is not on PATH
```

`resource_id` is the element's accessibility identifier; AppKit's generated `_NS:` identifiers are
left out. Screenshots are the window only, at 1x.

## Sheets and macOS prompts

When the window has a sheet open (a save or keep-document question), `analyze` shows the sheet
instead of the window, because a window picture leaves sheets out.

When macOS shows a permission prompt (`UserNotificationCenter`, `SecurityAgent`), `analyze` shows
the prompt instead of the app, with `window: system` on its elements. The rules:

- Declining (Don't Allow, Cancel, Not Now, Close) needs nothing.
- Allow, OK and any other button need `platforms.macos.allow_os_prompts: true`. Each one pressed
  is logged.
- A prompt that names a terminal or an agent app (Claude, Codex, ChatGPT, Terminal, iTerm,
  Ghostty, cmux, Warp) always goes to the user, so one agent cannot widen its own access.
- AUA never types into a password prompt.

## Fallback for the web platform

`--platform web` stops at the page. Chrome's own pages (`chrome://`, the Web Store), file pickers
and system prompts are native Mac UI. On a Mac with Peekaboo, extension errors say so, and
`aua --platform macos` with `platforms.macos.app: com.google.Chrome` reaches them. In a file
picker, `key cmd+shift+g`, type the folder path, then `key enter`.

## What it does not do

| Capability | macOS |
| --- | --- |
| Tree, screenshot, taps, typing, keys, scrolling, clipboard, links | yes |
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
