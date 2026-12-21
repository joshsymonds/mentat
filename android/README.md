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

A foreground microphone service and a CPU wake lock keep the local detector
running. Expect extra battery use. Music and other media can keep playing
during wake detection, including over Bluetooth and Android Auto. The listener
uses Android’s selected microphone and leaves the audio route alone. It pauses
for calls, microphone mute and competing recordings. On a local hit, the phone sends a short recording
to your Mentat server to verify “Hey Google” before choosing which device
should answer. Only a winner starts an ordinary Mentat voice session. Speech
recognition, conversation and synthesis then use the configured upstream
services.

## Timers on this phone

After enrollment, open **Settings → This phone and Hey Google → Timers**.
To let Mentat start and update timers, tap **Open Alarms & reminders**
and allow Mentat in Android. You can leave access off. Returning to Mentat
refreshes the status without retrying a request. If the shortcut is
unavailable, find **Alarms & reminders** under **Special app access** in
Android Settings. Raise the phone's alarm volume if it is muted.

Unlock the phone before managing timers. If more than one matches, ask
for the timers and choose one by its label or time remaining. Listing
and cancelling timers work without exact alarm access or audible volume.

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
Both phones use server verification whenever listening is enabled. Use
**Stop listening** to turn off wake detection and capture.

For a disposable Android 16 emulator check, assemble the debug and
instrumentation APKs, then run `nix develop .#android --command bash
android/scripts/assistant-check.sh` from the repository root. It uses
a fresh emulator, no host audio and a synthetic loopback enrollment.

## Election and privacy

Each participating listener estimates the clarity of the wake using up to
1.5 seconds of existing detector audio. It compares loud and quiet frames,
gives some weight to loudness and penalizes clipping. The phone sends a score
from 0 to 100 if it has at least 300 ms of detector audio. A gain-controlled
microphone or sudden background noise can affect this estimate.

Phones and satellites must pass a second wake phrase check before arbitration.
The highest measured score wins. Missing scores rank last. Equal scores favor
headsets, interactive unlocked phones, verified satellites, then idle phones.
Detector confidence and a stable device ID resolve remaining ties. The daemon
suppresses additional claims across the household for two seconds. This can
suppress simultaneous requests in different rooms. Delayed detections beyond
the cooldown can create separate wakes. Winning identifies a device only.

A winning phone has five seconds to exchange its one-use grant. A failed
verification, loss, network error or unrecognized response leaves the phone silent.
A verified satellite can proceed only with its own win in enrolled mode.
A disabled satellite integration or an unrelated assistant cannot participate.

### Wake audio

While listening, the phone keeps the last three seconds of microphone audio
in RAM. Each local trigger freezes the available audio through the triggering
read. The same recorder captures another 100 ms for verification only. This
extra audio never reaches the local detector or quality calculation. After
startup or a capture gap the phone uses only the available history. If it
cannot capture the entire 100 ms within 500 ms, or listening is interrupted,
it discards the detection. The phone clears its buffers and never writes
wake recordings to disk or logs them.

Both Josh’s and Justin’s phones send this audio automatically, including on
false triggers and when another device wins. It can include nearby speech.
The server removes the final 100 ms before saving any wake audio to history
and skips wake history entirely for Justin’s phone. Manual Assist takes
priority and does not require a wake recording.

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
HTTPS. It supports wake verification, token issuance, command
streams and results. Keep the general API on 8484 private. It trusts local
chat and MCP callers.
The worker resolves each room on that loopback API and authenticates voice
turns. Use the daemon's HTTP mentat MCP server for call-specific routing.
Calls have separate routes that expire at close or after one hour.
Other sessions have no default phone in enrolled mode.

Each complete detection makes one `POST /v1/wake/verify` using the enrolled
Bearer token and `Content-Type: application/json`. The object contains a
fresh lowercase UUIDv4 `id`, `confidence` from 0 to 1, optional integer
`quality`, booleans `active` and `headset`, and `pcm16le`. The last field is
one standard padded base64 string without whitespace. Encode the combined
audio once as signed little-endian PCM16, 16 kHz mono. The first 2 to
96,000 bytes (an even count) end at the trigger. Exactly 3,200 bytes
(1,600 samples) from the same stream follow immediately.

The phone waits up to three seconds for HTTP 200 with exactly the matching
`id` and a boolean `won`. It never follows redirects, retries a detection,
falls back to an older endpoint or uploads a separate clip.

The Android build uses the pinned minimal Home Assistant Companion release
for the native engine. For offline builds, populate the Gradle cache once
or set MENTAT_WAKE_APK to the matching archive. Both the archive and the
arm64-v8a and x86_64 libraries have pinned SHA-256 digests. The model and
license files ship in the assets directory. The instrumentation test
HeyGoogleDetectorSmokeTest exercises native initialization and reset on
synthetic silence, without opening the microphone.
