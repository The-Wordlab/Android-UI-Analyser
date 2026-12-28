"""The post-action `observation` every action returns: the shared _observe pipeline, the loading/readiness predicate and settle waits, arrival and stale-risk verdicts, the before/after change summary, and crash and app-log evidence.

Engine methods for observation. Each function's first parameter ``self`` is the
:class:`~android_ui_analyser.engine.Engine`; ``Engine`` binds these functions as methods in its
class body, so ``engine.<name>(...)`` runs ``engine_observation.<name>(engine, ...)``. Static helpers are
plain functions bound with ``staticmethod``. Add a new method for this domain here, then attach
it in ``Engine``.
"""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING, Any

from . import read_budget
from .config import PerfCfg
from .engine_support import _hierarchy_fingerprint, _label, logger, proved_unchanged
from .errors import (
    AuaError,
    DeviceError,
    JobCancelledError,
    TargetClosedError,
    WindowClosedError,
)
from .memory import _id_tail
from .schema import ActionResult, AnalyzeResult, AppContext, Element, Source
from .selectors import app_elements

if TYPE_CHECKING:
    from .engine import Engine


# A hierarchy dump quicker than this can outrun the screen it is reading, so a post-action
# sample may catch a half-attached tree; a slower one cannot (the render has finished by the
# time it returns). Measured ~150ms headless vs 600-1200ms windowed on the same emulator.
_FAST_DUMP_MS = 250.0


_CHANGE_TEXT_CAP = 12  # text deltas echoed back per direction; a list screen would dump hundreds


_CRASH_LOG_SCAN_LINES = 600  # bounded read from one already-short last-action window


def _compact_action_diff(element_diff: dict[str, Any] | None) -> dict[str, Any] | None:
    """Keep inline diffs token-cheap and machine-readable."""
    if not isinstance(element_diff, dict):
        return None
    added = element_diff.get("added", [])
    removed = element_diff.get("removed", [])
    changed = element_diff.get("changed", [])
    out: dict[str, Any] = {
        "added": len(added) if isinstance(added, list) else added,
        "removed": len(removed) if isinstance(removed, list) else removed,
        "changed": len(changed) if isinstance(changed, list) else changed,
    }
    if "prev_count" in element_diff:
        out["prev_count"] = element_diff["prev_count"]
    if "curr_count" in element_diff:
        out["curr_count"] = element_diff["curr_count"]
    if element_diff.get("unchanged") is not None:
        out["unchanged"] = bool(element_diff["unchanged"])
    return out


def _focused_dialog(elements: Sequence[Element]) -> bool:
    """A usable dialog can be much smaller than the screen it replaced."""
    # Some adapters isolate a modal as a window in its own right. One named
    # control suffices there. The settle path still compares two complete reads,
    # including the window identity, and still rejects progress indicators.
    if elements and all(el.window == "sheet" for el in elements):
        return any(el.enabled and el.clickable and (el.text or el.content_desc) for el in elements)
    roots = {el.id for el in elements if el.type == "Dialog"}
    if not roots:
        return False
    parents = {el.id: el.parent for el in elements}
    controls = 0
    focused = False
    for el in elements:
        if not (el.enabled and el.clickable and (el.text or el.content_desc)):
            continue
        parent = el.parent
        visited: set[int | str] = set()
        while parent is not None and parent not in visited:
            if parent in roots:
                controls += 1
                focused |= el.focused
                if focused and controls >= 2:
                    return True
                break
            visited.add(parent)
            parent = parents.get(parent)
    return False


def _analyze_post_action(
    self: Engine,
    with_image: bool | str | None,
    *,
    record_screen: bool = False,
) -> AnalyzeResult:
    """Read the post-action screen, escalating thin trees exactly as ``analyze`` would."""
    # analyze resolves the session default once. Resolving False to None
    # here would turn the caller's opt-out back into the session default.
    obs = self.analyze(
        source="hierarchy",
        record=record_screen,
        with_image=with_image,
    )
    # Hierarchy first because it is tens of milliseconds and answers for most screens.
    # But pinning the folded observation to hierarchy made every Compose/canvas/WebView
    # caller pay for a second explicit analyze. Escalate once through the normal gate.
    if (
        self.config.perception.observe_escalates_to_vision and read_budget.current() is None
        and not (self.platform.direct_arrival_wait and _focused_dialog(obs.elements))
    ):
        with contextlib.suppress(Exception):
            decision = self._gate_decide(
                obs.elements,
                package=obs.screen.package,
                activity=obs.screen.activity,
            )
            if decision.use_vision:
                richer = self.analyze(
                    source="auto",
                    record=record_screen,
                    with_image=with_image,
                )
                # Keep the hierarchy answer unless escalation actually found more.
                if len(richer.elements) > len(obs.elements):
                    obs = richer
    return obs


def _change_has_semantic_effect(change: dict[str, Any] | None) -> bool:
    """Whether the readback names an effect beyond node/layout churn."""
    if not change:
        return False
    return bool(
        change.get("activity_changed") is True
        or change.get("focus_moved") is True
        or change.get("text_added")
        or change.get("text_removed")
        or change.get("state_changed")
    )


def _unready_destination_risk(
    self: Engine,
    change: dict[str, Any] | None,
    obs: AnalyzeResult,
    *,
    before_state: dict[str, Any] | None,
    destination_confirmed: bool,
) -> tuple[str, str] | None:
    """``(detector name, why)`` for a loading/unrendered destination, or ``None``.

    The journalled failure this exists for: a tap started a new Activity that then waited
    on the network before drawing. The settle wait truthfully reported quiet pixels and a
    stable tree (``via=hierarchy``), the change summary said the Activity moved with
    nothing added — and the result still cleared every caveat. The screen was *physically
    settled and semantically loading*, so no settle-loop tuning can catch it; only
    classification can. This is Phase 0 of the arrival design: classification only, from
    evidence already in hand — no new waits, no new device reads, the same facts finally
    consulted.

    Three detectors, most explicit first:

    * the screen *says* it is loading — a progress widget, loading text, or a mapped
      ``loading`` screen (:meth:`_observation_is_loading`, until now consulted only by
      goto/back/await). Explicit beats inference, so this fires even on a recognized or
      additive destination: a loading shell that arrived is still a loading shell.
    * departure without arrival — the Activity changed while nothing was added: no new
      text, a tree that did not grow, and no new actionable control. Removal-only change
      proves the old screen was *left*, not that the new one has rendered
      (``_change_has_semantic_effect`` treats those symmetrically, which is exactly how
      the journalled frame passed for arrival). Suppressed when recognition confirmed a
      different known screen — the map is stronger arrival evidence than this inference —
      and when the app left the foreground, which is its own, stronger report.
    * the same departure without the Activity evidence — a strong subtractive transition
      landing on a content-bare tree. Single-Activity (Compose) apps never change
      Activity for in-app navigation, which measured live made the detector above inert
      for the dominant modern app shape.

    Additive arrival is measured on the app's own elements, never on
    ``change.text_added``: that field counts every window, and the status-bar clock
    ticking over vetoed the verdict live on exactly the frame that needed it.
    """
    if self._observation_is_loading(obs):
        return (
            "loading_indicator",
            "the post-action screen shows an explicit loading state (progress indicator, "
            "loading text, or a mapped loading screen). Content may replace these ids when "
            "it lands — run `aua wait-and-analyze --after-change` or wait for an exact "
            "destination predicate instead of acting on this frame.",
        )
    if destination_confirmed and (before_state or {}).get("known_screen"):
        # Recognition suppresses the inference only when the *origin* was also known:
        # `destination_confirmed` is "recognized name differs from the before name", and
        # with an unstamped before name (cold session, async memory) it is True whenever
        # anything is recognized at all. Under this detector's own preconditions the after
        # tree barely differs from the before tree, so that recognition is at least as
        # likely to be the origin's map entry as a reached destination — no differential,
        # no suppression.
        return None
    if not isinstance(change, dict):
        return None
    if change.get("app_left_foreground"):
        return None
    # Additive arrival, measured on the app's own elements only. `change.text_added`
    # counts every window, and measured live the status-bar clock ticking over ("8:15")
    # and the Wi-Fi icon returning counted as "content arrived" — vetoing the verdict on
    # exactly the frame that needed it. A new app label or a new actionable app control
    # is arrival evidence; system chrome is not.
    before_labels = set((before_state or {}).get("labels") or [])
    before_rids = set((before_state or {}).get("rids") or [])
    # Bareness outranks additive chrome: a loading shell's own nav-back button is a NEW
    # actionable control, and measured live it counted as "content arrived" on a screen
    # with nothing readable on it. Only a non-bare tree gets to prove arrival additively.
    bare = self._content_bare(obs)
    if not bare and self._destination_rendered(obs, before_labels, before_rids):
        return None
    delta = change.get("node_count_delta")
    if change.get("activity_changed") is True:
        if not isinstance(delta, int) or delta > 0:
            return None
        return (
            "departure_without_arrival",
            "the action left the previous screen (the Activity changed) but the new one "
            "has rendered nothing yet: no text or actionable control was added and the "
            "tree did not grow. This observation is a transitional/loading frame, not "
            "arrival evidence — run `aua wait-and-analyze --after-change` or wait for an "
            "exact destination predicate before acting on ids from it.",
        )
    # Single-Activity (Compose) apps navigate without an Activity change — the dominant
    # modern shape, and the one the recorded live miss came from: a strong subtractive
    # transition that lands on a tree with no readable app content is the same departure,
    # minus the Activity evidence. The bareness test keeps a thin-but-labelled screen
    # (an empty-state message, an image viewer with OCR-legible text) out of it.
    removed = change.get("text_removed") or []
    strongly_subtractive = len(removed) >= 3 or (isinstance(delta, int) and delta <= -8)
    if strongly_subtractive and bare:
        return (
            "shell_only_tree",
            "the action left the previous screen, but the destination shows no readable "
            "app content yet — only bare or unlabelled containers/controls. It may still "
            "be loading (single-Activity apps navigate without an Activity change), or it "
            "may be visual-only content the tree cannot describe. Run `aua "
            "wait-and-analyze --after-change`, or `aua analyze --source vision` if this "
            "screen is an image/canvas.",
        )
    return None


