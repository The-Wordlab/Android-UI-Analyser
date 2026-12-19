# Short navigation in one call

Start or reuse an owned session. Use a saved flow for a path you already trust.
Use `session_walk` to answer a short question about the current screen.
It costs one caller request and records each input in order. The CLI and all MCP
profiles use the same engine.

## Which page has the information?

Only compare destinations you have permission to visit and know are reversible.
For example, you know both buttons open sections, but do not know which section
contains the item. Send these arguments to `session_walk`.

```json
{"steps":["News","Books"],"compare":true,"with_image":true,"with_video":true}
```

```sh
aua --platform web session walk --compare --images --video News Books
```

AuA checks both controls before the first tap. It opens News, checks the new
screen, returns, verifies the starting view, then repeats for Books. That is
four inputs total. The overview shows the destinations side by side and the
return screens below. Read `comparison` first for up to eight labels unique
to each destination. Empty lists mean no differing labels were found. Other
details such as images or state can still differ. Steps 1 and 3 are the
destinations. Steps 2 and 4 must say `restored` for `status: compared`.

In browsers, Back needs evidence of an adjacent history entry in the same tab
and origin. Escape can dismiss a new modal without a history change. New tabs,
replaced history entries, a changed start screen or an unproven return stop
the comparison. On native apps the adapter handles Back and AuA checks the
app, surface and visible controls on return. Avoid pages with unsaved edits.

**Back cannot undo a write.** Never use comparison to find out whether a
button charges, saves, sends, deletes, grants access or has any other unknown
effect. Labels and markup cannot prove what a handler actually does. Use
disposable test data even when the controls appear safe.

## Open a menu and choose a filter

```json
{
  "steps": ["Catalog", "Filter", {"target":"Featured","until":"text:Filtered"}],
  "with_image": true
}
```

```sh
aua --platform web session walk --images Catalog Filter '{"target":"Featured","until":"text:Filtered"}'
```

A run stays on its last screen. Give one to four unique, exact targets in order.
Each may be a visible label, a current `el:` handle or a `rid:` identifier.
Use an object to specify an arrival check. A new `text:`, `desc:` or `rid:`
match verifies arrival. When the following label or resource ID is absent on
the current screen, AuA can use it as an implicit check. Always specify the
last check if the outcome matters. An observed change alone gives `observed`.
A satisfied final check gives `verified` and `observation_contract.readiness=ready`.

For a native HTML select, give the option label explicitly on a supported adapter.
Only use this for an approved temporary selection with no autosave.

```json
{"steps":["Directory",{"target":"rid:region","option":"North","until":"text:North"}]}
```

## Let the local selector choose one tap

Exact targets need no model. If the [local policy](LOCAL_POLICY_SETUP.md) is
enabled, authenticated and in advisory mode, an explicit `intent` step can
ask it to choose among guarded candidates during a verification phase.

```json
{"steps":[{"intent":"Open Catalog","until":"text:Filter"},"Filter",{"target":"Featured","until":"text:Filtered"}]}
```

Every intent requires an explicit arrival check. The selector can return only
a candidate ID. AuA checks the screen again before dispatch. It never uses an
intent for comparison or option selection. No installed agent subscription is
invoked by this feature. A selection that takes over 1.5 seconds loses its turn.
AuA admits no further inputs after eight seconds. Observing an in-flight action
and packaging evidence may take longer.

## Read the result

- `steps` gives the action, target, status, elapsed offsets in milliseconds,
  appeared and disappeared labels, a short list of controls and any expected
  result. `browser_issues` highlights captured errors when available.
- Use only the final `observation` for the next input. Check `observation_contract`
  for freshness and reusable IDs. A missing observation after uncertain input
  means the previous handles are stale.
- `with_image` requests per-step PNGs under `meta.raw_image` and a numbered
  `overview`. MCP includes the overview inline. Check `image_unavailable` if
  a step has no picture. Treat all visual evidence as private.
- `recording` describes the existing capture window when available. With
  `with_video`, AuA can encode the recorded samples to a local MP4 using
  FFmpeg. Check `video_status`, `video_path` and, on supported remote workspaces,
  `video_url`. An inactive recorder, sparse samples or a missing encoder can
  leave no clip. This request never starts a recorder or changes browser settings.
- A stopped job reports `stopped_at`, `reason`, `retry_safe: false` and the
  partial trace. The CLI exits nonzero and MCP signals a tool error. Inspect
  that result before deciding what to do. AuA never repeats an uncertain input
  or blindly backs out of an unexpected page.
