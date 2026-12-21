# iOS simulators and physical devices

`aua` drives iOS simulators with the same agent-facing surface it offers for Android: `analyze`
returns elements with stable ids, and every `*-and-analyze` action, `has`, `wait`, `goto`, flows
and maps work unchanged. Start an agent-owned session on a free booted simulator. Keep the
platform on every CLI call (or set `AUA_PLATFORM=ios` for the process):

```bash
aua --platform ios session start --goal "Verify settings" --app com.example.app --no-provision-target
# Reuse the returned observation and recommended_call, then finish with the evidence.
aua --platform ios session finish
```

or in `~/.config/android-ui-analyser/config.yaml`:

```yaml
device:
  platform: ios
platforms:
  ios:
    axe_path: /opt/homebrew/bin/axe   # optional, when `axe` is not on PATH
    boot_timeout_s: 120               # optional, wait for a named simulator to boot
```

## What you need

| Requirement | Why |
|---|---|
| macOS with **Xcode 26 or newer** and at least one iOS simulator runtime | `xcrun simctl` owns simulator inventory, boot state, app lifecycle, screenshots, clipboard, links, permissions and location. |
| **AXe** (`aua --platform ios doctor --fix`, or `brew tap cameroncooke/axe && brew trust cameroncooke/axe && brew install axe`) | `axe describe-ui` reads the accessibility tree of a booted simulator; `axe tap/swipe/type/key/button` sends HID input. A current Homebrew refuses an untrusted tap, which is why the one-liner has the `trust` step. |
| A **booted simulator**, or a simulator name/UDID to boot | `aua --platform ios doctor` shows what is available and booted. |

A normal unpinned simulator session selects
a free booted simulator; it does not provision one. Omit `--headed`, which this adapter does not
support. Finish releases the lease without shutting down the simulator. For MCP, select iOS in
the server's config or environment before launch; `session_start` cannot switch platforms.

AXe drives simulators only. Physical iPhones and iPads use the separate
`ios-device` adapter below.

## Capture a physical iPhone or iPad

Requires a paired, connected device with Developer Mode enabled, and an Xcode/device
combination exposing `devicectl device capture screenshot`. Unlock the phone and accept
Trust This Computer if prompted. No helper is installed and the current app is left open.

```bash
aua --platform ios-device --serial <UDID> session start \
  --goal 'Capture current screen' --no-start-emulator
# View the returned observation.meta.raw_image. Capture a newer frame only if needed:
aua --platform ios-device screenshot /tmp/current.png
aua --platform ios-device --phase-done 'phase_1=Current screen captured and visually inspected' \
  session finish
```

CLI and MCP use the same `ui.screenshot` implementation, including normal session leasing,
evidence and cleanup. MCP callers select `device.platform: ios-device` and `device.serial`
through configuration, then use `session_start`, `screenshot`, and `session_finish`.
`aua --platform ios-device doctor` reports discovery status. Use an explicit UDID to
select the intended screen when multiple phones are connected.

The default is screenshot-only. Even with taps enabled there is no hierarchy, app discovery,
typing, swiping, app launch or semantic assertion support. An empty element list is expected.
Review the PNG visually before completing a phase. Unsupported commands return capability errors.

Discovery accepts both current and older CoreDevice JSON layouts, excludes simulators and
non-iOS devices, and probes dormant paired connections before declaring them available.
Locked, disconnected, unsupported, missing-image and invalid-image failures never return an
older screenshot or switch to another device. Temporary CoreDevice output files are removed
on both success and failure; the requested screenshot/evidence file is retained.

## Enable physical-device taps