def _content_bare(obs: AnalyzeResult) -> bool:
    """No readable app content and at most one (unlabelled) affordance.

    The launch-shell test refuses *any* clickable node; a navigated-to loading shell
    usually keeps its one nav-back affordance, so a single unlabelled clickable is
    allowed here. OCR-augmented reads put legible pixels into ``elements`` too, so a
    canvas screen with readable text does not count as bare.
    """
    affordances = 0
    for element in app_elements(obs.elements):
        if element.window in {"system", "ime", "overlay"}:
            continue
        label = (element.text or "").strip() or (element.content_desc or "").strip()
        if label and _readable_label(label):
            return False
        if (
            element.clickable is True
            or element.checkable is True
            or element.long_clickable is True
            or bool(element.focused)
        ):
            affordances += 1
            if affordances > 1:
                return False
    return True


def _destination_confirmed(known_after: str | None, before_known: str | None) -> bool:
    """Recognition is arrival evidence only with a known origin to differ from.

    The weak form — "recognised name differs from the before name" — is True on a cold
    session (async memory, first action after the first analyze) whenever *anything* is
    recognised, including the origin's own map entry, because the before name is still
    unstamped. That let recognition clear stale caveats and suppress the unready verdict
    on exactly the frames that need them. No known origin, no differential, no claim.
    """
    return bool(known_after and before_known and known_after != before_known)


def _tap_changed_nothing(
    before_state: dict[str, Any] | None,
    obs: AnalyzeResult,
    ready: dict[str, Any] | None,
    change: dict[str, Any] | None,
) -> bool:
    """Did the app's own tree stay as it was, through the wait and in the final read?

    Recognised pixels are left out of the comparison: a second reading of the same picture can
    differ by a letter.
    """
    if before_state is None or ready is None or ready.get("changed") or ready.get("timeout"):
        return False
    if change is not None and (change.get("activity_changed") or change.get("state_changed")):
        return False
    known = set(before_state.get("labels") or [])
    return not any(
        _label(label) not in known
        for element in obs.elements
        if element.source is Source.hierarchy
        and (label := (element.text or element.content_desc or "").strip())
    )


def _post_action_change(
    self: Engine,
    obs: AnalyzeResult,
    before_state: dict[str, Any] | None,
    *,
    hierarchy_only: bool,
    ready: dict[str, Any] | None,
    confirmed_stable: bool,
) -> tuple[dict[str, Any] | None, bool]:
    """Change summary + passive recognition for one post-action readback.

    One method because the content wait can adopt a later, better readback, and the
    second readback must be summarised and recognised exactly like the first — the
    launch content poll grew a subtle drift bug from duplicating this by hand.

    Post-action analyzes deliberately do not write memory: their frame may still be
    transitional. Recognition against the existing map is safe, and is strong
    destination evidence — evaluated before stale risk so a looping animation cannot
    make a correctly recognised, semantically different destination look unsafe merely
    because its extended quiet-window timed out.
    """
    change: dict[str, Any] | None = None
    if not hierarchy_only:
        with contextlib.suppress(Exception):
            change = self._change_summary(before_state, obs)
    if ready is not None and (confirmed_stable or ready.get("confirmation_timeout")):
        ready["semantic_confirmation"] = self._change_has_semantic_effect(change)
    mem = self._memory
    if mem is not None and self._device is not None:
        with contextlib.suppress(Exception):
            known = mem.observe_screen_passive(
                self._device.serial,
                package=obs.screen.package,
                elements=obs.elements,
                activity=obs.screen.activity,
                screen_height=obs.screen.height,
            )
            if known:
                obs.meta.known_screen = known
    destination_confirmed = self._destination_confirmed(
        obs.meta.known_screen, (before_state or {}).get("known_screen")
    )
    return change, destination_confirmed


def _await_rendered_destination(
    self: Engine,
    initial: AnalyzeResult,
    before_state: dict[str, Any] | None,
    *,
    budget_ms: int,
    poll_ms: int = 120,
) -> AnalyzeResult | None:
    """Hold the call until the unready destination renders, bounded; None on expiry.

    The launch content poll, generalised to actions: instead of handing back a frame the
    classifier just called unready — sending the caller into a blind wait plus a
    re-analyze, or worse, a tap on a control that no longer exists — spend a bounded
    budget re-reading the cheap hierarchy until content that provably was not there
    arrives. Only ever entered when the answer in hand is already wrong, so a settled
    action pays nothing.

    The polls are internal freshness reads (``record_ids=False``): none of them is
    published, so a caller's ids always match the observation it was actually handed.
    The accepted candidate is only a trigger — the caller-facing re-read happens in
    ``_observe`` through the same ``_analyze_post_action`` path as the first readback.
    """
    package = initial.screen.package
    if not package or budget_ms <= 0:
        return None
    before_labels = set((before_state or {}).get("labels") or [])
    before_rids = set((before_state or {}).get("rids") or [])
    started = time.monotonic()
    deadline = started + budget_ms / 1000.0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        self._job_sleep(min(poll_ms / 1000.0, remaining))
        try:
            candidate = self.analyze(
                source="hierarchy",
                with_ocr=False,
                no_cache=True,
                record=False,
                record_ids=False,
                with_image=False,
            )
            # Never adopt a transition owned by SystemUI or another app, and never call
            # a still-loading frame rendered — a spinner over partial content keeps the
            # wait alive until the budget rules.
            if candidate.screen.package != package:
                continue
            if self._observation_is_loading(candidate):
                continue
            if self._content_bare(candidate):
                # A shell's own chrome (a new nav-back control) is not arrival — the
                # additive test below would accept it on the first poll and hand the
                # wait's whole budget to a frame with nothing readable on it.
                continue
            if self._destination_rendered(candidate, before_labels, before_rids):
                return candidate
        except (TargetClosedError, JobCancelledError, read_budget.ReadDeadlineExceeded):
            raise
        except Exception:
            # A transient hierarchy read can recover on the next poll.
            continue


def _readable_label(label: str) -> bool:
    """Whether *label* is readable content, not decoration.

    Measured live: a loading shell's page-indicator dot ("•") was the destination's only
    text, and it counted both as content (not bare) and as additive arrival. Punctuation
    and dingbats are decoration; one alphanumeric character in any script is the bar.
    """
    return any(ch.isalnum() for ch in label)


def _destination_rendered(
    candidate: AnalyzeResult,
    before_labels: set[str],
    before_rids: set[str],
) -> bool:
    """Additive evidence relative to the pre-action snapshot: new text or a new control."""
    for element in app_elements(candidate.elements):
        label = _label((element.text or element.content_desc or "").strip())
        if label and label not in before_labels and _readable_label(label):
            return True
        if element.clickable is True:
            rid = _id_tail(element.resource_id)
            if rid and rid not in before_rids:
                return True
    return False


def _arrival_report(
    *,
    settle: bool,
    hierarchy_only: bool,
    ready: dict[str, Any] | None,
    destination_confirmed: bool,
    semantic_change_confirmed: bool,
    unready: tuple[str, str] | None,
    entry_kind: str | None,
    content_wait_ms: int,
    content_arrived: bool,
    launch_transitional: bool,
) -> dict[str, Any] | None:
    """The machine-readable arrival verdict, or ``None`` for a silently settled action.

    Mirrors :meth:`_stale_observation_risk`'s branch order — the prose caveat and this
    state must never disagree, and that method's docstring owns the reasoning for each
    branch. Emitted only when there is something to say (a non-settled state, or a
    settled one that had to be waited for): like ``screen_moved`` and ``stale_risk``,
    absence is the cheap, healthy answer. Named evidence, never a confidence score.
    """
    if not settle or hierarchy_only:
        return None

    def report(state: str, evidence: list[str]) -> dict[str, Any]:
        out: dict[str, Any] = {"state": state, "evidence": evidence}
        if content_wait_ms:
            out["waited_ms"] = content_wait_ms
        return out

    if launch_transitional:
        return report("unconfirmed", ["shell_only_tree"])
    if ready is None:
        return report("unconfirmed", ["no_settle_wait"])
    if unready is not None:
        evidence = [unready[0]]
        if content_wait_ms:
            evidence.append("content_wait_expired")
        state = "loading" if unready[0] == "loading_indicator" else "unconfirmed"
        return report(state, evidence)
    if ready.get("confirmation_timeout"):
        if destination_confirmed and ready.get("semantic_confirmation") is True:
            pass  # recognition + semantic delta outrank a looping animation
        else:
            return report("transitioning", ["confirmation_timeout"])
    if ready.get("semantic_confirmation") is False:
        return report("unconfirmed", ["visual_only_change"])
    if ready.get("timeout") and not semantic_change_confirmed:
        return report("transitioning", ["settle_timeout"])
    if ready.get("via") in ("scroll-offset", "scroll-edge"):
        return report("settled", [str(ready["via"])])
    if not ready.get("changed"):
        return report("no_change", ["no_confirmed_change"])
    if content_arrived:
        evidence = [entry_kind] if entry_kind else []
        evidence.append("content_arrived")
        return report("settled", evidence)
    return None


