# Platform adapter API v1

AuA selects one platform strategy from `device.platform`, `--platform`, or `AUA_PLATFORM`.
`android` is the built-in default and `ios` (simulators, see [docs/ios.md](ios.md)) is the second
built-in. A third-party distribution can add another strategy without changing AuA's Engine, CLI,
MCP server, daemon, or state stores.

API v1 separates three scopes:

1. `PlatformAdapter` discovers and connects targets, normalizes native accessibility trees, and
   owns platform-wide operations.
2. `TargetRuntime` performs semantic operations on one connected target.
3. A named service returned by `PlatformAdapter.load_capability()` implements an optional
   host-wide feature such as `virtual_targets`.

Capability names are promises. A missing optional capability returns
`platform_capability_unsupported`; a declared but structurally incomplete one returns
`platform_capability_invalid`. A non-Android adapter never falls back to ADB or another Android
tool.

## Packaging and selection

Publish the adapter class as a Python entry point:

```toml
[project.entry-points."aua.platforms"]
ios = "my_aua_ios:IOSPlatform"
```

The entry-point name is the value users put in configuration:

```yaml
device:
  platform: ios
  serial: simulator-1       # optional adapter-local target id

platforms:
  ios:                      # opaque to AuA; validated by IOSPlatform
    endpoint_env: IOS_AUTOMATION_ENDPOINT
```

AuA indexes entry-point names without importing their modules. It imports only the selected
adapter, checks `platform_api_version`, constructs it, passes only `platforms.<selected-name>` to
`validate_options()`, and freezes the returned mapping as `adapter.options`. A broken unselected
plugin therefore cannot stop Android or another plugin from loading.

API v1 is exported as `PLATFORM_API_VERSION == 1`. These selection failures have stable codes:

| Condition | Error code |
| --- | --- |
| Entry point cannot import or adapter initialization fails | `platform_plugin_load_failed` |
| Plugin API version differs from AuA | `platform_api_incompatible` |
| More than one distribution publishes the selected name | `platform_plugin_ambiguous` |
| Capability declaration is incomplete | `platform_capability_invalid` |

`validate_options()` should reject unknown keys. Keep credentials out of configuration; accept an
environment-variable name and resolve it inside the adapter when needed.

Use explicit JSON-compatible routing options and `*_env` (or camel-case `*Env`) references.
Do not derive target identity from an undocumented ambient variable or process working directory.
The core transports exactly the selected JSON option mapping by inherited descriptor; it fingerprints
the full mapping and the current values of its named environment references. Those values remain
inside a local HMAC, never in the persisted digest. Startup/validation errors expose the exception
type, not arbitrary plugin exception text that may contain credentials. Plugins remain responsible
for keeping their own runtime logs and operation errors free of secrets.

Empty option mappings use a constant non-secret identity, so default Android recovery needs no
key file. Nonempty mappings use a local `.platform-options-hmac-key`: ledger/watchdog identity
lives in `~/.cache/android-ui-analyser/device-state`, and worker identity keys live under `cache.dir`.
Back up the ledger and its key together. Losing or corrupting that key cannot be repaired by
re-entering the same options: restore the original key as well. AuA retains the pending undo and
names the missing identity proof; `--force` does not authorize a different endpoint or boot.

## Optional development tools

`development_tools` is an optional host-service capability. Its structural contract in
`platforms/services.py` includes installation status, explicit setup, an operation catalogue,
side-effect-free validation and host execution. Catalogue entries describe scope, effects,
accepted values, confirmation, UI handover and semantic action kind. The adapter owns native
command syntax; the core accepts semantic operation names and JSON values.

Target operations additionally require `device.development_tools` on the connected
`TargetRuntime`. The core acquires the ordinary target lease, registers diagnostic cleanup before
mutation, and supplies the exact target through that runtime. Native target/session overrides are
rejected. UI operations use background-work quiescence and the same post-action observation
pipeline as ordinary AuA actions. Missing capability or installation is an explicit error;
neither case falls back to another platform or installs software implicitly.

Android implements this optional service in `platforms/android_cli.py`. Its command catalogue is
versioned with AuA; Google Android CLI is installed separately. See [integration and operation
reference](android-cli.md). Preview artifact inspection and authored journeys reuse neutral
engine contracts; an agent's visual assessment never becomes machine-verified evidence.

## Optional batched selector queries

An adapter may declare `ui.query_batch` and implement
`TargetRuntime.find_texts(queries, *, match="contains", ignore_case=False)`. Queries are ordered
`(text, field)` pairs; return one canonical bounds tuple or `None` per query. The runtime contract
is registered in `platforms/contracts.py`. A wrong result count is an explicit error.

