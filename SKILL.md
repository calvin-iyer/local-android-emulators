---
name: local-android-emulators
description: Use before touching any Android emulator on this PC - starting one, adb install or shell, flutter run, integration or connectedAndroidTest runs, mobile-mcp, screenshots - and when a command is refused because an emulator is not reserved, when emulators are busy, when an AVD with the Play Store, a tablet, root or a certain Android version is needed, when old AVDs should be removed, or when the user mentions game mode.
---

# Local Android emulators

Several agents share this computer. Each one reserves its own emulator, and nobody touches another agent's. A hook refuses
device commands without a reservation.

All commands: `python "${CLAUDE_SKILL_DIR}/scripts/emu.py" <action>`, with `python3` on macOS and Linux. If that variable is empty, use this skill's folder.

## Get an emulator

1. **`reserve`**, with what the test needs. Give the tool call a timeout of 600000 ms, or run it in the background.

   | Need | Option |
   |---|---|
   | Play Store, billing, Play Games | `--play` |
   | A certain Android version | `--api 36`, `--api latest` (default), `--api lowest` |
   | `adb root` | `--root` (not with `--play`) |
   | Tablet | `--tablet` |
   | A signed-in Google account | `--keep AVD`, one that `catalog` shows as protected (see below) |
   | Vulkan (other graphics use the graphics card already) | `--gpu host --feature Vulkan` |
   | Another emulator feature | `--feature NAME`, or `--feature=-NAME` to switch it off |
   | See the window | `--window` |

2. **Exit code 3 and `WAITING`** means no emulator yet. Run the same command again to keep your place. Do not start one another way.
   After 15 minutes it suggests the [colab-android-emulator](https://github.com/calvin-iyer/colab-android-emulator) skill, which
   costs the user compute units: ask first.
3. **Use exactly what it prints.** Name the device in every command, because variables do not last between tool calls:
   - `adb -s emulator-55NN ...`, `flutter run -d emulator-55NN` (the serial, not the name)
   - `ANDROID_SERIAL=emulator-55NN ./gradlew connectedDebugAndroidTest`
   - mobile-mcp: the `lease-...` name as `device`
4. **`release`** as soon as you are done, also after a failure. Others may be waiting.

- **The device is new each time.** Nothing you install or change survives `release`. Save screenshots and logs first.
- **Reservations end by themselves** when your session ends, or after 30 minutes without a device command. A command that is still
  running counts as use.
- **A script that needs a fresh device per test part** may run `release` and `reserve --json` itself, as often as needed. It must handle
  exit code 3, because another agent may take the free place in between.
- **Subagents** share your reservation. For a second emulator, pass `--label NAME` to `reserve` and `release`.
- **Notes or scripts that name `emulator-5554`, `emulator-5556` or an AVD** are out of date. Pass your own serial instead.
- **A script that picks its own device** is not checked by the hook. Read it first, and make it use your serial.
- **Other agents than Claude Code** add `--owner NAME --pid PROCESS_ID`, with the id of a process that lives as long as the agent.

## Signed-in AVDs

`--keep` starts a protected AVD itself, not a copy, for one agent at a time. Its data stays, so do not sign out, wipe it or remove
apps that are not yours. Use it only when the test needs the account.

## Look around

- `status`: emulators, who has them, the queue, free memory. `catalog`: every AVD and image with what it can do. Both take `--json`.
- No image fits: tell the user which one is missing. A download is several GB and needs their yes.

## Only when the user says so

| Command | Effect |
|---|---|
| `game on`, `game off` | Game mode. On: all emulators close within 2 minutes and none can start. The user has desktop shortcuts for it. Never switch it off yourself |
| `cleanup` | Lists AVDs above 2 per type (services and form; the lowest and the latest version stay). `cleanup --delete NAME...` deletes for good: show the user the list with sizes and get a yes for each name |
| `prepare AVD` | Wipes an AVD, so that its copies are clean |
| Editing `~/.android/agent-emulators/extra.json` | Android versions beyond the 2 per type, as `{"agents_phone_google_api_34": "reason"}`. `reserve --api 34` then creates it, and `cleanup` leaves it alone |
| Editing `~/.android/agent-emulators/protected.json` | AVDs that are never copied, wiped or deleted, with the reason: `{"My_AVD": "signed in to Play Games"}` |

## Problems

| Message | Do |
|---|---|
| `not enough memory` | Wait. Do not close anything that is not yours |
| `was closed: ...` | Reserve again. The text says why |
| `did not start in 2 tries` | The AVD's data may be damaged. Tell the user; `prepare` repairs it by wiping it |
| `Another emulator instance is running` | Something outside this tool holds that AVD. `status` lists it. Tell the user |
| `was closed: the emulator closed by itself` | The message gives the exit code (Windows) and the path of the saved log. `0xc0000005` means that the emulator crashed. Drawing in software does that with some Flutter apps, so do not use `--gpu software` for them |
| The emulator disappears when an app uses Vulkan | Emulator 36.6 crashes with Vulkan on Android 17, and 37.3 does not. Tell the user to update the emulator, or use `--api 34` |
| `/dev/kvm` permission error (Linux) | The user must join the `kvm` group and log in again: `sudo usermod -aG kvm $USER`. Do not change it for them |
| `Cannot tell which agent this is` | Pass `--owner` and `--pid` |

Limits and rules are at the top of `scripts/leases.py`. The reasons are in `docs/design.md`.