def _tap_settle_needs_confirmation(action_kind: str | None, ready: dict[str, Any] | None) -> bool:
    """Whether an early tap settle needs a longer quiet window before analysis.

    The synthetic transition fixtures defeat content heuristics in three different ways: an
    old screen plus one pager node, OCR destination text over the old hierarchy, and a mixed hierarchy with
    both old and new screens. Therefore no single early frame certifies arrival. Confirm every
    tap-like fast hierarchy/pixel settle; slower double-sampled hierarchy settles keep their
    existing path — but only when the tree *grew*.
    """
    if action_kind not in {"tap", "tap-point", "double-tap", "long-press"}:
        return False
    if not ready or ready.get("timeout") or not ready.get("changed"):
        return False
    if ready.get("via") in {"hierarchy-fast", "pixels"}:
        return True
    # Double-sampling earns its exemption only by growth. Two agreeing dumps of a tree
    # that only LOST parts are the recorded transitional shape: uiautomator serving the
    # old window frozen minus one label while the new Activity waits on the network.
    # An absent count is a legacy/monkeypatched settle — keep its old exemption rather
    # than inventing evidence it never measured.
    return ready.get("via") == "hierarchy" and ready.get("tree_added") == 0


def _observe(
    self: Engine,
    result: ActionResult,
    observe: bool,
    with_image: bool | str | None = None,
    *,
    settle: bool = True,
    record_screen: bool = False,
    hierarchy_only: bool = False,
    adopt_action: bool = False,
    defer_until: bool = False,
    scroll_evidence: str | None = None,
    unchanged_hint: str | None = None,
    finalize: bool = True,
) -> ActionResult:
    """Attach the post-action screen so callers skip a separate ``analyze`` round-trip.

    The folded ``analyze`` also re-populates the id cache, so the agent can act on an id
    from ``result.observation`` immediately (e.g. type → tap send) in one fewer call.

    When ``settle`` is True (default for actions), wait until pixels differ from the
    pre-action frame and the non-animated region is idle — otherwise agents get the
    previous screen and burn a second ``wait --for-stable`` + re-analyze.
    """
    budget = read_budget.current()
    if budget is not None:
        # This is the boundary between proving the predicate and optionally reading the
        # result screen. A late predicate must fail; a timely one can remain proved even
        # when its final observation cannot finish inside the remaining budget.
        budget.check()
        budget.result = result
    if defer_until:
        # The CLI/MCP wrapper immediately runs await_predicate(adopt_action=True).
        # Compare its fresh frame against the original screen, without a second
        # settle, prefetch or recording of an intermediate loading screen.
        self._action_observation_baseline = self._pre_action_state
        if self._action_observation_baseline is not None and result.action == "tap":
            self._action_observation_baseline["clicked_id"] = result.id
        self._pre_action_state = None
        self._pre_action_tree_fp = None
        self._pre_action_sig = None
        result.observation_present = False
    elif observe:
        try:
            if result.action == "tap-point" and not self.platform.supports("ui.tree"):
                # There is no hierarchy to settle or analyze. Use the same fresh, visual-only
                # evidence as session start. A failed readback must preserve the dispatch.
                result.observation = self._session_observation(with_image=with_image)
                result.observation_present = True
                result.note = "Tap dispatched. Verify the effect visually before continuing."
                result.capture_evidence = self._capture_evidence()
                return self._finalize_observed_action(result) if finalize else result
            # Read before the settle consumes the pre-action bookkeeping.
            looked_first = self._pre_action_tree_fp is not None
            if adopt_action:
                before_state = self._action_observation_baseline
                self._action_observation_baseline = None
            else:
                before_state = self._pre_action_state
                self._pre_action_state = None
                if before_state is not None:
                    self._action_observation_baseline = before_state
            ready: dict[str, Any] | None = None
            confirmed_stable = False
            # A deliberate pause before anything is read. The poll loop's 45ms quiet
            # window cannot tell a splash that has gone quiet while loading from a screen
            # that is finished, and in the field it returned `shown=0` as a settled
            # result. This is the knob that trade-off is tuned on; see
            # `perf.stable_delay_ms`.
            # Two matching offsets in the verified panel already proved the
            # gesture settled. A second text/pixel wait can see identical rows
            # and incorrectly tell the agent it is looking at the old screen.
            measured = result.ok and scroll_evidence in ("scroll-offset", "scroll-edge")
            pause = budget is None and not measured
            if not settle and self.platform.settles_by_tree():
                pause = False  # The caller proved the destination, and a read here is live.
            spent_delay = self._spend_stable_delay() if pause else 0
            if spent_delay:
                result.stable_delay_ms = spent_delay
            if measured:
                ready = {"via": scroll_evidence, "changed": scroll_evidence == "scroll-offset"}
            elif settle:
                settle_ms, total_ms = 45, 1100
                if self.config.perf.settle_profiles and self._last_action_kind:
                    settle_ms, total_ms = self._settle_profiles.budget(
                        self._last_action_kind,
                        total_max_ms=self.config.perf.settle_total_max_ms,
                    )
                    if self.platform.direct_arrival_wait and self._last_action_kind == "tap":
                        # Previous instant clicks cannot predict a pending save.
                        # Keep the cold settle allowance for the tree probe.
                        # An idle destination still exits on the second sample.
                        total_ms = min(
                            self.config.perf.settle_total_max_ms, max(1100, total_ms)
                        )
                # A control with its own history overrides the per-kind guess. This is the
                # only path that can exceed `settle_total_max_ms`: that ceiling exists to stop
                # a *blind* timer taxing every same-screen tap, and it is the wrong instrument
                # for a control we have actually measured at 18s.
                learned = self._learned_action_budget(total_ms)
                if learned is not None:
                    total_ms = learned
                ready = self._await_post_action_ready(
                    settle_ms=settle_ms, total_timeout_ms=total_ms
                )
                # Only learn from real transitions — same-screen / timeouts poison the EMA
                # and made subsequent taps ~2× slower (450→900ms) in the field.
                if (
                    ready
                    and self.config.perf.settle_profiles
                    and self._last_action_kind
                    and ready.get("changed")
                    and ready.get("via") in {"hierarchy-fast", "hierarchy", "pixels"}
                    and ready.get("ms") is not None
                ):
                    self._settle_profiles.observe(
                        self._last_action_kind,
                        min(float(ready["ms"]), self.config.perf.settle_learn_cap_ms),
                    )
                # Persist the per-site cost regardless of whether the EMA accepted it: the
                # coarse profile refuses timeouts because they poison an app-wide average,
                # but "this control timed out" is precisely what a future run needs told.
                if ready is not None and ready.get("ms") is not None:
                    self._record_action_timing_safe(
                        float(ready["ms"]),
                        outcome=("changed" if ready.get("changed") else "unchanged"),
                    )
            if self._tap_settle_needs_confirmation(self._last_action_kind, ready):
                confirm_t0 = time.monotonic()
                try:
                    # A 350ms quiet window outlives a ripple and a single Compose pager
                    # frame, while the 1.4s ceiling keeps a looping surface bounded.
                    self.wait_stable(
                        interval_ms=80,
                        settle_ms=350,
                        timeout_ms=1400,
                        observe=False,
                    )
                    confirmed_stable = True
                except (TargetClosedError, JobCancelledError, read_budget.ReadDeadlineExceeded):
                    raise
                except Exception:  # noqa: BLE001 — observation remains best-effort
                    if ready is not None:
                        ready["confirmation_timeout"] = True
                if ready is not None:
                    ready["confirmation_ms"] = int((time.monotonic() - confirm_t0) * 1000)

            # Analyze only after the confirmation. Besides being safer, this avoids paying
            # for and returning an OCR-enriched read of a frame we already distrust.
            if hierarchy_only:
                # Explicitly frame-free, not merely defaulted so. This branch is the cheap
                # read for *intermediate* navigation, and it can run once per poll — letting
                # it inherit the session `with_image` default would put a screenshot on the
                # inside of a wait loop, which is exactly the visual work this path exists
                # to skip. An explicit per-call request still reaches the returned
                # observation through the non-hierarchy-only branch.
                obs = self.analyze(
                    source="hierarchy",
                    with_ocr=False,
                    record=record_screen,
                    with_image=False,
                )
            else:
                # Only a complete, double-sampled change can supply the frame.
                # Predicate waits still re-read and verify the returned result independently.
                confirmed = (
                    ready and (
                        (ready.get("via") == "hierarchy" and ready.get("tree_added"))
                        or (ready.get("via") == "tree" and ready.get("changed"))
                    ) and not ready.get("timeout") and self.platform.direct_arrival_wait
                ) or (
                    # The frame that proved the scroll is the result, and nothing was sent since.
                    measured
                    and self.platform.direct_arrival_wait
                    and self.platform.supports("ui.scroll_container")
                )
                capture = (
                    self.platform.confirmed_observation(self.device) if confirmed
                    else contextlib.nullcontext()
                )
                with capture:
                    obs = self._analyze_post_action(with_image, record_screen=record_screen)
            launch_content_wait_ms = 0
            if (
                result.action == "app-launch"
                and obs.screen.package
                and self._launch_observation_is_transitional(obs)
            ):
                obs, launch_content_wait_ms = self._await_meaningful_launch_observation(obs)
            change, destination_confirmed = self._post_action_change(
                obs,
                before_state,
                hierarchy_only=hierarchy_only,
                ready=ready,
                confirmed_stable=confirmed_stable,
            )
            caveat = self._stale_observation_risk(
                settle,
                ready,
                destination_confirmed=destination_confirmed,
                semantic_change_confirmed=self._change_has_semantic_effect(change),
            )
            launch_transitional = bool(
                result.action == "app-launch" and self._launch_observation_is_transitional(obs)
            )
            launch_content_ready = bool(
                result.action == "app-launch" and launch_content_wait_ms and not launch_transitional
            )
            if launch_transitional:
                caveat = (
                    "the app reached the foreground, but launch produced only framework shell "
                    "nodes and no meaningful app content. This observation is transitional, "
                    "not arrival evidence. Use `aua wait-and-analyze --after-change` or wait "
                    "for an exact destination predicate."
                )
            elif launch_content_ready:
                # The initial pixel settle may have called the framework shell unchanged.
                # The bounded package-owned poll subsequently found semantic app content,
                # which is newer and stronger evidence than that early frame.
                caveat = None
            arrival_unready: tuple[str, str] | None = None
            if caveat is None and settle and not hierarchy_only and not launch_transitional:
                # Only where the settle machinery cleared every caveat: an existing caveat
                # (unchanged / timeout / unconfirmed) is already honest, and the repeat-
                # mutation warning on `unchanged` must never be replaced by a softer one.
                # Its own suppress: the surrounding blanket suppress would otherwise let a
                # classifier bug silently discard the whole observation attachment.
                with contextlib.suppress(Exception):
                    arrival_unready = self._unready_destination_risk(
                        change,
                        obs,
                        before_state=before_state,
                        destination_confirmed=destination_confirmed,
                    )
                if arrival_unready:
                    caveat = arrival_unready[1]
            # ---- the arrival extension: hold the call while the wrong answer fixes itself.
            # Entered ONLY when the classifier said the frame is unready — a settled action
            # never reaches this line, which is what keeps the hot path at +0ms. Launch has
            # its own (longer) content poll above; an adopted-baseline observe belongs to an
            # await that manages its own evidence wait. The budget shares the extended
            # confirmation's ceiling: whatever the confirmation already spent comes off it,
            # so the two phases can never stack past max(confirmation_cap, extension).
            content_wait_ms = 0
            content_arrived = False
            entry_kind = arrival_unready[0] if arrival_unready else None
            if arrival_unready and result.action != "app-launch" and not adopt_action:
                from .perf import arrival_extension_for

                arrival_budget = arrival_extension_for(self.config) - int(
                    (ready or {}).get("confirmation_ms") or 0
                )
                if arrival_budget > 0:
                    wait_t0 = time.monotonic()
                    rendered = self._await_rendered_destination(
                        obs, before_state, budget_ms=arrival_budget
                    )
                    if rendered is not None:
                        # One caller-facing re-read through the same path as the first
                        # readback (image, vision gate, published ids), then re-derive the
                        # verdict from scratch — the wait proved nothing by itself.
                        obs = self._analyze_post_action(with_image, record_screen=record_screen)
                        change, destination_confirmed = self._post_action_change(
                            obs,
                            before_state,
                            hierarchy_only=hierarchy_only,
                            ready=ready,
                            confirmed_stable=confirmed_stable,
                        )
                        caveat = self._stale_observation_risk(
                            settle,
                            ready,
                            destination_confirmed=destination_confirmed,
                            semantic_change_confirmed=self._change_has_semantic_effect(change),
                        )
                        arrival_unready = None
                        if caveat is None:
                            with contextlib.suppress(Exception):
                                arrival_unready = self._unready_destination_risk(
                                    change,
                                    obs,
                                    before_state=before_state,
                                    destination_confirmed=destination_confirmed,
                                )
                            if arrival_unready:
                                caveat = arrival_unready[1]
                        content_arrived = caveat is None
                    content_wait_ms = int((time.monotonic() - wait_t0) * 1000)
                    if arrival_unready and content_wait_ms:
                        # The prose must say the wait already happened, or the caller's
                        # obvious next move is the very wait that just expired.
                        caveat = (
                            f"{arrival_unready[1]} AuA already waited {content_wait_ms}ms "
                            "beyond the settle for content; none arrived."
                        )
            # A private poll or OCR pass can already have read the final
            # frame. Count changes from the same origin as the text delta.
            origin = (before_state or {}).get("source_frame")
            if origin is not None and self.config.perf.differential:
                from .perf import element_diff

                diff = element_diff(origin.elements, obs.elements)
                obs.meta.element_diff = diff
                if diff["added"] or diff["removed"] or diff["changed"]:
                    obs.meta.unchanged = False
            result.observation = obs
            if change is not None and measured and scroll_evidence == "scroll-offset":
                change["scroll_moved"] = True
                if not change.get("changed"):
                    change.update(changed=True, detail="Scroll offset changed in the same panel.")
            result.change = change
            if unchanged_hint and not getattr(
                self.device, "read_was_cut", False
            ) and (
                _tap_changed_nothing(before_state, obs, ready, change) if result.action == "tap"
                else proved_unchanged(change) or (
                    # The first command in an app has only its own quick look to compare with.
                    before_state is None and looked_first
                    and ready is not None and ready.get("via") == "hierarchy-same"
                    and _same_words(self)
                )
            ):
                if result.action == "tap":  # elsewhere the detail names what ran
                    result.detail = "no-change"
                result.hint = unchanged_hint
            if caveat:
                obs.meta.stale_risk = caveat
                # Also at the top level of the action result, because a runner reading only the
                # terse form must not have to know the caveat exists to find it. It gets its
                # own field rather than being appended to `detail`: `detail` carries a
                # *semantic value* for several actions — `app launch` puts the launched
                # package/activity there — and appending a marker to it corrupts the thing a
                # caller parses. The caveat text, not a bare flag, so the reason travels too.
                result.stale_risk = caveat
            # The launch readback cannot be stood behind: its ids may be gone before the
            # caller's next command reaches them.
            launch_ids_unstable = bool(
                result.action == "app-launch"
                and not launch_content_ready
                and (
                    launch_transitional
                    or ready is None
                    or ready.get("timeout")
                    or not ready.get("changed")
                    # hierarchy-fast proves departure from the old tree with one sample. It
                    # is enough for an observation, but not for advertising numeric ids that
                    # may disappear before the next command reaches them.
                    or ready.get("via") not in {"pixels", "hierarchy"}
                )
            )
            if ready and ready.get("ms") is not None and ready.get("via") != "unchanged":
                # Surface settle cost so agents/tests can see why a tap took >50 ms — in its own
                # field. This used to be appended to `detail` as a "settle=295ms via=pixels"
                # tag, which corrupts the semantic value `detail` carries for some actions:
                # `app launch` puts the launched package/activity there, so an observed launch
                # answered `detail: "<pkg>/<activity> settle=295ms via=pixels"` and a caller
                # parsing it got the timing glued onto the component name. Structured here, so
                # it can be read as a number rather than scraped out of prose.
                # Named apart from the `settle: bool` parameter this used to shadow. Nothing
                # read the flag again after the rebind, so the behaviour was right, but any
                # later `if settle:` would have tested a dict that is always truthy.
                settle_report: dict[str, Any] = {"ms": ready["ms"]}
                if ready.get("via"):
                    settle_report["via"] = ready["via"]
                if ready.get("masked"):
                    settle_report["anim"] = ready["masked"]
                if ready.get("confirmation_ms") is not None:
                    settle_report["confirmation_ms"] = ready["confirmation_ms"]
                if ready.get("semantic_confirmation") is not None:
                    settle_report["semantic_confirmation"] = ready["semantic_confirmation"]
                if launch_content_wait_ms or content_wait_ms:
                    settle_report["content_ms"] = launch_content_wait_ms or content_wait_ms
                result.settle = settle_report
            elif launch_content_wait_ms or content_wait_ms:
                result.settle = {"content_ms": launch_content_wait_ms or content_wait_ms}
            result.observation_present = True
            # The learned cost belongs on the control it describes, and this is where it
            # reaches the caller: `meta.slow_controls` is not in the `changed` preset a
            # folded observation is trimmed to.
            self._price_elements(obs)
            # Three independent reasons to withhold the derived list, and the third is the
            # honesty one: an unready destination's ids may vanish when content finally
            # lands, so advertising next actions from it invites exactly the wrong tap the
            # caveat exists to prevent. That suppression is best-effort — the list is now
            # off by default anyway, so `stale_risk` and the note carry the verdict.
            result.next_actions = (
                self._next_actions(obs)
                if (
                    self.config.output.next_actions
                    and not launch_ids_unstable
                    and not arrival_unready
                )
                else None
            )
            nav = list(obs.meta.known_routes or []) + list(obs.meta.suggested_gotos or [])
            result.routes = nav or None
            result.known_screen = obs.meta.known_screen
            result.action_diff_summary = self._compact_action_diff(obs.meta.element_diff)
            arrival = self._arrival_report(
                settle=settle,
                hierarchy_only=hierarchy_only,
                ready=ready,
                destination_confirmed=destination_confirmed,
                semantic_change_confirmed=self._change_has_semantic_effect(change),
                unready=arrival_unready,
                entry_kind=entry_kind,
                content_wait_ms=content_wait_ms,
                content_arrived=content_arrived,
                launch_transitional=launch_transitional,
            )
            if arrival:
                result.arrival = arrival
                obs.meta.arrival_state = str(arrival["state"])
            if launch_transitional:
                result.note = (
                    "The app is foreground, but its launch readback contains only framework "
                    "shell nodes, so it is not a settled/reusable destination. Run `aua "
                    "wait-and-analyze --after-change` or wait for an exact destination "
                    "predicate; do not act on ids from this frame."
                )
            elif launch_ids_unstable:
                result.note = (
                    "The app is foreground, but its launch screen has not produced a stable "
                    "readback yet, so its ids may not survive until your next call. Run "
                    "`aua analyze` once before acting on an id."
                )
            elif arrival_unready:
                waited = (
                    f" AuA already held this call {content_wait_ms}ms waiting for it."
                    if content_wait_ms
                    else ""
                )
                result.note = (
                    "The action dispatched, but the destination has not rendered usable "
                    f"content yet (see stale_risk).{waited} Do not act on ids from this "
                    "frame; run `aua wait-and-analyze --after-change` or wait for an exact "
                    "destination predicate."
                )
            elif ready and ready.get("timeout") and self._change_has_semantic_effect(change):
                result.note = (
                    "Fresh hierarchy confirms the action changed the screen. Use this "
                    "observation; if an exact destination is still absent, run one exact "
                    "predicate wait instead of a predicate-less settle wait."
                )
            elif self.platform.direct_arrival_wait and (
                caveat or (arrival and arrival.get("state") in {"no_change", "unconfirmed", "transitioning"})
            ):
                result.note = (
                    "Action dispatched. The destination is unconfirmed. Inspect this frame "
                    "or wait for the expected result. Do not repeat the action blindly."
                )
            else:
                result.note = "No separate analyze needed; state is in observation."
            # The world arriving on its own is not about this action at all, so it is not in
            # the chain above — it is prepended to whatever that chain concluded. In the
            # note as well as in `meta` because a field a caller must remember to check is
            # weaker than a sentence in the place it is already reading, which is the whole
            # reason `stale_risk` says itself twice too. Free when it does not fire.
            moved = self._consume_screen_moved()
            if moved:
                obs.meta.screen_moved = moved
                result.note = f"WARNING: {moved} {result.note}"
            # Say it in the note too, not only in `change`: the screen this observation
            # describes belongs to a different app, so every id in it is a dead end for
            # whatever the caller was doing.
            # What the app said while it was doing this, before the crash branch below:
            # that branch reads the same window for a different, stronger purpose, and
            # reading it twice would pay for two dumps to say one thing.
            left = change.get("app_left_foreground") if isinstance(change, dict) else None
            if not left:
                with contextlib.suppress(Exception):
                    # Order matters. The app that was in front when the action was dispatched
                    # is the one that logged the response to it, so it wins over the screen we
                    # landed on. Adapter-owned policy excludes platform shell surfaces, and the
                    # remembered app under test then carries a cold launch — the window that has
                    # no previous app at all and the most to say.
                    for candidate in (
                        (before_state or {}).get("package"),
                        obs.screen.package,
                    ):
                        self._note_app_under_test(candidate)
                    scope = next(
                        (
                            pkg
                            for pkg in (
                                (before_state or {}).get("package"),
                                obs.screen.package,
                                self._app_under_test,
                            )
                            if self._could_be_app_under_test(pkg)
                        ),
                        None,
                    )
                    if scope:
                        result.app_logs = self._app_logs(str(scope))
            if left:
                result.crash_evidence = self._crash_evidence(str(left["from"]))
                dialog = " A system crash dialog is on screen." if left.get("crash_dialog") else ""
                evidence = result.crash_evidence
                if evidence.get("available") and evidence.get("count"):
                    log_note = "The crash/error log block is attached in `crash_evidence`."
                elif evidence.get("available"):
                    log_note = (
                        "AuA checked the action's diagnostic-log window but found no "
                        "fatal, ANR, or error-priority lines; the checked window is in "
                        "`crash_evidence`."
                    )
                else:
                    log_note = (
                        "AuA could not read this platform's diagnostic logs; the structured "
                        "reason is in `crash_evidence`."
                    )
                result.note = (
                    f"WARNING: {left['from']} left the foreground — {left['to']} is in front "
                    f"now, so this observation is NOT your app.{dialog} {log_note} Then "
                    "relaunch with `aua app restart-and-analyze "
                    f"{left['from']}` instead of navigating this screen. {result.note}"
                )
        except (TargetClosedError, JobCancelledError):
            raise
        except read_budget.ReadDeadlineExceeded:
            if budget is None:
                raise
            # The predicate held on time. Report the missing final read below.
        except Exception as exc:
            # Preserve dispatch, but never let a failed read look like verified
            # arrival. Optional telemetry after a valid frame is best-effort.
            if result.observation is None:
                result.observation_present = False
                result.observation_error = exc.code if isinstance(exc, AuaError) else "read_failed"
                why = f": {exc.message.rstrip('.')}" if isinstance(exc, AuaError) else ""
                result.note = (
                    f"Readback unavailable{why}. The action may have run. "
                    "Verify the current state before repeating it."
                )
                if isinstance(exc, WindowClosedError):
                    result.note = f"{exc.message} Do not repeat the action. {exc.hint or ''}".strip()
    else:
        self._pre_action_sig = None
        if self.config.perf.prefetch:
            self._kick_hierarchy_prefetch()
        result.observation_present = False
    if budget is not None and observe and not result.observation_error:
        if result.observation is None:
            result.observation_present = False
            result.note = (
                "The predicate was evaluated before the deadline; the final observation "
                "was unavailable within the shared wait budget."
            )
        else:
            result.note = (
                (result.note or "")
                + " Bounded wait observation uses accessibility and available warm OCR; cold providers and native log enrichment were omitted."
            )
    if self._frame_history_matters(result):
        hint = self._capture_hint()
        if hint:
            result.capture_hint = hint
    result.capture_evidence = self._capture_evidence()
    if finalize:
        result = self._finalize_observed_action(result)
    return result


