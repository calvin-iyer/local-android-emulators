# Local Android emulators for coding agents

[![Sponsor on GitHub](https://img.shields.io/badge/Sponsor-GitHub-EA4AAA?logo=githubsponsors&logoColor=white)](https://github.com/sponsors/calvin-iyer)
[![Buy me a coffee](https://img.shields.io/badge/Buy%20me%20a%20coffee-support-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/calvin.iyer)

An [agent skill](https://agentskills.io) and Python script that let several coding agents on one computer (Windows, macOS or
Linux) use Android emulators without getting in each other's way.

- **Reservations.** Every agent gets its own emulator, started as a clean copy of an AVD. What one agent installs or changes is
  never seen by another.
- **A queue.** When the PC is short of memory, agents wait in order.
- **A catalog.** Agents ask for what they need: Play Store, Android version, root or tablet.
- **A hook for Claude Code.** It refuses `adb`, Flutter, Gradle and mobile-mcp commands on an emulator that the agent has not
  reserved, and says how to reserve one.
- **AVD cleanup.** At most 2 AVDs of each type: the lowest and the latest Android version. Nothing is deleted without your yes.
- **Game mode.** One click closes all emulators after 2 minutes and keeps them off until you switch it back.

**No room on your PC, or want it free?** The sister skill
[colab-android-emulator](https://github.com/calvin-iyer/colab-android-emulator) runs emulators on Google Colab instead. When an
agent has waited 15 minutes, this skill suggests it.

## Requirements

- One of:
  - Windows, with Windows Hypervisor Platform switched on, and [Git for Windows](https://git-scm.com/downloads/win) for the hook
  - Linux, with permission to use `/dev/kvm`
  - macOS. A Mac with an Apple chip needs `arm64-v8a` system images; others are left out of the catalog
- Python 3.9 or later on `PATH`, as `python` on Windows and `python3` elsewhere. No packages are needed
- The Android SDK with the emulator (37.2 or later if you test Vulkan on Android 17), platform tools and command-line tools, and `ANDROID_HOME` set if it is not in the default folder
- At least one installed system image
- Memory: each emulator needs about 6 GB. On a 64 GB PC 10 GB stay free, on a 16 GB PC 2.6 GB

**What has been tested**

| | |
|---|---|
| Windows 11 | Real use by several agents. Emulator 36.6 and 37.3, Android 7, 10, 14, 15 (tablet), 16 and 17, with Gradle and Flutter tests |
| Linux (Ubuntu, x86_64) | Real emulators with Android 14 on GitHub's machines: reservations, two at once, the hook, release and game mode |
| macOS (Intel) | The same with one emulator |
| macOS (Apple chip) | Only the automated tests. GitHub's machines cannot run an emulator there, so [reports](https://github.com/calvin-iyer/local-android-emulators/issues) are welcome |

The mobile-mcp part of the hook has only been covered by the automated tests.

## Install in Claude Code

```
/plugin install local-android-emulators --marketplace calvin-iyer/local-android-emulators
```

This also switches on the hook. Restart open sessions so that they use it too.

**Then, before the first use:** if an AVD holds something you want to keep, such as a signed-in account, list it in
`.android/agent-emulators/protected.json` in your home folder. Listed AVDs are never copied, wiped or deleted.

```json
{ "My_AVD": "signed in to Play Games" }
```

For the game mode shortcuts on your desktop, ask Claude to "add the game mode shortcuts", or run `emu.py shortcuts`. On Linux they
also go into the applications menu, and some desktops ask you to allow a desktop shortcut once.

Then ask, for example, "run my instrumented tests on an emulator".

## Use without Claude Code

Other agents can use the same command. They pass a name and the ID of a process that lives as long as the agent:

```
python scripts/emu.py reserve --play --owner my-agent --pid 1234
python scripts/emu.py release --owner my-agent --pid 1234
```

| Command | Does |
|---|---|
| `reserve` | Waits for a place, starts an emulator and prints its serial. Options: `--play`, `--api`, `--root`, `--tablet`, `--window`, `--keep`, `--gpu software`, `--feature` |
| `release` | Closes your emulator |
| `status`, `catalog` | What runs, who waits, and which AVDs and images exist |
| `cleanup` | Lists AVDs above the limit; `--delete NAME` deletes them for good |
| `prepare AVD` | **Wipes** an AVD so that its copies are clean |
| `game on`, `game off` | Game mode |

[SKILL.md](SKILL.md) has the details.

## Good to know

- **The hook reads commands, not scripts.** A script that picks its own emulator is not stopped.
- **Game mode closes every emulator,** also ones you started yourself, for example from Android Studio.
- **AVDs are created when needed.** If an installed image has no AVD and its type has fewer than 2, `reserve` creates one. It
  never downloads an image.
- **A third Android version** of a type is possible if you allow it in `extra.json`, next to `protected.json`:
  `{ "agents_phone_google_api_34": "our main test version" }`. The refusal of `reserve --api 34` prints the name to use.
- **Limits** such as 4 emulators at once are at the top of [scripts/leases.py](scripts/leases.py).

## What it leaves on your computer

- Reservations and settings in `.android/agent-emulators` in your home folder
- Data of running copies in `agent-emulators-tmp`, next to your AVD folder. It is removed when an emulator closes, except the
  logs of the last 10 emulators that ended by themselves
- AVDs it created, named `agents_...`

It sends nothing to its author, has no analytics and makes no network requests of its own.

How it works and what was measured: [docs/design.md](docs/design.md).

Not affiliated with Google.

[MIT licence](LICENSE)
