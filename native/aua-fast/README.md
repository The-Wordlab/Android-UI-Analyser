# aua-fast

C thin client for the warm `aua` daemon. Skips Python/typer startup when the daemon
is already listening on its unix socket.

```bash
cd native/aua-fast && make && make install   # → ~/.local/bin/aua-fast
aua daemon start --quiet
aua-fast analyze          # ~ms instead of hundreds of ms cold Python
aua-fast tap "$element_id"  # stable el: id from the previous result
aua-fast has "Sign in"    # exit 0/1
```

If the daemon is down, `aua-fast` **exec's** `aua` on PATH (full CLI, all flags).

Socket path: `$AUA_DAEMON_SOCKET` or `~/.cache/android-ui-analyser/daemon.sock`.

Supported hot commands: `ping`, `analyze`, `devices`, `has`, `tap`, `key`, `input`,
`swipe`, `wait`. Everything else falls through to Python `aua`.

For web sessions set `AUA_DAEMON_SOCKET` to a dedicated path inside a private directory
before `aua --platform web session start`. Keep that setting for the whole session.
Use a different directory per worker. `AUA_FAST_COMPACT=1` asks a compatible daemon for
compact `analyze`, `tap` and `input` results. A daemon with no compact support still
returns its normal reply. Include `--until` on analyzed commands for a verified
destination through the full CLI, using the same web configuration and owner.
After connecting, an interrupted request returns an uncertain outcome. Read the
current screen before deciding whether to repeat it.