def _frame_history_matters(result: ActionResult) -> bool:
    """Is there anything about this response the rolling frame buffer could explain?

    `capture_hint` names the one artefact that shows *what happened in between* — an
    interstitial sliding in, a screen replaced twice — and it was trimmed out of the
    observation because on a settled, successful action it answered a question nobody had
    asked. Three verdicts do ask it: the action failed, the settle never confirmed the
    screen had moved (`stale_risk` / `settled_unmet`), or the screen came back empty. A
    healthy arrival raises none of them and pays nothing.
    """
    observation = result.observation
    return bool(
        not result.ok
        or result.stale_risk
        or result.settled_unmet
        or (observation is not None and not observation.elements)
    )


def _finalize_observed_action(self: Engine, result: ActionResult) -> ActionResult:
    """Attach final timing/emptiness and journal the response the caller will receive."""
    result = self._note_empty_observation(result)
    if result.wall_ms is None:
        result.wall_ms = self._wall_ms()
    self._journal_call_answer(result)
    return result


def _stale_observation_risk(
    settle: bool,
    ready: dict[str, Any] | None,
    *,
    destination_confirmed: bool = False,
    semantic_change_confirmed: bool = False,
) -> str | None:
    """Why this post-action observation may describe the screen as it was *before* the action.

    Observed: a `tap` succeeded and the device advanced, yet the returned observation reported
    an empty `element_diff` with `unchanged=true` — measured against a snapshot taken before
    the screen changed. A screenshot plus a fresh `analyze` showed the app had in fact moved
    on.

    The mechanism is the settle wait giving up early. `_await_post_action_ready` returns
    `via=unchanged` after ~80ms of identical frames, and `via=hierarchy-same` on two matching
    trees; the folded `analyze` then dumps a tree that still matches the previous one, so
    `skip_unchanged_analyze` reuses the *previous* payload and stamps `unchanged=true`. The
    device advances a few milliseconds later. Nothing was wrong with any individual step —
    the claim is just older than it looks.

    This is the dangerous direction. The other ways a tap can look inert risk an agent giving
    up too early; this one risks it **repeating an action that already happened** — a second
    submit, a second message, a second purchase attempt. So the engine cannot report
    `unchanged` as a fact here: it genuinely cannot tell "no effect" from "not yet", and
    saying which one it is would be a guess presented as evidence.

    Deliberately conservative: only a *confirmed* transition (the wait saw the screen change
    and then stop, without timing out) clears the caveat. A real in-screen no-op therefore
    carries it too — correct, because the engine cannot distinguish that case either, and the
    expensive mistake is the other direction.
    """
    if not settle:
        # No wait was performed, so there is nothing to be stale relative to; the caller
        # asked for a raw read.
        return None
    if ready is None:
        return (
            "post-action wait did not run, so `unchanged` / `element_diff` may describe the "
            "pre-action screen. Re-analyze before concluding the action had no effect."
        )
    via = str(ready.get("via") or "?")
    if via == "scroll-edge":
        return None  # Already at the requested edge is an observed postcondition.
    if (
        ready.get("confirmation_timeout")
        and destination_confirmed
        and ready.get("semantic_confirmation") is True
    ):
        # The stability wait answers whether every pixel stopped moving. Recognition plus a
        # semantic before/after delta answers the question agents actually need: whether the
        # action reached a different known destination. Persistent animation must not turn
        # that stronger evidence into a false stale warning.
        return None
    if ready.get("confirmation_timeout"):
        return (
            "post-action read looked transitional and its extended stability confirmation "
            "timed out. The later observation is safer but may still be in flight — wait or "
            "re-analyze; never repeat a mutating action from this readback alone."
        )
    if ready.get("semantic_confirmation") is False:
        return (
            "post-action screen stabilized, but AuA observed no semantic destination beyond "
            "layout/node movement. The action may have a visual-only effect — do not repeat a "
            "mutating action from this readback alone."
        )
    if ready.get("timeout") and semantic_change_confirmed:
        # The visual settle budget expired, but the fresh hierarchy has different text,
        # focus, or Activity. It may still be rendering, yet it demonstrably does not
        # predate the action. Calling that stale made fresh agents start a predicate-less
        # 60s wait even when the requested content was already present.
        return None
    if ready.get("timeout"):
        return (
            f"post-action wait timed out (via={via}) — this observation may be mid-transition "
            "or predate the action. Re-analyze before concluding anything from it."
        )
    if not ready.get("changed"):
        return (
            f"post-action wait saw no confirmed screen change (via={via}), so `unchanged` and "
            "`element_diff` may be measured against a frame that predates the action. NOT "
            "evidence the action had no effect — re-analyze, and never retry a mutating "
            "action on `unchanged` alone."
        )
    return None