The default helper delegates to `find_text` and preserves Android's native matching behavior.
The iOS implementation reads one fresh AXe tree for all conditions in a poll. Never retain that
snapshot across calls or actions. Other adapters keep their existing individual-query path until
they opt in. A failed batch does not retry individual reads or count as evidence of absence.
CLI and MCP compound waits both use the same engine implementation.

## Attached-target contract

An adapter that passes the API-v1 attached-target profile declares:

```python
capabilities = frozenset({"ui.tree", "ui.input", "ui.screenshot", "ui.read_deadline"})
```

Its minimum shape is:

```python
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager

from android_ui_analyser.platforms import (
    AppContext,
    Element,
    DisplayGeometry,
    NormalizedTree,
    PLATFORM_API_VERSION,
    PlatformAdapter,
    ReadBudget,
    ScreenImage,
    TargetInfo,
    TargetRuntime,
)


class IOSRuntime(TargetRuntime):
    target_id = "simulator-1"

    def window_size(self) -> tuple[int, int]: ...
    def display_geometry(self) -> DisplayGeometry: ...
    def dump_hierarchy(self, compressed: bool = False) -> str: ...
    def screenshot(self) -> ScreenImage: ...
    def current_app(self) -> AppContext: ...
    def read_deadline(self, budget: ReadBudget) -> AbstractContextManager[None]: ...

    # All coordinates received or returned here are canonical screenshot pixels.
    def click(self, x: int, y: int) -> None: ...
    def long_click(self, x: int, y: int, duration_ms: int = 600) -> None: ...
    def send_text(self, text: str, *, clear: bool = True) -> None: ...
    def clear_text(self) -> None: ...
    def send_ime_action(self, action: str = "search") -> None: ...
    def swipe(self, x1: int, y1: int, x2: int, y2: int,
              duration_ms: int = 300) -> None: ...
    def press(self, key: str) -> None: ...
    def find_text(self, text: str, *, match="contains", ignore_case=False,
                  by="text"): ...


class IOSPlatform(PlatformAdapter):
    platform_api_version = PLATFORM_API_VERSION
    capabilities = frozenset({"ui.tree", "ui.input", "ui.screenshot", "ui.read_deadline"})

    def validate_options(self, options: Mapping[str, object]): ...

    def list_targets(self) -> list[TargetInfo]:
        return [
            TargetInfo(
                target_id="simulator-1",
                platform=self.name,
                os_name="ios",
                os_version="20.0",
            )
        ]

    def connect(self, target_id: str | None = None) -> TargetRuntime: ...

    def normalize_tree(
        self,
        raw_tree: str,
        screen_size: tuple[int, int],
        *,
        geometry: DisplayGeometry | None = None,
        ignored_app_ids: Sequence[str] = (),
    ) -> NormalizedTree:
        # Parse native nodes and transform every native bound with
        # geometry.bounds_to_canonical(...).
        return NormalizedTree(elements=[Element(...)], app_id="org.example.app")

    def capture_screenshot(self, runtime: TargetRuntime) -> ScreenImage:
        return runtime.screenshot()
```

`list_targets()` returns neutral `TargetInfo` values. `connect()` returns a `TargetRuntime`; the
runtime's `target_id` is its stable adapter-local identity. `current_app()` returns
`AppContext(app_id, surface_id)`. Historical `serial`, `package`, and `activity` spellings remain
compatibility projections, not identities a new adapter needs to model as Android concepts.

Two platforms may return the same `target_id`. Shared coordination uses
`TargetRef(platform, target_id)`, so their leases, sessions, journals, captures, diagnostic marks,
and teardown records remain separate. Bare legacy serials are interpreted as Android only.
Plugin storage components are percent-encoded, including uppercase bytes on case-insensitive
hosts, and use a delimiter that cannot occur in Android's legacy keys.

## Coordinate contract

AuA has one public coordinate space: physical pixels in the screenshot for the current frame.
Element/OCR/detection bounds, annotations, action targets, and `window_size()` all use it.

If a native automation API uses logical points, a cropped viewport, or rotated coordinates, the
runtime returns an invertible `DisplayGeometry`:

```python
geometry = DisplayGeometry(
    native_size=(100.0, 200.0),
    canonical_size=(400, 200),
    # 2x clockwise rotation: native -> screenshot pixels
    native_to_canonical=(0.0, 2.0, -2.0, 0.0, 400.0, 0.0),
)
```

The adapter passes `geometry.bounds_to_canonical(native_bounds)` into each normalized `Element`.
The runtime accepts canonical points from the Engine and calls `geometry.to_native(point)` before
its native input transport. Do not infer scale or orientation in shared code.

