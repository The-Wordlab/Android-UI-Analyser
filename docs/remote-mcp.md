# Remote MCP: one AUA machine for a whole team

`aua mcp --http` serves AUA's MCP tools over HTTP, so agents on other machines use this
machine's emulators, simulators and browsers. Run it on a machine with plenty of memory and
everyone's agents get devices without installing an SDK or running an emulator themselves.

- **Each MCP session runs its own `aua mcp` process.** A remote agent gets exactly what a local
  agent gets: its own session state, its own lease, and the same cleanup when it leaves. A
  session nobody has used for an hour (`--idle-timeout`) ends, and its emulators are stopped.
- **One address serves every platform.** Sessions run on the server's platform (`aua --platform
  web mcp --http`, Android unless set) until `session_start` names another with `platform`,
  such as `web` or `ios`. The connection stays on that platform for its later sessions;
  switching needs the previous session finished.
- **Nobody gets in without signing in.** People sign in with Google, and only accounts of the
  Google Workspace domains you allow get through. Scripts use machine tokens. Only hashes of
  issued tokens are stored, so sign-ins survive a restart.
- **Files travel through one-time links.** Over HTTP every tool profile gains `upload_url`,
  which returns a `curl` command that puts a file from the agent's machine into the
  connection's workspace (optionally a folder in it, and unzipped next to itself with
  `unzip: true`) and the path to pass to `install_app` or `session_start`, and `download_url`,
  which returns a `curl` command that fetches a file, or a whole folder as a `.zip`, from the
  workspace. Links work once and expire after 15 minutes. `credential_request` is left out and
  refused: its dialog would open on the server's desktop.
- **A frame comes as a link, not as an image.** Analyze and action results name the frame
  they saved in `meta.raw_image` (on actions `observation.meta.raw_image`), a path on the
  server. Next to it, `raw_image_url` (and `annotated_image_url`) is a link of the same kind
  as `download_url` returns, made by the server for that one PNG: the agent runs
  `curl -fsS -o frame.png '<raw_image_url>'` when it wants to look, and pays nothing when it
  does not. The link works once and expires after 15 minutes; AUA keeps only a device's newest
  frames, so an old link may answer 404. `screenshot` still returns a fresh picture inline.
- **Each connection gets its own workspace folder, cleaned up for the next session.** Its
  `aua mcp` runs in that folder, so relative paths the agent gives (a recording saved as
  `flow.mp4`) and scenario runs (`.aua-runs/`) land there. `session_start` names the folder in
  `remote_files`. `download_url` serves files from this folder only, never anything else on the
  server; frames are outside it and reachable only through their `raw_image_url`. Files stay until the connection's next `session_start` or until it closes, so the
  agent fetches them after `session_finish`, evidence that finish writes included, and before
  it starts another session. That `session_start` deletes only what the previous session left:
  files uploaded after it finished stay for the new session. Folders a crashed server left
  behind are removed 24 hours later, when the server starts.

## What works remotely

- **Files** go through `upload_url`, into the workspace (a folder of it with `path`, unzipped
  with `unzip: true`), and come back through `download_url`, folders as a `.zip`.
- **Paths stay on the connection's own files.** Paths a tool writes (screenshots, recordings,
  `artifacts_dir`, `output`) must be in the workspace. Paths it reads (`apk`, `bundle`, flow and
  journey files, WAVs, media, project folders) must be in the workspace, the uploads folder or
  a folder the owner lists in the server's config:

  ```yaml
  remote:
    input_roots:
      - /srv/ci/builds
  ```

  Relative paths resolve against the workspace; any other path is refused with a `usage` error,
  so an agent cannot read `~/.ssh` or write over the server's files.
- **Prepared scenarios** (`prepare_answer`, `prepare_run`) hand back MCP calls instead of `aua`
  commands.
- **Nothing opens on the server's desktop.** Refused: `session_start` with `headed: true`,
  `headless: false` on `emulator_start` and `virtual_target_start`/`provision`, a headed web
  browser or the `existing-chrome`/`existing-cdp` connections, the `macos` platform,
  `credential_request`, and `report_publish` (publish from the agent's machine). Watch a run
  with `screen_record_start`/`stop` or `capture_sheet` and fetch the file instead.

### Testing a website that needs sign-in

The Google sign-in above authorizes the MCP connection. The test website
has its own login. Use `session_start` with `platform: "web"` and the test
URL. Keep the same MCP connection for the whole run.

If the test site offers device sign-in, the tester can approve its pairing
request on their computer. Verify the destination and account before
approving. Resume in the same isolated remote browser and check for a
specific signed-in control. If the site requires an interactive challenge
in that browser, the remote runner needs a separate user-controlled sign-in
surface. Remote MCP currently has no such view.

Use a dedicated test identity. Keep personal profiles, authentication files
and tokens out of shared workspaces, agent messages and recordings. Files
can remain available after `session_finish`, and the session can inspect its
own browser state. Never set a personal login as the server-wide default.

With the `web-compact` profile, changing pages, proxy settings, HAR mode or
browser storage returns a fresh observation in the same reply. Use the
returned IDs. If the read failed, check the page without repeating the
change. Read-only storage inspection does not trigger a page read.

## 1. Try it on a private network with a machine token

```bash
aua mcp-token add alice          # prints the token once; only its hash is kept
aua mcp --http --host 0.0.0.0 --port 8765 --public-url http://aua-box.internal:8765
```

On the agent's machine:

```bash
claude mcp add --transport http --scope user aua http://aua-box.internal:8765/mcp \
  --header "Authorization: Bearer <token>"
