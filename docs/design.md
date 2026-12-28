# Design

## Purpose

Several coding agents on one PC used the same Android emulators. They installed over each other's apps, waited on each other for
hours, and followed notes that hard-code `emulator-5554`. This skill gives every agent its own emulator, makes agents wait in
order when the PC is full, and lets the user turn all emulators off.

**It has failed if** an agent's emulator is closed or changed by another agent, a protected AVD is wiped, or an emulator starts
during game mode.

## Approaches

| | Approach | Trade-off |
|---|---|---|
| **Chosen** | One command, state in a small database, no background program | Abandoned emulators are noticed at the next call, not at once |
| | Background service | Reacts at once, but needs auto-start, uses resources during games, and blocks everyone if it fails |
| | Gradle managed devices | Do not work for Flutter runs or mobile-mcp |

## What was measured

On a 16-thread PC with 64 GB of RAM, Windows 11, emulator 36.6.11 and Windows Hypervisor Platform.

| Fact | Evidence |
|---|---|
| Several copies of one AVD can run together | Two `-read-only` copies ran at once. A file made in one was missing in the other, and the AVD's data file did not change |
| Each copy can have its own name | Extra `.ini` files pointing to one AVD folder. The console, `ro.boot.qemu.avd_name` and mobile-mcp all showed the separate names |
| mobile-mcp names devices by AVD name, not serial | Its calls use the AVD name as `device` |
| Starts must be one at a time | Of two starts at the same instant, one hung with no CPU use. Starting the second once the first was online worked |
| Start time | 27 to 41 s for a clean copy without a window |
| Memory | About 2.7 GB in use and 5.3 GB reserved per copy, although the AVD says 2 GB |
| Changed data goes to the temporary folder | So `TEMP` (`TMPDIR` on macOS and Linux) is set to a folder next to the AVDs |
| Android 7 crashes in most starts | Its kernel panics in `goldfish_dma_mmap`. With `-feature -GLDMA,-GLDMA2`, 8 of 8 starts worked, and 14 of 14 on emulator 37.3.10. The first two starts right after that update hung for an unknown reason |
| Vulkan on Android 17 crashes emulator 36.6.11 | With `-gpu host -feature Vulkan`, `cmd gpu vkjson` ended the emulator with `FATAL: Unhandled V`. Android 14 was fine, and so were both with emulators 37.2.13 and 37.3.10. `-gpu host` alone gives no Vulkan device |
| A slow start looks like a hung one | GitHub's Intel Mac was online after about 2 minutes and started after 10, always using about one CPU core. A hung start uses almost none. So a start is given up early only if it uses less than 0.2 of a core |
| Drawing in software can crash the emulator | On emulator 37.3.10 a Flutter test ended it with `0xc0000005` on Android 14 and 17, without a crash report or a line in the log. It happened with `swiftshader_indirect`, `lavapipe` and, in 1 of 2 runs, `swangle`; the driver name was SwiftShader each time. With `host` the test passed. So the graphics card is the default, and software is used only if there is none (also on a Mac that is a virtual machine) or the first try fails |
| `sys.boot_completed` comes before the screen is drawn | Android 7 screenshots were black for about 1 s. So "ready" also waits for the home or lock screen |

## Differences between systems

`machine.py` holds what is the same everywhere. `system_windows.py` and `system_posix.py` hold the rest.

| | Windows | macOS and Linux |
|---|---|---|
| Emulator process | Starts qemu as a child process | Turns into qemu and keeps its process ID |
| Ended process whose parent has not noticed | Not listed | Still listed as a zombie, so it is treated as ended |
| Port of a closed emulator | Free at once | Lingers for a minute, so the check allows reuse |
| Start time of a process | Exact | Whole seconds on macOS, and calculated from the clock on Linux. So 3 seconds of difference are accepted |
| Shortcut | Knows the user's variables | Does not, so the Android folders are written into it |

## Rules

**Reservations**
- Each one gets a name such as `lease-my-app-3f2a`, a free port from 5560 to 5584, and a clean `-read-only` copy.
  Ports are used in turn, so that a script that still holds an old serial does not reach the next owner.
  5554 and 5556 stay unused, so old notes that name them fail instead of reaching another agent's device.
- The owner is the Claude session, found through `CLAUDE_CODE_SESSION_ID` and `CLAUDE_PID`. Other agents pass `--owner` and `--pid`.
- A reservation ends with `release`, when the owner's process is gone, or after 30 minutes without a device command.
- Subagents share their session's reservation. For another device they pass `--label`.

- An emulator that ended by itself leaves its log, and on Windows its exit code, in `agent-emulators-tmp/ended-by-itself`. The last
  10 are kept. On Windows a small process waits beside each emulator to note the code.

**Protected AVDs** are never wiped, deleted or copied. They run as themselves, keep their data, serve one agent at a time and are
shut down normally.

**Limits:** at most 4 emulators. A new one starts only if enough RAM and reservable memory stay free, counting 6 GB for the new
one. Emulators started outside the skill count too.

**Queue:** first come, first served, except that an agent interrupted by game mode goes to the front. An agent whose need can be
met may pass one that waits for a busy protected AVD. `reserve` returns after at most 9 minutes with its place in the queue, and
the same command continues the wait, because agent commands have a time limit.

**AVD limit:** type means services plus form. Each type keeps 2 AVDs, the lowest and the latest Android version. Protected AVDs
and extra versions that the user listed in `extra.json` come on top.

**Hook**
- Blocks `adb`, `flutter`, Gradle and mobile-mcp commands whose device is not reserved by this session, or that name no device.
- Blocks direct emulator starts, `adb kill-server`, and killing emulator processes.
- Allows device lists, physical phones, and devices on other adb ports.
- If the hook itself fails, the command is allowed and the failure is logged, so a bug here cannot stop all work.
- It reads the command, not the scripts that the command runs.

**Game mode** blocks new emulators at once and closes all emulators after 2 minutes. It survives a restart and stays on until it
is switched off.

## Tests

`test_leases.py` uses a fake PC. `test_system.py` checks memory, processes, ports and shortcuts of the real computer.
`real_emulator.py` runs real emulators on a test machine, from the first reservation to game mode. Each rule in `leases.py` was removed once to see that a test then fails.