`Element.parent` remains optional for general analysis. Verified list movement requires enough
parent links to associate the sampled rows with their actual scrollable container. Return the
parent's element ID from the same normalized frame; these IDs may change between frames. AuA
compares container ancestry, application context, and root structure before accepting row movement
or virtualized content turnover. A flat tree without row ownership returns `movement-unverified`,
including for `to_end`; it cannot establish that the list reached an end. Preserve real ownership
from the native tree rather than inventing parents from overlapping bounds.

`NormalizedTree.scroll_axis` is optional. When the native tree says a scroll container moves along
one axis only, map that element's ID from the same normalized frame to `"x"` or `"y"`. AuA then
never aims a scroll along the other axis at it; with no other candidate the scroll goes to the
screen. Leave the map empty when the platform reports a single scrollable flag: every scroll
container then counts for both axes.

Adapters with native hit testing can declare `ui.target_tap`. Their
`click_element(element, x, y)` binds the observed element, checks which control receives the
tap, and returns the coordinates used. A control the pointer cannot reach can set
`pointer_blocked` in its normalized element so label resolution preserves its identity.

Where a swipe is not the way to scroll, declare `ui.scroll_container`. The engine passes
`scroll_container(box, direction, percent=…)` the bounds a container was published with and uses
the returned `ScrollStep` for `scroll`, `scroll_to` and verified swipes. The runtime reads the
target back itself. It reports `moved` only with evidence, `scroll-edge` only when the container
shows its end, and `container-unverified` for everything it cannot prove. It returns the
container's present bounds, never repeats an input whose outcome is unknown, and never sends one
that could type, submit or change a value. `ui.list_rows` adds `list_rows(box)`, the rows of a
container in reading order with off-screen ones included, for `read_list`. Both are implemented
by the Mac adapter. Android, iOS and web keep the verified swipe, and `read_list` returns the
unsupported-capability error there.

Where a control can accept its accessibility action and ignore it, declare `ui.mouse_click` and
return a sentence from `ignored_tap_hint(mouse=…)`. `mouse_click(element, x, y)` clicks the same
named control with pointer events, and only when the caller asks for it. The engine uses the hint
when a tap left the app's own tree unchanged. It then reports `detail: no-change` and no
`action_succeeded` claim. It never sends the second press itself.

Explicit point taps resolve `ui.tap_point` and call `runtime.click(x, y)` in screenshot pixels.
`ui.input` already includes this operation. An adapter that only supports coordinate taps can
declare `ui.tap_point` independently. With `ui.screenshot` and no `ui.tree`, the shared engine
returns a fresh PNG after dispatch and leaves semantic readiness unchecked.

The optional `point_tap_setup` service selects the target, inspects prerequisites,
installs or renews an approved helper, configures a private profile and can remove a
new helper left by an interrupted setup. It grants no input capability. The Android
adapter already provides point taps through `ui.input` and needs no signing service.

## Capability scopes

Complete structural specifications live in `platforms/contracts.py` and
`platforms/services.py`. The API-v1 names are:

| Scope | Capability names |
| --- | --- |
| Runtime | `ui.tree`, `ui.input`, `ui.tap_point`, `ui.target_tap`, `ui.scroll_container`, `ui.list_rows`, `ui.mouse_click`, `ui.read_deadline`, `app.lifecycle`, `app.files`, `app.links`, `device.keyboard`, `device.clipboard`, `device.location`, `device.orientation`, `device.airplane`, `device.media`, `device.recording`, `device.clock`, `device.accessibility`, `device.touch`, `device.drag`, `device.proxy`, `device.shell` |
| Adapter | `ui.screenshot`, `ui.peek`, `app.status`, `app.install`, `device.logs` |
| Service | `app_database`, `developer_settings`, `device_agent`, `feature_flags`, `microphone`, `network`, `network_profiles`, `point_tap_setup`, `proxy`, `target_supervision`, `virtual_targets`, `webview` |

Declare only complete capabilities. Runtime calls are resolved with
`adapter.runtime_capability(name, runtime)`, adapter calls with
`adapter.adapter_capability(name)`, and services with `adapter.capability(name)`. Service loading is
lazy and cached:

```python
def load_capability(self, name: str):
    if name == "virtual_targets":
        from .simulators import IOSSimulatorService
        return IOSSimulatorService(self.options)
    return None
```

`ui.peek` is the watcher's contract: `peek_foreground_app(target_id)` and
`peek_screenshot(target_id)` answer without connecting a runtime, so the dashboard can poll
every visible target - including one another agent is driving - without installing, starting, or
attaching an automation session. Implement it with the platform's cheapest read-only tooling.

Native framework imports belong inside the selected adapter/runtime/service modules. Do not put
them in the Engine, CLI, MCP server, daemon, dashboard, or generic state modules.