```

`aua mcp-token list` shows token names and `aua mcp-token revoke alice` cuts one off at once.
`aua mcp-token add alice-tmp --ttl 24h` makes a token that stops working by itself after a day,
for handing out short-lived access, for example from a CI job that only teammates can start.
Use plain HTTP only inside a private network (a VPN or a mesh such as Tailscale or NetBird):
the token travels with every request.

## 2. Google sign-in

1. In Google Cloud Console, create an OAuth client of type **Web application** with the
   redirect URI `https://<public address>/oauth/google/callback`. An internal OAuth consent
   screen keeps it to your Workspace.
2. Give the server its id and secret through the environment, never on the command line:

   ```bash
   export AUA_GOOGLE_CLIENT_ID=...
   export AUA_GOOGLE_CLIENT_SECRET=...
   aua mcp --http --port 8765 --public-url https://aua.example.com --allow-domain example.com
   ```

`--allow-domain` is required and repeatable. A person must sign in with a verified account
whose Workspace domain (`hd`) is allowed; personal Gmail accounts and other domains are refused.
MCP clients register themselves and run the standard MCP OAuth flow, so there is nothing to
hand out: people add the URL and sign in. Machine tokens keep working next to Google sign-in.

## 3. Publish it with Cloudflare Tunnel

A tunnel gives the server a public HTTPS address without opening a port or needing a public IP.
Keep AUA listening on `127.0.0.1`; only the tunnel reaches it.

1. In the Cloudflare dashboard (Zero Trust, Networks, Tunnels), create a tunnel and add a
   public hostname, e.g. `aua.example.com`, pointing at `http://localhost:8765`.
2. On the AUA machine, install the connector as a service with the token the dashboard shows:

   ```bash
   brew install cloudflared
   sudo cloudflared service install <tunnel token>
   ```

3. `curl https://aua.example.com/healthz` answers `{"status": "ok", ...}`.

Never publish the server without Google sign-in or machine tokens; `aua mcp --http` refuses to
start without either.

## 4. Keep it running on macOS

