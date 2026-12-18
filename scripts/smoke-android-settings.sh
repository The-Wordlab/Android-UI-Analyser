#!/usr/bin/env bash
# Requires a free, English-language AOSP emulator and jq. Leaves Settings on its main screen.
set -euo pipefail

aua() { command "${AUA_BIN:-aua}" --platform android --format json "$@"; }
contract='
version: 1
checkpoints:
  - id: connected_devices
    description: Open the Connected devices screen
    assertions:
      - assert: {text: Connection preferences, exists: true}
cleanup:
  description: Return to the Settings home screen
  assertions:
    - assert: {text: "Network & internet", exists: true}
'
session_id=
finish_failed_run() {
  local status=$?
  if (( status != 0 )); then
    adb shell dumpsys window 2>/dev/null | grep -E 'mCurrentFocus|mFocusedApp' || true
  fi
  if [[ -n "$session_id" ]]; then
    aua session finish --session-id "$session_id" --allow-incomplete >/dev/null
  fi
}
trap finish_failed_run EXIT

# A cold first start of Settings on CI's emulator can outlast AUA's 20 s foreground window;
# `am start -W` returns once Settings is drawn, so the session starts it warm.
echo "Starting Settings once"
adb shell am start -W -n com.android.settings/.Settings >/dev/null

echo "Launching Settings"
start=$(aua session start --no-provision-target --app com.android.settings \
  --activity .Settings --goal "Open Connected devices and return to Settings" \
  --contract-yaml "$contract")
session_id=$(jq -er '.session_id | strings | select(length > 0)' <<< "$start")
jq -e '.ok == true' <<< "$start" >/dev/null

arrived='.ok == true and .observation_contract.action_succeeded == true and
  .observation_contract.evidence_fresh == true and .observation_contract.readiness == "ready"'
echo "Opening Connected devices"
aua --until 'text:Connection preferences' tap-and-analyze --text 'Connected devices' | jq -e "$arrived"
echo "Returning to the Settings home screen"
aua --until 'text:Network & internet' key-and-analyze back | jq -e "$arrived"
echo "Verifying the contract and session cleanup"
aua session finish --session-id "$session_id" |
  jq -e '.ok == true and .finished == true and .verdict == "passed" and .errors == [] and
    any(.cleanup[]; .action == "lease_release" and .ok == true and .result.released == true)'
session_id=