Only do this with the device owner's approval. The optional [AuATap project](../ios-helper/AuATap.xcodeproj)
is a standalone iOS UI testing target. It needs no changes to the app you want to test.
It uses [XCUITest coordinates](https://developer.apple.com/documentation/xcuiautomation/xcuicoordinate)
and has no network listener. Use Xcode with the screenshot support above and iOS 17 or later.

### Set up with AuA

On the Mac, sign in to Xcode with your Apple Account. Connect and unlock the device,
enable Developer Mode and handle trust prompts yourself. Finish any session on the
device. Preview setup using the installed app's bundle ID.

```bash
aua ios-device setup --app com.example.app
```

The preview identifies the device, checks the app and looks for a signing team and
runner. It never signs, installs, launches or taps. If selection is ambiguous, supply
`--device UDID` or `--team TEAM_ID`. The user can choose the team in Xcode and manage
certificates in Accounts. Never ask them to share their credentials or signing keys.

Follow the returned `next` command with the exact device, app and team.

- `--action configure` reuses an installed runner. If the result already says
  `configured`, use the existing profile.
- `--action install` requires the owner's approval. Xcode can register this device
  with Apple, provision the selected team and sign a local build. AuA checks the
  signature and bundle ID and installs only the AuATap runner. The unsigned sources
  ship with the Python package. No checkout or App Store download is needed.
- `--action renew` replaces an existing runner only with fresh approval. Use it when
  signing expires or a runner update is needed. Apple's
  [Personal Team provisioning](https://developer.apple.com/help/account/basics/about-your-developer-account)
  lasts seven days. The presence check cannot detect every expired signature.

Use the returned private `config` path in place of `~/aua-phone.yaml` in the session
example below. AuA keeps separate profiles under `~/.config/aua/ios-device/` and
leaves your defaults alone. An interrupted first install can be rolled back through
the device ledger. A completed install stays available across sessions.

For local MCP, preview with `ios_device_setup(app="com.example.app")`. After approval,
call it with the returned `device`, `team`, `app`, the chosen `action` and `activate=true`.
Start `session_start(platform="ios-device", goal="Check the selected control")` on
the same connection. Setup is unavailable over HTTP. The user must authorize control
separately. Check the first screenshot before tapping. If setup is unavailable, use
the default screenshot workflow above.

### Manual setup in Xcode

1. Open `ios-helper/AuATap.xcodeproj` in Xcode. Select the **AuATap** target, choose your
   [signing team](https://developer.apple.com/documentation/xcode/running-your-app-on-simulated-or-physical-devices)
   under **Signing & Capabilities** and select the intended physical phone as the destination.
2. With permission to sign and install, choose **Product → Test** once. Xcode installs the
   runner. A skipped `testTap` is expected without coordinates. Copy the runner bundle ID
   from the skip message, including `.xctrunner`. Accept any required device trust prompts
   yourself. Repeat this step if the development signature expires or the helper changes.
3. Keep the following in a private file such as `~/aua-phone.yaml`. Replace all three
   example values. Use the actual hardware UDID and the bundle ID of the app to control.

```yaml
device:
  platform: ios-device
  serial: "00000000-0000000000000001"
platforms:
  ios-device:
    tap:
      runner: org.example.AuATapTEAM123456.xctrunner
      app: com.example.app
```

### Run a tap session

Open the app full screen on the unlocked phone. Keep it still during the request.

```bash
aua --config ~/aua-phone.yaml doctor
aua --config ~/aua-phone.yaml session start --goal 'Check the selected control' --no-start-emulator
# Inspect observation.meta.raw_image. Replace X,Y with the intended pixel in the original PNG.
aua --config ~/aua-phone.yaml tap-and-analyze --point X,Y
# Inspect the new observation.meta.raw_image and supply what you actually saw.
aua --config ~/aua-phone.yaml --phase-done 'phase_1=<observed result>' session finish
```

For MCP, start `aua --config ~/aua-phone.yaml mcp`, use `session_start` and call
`tap_and_analyze` with e.g. `{"point":[412,733]}`. Finish with `session_finish`.
Coordinates start at the top left of the original PNG. Do not use scaled preview pixels,
selectors or `until`. A successful dispatch alone cannot establish what changed.

The `tap` check in `doctor` only looks for the runner. Each tap rechecks the selected
device, runner and screenshot bounds. AuA runs one `xcodebuild test-without-building`
using `UseDestinationArtifacts` (see `man xcodebuild.xctestrun`). It never builds, signs
or installs anything on demand. The runner checks the foreground app and screen geometry,
then maps the pixel to a normalized app coordinate. Allow several seconds for Xcode.

- If the runner is missing, screenshots still work. Check the runner ID and Xcode signing.
- For `input_unconfirmed` or a failed screenshot after a tap, **do not repeat the tap**.
  Take a new screenshot and check the phone first. Resolve interruptions manually.
- To disable taps, omit the `tap` configuration. Finish the session and restart any MCP server
  with the read-only configuration. The separately installed runner stays on the device until
  its owner removes it.

## How the simulator maps

- **Elements.** `type` is the accessibility type (`Button`, `StaticText`, `TextField`, `Switch`,
  `Cell`, …). `text` is the accessibility label; text entries and value-bearing controls (sliders,
  segmented controls, pickers) show their value as `text` and their caption as `content_desc`, so
  ids stay stable while the value moves. `resource_id` is the `accessibilityIdentifier`,
  so `--rid` and `has --by id` work when the app sets identifiers. Switches are `checkable` with
  `checked` read from their value. The keyboard is `window: ime`; the home screen is `system`.
- **Bounds are accessibility frames.** They are what AXe reports for the element, which can be
  larger than the view's layout frame: a decorative overlay that runs past the edge (a blurred
  rim, artwork bleeding out of a card's corner) or a container that combines its children
  widens the frame by a few points. Use them to locate and tap; for a pixel-exact layout
  assertion, measure the screenshot.
- **Coordinates.** AXe reports logical points; `aua` publishes screenshot pixels. The scale is
  measured once per connection from a screenshot and the accessibility root, so bounds, centers and
  taps line up with the PNG `analyze` returns.
- **Foreground app.** `screen.package` is the bundle identifier of the process that owns the
  screen (`com.apple.springboard` on the home screen).
- **Viewport checks.** `has`, selector waits and `scroll-to` reject accessibility nodes entirely
  outside the screen, including off-screen rows retained by SwiftUI. They use the same viewport
  bounds as `analyze`. Intersecting bounds are not proof that another view does not cover a node;
  use the screenshot for visual assertions.
- **Keys.** `enter`, `delete`/`backspace`, `tab`, `space`, `escape`, arrow keys, `home`, `lock`,
  `siri`, `side_button`, `apple_pay`, and `hid:<usage-code>` for anything else. There is no back
  key on iOS: `aua key-and-analyze back` performs the system back gesture (a swipe in from the left edge).
- **Typing.** ASCII goes through the HID keyboard. Anything else (accents, emoji, other scripts)
  is placed on the simulator pasteboard and pasted, so `input-and-analyze` accepts any text.
- **Tapping.** AuA selects AXe's physical touch-down/up tap style. This avoids the simulator
  tap path that can acknowledge a tap without delivering it on Xcode 27. AXe must support
  `tap --tap-style physical` (verified with AXe 1.8.0); use `brew upgrade axe` if an older
  installation rejects the option. A successful tool exit still needs a fresh observation
  or an arrival assertion to prove that the intended control responded.
- **Connecting.** `session start` chooses a free booted simulator and retains its lease for
  later calls; omit `--serial`. An explicit UDID/unique name can select an existing simulator;
  naming a shut-down simulator boots it first (`boot_timeout_s`).
- **Apps.** `aua install <Build.app>` installs an `iphonesimulator` `.app` bundle (not an
  `.ipa`); `aua app launch|stop|clear|grant|exists` map to `simctl launch|terminate|…`.
  `aua app launch <bundle> --arg --uitesting --arg --feature-flag-x:on` hands the app its
  process arguments, the way a test build reads launch flags; add the global `--until
  rid:<landing>` to the same call to wait on the screen it opens instead of sleeping.
  `aua app uninstall <bundle-id> --yes` removes the app and its data.
  `clear` empties the app's data container and resets its permissions. Permission grants use
  `simctl privacy`, which covers calendar, contacts, photos, media library, microphone, motion,
  reminders, Siri and location; grants it cannot express (camera, notifications) are left to the app's
  own prompts.

## Capabilities

| Works | Not yet |
|---|---|
| `ui.tree`, `ui.input`, `ui.query_batch`, `ui.screenshot`, `ui.read_deadline`, `ui.peek` (dashboard tiles) | `device.logs` (unified log diagnostics) |
| `device.touch` (held touches, single-attempt taps), `device.drag` (AXe swipe; no hold before moving) | `device.recording` (`simctl io recordVideo`) |
| `app.lifecycle`, `app.links`, `app.status`, `app.install` | `virtual_targets` (`aua virtual-target …` boot/create/delete) |
| `device.clipboard`, `device.location` | `device.orientation`, `device.keyboard`, `device.clock`, `device.airplane`, `app.files` |
| `app_database` (SQLite), `feature_flags` (UserDefaults and configured deeplinks) | `proxy`, `network*`, `microphone`, `device_agent`, `webview` |

A missing capability fails with `platform_capability_unsupported`; nothing falls back to `adb`.

## App data and test setup

SQLite databases are discovered inside the installed app's data container. Use the relative
path returned by `db list`; encrypted stores, Keychain and shared app-group containers are not
included. Reads use a consistent SQLite snapshot including committed WAL data without stopping
the app. `--coherent` additionally stops it. Mutations accept a single data-only SQL statement,
require `--yes`, create a restore point, validate integrity and relaunch by default.

```bash
aua --platform ios db list com.example.app
aua --platform ios db query com.example.app Documents/example.sqlite 'SELECT * FROM items'
aua --platform ios db execute com.example.app Documents/example.sqlite \
  "UPDATE items SET label='Fixture' WHERE id=1" --yes
aua --platform ios db backups com.example.app Documents/example.sqlite
aua --platform ios db restore com.example.app Documents/example.sqlite <backup-id> --yes
```

Feature-flag deeplinks use the same `flags.templates` config as Android. Verification reads
UserDefaults through the simulator's preferences service (not a potentially stale plist file).
The default preference domain is the bundle id; `--prefs-file` can select another plist in that
app's preferences directory. An initial iOS "Open in…" prompt must be handled through the UI;
an unverified flag is reported as failure, not accepted as a test precondition.

For direct setup without an app-owned deeplink, use a flow with an explicit `.plist` filename:

```yaml
name: fixture_setup
app: com.example.app
steps:
  - prefs_write:
      file: com.example.app.plist
      values:
        fixture_enabled: true
```

Run it with `aua --platform ios flow run --file fixture_setup.yaml`. Only string, boolean and
number values are accepted; unrelated keys are preserved. The original preferences are recorded
before writing and restored by session cleanup, including after repeated writes. This does not
grant access to arbitrary server-side or remote-config flags: the app must use these values.

Offline simulation and physical iPhones remain unsupported by this adapter. AuA does not change
the Mac's network to simulate a disconnected iPhone.

## Compound wait performance

A predicate such as `--until 'rid:result,!rid:spinner,text:Done'` evaluates its accessibility
terms against one fresh AXe tree per poll. The snapshot is discarded after that poll; later
polls and post-action observations read again. This reduces repeated native calls and prevents
conditions from different transition frames being combined into one successful check. Existing
OCR checks for visible text and deadline enforcement still apply.

An alternating comparison on one warm simulator (Xcode 27.1, AXe 1.8.0, three pairs) measured a
three-condition wait including its final observation at a median **3.22 s before, 2.31 s after**
(28% lower). Full accessibility reads fell from four to two: one for the predicate, one for the
returned observation. All six comparison runs returned observations. These figures describe this
local workload, not every device or UI flow.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `AXe (axe) was not found on PATH` | `brew tap cameroncooke/axe && brew install axe`, or set `platforms.ios.axe_path`. |
| `no booted iOS simulator` | `xcrun simctl boot <udid>` (UDIDs from `aua --platform ios devices`), or pass `--serial <name>` to boot by name. |
| `multiple booted iOS simulators` | Pass `--serial <udid>`. |
| `simulator … exposes no accessibility root yet` | The simulator is still showing its boot screen; retry once the home screen is up. |
| Typed text is missing accents | Update AXe; `aua` already pastes non-ASCII text, but the field must accept paste. |