Put the secrets in a private file, e.g. `~/.config/android-ui-analyser/secrets.env` (mode
600), and let launchd start the server at login and restart it if it stops. Save as
`~/Library/LaunchAgents/com.aua.mcp-http.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.aua.mcp-http</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/zsh</string><string>-lc</string>
    <string>set -a; source ~/.config/android-ui-analyser/secrets.env; set +a; exec caffeinate -i aua mcp --http --port 8765 --public-url https://aua.example.com --allow-domain example.com</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/tmp/aua-mcp-http.log</string>
  <key>StandardErrorPath</key><string>/tmp/aua-mcp-http.log</string>
</dict>
</plist>
```

```bash
launchctl load ~/Library/LaunchAgents/com.aua.mcp-http.plist
```

It runs as a login item of that user, so emulators and simulators have a desktop session.
`caffeinate -i` stops the machine sleeping while the server runs.

## 5. Connect agents

- **Claude Code:** `claude mcp add --transport http --scope user aua https://aua.example.com/mcp`,
  then sign in from `/mcp`.
- **claude.ai:** an organization owner adds `https://aua.example.com/mcp` as a custom connector;
  each person signs in with Google the first time they use it.
- **Other MCP clients:** any client with streamable HTTP and MCP OAuth support, or a machine
  token in the `Authorization: Bearer` header.

Installing an app that is already on the server, for example one a CI job built there: call
`install_app` with its path on the server. Its folder must be listed in `remote.input_roots`.

Installing a build from the agent's machine:

1. Call `upload_url` with the file name, e.g. `app-debug.apk`.
2. Run the returned `curl` command on the agent's machine, with the local path in place of
   `<local file>`.
3. Call `install_app`, or `session_start` with `apk`, with the returned `path`.

An iOS simulator app is a folder: zip it (`ditto -c -k --keepParent MyApp.app MyApp.app.zip`),
upload it with `unzip: true`, and install the `MyApp.app` folder from the `extracted` list in
the upload's reply. Report and project folders come over the same way.

Bringing a recording or a scenario run's evidence back to the agent's machine:

1. Save it under a relative path, e.g. `screen_record_stop` with `flow.mp4`, so it lands in the
   connection's workspace. `prepare_run` puts its run there by default.
2. After `session_finish` and before the next `session_start`, call `download_url` with that
   path. A folder, such as `.aua-runs/<scenario>` or a recording's `flow.mp4.segments/`, comes
   as a `.zip`.
3. Run the returned `curl` command on the agent's machine, with the local path in place of
   `<local file>`.

Evidence pages are built and published on the agent's machine, so no Drophere key sits on the
shared server. For a page there, `report_player` returns a `download_url` link to the player
script and says where to inline it; `report_publish` refuses and points to `aua report publish`
on the agent's machine.

## Capacity: limits for a shared machine

Each session is one `aua mcp` process plus whatever devices it starts; an Android emulator
takes 2 to 4 GB. Leases keep sessions on separate devices, and a session reuses a free running
device before it boots a new one.

On a machine that also does other work, such as CI runners, set limits so AUA never fills it:

```bash
aua host limits --min-free-memory-gb 12 --min-free-disk-gb 40
```

This writes a `host:` block to the user config of the account AUA runs as; `--off` clears it.
From then on, before every emulator or simulator boot, AUA checks:

- **memory:** at least `min_free_memory_gb` available, as macOS's memory pressure counts it
  (`MemAvailable` on Linux);
- **disk:** at least `min_free_disk_gb` free on the volume holding the home folder.

Boots then run one at a time, so each check sees what the previous boot uses. A session that
does not fit waits in a first-come queue for up to `queue_wait_s` (60 s), then gets `host_busy`
with its place in line; its place is kept for two minutes, so retrying the same call continues
from there. When a session finishes, its devices are freed and the next in line boots.

Agents call `host_status` (`aua host status` on the machine) to see free memory and disk, the
room left under each limit, running devices, the running build and who is waiting. Only the machine owner sets
limits: there is no MCP tool for it, so a remote agent cannot lift them. Connecting to one
named simulator that is shut down boots it without the check.
