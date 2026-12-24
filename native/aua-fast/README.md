# aua-fast

C thin client for the warm `aua` daemon. Skips Python/typer startup when the daemon
is already listening on its unix socket.

```bash
cd native/aua-fast && make && make install   # → ~/.local/bin/aua-fast
aua daemon start --quiet
aua-fast analyze          # ~ms instead of hundreds of ms cold Python
aua-fast click "$element_id" --until 'text:Saved,!text:Saving'
aua-fast select-option "$choice_id" --label Second --until 'text:Updated'
aua-fast scroll page-down --from "$panel_id" --until 'text:Next section'
aua-fast has "Sign in"    # exit 0/1
aua-fast open textedit            # Mac: an app, path or web address
aua-fast menu "File > New"        # Mac: a menu command
aua-fast window "Budget"          # Mac: a window by title
```

If the daemon is down, `aua-fast` **exec's** `aua` on PATH (full CLI, all flags).

Socket path: `$AUA_DAEMON_SOCKET` or `~/.cache/android-ui-analyser/daemon.sock`.

The native commands are `ping`, `analyze`, `devices`, `has`, `tap` / `click`, `key`, `input`,
`select-option`, `scroll`, `swipe`, `wait`, `open`, `menu` and `window`. Use a returned element id or ordinal. Add `--until` to
tap, click, input, key, select-option or scroll to validate and verify the action in one daemon request.
The optional `--until-timeout` and `--until-poll` values use milliseconds.
The daemon rejects malformed predicates before performing the gesture. Check
`observation_contract.readiness` for `ready` before assuming the result arrived.

For web sessions set `AUA_DAEMON_SOCKET` to a dedicated path inside a private directory
before `aua --platform web session start`. Keep that setting for the whole session.
Use a different directory per worker. Set `AUA_PLATFORM=web` and `AUA_CONFIG` to the
same settings as the parent CLI when using fallback. Keep the socket and its
configuration together throughout the session. `AUA_FAST_COMPACT=1` requests smaller
replies. For an attached session use `AUA_FAST_REQUIRE_DAEMON=1` to refuse unsupported
syntax or an unavailable socket without starting the full CLI. After a connection
has been made, an interrupted request always returns an uncertain outcome. Inspect
the effect before deciding what to do next. Never replay a submit automatically.