`ui.read_deadline` supplies the runtime's `read_deadline(budget)` context manager for bounded
waits. It activates the shared `ReadBudget` and bounds every synchronous read, including the
final observation, to its absolute monotonic deadline. Transport timeouts must use the remaining
budget; scope exit must cancel and join any owned transport work. A deadline must not trigger a
reconnection, automation restart, replayed mutation, or device worker that continues after return.
Import `ReadBudget`, `ReadDeadlineExceeded`, and `activate_read_budget` from the stable
`android_ui_analyser.platforms` facade. The runtime enters `activate_read_budget(budget)` inside
its `read_deadline` implementation, applies `budget.remaining()` to transport I/O, and calls
`budget.check()` before returning a read. Merely activating the context does not bound a blocking
transport: adapters must enforce and cancel their own I/O within that remaining time.
Both CLI and MCP use this Engine path. A cold runtime returns `wait_runtime_not_ready`, and an
adapter without this capability returns `platform_capability_unsupported`; neither falls back to Android.
The built-in Android runtime uses a single read-only RPC attempt on its existing connection and
bounded subprocess reads. Scheduler, journal, and transport cleanup overhead still apply, so this
is an I/O deadline rather than a hard real-time guarantee.

`target_supervision` is optional lifecycle metadata for dashboard observability. Its
`target_supervision_status(target_id, cache_dir=...)` operation returns a
`TargetSupervisionStatus` (or `None` for an unmanaged target), allowing a platform to report the
owner, instance identity, idle-retirement policy, and monitor health without exposing native
process-record storage to shared code.

## Virtual targets

`virtual_targets` is the neutral optional provisioning service. Its public
`VirtualTargetsService` protocol and all typed requests/results are exported from the stable
`android_ui_analyser.platforms` facade. It implements
`list_virtual_targets`, `select_virtual_target`, `start_virtual_target`,
`provision_virtual_target`, `virtual_target_status`, `stop_virtual_targets`,
`stop_virtual_target_instance`, `reclaim_virtual_targets`, `create_virtual_target`, and
`delete_virtual_target`. Typed requests/results are in `platforms.virtual_targets`.

Keep these identities distinct:

- `definition_id`: reusable simulator definition;
- `target_id`: attached automation target;
- `instance_token`: exact process/boot AuA started.

A successful start/provision returns an opaque `instance_token`. Rollback calls
`stop_virtual_target_instance()` with that token, never a reusable target id that could now belong
to another worker. `virtual_devices` and `emulator` remain accepted capability aliases;
`aua emulator ...` remains an Android-compatible command alias. New integrations use
`virtual_targets`, `aua virtual-target ...`, and the `virtual_target_*` MCP tools. An attached-only
adapter simply omits this capability.

## Published conformance profile

Plugin test suites can run the executable attached-target profile without depending on pytest:

```python
from android_ui_analyser.platforms import (
    AttachedTargetCase,
    PlatformFactory,
    run_attached_target_conformance,
)

adapter = PlatformFactory(config).create()
report = run_attached_target_conformance(
    adapter,
    AttachedTargetCase(
        target_id="simulator-1",
        element_text="Continue",
        expected_bounds=(300, 20, 360, 60),
        expected_app_id="org.example.app",
        require_non_identity_geometry=True,
        input_element_text="Continue",       # optional text-input check
        key_name="back",                     # optional semantic-key check
        expected_scrollable_bounds=(0, 80, 400, 760),  # optional verified swipe
    ),
)
```

Use a deterministic fake or disposable prepared screen: the profile intentionally taps the center
of the named element. It verifies API version and capability declarations, discovery/connection,
absence of Android transport conveniences, canonical geometry, screenshot dimensions, hierarchy
normalization through the Engine, Engine-routed tap and bounded wait, requested text/key/verified-swipe
checks, and a typed refusal for one omitted optional capability. The connected runtime is closed
before the report is returned.

The profile requires `ui.read_deadline` because it exercises bounded waiting; adapters may omit
that optional capability elsewhere, in which case waits refuse explicitly. Profile validation
reports a missing declaration before connecting or sending its prepared tap.

An adapter that passes this profile has proved the attached UI/input foundation. It has not proved
every AuA feature or every process boundary: add focused tests for each optional runtime, adapter,
or service capability it declares, including CLI/MCP transport parity, detached-worker
configuration identity, and failure/ownership/rollback behavior for persistent mutations.

AuA's repository gate additionally builds the strict fixture as a wheel, discovers its real entry
point in a fresh isolated Python process, blocks Android imports and native subprocess execution,
and runs this profile. That gate proves the published surface is sufficient for an independently
packaged attached-target plugin; it is separate from a plugin's own native transport tests.

The same contract backs AuA's built-in Android, iOS-simulator, and Playwright web adapters. It does
not rename the `aua` command or project, and external transports still register through the same
entry-point boundary.
