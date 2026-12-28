"""What the hook blocks and allows."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
from hook import QUICK, decide

MINE = {"name": "lease-me-1", "serial": "emulator-5560", "project": "me"}
OTHER = {"name": "lease-you-2", "serial": "emulator-5562", "project": "you"}

BLOCKED = r"""
adb -s emulator-5562 install app.apk
adb -s emulator-5554 shell ls
adb install app.apk
adb shell input tap 1 2
cd /f/x && adb logcat -d
C:\Android\Sdk\platform-tools\adb.exe -s emulator-5562 shell ls
& "C:\Android\Sdk\platform-tools\adb.exe" -s emulator-5562 shell ls
"$S/platform-tools/adb" -s emulator-5562 shell
$ADB -s emulator-5562 shell ls
timeout 40 adb -s emulator-5562 shell ls
for i in 1 2; do adb -s emulator-5562 shell ls; done
if ($true) { adb -s emulator-5562 shell ls }
x=$(adb -s emulator-5562 shell getprop)
echo "$(adb -s emulator-5562 shell getprop)"
A="adb -s emulator-5562"; $A shell ls
S=emulator-5562; adb -s $S shell ls
$s = 'emulator-5562'; adb -s $s shell ls
bash -c "adb -s emulator-5562 shell ls"
pwsh -NoProfile -Command "adb -s emulator-5562 shell ls"
cmd /c adb -s emulator-5562 shell ls
export ANDROID_SERIAL=emulator-5562; adb shell ls
$env:ANDROID_SERIAL = 'emulator-5562'; ./gradlew connectedDebugAndroidTest
ANDROID_SERIAL=emulator-5560,emulator-5562 ./gradlew connectedDebugAndroidTest
./gradlew connectedDebugAndroidTest
gradlew.bat :app:installDebug
adb kill-server
adb -e shell ls
flutter run
flutter run -d emulator-5562
flutter drive --device-id=emulator-5554
flutter test integration_test/a_test.dart
flutter emulators --launch pixel
emulator -avd Pixel_8
& "C:\Android\Sdk\emulator\emulator.exe" -avd Pixel_9
Start-Process C:\Android\Sdk\emulator\emulator.exe -ArgumentList '-avd x'
nohup emulator @pixel &
taskkill /IM qemu-system-x86_64.exe /F
taskkill /F /PID 777
Stop-Process -Id 777
Stop-Process -Name emulator
Get-Process qemu* | Stop-Process
pkill -f qemu
~/Library/Android/sdk/platform-tools/adb -s emulator-5562 shell ls
"$HOME/Library/Android/sdk/emulator/emulator" -avd Pixel_9 &
~/Android/Sdk/emulator/emulator @pixel
zsh -c "adb -s emulator-5562 shell ls"
sg kvm -c "emulator -avd x"
caffeinate -i adb -s emulator-5562 shell ls
kill -9 777
killall qemu-system-aarch64-headless
kill $(pgrep -f qemu-system)
kill -9 `pidof qemu-system-x86_64-headless`
pgrep qemu | xargs kill
ps aux | grep qemu | awk '{print $2}' | xargs kill -9
avdmanager delete avd -n x
avdmanager create avd -n x -k y
""".strip().splitlines()

ALLOWED = r"""
adb -s emulator-5560 install app.apk
S=emulator-5560; adb -s "$S" shell ls
for p in 5560; do adb -s emulator-$p shell ls; done
export ANDROID_SERIAL=emulator-5560; adb shell ls
ANDROID_SERIAL=emulator-5560 ./gradlew connectedDebugAndroidTest
$env:ANDROID_SERIAL = 'emulator-5560'; ./gradlew connectedDebugAndroidTest
flutter run -d emulator-5560
flutter run -d lease-me-1
flutter run -d chrome
flutter test
flutter build apk --debug
adb devices -l
adb version
adb -s R5CT10ABCDE install app.apk
adb -d install app.apk
adb -H 127.0.0.1 -P 15037 -s emulator-5600 shell ls
export ANDROID_ADB_SERVER_ADDRESS=127.0.0.1 ANDROID_ADB_SERVER_PORT=15037 ANDROID_SERIAL=emulator-5600; ./gradlew connectedDebugAndroidTest
./gradlew assembleDebug assembleDebugAndroidTest testDebugUnitTest
./gradlew installDist
grep -rn "adb install" docs
git commit -m "Use adb shell; then flutter run"
echo 'adb -s emulator-5562 shell ls'
echo done # adb -s emulator-5562 shell ls
emulator -list-avds
emulator -version
avdmanager list avd
taskkill /F /PID 778
Stop-Process -Id 12
kill 12
kill $(pgrep node)
ps aux | grep qemu
pgrep -fl emulator
~/Library/Android/sdk/emulator/emulator -list-avds
cat adb.log | grep emulator-5562
ls C:/Android/Sdk/emulator
""".strip().splitlines() + ["cat > run.sh <<'EOF'\nadb -s emulator-5562 shell ls\nEOF\necho ok",
                            "git commit -m @'\nadb install x\n'@", "python - <<'X'\nprint('adb install')\nX",
                            "cat > t.txt <<'X'\npgrep qemu | xargs kill\nkill $(pgrep qemu)\nX"]


def ask(command, mine=(MINE,), tool="Bash", emulators=(777,)):
    return decide(tool, {"command": command}, [MINE, OTHER], list(mine), list(emulators))


class Hook(unittest.TestCase):
    def test_quick_check_lets_everything_blocked_through(self):
        for command in BLOCKED:
            with self.subTest(command): self.assertRegex(command, QUICK)

    def test_blocked(self):
        for command in BLOCKED:
            with self.subTest(command): self.assertTrue(ask(command)[0])

    def test_allowed(self):
        for command in ALLOWED:
            with self.subTest(command): self.assertIsNone(ask(command)[0])

    def test_own_device_counts_as_used(self):
        self.assertEqual(ask("adb -s emulator-5560 shell ls")[1], ["lease-me-1"])
        self.assertEqual(ask("ANDROID_SERIAL=emulator-5560 ./gradlew connectedCheck")[1], ["lease-me-1"])

    def test_without_a_reservation(self):
        for command in ("adb -s emulator-5560 shell ls", "for p in 5560; do adb -s emulator-$p shell ls; done", "adb shell ls"):
            self.assertTrue(ask(command, mine=())[0], command)

    def test_no_device_named_is_fine_when_no_emulator_runs(self):
        self.assertIsNone(ask("adb install app.apk", mine=(), emulators=())[0])

    def test_message_names_the_holder_and_the_way_out(self):
        text = ask("adb -s emulator-5562 shell ls")[0]
        self.assertIn("you", text); self.assertIn("reserve", text)

    def test_mobile_mcp(self):
        def tool(device):
            return decide("mcp__mobile-mcp__mobile_take_screenshot", {"device": device, "_avds": ["Pixel_8", "lease-me-1", "lease-you-2"]},
                          [MINE, OTHER], [MINE], [777])
        self.assertEqual(tool("lease-me-1"), (None, ["lease-me-1"]))
        self.assertIsNone(tool("R5CT10ABCDE")[0])
        for device in ("lease-you-2", "Pixel_8", "emulator-5554"):
            self.assertTrue(tool(device)[0], device)


if __name__ == "__main__":
    unittest.main()