def _spend_stable_delay(self: Engine) -> int:
    """Sleep the configured post-action pause for the current action kind.

    Deliberately blunt: a fixed pause the operator can sweep, rather than another
    heuristic. Returns the milliseconds actually spent so a caller can attribute latency
    to this knob instead of guessing at it.
    """
    from .perf import stable_delay_for

    own = self.platform.stable_delays()
    if own is not None and self.config.perf.stable_delay_ms == PerfCfg().stable_delay_ms:
        delay_ms = own.get(self._last_action_kind or "", own.get("default", 0))
    else:
        delay_ms = stable_delay_for(self._last_action_kind, self.config)
    if delay_ms <= 0:
        return 0
    self._job_sleep(delay_ms / 1000.0)
    return delay_ms


def _note_empty_observation(self: Engine, result: ActionResult) -> ActionResult:
    """Say so when the folded observation has nothing in it.

    An action that reports ``ok`` while returning a screen with no visible elements sends
    the caller away to wait for something that may already have arrived — which is how a
    5s launch turned into a 42s wait downstream. Naming it costs one field and lets the
    caller re-read instead of blocking.
    """
    obs = result.observation
    if obs is None:
        return result
    if obs.elements or obs.meta.via == "screenshot-only":
        return result
    result.observation_empty = True
    hint = (
        "the observation is empty — nothing was visible yet. Re-read with `analyze` "
        "rather than waiting for a change: the screen may already have arrived."
    )
    result.note = f"{result.note} {hint}".strip() if result.note else hint
    return result


