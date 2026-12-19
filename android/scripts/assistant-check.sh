#!/usr/bin/env bash
# Run from the repository root in the android dev shell, after assembling both APKs.
# All lifecycle changes are confined to a fresh, no-audio emulator.
set -euo pipefail
work=$(mktemp -d)
export ANDROID_AVD_HOME="$work/avd" ANDROID_USER_HOME="$work/android" HOME="$work"
export ANDROID_ADB_SERVER_PORT=5059 ADB_SERVER_SOCKET=tcp:localhost:5059
mkdir "$ANDROID_AVD_HOME" "$ANDROID_USER_HOME"
cleanup() {
    android/scripts/emulator.sh stop
    adb kill-server
    rm -rf -- "$work"
}
trap cleanup EXIT
adb start-server
android/scripts/emulator.sh create-avd
serial="$(android/scripts/emulator.sh start)"
device() { adb -s "$serial" "$@"; }
test "$serial" = emulator-5554
test "$(device shell getprop ro.kernel.qemu)" = 1
test -s "$ANDROID_AVD_HOME/emulator.pid"
pkg=gg.savecraft.mentat
apk=android/app/build/outputs/apk/debug/app-debug.apk
fixture() {
    device shell am instrument -w -e class "$pkg.AssistantFixture" -e fixtureListening "$1" \
        "$pkg.test/androidx.test.runner.AndroidJUnitRunner" | tee "$work/result"
    grep -Fq 'OK (1 test)' "$work/result"
}
check_state() {
    local expected=$1
    for delay in 1 1 2 3 4 5; do
        sleep "$delay"
        device shell dumpsys activity services "$pkg" > "$work/services"
        grep -Fq "$pkg/.MentatAssistant" "$work/services" || continue
        if [[ $expected == on ]]; then
            if grep -Fq "$pkg/.session.WakeListenerService" "$work/services" &&
               device shell dumpsys notification | grep -F 'NotificationRecord(' | grep -F "pkg=$pkg " | grep -F 'id=3 ' > /dev/null; then
                device shell cmd appops get "$pkg" RECORD_AUDIO > "$work/recording"
                if grep -q running "$work/recording"; then
                    echo 'Assistant bound, wake notification visible and RECORD_AUDIO running'
                    return
                fi
            fi
        elif ! grep -Fq "$pkg/.session.WakeListenerService" "$work/services"; then
            echo 'Assistant bound with listener off'
            return
        fi
    done
    if [[ -s $work/recording ]]; then cat "$work/recording"; fi
    device shell settings get secure voice_interaction_service
    grep -E 'ServiceRecord|isForeground|startRequested' "$work/services" || :
    device logcat -d -t 700 | grep -E 'MentatWake|voiceinteraction|VoiceInteraction|AndroidRuntime' | tail -30 || :
    return 1
}
device install "$apk"
device install android/app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk
device shell pm grant "$pkg" android.permission.RECORD_AUDIO
device shell pm grant "$pkg" android.permission.POST_NOTIFICATIONS
fixture true
device shell cmd role add-role-holder --user 0 android.app.role.ASSISTANT "$pkg"
check_state on
echo 'Replacing enabled app'
device install -r "$apk"
check_state on
echo 'Reclaiming the assistant process'
pid="$(device shell pidof "$pkg")"
[[ "$pid" =~ ^[0-9]+$ ]]
device shell run-as "$pkg" kill -9 "$pid"
check_state on
test "$(device shell pidof "$pkg")" != "$pid"
echo 'Rebooting emulator'
device reboot
device wait-for-device
for delay in {1..60}; do
    if [[ "$(device shell getprop sys.boot_completed)" == 1 ]]; then break; fi
    sleep 2
done
test "$(device shell getprop sys.boot_completed)" = 1
device shell wm dismiss-keyguard
check_state on
echo 'Explicit stop, then another update'
fixture false
device install -r "$apk"
check_state off
echo 'Invoking the system assistant on the unlocked emulator'
device shell input keyevent KEYCODE_ASSIST
sleep 2
device logcat -d -s MentatAssist:I | grep -F 'MENTAT_ASSIST_RECEIVED action=android.intent.action.ASSIST'
