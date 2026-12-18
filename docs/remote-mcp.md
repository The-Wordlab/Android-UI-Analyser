# Remote MCP: one AUA machine for a whole team

`aua mcp --http` serves AUA's MCP tools over HTTP, so agents on other machines use this
machine's emulators, simulators and browsers. Run it on a machine with plenty of memory and
everyone's agents get devices without installing an SDK or running an emulator themselves.

- **Each MCP session runs its own `aua mcp` process.** A remote agent gets exactly what a local
  agent gets: its own session state, its own lease, and the same cleanup when it leaves. A
  session nobody has used for an hour (`--idle-timeout`) ends, and its emulators are stopped.
- **Nobody gets in without signing in.** People sign in with Google, and only accounts of the
  Google Workspace domains you allow get through. Scripts use machine tokens. Only hashes of
  issued tokens are stored, so sign-ins survive a restart.
- **Files travel through one-time links.** Over HTTP the catalogue gains `upload_url`, which
  returns a `curl` command that puts a file from the agent's machine on the server and the path
  to pass to `install_app`. Links work once, expire after 15 minutes, and files are deleted
  after 24 hours. `credential_request` is left out: its dialog would open on the server's desktop.

Headed windows and recordings happen on the server: watch them there, or have the agent publish
a report.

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

Building on the server, so the agent's machine does not compile at all:

1. Push the branch.
2. Call `build_start` with a project from `build_status` and the branch.
3. Call `build_status` with the `build_id` and `wait_s` (up to 600) until `state` is
   `succeeded`, then `install_app` with its `artifact` path.

The machine owner lists what can be built in the server's config; callers choose a project and
a ref, never a command:

```yaml
builds:
  my-app:
    repo: https://github.com/example/my-app.git   # the server needs read access
    command: ./gradlew assembleDebug
    artifact: app/build/outputs/apk/debug/*.apk   # the newest match after the build
    env_file: ~/.config/android-ui-analyser/my-app-build.env   # optional, for git and the build
    timeout_s: 3600
```

The env file's variables reach both `git` and the build command. For a private repository, give
git a token without writing it into any git config:

```bash
GIT_CONFIG_COUNT=1
GIT_CONFIG_KEY_0=http.https://github.com/.extraheader
GIT_CONFIG_VALUE_0=AUTHORIZATION: basic <base64 of x-access-token:TOKEN>
```

Each project keeps one checkout under AUA's cache, so later builds are incremental. Builds run
one at a time in arrival order, behind the memory and disk limits below; each build's artifact
is copied out and kept for 24 hours.

Installing a build from the agent's machine instead:

1. Call `upload_url` with the file name, e.g. `app-debug.apk`.
2. Run the returned `curl` command on the agent's machine, with the local path in place of
   `<local file>`.
3. Call `install_app` with the returned `path`.

## Capacity: limits for a shared machine

Each session is one `aua mcp` process plus whatever devices it starts; an Android emulator
takes 2 to 4 GB. Leases keep sessions on separate devices, and a session reuses a free running
device before it boots a new one.

On a machine that also does other work, such as CI runners, set limits so AUA never fills it:

```bash
aua host limits --min-free-memory-gb 12 --min-free-disk-gb 40 --max-virtual-targets 2
```

This writes a `host:` block to the user config of the account AUA runs as; `--off` clears it.
From then on, before every emulator or simulator boot, AUA checks:

- **memory:** at least `min_free_memory_gb` available, as macOS's memory pressure counts it
  (`MemAvailable` on Linux);
- **disk:** at least `min_free_disk_gb` free on the volume holding the home folder;
- **count:** fewer than `max_virtual_targets` emulators and simulators running, whoever started
  them, CI jobs included.

Boots then run one at a time, so each check sees what the previous boot uses. A session that
does not fit waits in a first-come queue for up to `queue_wait_s` (60 s), then gets `host_busy`
with its place in line; its place is kept for two minutes, so retrying the same call continues
from there. When a session finishes, its devices are freed and the next in line boots.

Agents call `host_status` (`aua host status` on the machine) to see free memory and disk, the
room left under each limit, running devices, the running build and who is waiting. Only the machine owner sets
limits: there is no MCP tool for it, so a remote agent cannot lift them. Connecting to one
named simulator that is shut down boots it without the check.