def _confirmed_tree_change(
    engine: Engine, before: tuple[str, ...], quiet_s: float, deadline: float,
) -> int | None:
    """Count additions, return zero for pixel fallback or None for ongoing progress."""
    from .perf import arrival_extension_for

    runtime = engine.platform.runtime_capability("ui.tree", engine.device)
    compact = bool(engine.config.device.compressed_hierarchy)
    # A perfectly still "Saving" status is not a settled page. Spend the
    # existing settle window on cheap tree reads while progress is visible.
    # Reserve time for the normal fallback and never inherit a long learned
    # timeout from a previous action on the same control.
    busy_ms = min(1000, arrival_extension_for(engine.config))
    busy_deadline = min(deadline - quiet_s - 0.025, time.monotonic() + busy_ms / 1000)
    # A click can start an asynchronous update without a spinner. Idle pixels in
    # the old document aren't confirmation. Wait for a wakeup only on runtimes
    # that provide one. Recheck at least once even if the notification was missed.
    activity_deadline = min(busy_deadline, time.monotonic() + 0.5)
    baseline = (engine._action_observation_baseline or {}).get("source_frame")
    stable_since = time.monotonic()
    previous_tree = None
    wakeups = 0
    interval = 0.035
    while True:
        first = engine.platform.dump_tree(runtime, compact=compact)
        tree = engine.platform.normalize_tree(
            first, runtime.window_size(), geometry=runtime.display_geometry()
        )
        nodes = tree.elements
        if first != previous_tree:
            previous_tree, stable_since = first, time.monotonic()
        if not _has_loading_indicator(nodes):
            after = _hierarchy_fingerprint(nodes)
            added = len(set(after) - set(before))
            # A modal drops the background controls. New labels, a focused control
            # and two identical full reads are stronger evidence than the row count.
            if added and (len(after) >= len(before) or _focused_dialog(nodes)):
                break
            # A destination can legitimately be smaller than its menu. Require
            # actual content plus a usable control, and either a new surface
            # within the same app or sustained stability through the grace window.
            if added >= 2 and any(
                el.clickable and el.enabled and not el.pointer_blocked and not el.clipped
                and (el.text or el.content_desc) for el in nodes
            ) and (
                (baseline and tree.app_id and tree.app_id == baseline.screen.app_id
                 and tree.surface_id and baseline.screen.surface_id
                 and tree.surface_id != baseline.screen.surface_id)
                or time.monotonic() - stable_since >= 0.45
            ):
                break
            remaining_ms = int((activity_deadline - time.monotonic()) * 1000)
            if remaining_ms < 20 or wakeups >= 8 or not engine.platform.wait_for_tree_activity(
                runtime, timeout_ms=min(250, remaining_ms),
            ):
                return 0
            wakeups += 1
            continue
        remaining = busy_deadline - time.monotonic()
        if remaining <= 0:
            return None if busy_ms and _hierarchy_fingerprint(nodes) != before else 0
        engine._job_sleep(min(remaining, interval))
        interval = min(0.1, interval * 1.5)
    if time.monotonic() + quiet_s >= deadline:
        return 0
    engine._job_sleep(quiet_s)
    # Compare the entire tree, including bounds, not only the label sample.
    second = engine.platform.dump_tree(runtime, compact=compact)
    return added if first == second and time.monotonic() < deadline else 0


def _first_look(self: Engine) -> tuple[str, ...] | None:
    """What the screen says before an action nobody looked first for, where a look is cheap.

    Without it the first action of a session has nothing to compare with and is reported as
    "no confirmed change", although it worked.
    """
    self._first_words = None
    if not self.platform.settles_by_tree():
        return None
    nodes = _look(self)
    if not nodes:
        return None
    self._first_words = _hierarchy_fingerprint(nodes, whole=True)
    return _hierarchy_fingerprint(nodes) or None


def _look(self: Engine) -> list[Element] | None:
    with contextlib.suppress(DeviceError):
        runtime = self.platform.runtime_capability("ui.tree", self.device)
        size = self.platform.begin_observation(runtime)
        raw = self.platform.dump_tree(
            runtime, compact=bool(self.config.device.compressed_hierarchy)
        )
        nodes = self.platform.normalize_tree(raw, size, geometry=runtime.display_geometry())
        return list(nodes.elements)
    return None


def _same_words(self: Engine) -> bool:
    """Whether every word is still the one the first look saw. The quick compare reads only a part."""
    before = self._first_words
    now = _look(self) if before else None
    return now is not None and _hierarchy_fingerprint(now, whole=True) == before


def _await_tree_settled(
    self: Engine, before: tuple[str, ...] | None, quiet_s: float, total_s: float,
) -> dict[str, Any]:
    """Settle on the hierarchy alone, where one read costs milliseconds and a picture does not."""
    runtime = self.platform.runtime_capability("ui.tree", self.device)
    compact = bool(self.config.device.compressed_hierarchy)
    started = same_since = time.monotonic()
    first: str | None = None
    previous: str | None = None

    def ready(changed: bool, via: str, *, added: int = 0, timeout: bool = False) -> dict[str, Any]:
        return {
            "changed": changed, "masked": 0, "ms": int((time.monotonic() - started) * 1000),
            "timeout": timeout, "via": via, "tree_added": added,
        }

    while True:
        width, height = self.platform.begin_observation(runtime)
        raw = self.platform.dump_tree(runtime, compact=compact)
        nodes = self.platform.normalize_tree(
            raw, (width, height), geometry=runtime.display_geometry(),
        ).elements
        now = time.monotonic()
        labels = _hierarchy_fingerprint(nodes)
        first = raw if first is None else first
        changed = raw != first or (before is not None and labels != before)
        if raw != previous:
            previous, same_since = raw, now
        added = len(set(labels) - set(before or ()))
        # A tree that only lost parts is often an old window on its way out. Watch it longer.
        quiet = max(quiet_s, 0.06) if added or before is None else max(quiet_s, 0.25)
        if now - same_since >= quiet and not _has_loading_indicator(nodes):
            if changed or before is None:
                return ready(changed, "tree", added=added)
            if now - started >= 0.25:
                return ready(False, "hierarchy-same")
        if now - started >= total_s:
            return ready(changed, "tree", added=added, timeout=True)
        self._job_sleep(0.03)


