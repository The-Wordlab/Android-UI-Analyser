"""Canonical agent-facing AUA capability catalogue.

The CLI, generated skills, and MCP server all teach from this module.  Command adapters stay
typed and explicit in their own modules; this catalogue owns discovery, ordering, examples,
risk, and cleanup so a new agent is not given three subtly different operating protocols.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from . import CHAT_NAME_INSTRUCTION


@dataclass(frozen=True)
class Capability:
    id: str
    summary: str
    triggers: tuple[str, ...]
    priority: int
    cli: str
    mcp: str | None = None
    risk: str = "read-only"
    cleanup: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {key: value for key, value in asdict(self).items() if value not in (None, ())}


CAPABILITIES: tuple[Capability, ...] = (
    Capability(
        "development_tools",
        "Optional platform developer tools: project builds, artifact analysis, official docs, "
        "SDK management, deployment, Studio and field diagnostics; discover exact supported options.",
        ("android cli", "build", "sdk", "crashlytics", "r8", "artifact", "android studio"),
        5, "aua devtools catalogue", "development_tools_catalogue",
        risk="operation-specific; optional installation is explicit",
    ),
    Capability(
        "compose_previews",
        "Compile and render Compose previews without a device; inspect semantic component trees "
        "and source locations, then check saved evidence without claiming runtime behavior.",
        ("compose", "preview", "component", "layout", "design", "before install"),
        4, "aua preview list --project <project>", "preview_list",
        risk="builds local project code; requires optional Android CLI",
    ),
    Capability(
        "profiling",
        "Record system/Compose traces and capture HPROF or Perfetto JVM heaps on the leased "
        "target alongside AuA actions; check devtools status/catalogue for prerequisites.",
        ("profile", "profiling", "slow", "performance", "jank", "heap", "memory leak", "perfetto", "recomposition"),
        5, "aua profile start --package <package> --output <trace>", "development_tool",
        risk="temporary device/app profiling changes",
        cleanup="profile stop/cancel or durable device-ledger cleanup ends the exact owned session",
    ),
    Capability(
        "agent_journeys",
        "Run authored natural-language journey steps with deterministic assertions and separately "
        "labeled visual agent assessments, using normal goal-session evidence and cleanup.",
        ("journey", "acceptance", "visual review", "test plan", "natural language test"),
        4, "aua journey start <journey.yaml>", "journey_start",
        risk="the calling agent performs authorized steps; a journey is not an autonomous executor",
        cleanup="journey finish uses ordinary session cleanup",
    ),
    Capability(
        "evidence_report",
        "Turn a run's recording and screenshots into a page people can open: read the guide, "
        "add AuA's seekable video player with chapters and a zooming image viewer to your HTML, "
        "then publish the folder to Drophere, public or limited to email domains/addresses, with "
        "an expiry and a check.",
        ("report", "evidence page", "share", "publish", "drophere", "video player", "image viewer",
         "pr evidence"),
        4, "aua report guide", "report_guide",
        risk="publish uploads the folder to an external host; public unless an allow-list is given",
    ),
    Capability(
        "credentials",
        "Ask the user privately for a missing API key and save it to a host .env file; status only.",
        ("api key", "apikey", "credential", "secret", "openrouter", ".env"),
        1,
        "aua config secret <ENV_NAME> --env-file <project>/.env",
        "credential_request",
        risk="host file update after private Save; no device or session required",
    ),
    Capability(
        "credential_exec",
        "Resolve named credentials and launch a command once, continuing automatically after Save.",
        ("api key", "apikey", "credential", "openrouter", ".env", "missing key"),
        2,
        "aua config exec --env-file <project>/.env --require <ENV_NAME> -- <command> <args>",
        risk="executes the caller-selected host command; missing credentials use a private dialog",
    ),
    Capability(
        "prepare",
        "Agree what a test must prove with the agent that wrote the feature, then keep the "
        "scenario: AuA asks only what it cannot know (build, sign-in, the pre-condition in terms "
        "the app stores, how to seed it, UI-only or end-to-end, what must be on screen), writes a "
        "contract whose every checkpoint quotes the answer it came from, and runs it on request.",
        (
            "prepare",
            "feature",
            "new feature",
            "just implemented",
            "first run",
            "first open",
            "shows once",
            "appears once",
            "appear once",
            "stops appearing",
            "not shown again",
            "what should i test",
            "how do i test",
            "scenario",
            "regression",
        ),
        0,
        'aua prepare start --goal "<claim>" --app <package>',
        "prepare_start",
        risk="no device; the interview and the saved scenario are host files",
    ),
    Capability(
        "session",
        "Start from a goal: observe once, track ordered phases, and receive the exact next call.",
        ("test", "verify", "inspect", "navigate", "open", "offline", "android"),
        0,
        'aua session start --goal "<goal>"',
        "session_start",
    ),
    Capability(
        "goto",
        "Replay a verified, context-compatible app-map route and verify every hop.",
        ("reach", "navigate", "open", "screen", "settings", "tool", "thread"),
        10,
        'aua goto "<goal>"',
        "goto",
        risk="previewed; unsafe route effects require explicit opt-in",
    ),
    Capability(
        "flow",
        "Replay a saved multi-step setup or journey in one call.",
        ("repeat", "setup", "login", "journey", "thread", "recent", "offline"),
        20,
        "aua flow run <name>",
        "flow_run",
        risk="expanded steps are preflighted before automatic selection",
    ),
    Capability(
        "back_until",
        "Exit nested screens in one bounded call, re-resolving Back on every fresh frame; "
        "an unlabeled first Back needs its fresh id.",
        ("back", "return", "compare", "nested", "thread", "recent"),
        25,
        "aua back-until-and-analyze '<known_screen|rid:destination>'",
        "back_until_and_analyze",
        risk="always stops when the foreground leaves the starting package",
    ),
    Capability(
        "deeplink",
        "Open a known shortcut only after goto/flow; the returned screen must prove arrival.",
        ("deeplink", "deep link", "open", "shortcut"),
        30,
        'aua open-and-analyze "<offered-uri>"',
        "open_link_and_analyze",
        risk="unsafe unless explicitly selected; intent delivery is not arrival",
    ),
    Capability(
        "action_until",
        "Act once and consume semantic arrival evidence; a stable wrong destination returns "
        "settled-unmet with corrected predicates instead of spending the whole timeout.",
        ("tap", "type", "input", "loading", "wait", "result", "interactive", "open"),
        40,
        "aua tap-and-analyze --rid <rid> --until 'rid:<destination>'",
        "tap_and_analyze",
    ),
    Capability(
        "await",
        "Wait for several positive/negative semantic terms in one assertion call.",
        ("wait", "loading", "spinner", "result", "assert", "visible", "absent"),
        45,
        "aua await-and-analyze 'rid:<ready>,!text:Loading' --observe",
        "await_and_analyze",
    ),
    Capability(
        "job",
        "Run a long read-only or no-device-touch duration wait with reconnectable status and cancellation.",
        ("wait", "long", "slow", "loading", "generate", "render", "background", "duration", "cancel"),
        46,
        "aua job start await --predicate 'rid:<ready>,!text:Loading'",
        "job_start",
    ),
    Capability(
        "network_offline",
        "Enter a verified offline state and restore the exact prior connectivity afterward.",
        ("offline", "network", "connectivity", "airplane", "cached"),
        5,
        "aua network offline --verify",
        "network_offline",
        risk="reversible environment mutation",
        cleanup="aua network restore",
    ),
    Capability(
        "mac_control",
        "Go to a Mac app by loose name, a folder, a web address or a settings pane, run menu "
        "commands and shortcuts by meaning, choose windows and save under an exact path. Works in "
        "the background and says when an app needed the front.",
        ("mac app", "menu", "shortcut", "window", "finder", "save as", "desktop"),
        3, "aua --platform macos menu-and-analyze 'File > Export…'", "menu_and_analyze",
        risk="commands act on the user's real apps and files",
        cleanup="quitting, deleting, sending and replacing need --allow-destructive",
    ),
    Capability(
        "file_selection",
        "Give a page local files with no native dialog: through a file input (also hidden), its "
        "label or the button that asks for one. Works in isolated, CDP and signed-in Chrome. On a Mac "
        "it picks files in an app's open file window (`pick-file`).",
        ("upload", "pick file", "open panel", "file input", "file-input", "filechooser", "photo", "video", "attach file"),
        3, "aua --platform chrome upload-and-analyze --text 'Add photo' /absolute/path/image.png",
        "upload_and_analyze",
        risk="shares the selected files with the app, which may upload immediately",
        cleanup="--clear clears selection but cannot undo a completed app upload",
    ),
    Capability(
        "browser_lab",
        "Inspect and control browser diagnostics, storage/cache, network/CORS/proxy, HAR, "
        "request mocks, pages/frames, and traces through one isolated web context.",
        (
            "web",
            "browser",
            "console",
            "cors",
            "cookie",
            "localstorage",
            "indexeddb",
            "cache",
            "har",
            "popup",
            "iframe",
            "proxy",
        ),
        6,
        "aua browser status",
        "browser_status",
        risk="context-local controls; storage values and HARs may contain private test data",
        cleanup="aua session finish or aua browser reset",
    ),
    Capability(
        "animations",
        "Keep Android animations enabled for visual timing/easing checks and restore prior scales.",
        (
            "animation",
            "animations",
            "animated",
            "motion",
            "transition",
            "transitions",
            "easing",
            "tween",
        ),
        4,
        'aua session start --goal "<goal>" --animations',
        "session_start",
        risk="reversible developer-setting mutation owned by the session",
        cleanup="aua session finish",
    ),
    Capability(
        "network_profile",
        "Apply reversible Wi-Fi, cellular, slow, or lossy connectivity conditions.",
        ("wifi", "cellular", "slow", "lossy", "latency", "network"),
        8,
        "aua network profile apply <profile>",
        "network_profile_apply",
        risk="reversible environment mutation",
        cleanup="aua network profile restore",
    ),
    Capability(
        "analyze",
        "Read the screen once as concise semantic rows with stable selectors.",
        ("inspect", "screen", "visible", "element", "ui"),
        50,
        "aua --format tsv analyze --fields id,text,rid,clickable",
        "analyze_screen",
    ),
    Capability(
        "suite",
        "Evaluate a reusable group of independent acceptance criteria in one call.",
        ("assertions", "criteria", "checklist", "suite", "many checks"),
        55,
        "aua suite run <checks.yaml>",
        "suite_run",
    ),
    Capability(
        "microphone",
        "Inject a PCM WAV or macOS-generated speech into an emulator microphone, optionally "
        "holding push-to-talk or toggling a tap-to-start control on and off.",
        (
            "audio",
            "microphone",
            "mic",
            "voice",
            "speech",
            "speak",
            "push to talk",
            "tap to talk",
            "toggle recording",
        ),
        58,
        "aua mic inject <audio.wav> [CONTROL-ID] [--control-mode hold|toggle]",
        "mic_inject_and_analyze",
        risk=(
            "emulator-only; needs audio-enabled AVD + [audio] extra; emulator 36.4.10 allows "
            "one injection attempt per boot; toggle is best-effort and assumes the same control "
            "stays actively recording until AuA's STOP tap"
        ),
    ),
    Capability(
        "database",
        "Inspect debuggable app SQLite state without disrupting UI; coherent snapshots "
        "remain optional.",
        ("database", "sqlite", "room", "cache", "persisted", "thread"),
        60,
        "aua db list <package>",
        "database_list",
        risk="queries may expose private test data; mutation requires confirmation and backup",
    ),
    Capability(
        "datastore",
        "Read or pre-set a debuggable app's Jetpack DataStore preferences - theme, onboarding "
        "state, counters - as a scenario precondition instead of driving the UI for it.",
        ("datastore", "preferences", "theme", "dark mode", "onboarding", "precondition"),
        60,
        "aua datastore list <package>",
        "datastore_list",
        risk=(
            "a write force-stops the app, so all in-app navigation state is lost; requires "
            "confirmation and takes a restore point first"
        ),
    ),
    Capability(
        "flags",
        "Apply configured feature flags and verify the required app restart.",
        ("flag", "experiment", "variant", "treatment"),
        60,
        "aua flags apply <flags.yaml>",
        "flags_apply_and_analyze",
        risk="reversible app configuration mutation",
    ),
    Capability(
        "capture",
        "Recover transient frames and export a timestamped PNG contact sheet without ffmpeg.",
        ("video", "animation", "flash", "transition", "loading", "frame"),
        65,
        "aua capture sheet transition.png --since last-action --max-frames 6 --timestamps",
        "capture_sheet",
    ),
    Capability(
        "logcat",
        "Mark and read only the device logs produced by the tested action.",
        (
            "crash",
            "log",
            "error",
            "exception",
            "diagnose",
            "backend",
            "request",
            "response",
            "api",
            "http",
            "round-trip",
            "round trip",
        ),
        65,
        "aua logcat mark",
        "logcat_mark",
    ),
    Capability(
        "map",
        "Inspect or improve context-scoped screens and verified routes.",
        ("map", "route", "unknown screen", "feature flag", "research"),
        70,
        'aua map --find "<goal>"',
        "map_find",
    ),
    Capability(
        "emulator",
        "Let goal-session bootstrap discover, lease, boot, and clean up an Android target.",
        ("device", "emulator", "avd", "headed", "headless"),
        75,
        'aua session start --goal "<goal>" --headed',
        "session_start",
        cleanup="aua session finish",
    ),
    Capability(
        "install",
        "Put a build on the device and open it, skipping the push when that version is present.",
        ("install", "apk", "build", "sideload", "bundle", "reinstall"),
        76,
        "aua install <app.apk> --launch",
        "install_app",
        risk="replaces the installed build; --fresh also removes its data",
    ),
    Capability(
        "app_status",
        "Check whether a package exists on the leased target and report its installed version.",
        ("package", "installed", "exists", "version", "app status"),
        77,
        "aua app status <package>",
        "app_status",
    ),
    Capability(
        "app_log_prefs",
        "Persist one app's log preferences: ignored or only-wanted tags, levels, line caps.",
        # Specific phrases only: `capabilities_for_goal` matches triggers as plain substrings, so
        # a bare "log" or "tag" would recommend this for goals with nothing to do with logging.
        ("log noise", "log tag", "chatty log", "app_logs", "quieter logs", "more log lines"),
        79,
        "aua logcat prefs show --app <package>",
        "app_log_prefs_get",
        risk="writes a local per-app preference; changes no device state",
    ),
    Capability(
        "shell_read_only",
        "Run a bounded read-only target diagnostic without selecting a device through adb.",
        ("shell", "getprop", "dumpsys", "package path", "pidof", "diagnostic"),
        78,
        "aua shell pm path <package>",
        "shell_read_only",
        risk="read-only allow-list; unknown or mutating commands are refused",
    ),
)


def capability_manifest() -> list[dict[str, Any]]:
    """Return the stable machine-readable discovery surface."""
    return [cap.as_dict() for cap in sorted(CAPABILITIES, key=lambda item: item.priority)]


def capabilities_for_goal(goal: str, *, limit: int = 8) -> list[dict[str, Any]]:
    """Rank capabilities for a natural-language goal, retaining the core session protocol."""
    lowered = goal.casefold()
    core = {"session", "goto", "flow", "action_until"}

    def rank(cap: Capability) -> tuple[int, int, int]:
        matches = sum(1 for trigger in cap.triggers if trigger in lowered)
        return (cap.priority, -matches, 0 if cap.id in core else 1)

    matched = [
        cap
        for cap in CAPABILITIES
        if cap.id in core or any(trigger in lowered for trigger in cap.triggers)
    ]
    return [cap.as_dict() for cap in sorted(matched, key=rank)[: max(1, limit)]]


REMOTE_FILES_INSTRUCTION = (
    "This server runs on another machine. Relative paths land in this connection's workspace; "
    "bring files in with upload_url and fetch recordings, screenshots and run folders with "
    "download_url. To see the frame a result names in meta.raw_image, curl its "
    "meta.raw_image_url (works once); screenshot returns a fresh picture inline."
)


DESKTOP_INSTRUCTION = (
    "For native Mac controls outside the page, check desktop_access() locally. "
    "Ask before setup or desktop control. Never retry an uncertain web action on the desktop."
)


def render_mcp_instructions(*, remote: bool = False, desktop: bool = True) -> str:
    """Short initialization contract for agents that never see shell help or a skill.

    ``remote`` is ``aua mcp --http``: the caller has no terminal and no desktop on this machine.
    """
    host_credentials = (
        "For missing API keys, credential_request opens a private dialog on "
        "this server's desktop and saves a host .env file; pass only the variable name and "
        "path, never the secret. No device session is needed. The consumer must explicitly "
        "load the file as data; saving does not change this process's environment. "
        "For an external program, CLI `aua config exec --env-file PATH --require NAME -- "
        "COMMAND ARGS` resolves credentials and continues once after Save; cancellation "
        "prevents launch. This wrapper is available through the terminal, not an MCP exec tool. "
    )
    return (
        f"{CHAT_NAME_INSTRUCTION} "
        "For new or just-implemented user-visible behavior with no prepared scenario, call "
        "prepare_start before leasing a device, answer with prepare_answer, then use prepare_run "
        "for AuA's contract verdict and evidence. Use prepare_list to reuse an existing scenario. "
        "Start Android, iOS, Mac or web work with session_start(goal). It observes once and ranks a verified "
        "goto, matching saved flow, proven deeplink, or manual analyzed action in that order. "
        "Use the returned recommended_call. Use session_walk for up to four approved navigation "
        "steps or compare=true for two known reversible routes. For multi-phase goals, every result carries "
        "goal_progress; acknowledge a completed checkpoint with phase_done on the next tool "
        "call, which costs no extra round trip. Analyzed actions already return fresh screen ids; "
        "do not call analyze_screen next. Put semantic arrival terms in until, including "
        "comma-separated positive and negative terms; an action-bound until must include at "
        "least one positive arrival term. Use back_until_and_analyze for nested "
        "returns; an unlabeled first Back requires its fresh back_id. Use network_offline, never airplane mode, "
        "to prove Android offline behavior and always call network_restore or session_finish. "
        "On `--platform web`, use browser_network/browser_cors/browser_proxy/browser_har/"
        "browser_mock for context-local browser controls; browser_storage values are sensitive, "
        "and session_finish restores the starting web context. Use "
        "job_start for a long read-only wait, or idle-duration for a guarded interval with no "
        "device reads; reconnect with job_status, bound a poll with "
        "job_wait, or stop it with job_cancel. Do not issue another device tool while it runs. Use "
        "session_autopilot only when an authenticated advisory local policy is configured: the "
        "warm daemon then executes a bounded safe-tap stretch itself and returns the fresh handoff "
        "screen, so do not relay its internal calls through the parent model. "
        "mic_inject_and_analyze for a PCM WAV, or mic_speak_and_analyze on macOS; either may "
        "use one id/rid/text/desc target: control_mode=hold (default) keeps it down, while "
        "control_mode=toggle taps once before and once after audio. "
        "session_review to find avoidable calls (`ok` is review success; `run_ok` is run health, "
        "and null means an older duplicated invocation has no provable caller-visible outcome). "
        "Its top_level_calls are caller-visible and split into lifecycle_calls plus task_calls; "
        "journal_events also include folded_internal_events. reporting_call_included=false "
        "means the snapshot precedes this reporting call. "
        "app_log_prefs_set persists one app's app_logs preferences — ignored tags, tags to "
        "report despite the built-in noisy list, an only-list, the line and per-tag caps — and "
        "every later session inherits them; configure changes this session only and is not per "
        "app. "
        "If a daemon call reports daemon_outcome_unknown, never repeat it: wait, then inspect "
        "one fresh screen. A busy live daemon remains the sole device controller. "
        "For animation or motion goals, session_start enables animations and restores their "
        "prior scales at session_finish. Use capture_sheet for a bounded timestamped PNG "
        "timeline without ffmpeg. "
        "Unsafe or destructive effects require explicit authorization. "
        + (DESKTOP_INSTRUCTION + " For physical iPhone or iPad taps, preview ios_device_setup "
           "with the app bundle ID before a session. Ask before signing, installing or tapping. "
           "Apply with activate=true, then session_start(platform='ios-device', goal=...). "
           if desktop and not remote else "")
        + (REMOTE_FILES_INSTRUCTION + " " if remote else host_credentials)
        + "capabilities(goal) provides progressive discovery for uncommon tasks."
    )
