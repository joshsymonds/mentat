# Enrolled phones and Hey Google

An installation identifies the owner of the phone. Anyone near a listening
phone can trigger it. Mentat does no speaker recognition.

## First use

1. Bring up the matching daemon, worker and satellite integration first.
   Check the HTTPS base in the app's Settings. Use only the phone ingress.
2. In **Settings → This phone and Hey Google**, save the key for this
   installation. The key is bound to the endpoint and stored in app-private
   storage excluded from backup. A changed endpoint clears enrollment.
   The key is checked by the server on requests. Saving it is a local action.
3. Turn off Google's own Hey Google listener on both phones. It cannot join
   Mentat's election. Choose **Set Mentat as assistant** and accept the
   Android prompt. If Mentat already appears in the system picker but the
   app still offers this button, select **None** and then **Mentat** again.
   Choose **Start listening**, allow microphone access and notifications,
   and leave the notification visible.
4. Say “Hey Google” and wait for the chime before speaking your request.
   Use **End session** to return to wake detection or **Stop listening** to
   end both. Manual Assist takes the microphone first.

Wake detection runs locally with a foreground microphone service and a CPU
wake lock. Expect extra battery use. The detector pauses for calls, music
and competing recording. The app sends a fresh detection ID, quality score
and activity and headset flags. The server can also request a separate
diagnostic clip for that detection, even if the phone loses. Only a winner
starts an ordinary Mentat voice session. Speech recognition, conversation
and synthesis then use the configured upstream services.

## Assistant and recovery

Android binds the selected voice interaction service. A system assist
gesture opens the existing conversation screen on an unlocked phone.
The service disables screen content and screenshot requests. Mentat
does not provide system dictation.

Listening is a separate opt-in stored alongside the local enrollment
outside backups. The first upgrade from an app without this preference
requires one explicit **Start listening**. After an update, reboot or
process loss, the selected assistant checks enrollment and permissions
when Android reconnects. Recovery starts a fresh wake detector, never a
previous call. If recovery fails, tap **Mentat listening is paused** or
reopen **This phone and Hey Google**. A device with notifications disabled
needs the settings screen. **Stop listening**, changing the endpoint or
replacing the enrollment key clears the opt-in.

If listening was already enabled before the upgrade, it stays enabled.
Diagnostic clips use that same listening setting and the server's permission
for each wake. There is no additional setup.

For a disposable Android 16 emulator check, assemble the debug and
instrumentation APKs, then run `nix develop .#android --command bash
android/scripts/assistant-check.sh` from the repository root. It uses
a fresh emulator, no host audio and a synthetic loopback enrollment.

## Election and privacy

Each participating listener estimates the clarity of the wake using up to
1.5 seconds of existing detector audio. It compares loud and quiet frames,
gives some weight to loudness and penalizes clipping. The claim carries an
integer from 0 to 100. It contains no recording. A gain-controlled microphone
or sudden background noise can affect this estimate.

Phones submit immediately. The daemon collects claims for 600 ms so the
satellite can finish verification. The highest measured score wins. Missing
scores (older apps or less than 300 ms of audio) rank last. Equal scores favor
headsets, interactive unlocked phones, verified satellites, then idle phones.
Detector confidence and a stable device ID resolve remaining ties. The daemon
suppresses additional claims across the household for two seconds. This can
suppress simultaneous requests in different rooms. Delayed detections beyond
the cooldown can create separate wakes. Winning identifies a device only.

A winning phone has five seconds to exchange its one-use grant. A lost
claim, network error or unrecognized response leaves the phone silent.
A verified satellite can proceed only with its own win in enrolled mode.
A disabled satellite integration or an unrelated assistant cannot participate.

### Wake diagnostics

While listening, the phone keeps a rolling three seconds of microphone audio
in RAM. A clip ends at the last sample in the read that triggered Hey Google.
It can include the wake phrase, nearby speech or a false trigger.
After startup or a break in capture, the clip contains only the available
history. The listener clears the buffer on capture gaps, resets and stops.
It never writes clips to disk or logs audio.

The server can request a clip from Josh's phone for a win or a loss.
It never offers this permission to Justin's phone. Manual calls do not
produce wake clips. Uploads are automatic and best effort. The phone
discards a clip if another upload is in progress, and the call never waits
for a clip. Use **Stop listening** to turn off wake detection and capture.

### Call access

Justin's calls and all hands-free calls use a restricted prompt, everyday
memory and the originating phone. They omit Josh's private voice context,
account integrations, memory writes, transcript write-up and resume. For
personal access Josh must manually open a call while unlocked. Every enrolled
phone checks the current lock state again for phone actions. Unlock and
request the action again if it was refused. A device key authenticates the
installation, so keep it private and revoke a lost phone's key on the server.

## Server contract

Set MENTAT_DEVICES_FILE and MENTAT_WORKER_KEY_FILE on mentatd and pass
the same worker key file to mentat-voice. Use a distinct random 32-byte key
encoded as 64 lowercase hex characters for each installation, the worker,
and Home Assistant. The registry is a JSON array. Each entry has a unique
lowercase id, kind (phone or satellite), owner (josh or justin for phones,
household for the HA group), and token. Set MENTAT_WAKE_KEY_FILE on the
patched HA service to a file containing the satellite token. Restart all
affected services after changing credentials.

Publish only the enrolled loopback listener on port 8487 behind tailnet
HTTPS. It supports wake claims, diagnostic clips, token issuance, command
streams and results. Keep the general API on 8484 private. It trusts local
chat and MCP callers.
The worker resolves each room on that loopback API and authenticates voice
turns. Use the daemon's HTTP mentat MCP server for call-specific routing.
Calls have separate routes that expire at close or after one hour.
Other sessions have no default phone in enrolled mode.

The wake claim JSON is unchanged. Only an HTTP 200 response with the matching
`id`, boolean `won` and a single `X-Mentat-Wake-Clip` header equal to the
lowercase claim UUID authorizes a separate `POST /v1/wake/clip`. It uses the
same HTTPS base and enrolled Bearer token, with `X-Mentat-Wake` set to that
UUID, `Content-Type: application/octet-stream` and an exact `Content-Length`.
The body is 1 to 48,000 raw signed little-endian PCM16 mono samples at 16 kHz
(up to 96,000 bytes). The phone expects HTTP 204 and never follows redirects
or retries a clip.

The Android build uses the pinned minimal Home Assistant Companion release
for the native engine. For offline builds, populate the Gradle cache once
or set MENTAT_WAKE_APK to the matching archive. Both the archive and the
arm64-v8a and x86_64 libraries have pinned SHA-256 digests. The model and
license files ship in the assets directory. The instrumentation test
HeyGoogleDetectorSmokeTest exercises native initialization and reset on
synthetic silence, without opening the microphone.