def _await_post_action_ready(
    self: Engine,
    *,
    change_timeout_ms: int = 500,
    settle_ms: int = 45,
    total_timeout_ms: int = 1100,
    poll_ms: int = 28,
) -> dict[str, Any]:
    """Wait for post-action content change, then pixel-idle (animation-aware).

    Runs pixel settle and hierarchy double-sample in one loop so a Compose
    transition that updates the tree early can return before pixels fully idle.
    """
    from . import imaging

    device = self.device
    pre = self._pre_action_sig
    pre_tree = self._pre_action_tree_fp
    self._pre_action_sig = None
    self._pre_action_tree_fp = None
    tree_device = (
        self.platform.runtime_capability("ui.tree", device) if pre_tree is not None else device
    )
    if self.platform.settles_by_tree():
        return _await_tree_settled(self, pre_tree, settle_ms / 1000, total_timeout_ms / 1000)
    try:
        screenshots = self.platform.adapter_capability("ui.screenshot")
    except AuaError:
        # Pixel settling is an internal optimization. A hierarchy-only adapter may still
        # perform and observe the action; unsupported screenshots must not trigger an Android
        # fallback or turn that otherwise valid action into a false device failure.
        return {
            "changed": pre is None,
            "masked": 0,
            "ms": 0,
            "timeout": False,
            "via": "screenshot-unsupported",
        }
    t0 = time.monotonic()
    deadline = t0 + total_timeout_ms / 1000.0
    change_deadline = t0 + change_timeout_ms / 1000.0
    if (
        pre_tree and self.platform.direct_arrival_wait and self._last_action_kind == "tap"
        and total_timeout_ms > max(settle_ms, 60)
    ):
        try:
            added = _confirmed_tree_change(self, pre_tree, max(settle_ms, 60) / 1000, deadline)
        except (TargetClosedError, JobCancelledError, read_budget.ReadDeadlineExceeded):
            raise
        except Exception:
            added = 0  # A transient or unavailable tree still gets the regular pixel path.
        if added is None:
            # A changed tree explicitly says it is still busy. Let the
            # content wait handle it. Idle pixels cannot confirm completion.
            return {
                "changed": True, "masked": 0, "ms": int((time.monotonic() - t0) * 1000),
                "timeout": True, "via": "progress",
            }
        if added:
            return {
                "changed": True, "masked": 0, "ms": int((time.monotonic() - t0) * 1000),
                "timeout": False, "tree_added": added, "via": "hierarchy",
            }
    changed = pre is None
    gs = imaging.GridSettle(streak=imaging.ANIMATION_STREAK)
    stable_since: float | None = None
    last_tree: tuple[str, ...] | None = None
    next_hier_at = t0 + 0.04
    hier_checks = 0
    identical_polls = 0
    same_tree_hits = 0

    while time.monotonic() < deadline:
        try:
            # Fresh frames only — reusing a capture-buffer JPEG (~2 fps) falsely
            # reports idle / change and stretches same-screen taps.
            img = screenshots.capture_screenshot(device)
        except (TargetClosedError, JobCancelledError, read_budget.ReadDeadlineExceeded):
            raise
        except Exception:
            break
        now = time.monotonic()
        sig = imaging.frame_signature(img)
        if not changed and pre is not None:
            if imaging.frames_differ(pre, sig):
                changed = True
                identical_polls = 0
            else:
                identical_polls += 1
                # No pixel movement and no tree rewrite → action was a visual no-op
                # (or FakeDevice). Don't burn the full change_timeout.
                if identical_polls >= 3 and now - t0 >= 0.08:
                    return {
                        "changed": False,
                        "masked": 0,
                        "ms": int((now - t0) * 1000),
                        "timeout": False,
                        "via": "unchanged",
                    }
        if not changed and now > change_deadline:
            changed = True  # give up waiting for a pixel delta; settle what we have

        visually_idle = gs.feed(img)
        if visually_idle and changed:
            if stable_since is None:
                stable_since = now
            if (now - stable_since) * 1000.0 >= settle_ms:
                return {
                    "changed": changed,
                    "masked": len(gs.masked_cells),
                    "ms": int((now - t0) * 1000),
                    "timeout": False,
                    "via": "pixels",
                }
        else:
            stable_since = None

        if pre_tree is not None and hier_checks < 8 and now >= next_hier_at:
            hier_checks += 1
            next_hier_at = now + 0.06
            with contextlib.suppress(Exception):
                dump_started = time.monotonic()
                xml = self.platform.dump_tree(
                    tree_device,
                    compact=bool(self.config.device.compressed_hierarchy),
                )
                dump_ms = (time.monotonic() - dump_started) * 1000.0
                w, h = tree_device.window_size()
                els = self.platform.normalize_tree(
                    xml,
                    (w, h),
                    geometry=tree_device.display_geometry(),
                ).elements
                cur = _hierarchy_fingerprint(els)
                if not cur:
                    pass
                elif cur == pre_tree:
                    # Same accessibility tree as pre-action — in-screen tap / ripple /
                    # selected-state. Element IDs are still valid; don't wait for pixels
                    # (GridSettle stays busy on animations and was the 2× regression).
                    same_tree_hits += 1
                    if same_tree_hits >= 2 or (same_tree_hits >= 1 and now - t0 >= 0.12):
                        return {
                            "changed": False,
                            "masked": len(gs.masked_cells),
                            "ms": int((time.monotonic() - t0) * 1000),
                            "timeout": False,
                            "via": "hierarchy-same",
                        }
                else:
                    same_tree_hits = 0
                    changed = True
                    s_cur, s_pre = set(cur), set(pre_tree)
                    delta = len(s_cur ^ s_pre)
                    union = max(1, len(s_cur | s_pre))
                    # A big delta is measured against the PRE-action tree, so it only says we
                    # LEFT the old screen — a header-only frame differs from where we came
                    # from maximally, and accepting it on sight handed the caller an
                    # observation with the list body missing (measured on a fast device: one
                    # run in four read zero rows off a screen that has five).
                    #
                    # "Arrived" is distinguished from "still painting" by the tree having
                    # stopped GROWING, which takes two samples to see. Whether that second
                    # sample is affordable depends entirely on the device: a hierarchy dump
                    # measured ~150ms headless but ~600-1200ms windowed, and on the slow one
                    # the render has always finished before the first dump even returns. So
                    # spend a confirming dump only when the remaining budget can absorb one —
                    # otherwise take what we have. Requiring it unconditionally turned 662ms
                    # actions into 1276ms ones with 9 of 12 hitting the deadline, which buys
                    # nothing on a device whose dumps are already slower than its rendering.
                    # A tree that is a small fraction of the one we left is the shape of a
                    # half-drawn screen — a header whose body has not been attached yet.
                    # That, not "differs from before", is what has to hold us.
                    #
                    # Only devices with FAST dumps can land in that state: a dump measured
                    # ~150ms headless but 600-1200ms windowed, and on the slow one the render
                    # has always finished before the first dump even returns (measured: rows
                    # present in the first sample every time, 807-1205ms after the tap). So
                    # the confirming sample is worth its cost exactly when dumps are cheap;
                    # spending it anywhere else buys nothing and cost +614ms per action.
                    thin = len(pre_tree) >= 6 and len(cur) * 2 < len(pre_tree)
                    settled = visually_idle or not thin or dump_ms > _FAST_DUMP_MS
                    # How much the tree GAINED relative to the pre-action fingerprint.
                    # Growth is what distinguishes "rendered something" from "left the old
                    # screen": a shrink-only double-sample is the recorded transitional
                    # shape and costs its confirmation exemption downstream.
                    tree_added = len(s_cur - s_pre)
                    if settled and delta >= max(4, union // 3):
                        return {
                            "changed": True,
                            "masked": len(gs.masked_cells),
                            "ms": int((time.monotonic() - t0) * 1000),
                            "timeout": False,
                            "tree_added": tree_added,
                            "via": "hierarchy-fast",
                        }
                    if settled and cur == last_tree:
                        return {
                            "changed": True,
                            "masked": len(gs.masked_cells),
                            "ms": int((time.monotonic() - t0) * 1000),
                            "timeout": False,
                            "tree_added": tree_added,
                            "via": "hierarchy",
                        }
                    last_tree = cur
        time.sleep(poll_ms / 1000.0)

    return {
        "changed": changed,
        "masked": len(gs.masked_cells),
        "ms": int((time.monotonic() - t0) * 1000),
        "timeout": True,
        "via": "timeout",
    }


def _observation_is_loading(self: Engine, observation: AnalyzeResult | None) -> bool:
    """Conservative signal that a wrong-screen verdict would be premature."""
    if observation is None:
        return False
    if self._mapped_screen_state(observation) == "loading":
        return True
    return _has_loading_indicator(observation.elements)


def _has_loading_indicator(elements: Iterable[Element]) -> bool:
    for element in elements:
        kind = (element.type or "").casefold()
        if element.busy or kind.endswith("progressbar"):
            return True
        # A description AUA guessed from an unlabelled icon's pixels is not the app saying it is
        # loading. Live (2026-12-11) the dimmed thumbs-up behind an open drawer was named "loading
        # indicator", and the drawer the run had reached was recorded as still loading.
        description = element.content_desc if element.named_by is None else None
        label = " ".join(value for value in (element.text, description) if value).strip()
        if re.search(r"\b(?:loading|please wait)\b", label, re.IGNORECASE):
            return True
        # A save status often replaces text without moving a single pixel
        # of layout. Only a standalone progress label counts. "Saving failed"
        # and a heading such as "Saving preferences" are not progress signals.
        if (not element.clickable or not element.enabled) and re.fullmatch(
            r"(?:saving|submitting|sending|uploading|processing|syncing)(?:\s*\d+%)?[.\s…]*",
            label, re.IGNORECASE,
        ):
            return True
    return False


def _app_left_foreground(
    self: Engine,
    context_before: AppContext | str | None,
    context_after: AppContext | str | None,
    obs: AnalyzeResult,
) -> dict[str, Any] | None:
    """Serialize adapter-owned evidence that the tested app left the foreground."""

    evidence = self.platform.app_exit_evidence(
        context_before,
        context_after,
        obs.elements,
    )
    return evidence.as_dict() if evidence is not None else None


def _crash_evidence(self: Engine, app_id: str) -> dict[str, Any]:
    """Read and reduce the diagnostic window already opened before the failed action."""
    source = "device.logs"
    if read_budget.current() is not None:
        return {
            "available": False,
            "source": source,
            "code": "wait_budget",
            "detail": "Diagnostic enrichment is outside the bounded UI-read contract.",
        }
    if not self.platform.supports(source):
        return {
            "available": False,
            "source": source,
            "app_id": app_id,
            "code": "platform_capability_unsupported",
            "detail": (f"platform {self.platform.name!r} does not support capability {source!r}"),
        }

    base: dict[str, Any] = {
        "available": True,
        "source": source,
        "app_id": app_id,
    }
    try:
        diagnostics = self.platform.adapter_capability(source)
        window = diagnostics.diagnostic_window(
            self.device,
            lines=_CRASH_LOG_SCAN_LINES,
            since=None,
            app_id=app_id,
        )
    except AuaError as exc:
        return {
            **base,
            "available": False,
            "code": exc.code,
            "detail": exc.message,
        }
    except Exception as exc:  # noqa: BLE001 — diagnostic evidence must not hide the action
        return {
            **base,
            "available": False,
            "code": "diagnostic_logs_failed",
            "detail": str(exc),
        }
    evidence = window.crash_evidence.as_dict()
    return {
        **base,
        "since": window.since,
        "since_unix_ms": window.since_unix_ms,
        "clock": window.clock,
        **evidence,
    }


def _app_logs(self: Engine, app_id: str) -> dict[str, Any] | None:
    """What *app_id* logged inside this action's own window, or None when it said nothing.

    Reuses the ``last-action`` mark ``_acting`` already stamps before the device is touched,
    so this costs one scoped dump and no extra bookkeeping. Returns None rather than an
    "empty" structure for a quiet window: a field that appears on every action to say
    nothing is a tax on every step of every flow, and measured on a real app most actions
    are quiet — an idle window logged 0 lines and an ordinary tap 0 after filtering.
    """
    if self.platform.supports("browser.diagnostics"):
        # Browser observations already contain console and network events in one bounded block.
        return None
    if read_budget.current() is not None or not self.config.logs.enabled or not app_id:
        return None
    # Per-app first: what this app was told to keep or drop outranks the host-wide default,
    # and it is re-read per action on purpose — a preference another process just wrote (the
    # CLI, or an agent through MCP) has to take effect on the very next observation.
    cfg = self._effective_app_logs(app_id)
    if not cfg.enabled:
        return None
    if not self.platform.supports("device.logs"):
        # Silent, deliberately. An unsupported optional extra is not the caller's problem
        # on every single action; `aua logcat` reports it properly when asked directly.
        return None
    device = self.device
    try:
        diagnostics = self.platform.adapter_capability("device.logs")
        window = diagnostics.diagnostic_window(
            device,
            lines=cfg.scan_lines,
            since="last-action",
            app_id=app_id,
        )
    except KeyError:
        # No window means no action bracketed this observation — a bare `analyze` must not
        # re-report the previous action's lines as if they were new.
        return None
    except AuaError as exc:
        logger.debug("app log window unavailable: %s", exc.message)
        return None
    since_ms = window.since_unix_ms
    if since_ms is not None and since_ms == self._app_logs_reported_ms:
        # A wait does not stamp a new mark, so its observation would otherwise re-report the
        # previous action's lines — reading as though the app had just said all of it again.
        return None
    self._app_logs_reported_ms = since_ms
    digest = window.digest(
        levels=cfg.levels,
        # Held apart from the built-in list on purpose: what a caller said about THIS app
        # outranks an allow-list, while the generic guess about apps in general does not.
        drop_source_prefixes=cfg.ignore_tags,
        keep_source_prefixes=cfg.keep_tags,
        only_source_prefixes=cfg.only_tags,
        limit=cfg.limit,
        per_source=cfg.per_tag,
    )
    if not digest["count"]:
        return None
    return {
        "app_id": app_id,
        "since": window.since,
        "since_unix_ms": since_ms,
        **digest,
    }


def _picture_was_read(self: Engine, frame: AnalyzeResult) -> bool:
    readers = set(self.config.ocr.chain)
    return any(e.source is Source.ocr for e in frame.elements) or bool(
        frame.meta is not None and readers.intersection(frame.meta.providers_used)
    )


def _change_summary(
    self: Engine, before: dict[str, Any] | None, obs: AnalyzeResult
) -> dict[str, Any]:
    """Structured before/after deltas, with "nothing changed" stated rather than implied.

    ``changed`` is an explicit boolean so a caller can branch on it without re-deriving the
    answer from four other fields — and so "nothing changed" is machine-checkable, which is
    the half that was missing. An unknown baseline is reported as ``None``, never as False:
    "I could not compare" and "they are the same" are different claims.
    """
    # Not shortened. These become `change.text_added` / `text_removed`, which is the field a
    # caller reads to decide whether the action did what it was for — so a cut here lands in
    # the verdict itself. Saving a few dozen characters there is a false economy: the reader
    # cannot tell a clipped line from a complete one, and the way out is another `analyze`,
    # which costs a round trip and kilobytes to recover the tens of bytes that were withheld.
    after_labels = [
        (e.text or e.content_desc or "").strip()
        for e in obs.elements
        if (e.text or e.content_desc or "").strip()
    ]
    after_focus = next((e.id for e in obs.elements if e.focused), None)
    # Preserve neutral values throughout orchestration; the Android-shaped strings below exist
    # only because ``change.activity_*`` predates the platform boundary. A hand-built legacy
    # baseline can still carry just ``activity`` and is passed through only for compatibility.
    context_before: AppContext | str | None = (before or {}).get("app_context")
    if context_before is None:
        context_before = self._last_app_context or (before or {}).get("activity")
    context_after = self._read_app_context()
    if context_after is not None:
        self._last_app_context = context_after
    activity_before = (
        context_before if isinstance(context_before, str) else self._activity_string(context_before)
    )
    activity_after = self._activity_string(context_after)

    out: dict[str, Any] = {
        "activity_before": activity_before,
        "activity_after": activity_after,
        "activity_changed": (
            None
            if activity_before is None or activity_after is None
            else activity_before != activity_after
        ),
        "node_count_after": len(obs.elements),
    }
    left = self._app_left_foreground(context_before, context_after, obs)
    if left is not None:
        out["app_left_foreground"] = left
    if before is None:
        # No baseline: say so instead of implying stability from silence.
        out.update(
            {
                "changed": None if out["activity_changed"] is None else out["activity_changed"],
                "node_count_before": None,
                "node_count_delta": None,
                "focus_moved": None,
                "text_added": [],
                "text_removed": [],
                "detail": "no pre-action snapshot — deltas unavailable",
            }
        )
        return out

    old_labels = dict.fromkeys(before["labels"])
    # The labels before are kept on one line each, so compare that and report the text itself.
    new_labels = {_label(t): t for t in after_labels}
    added = [text for line, text in new_labels.items() if line not in old_labels]
    removed = [t for t in old_labels if t not in new_labels]
    count_before, count_after = before["count"], len(obs.elements)
    focus_moved = before["focused"] != after_focus
    picture_only = False
    if before.get("picture_read") is not None and before["picture_read"] != self._picture_was_read(obs):
        # Only one of the two frames has words from the picture. They are neither new nor gone.
        app = [e for e in obs.elements if e.source is not Source.ocr]
        now = dict.fromkeys(_label(label) for e in app if (label := (e.text or e.content_desc or "").strip()))
        # On a wholly other screen the picture's words are new, and they help to read it.
        named = dict.fromkeys(before["named"])
        if now.keys() & named.keys() and now.keys() != named.keys():
            # The same screen with something new on it. Its drawn words were there before, or not:
            # only what the app names is sure.
            added = [text for text in added if _label(text) in now]
            removed = [text for text in removed if text in named]
            count_before, count_after = before["named_count"], len(app)
        elif now.keys() == named.keys():
            picture_only = bool(added or removed)
            added, removed = [], []
            count_before, count_after = before["named_count"], len(app)
            focus_moved = before["focused_key"] != next((e.published_id for e in app if e.focused), None)
    origin = before.get("source_frame")
    if origin is not None and not out["activity_changed"]:
        from .perf import selection_changes

        # A reading-order index may now name a different item. Compare only
        # durable identities with observable selection state on both frames.
        prior = {
            e.published_id: e for e in origin.elements
            if (e.checkable or e.selected is not None) and e.id_reusable is not False
            and e.published_id.startswith("el:")
        }
        if prior:
            changes = []
            for e in obs.elements:
                old = prior.get(e.published_id)
                if old is None or e.id_reusable is False:
                    continue
                if values := selection_changes(old, e):
                    changes.append({"id": e.published_id, **values})
                    if len(changes) == _CHANGE_TEXT_CAP:
                        break
            if changes:
                out["state_changed"] = changes
    title = obs.meta.window_title if obs.meta is not None else None
    if title and before.get("window_title") and title != before["window_title"]:
        out["window_title"] = title
    out.update(
        {
            "node_count_before": count_before,
            "node_count_delta": count_after - count_before,
            "focus_moved": focus_moved,
            "text_added": added[:_CHANGE_TEXT_CAP],
            "text_removed": removed[:_CHANGE_TEXT_CAP],
        }
    )
    out["changed"] = bool(
        out["activity_changed"] or added or removed or out["node_count_delta"] or focus_moved
        or out.get("state_changed") or out.get("window_title")
    )
    if not out["changed"] and picture_only:
        out["changed"] = None
        out["detail"] = (
            "the app names nothing new, and words that only the picture shows could not be compared: "
            "the picture was read on one side of the action only"
        )
    elif not out["changed"]:
        out["detail"] = (
            "nothing changed: same activity, same node count, no text added or removed, "
            "focus unmoved"
        )
    return out
