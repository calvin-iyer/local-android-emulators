"""What differs on macOS and Linux: memory, processes, notifications and desktop shortcuts."""
import calendar
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

MAC = sys.platform == "darwin"
QUIET = {}
DETACHED = {"start_new_session": True}  # else it ends together with the agent's command
SDK = Path.home() / ("Library/Android/sdk" if MAC else "Android/Sdk")
ADB, EMULATOR, AVDMANAGER = "adb", "emulator", "avdmanager"
TEMP_VARIABLES = ("TMPDIR", "ANDROID_TMP")
REUSE_PORT = True  # else a port stays taken for a minute after its emulator closed


def output(*command):
    env = {**os.environ, "LC_ALL": "C", "TZ": "UTC"}
    return subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=20, env=env).stdout


def parse_meminfo(text):
    """Free and total memory from Linux's /proc/meminfo, in bytes: (RAM, RAM plus swap, total RAM)."""
    kb = {name: int(value) for name, value in re.findall(r"^(\w+):\s+(\d+)", text, re.M)}
    return tuple(1024 * n for n in (kb["MemAvailable"], kb["MemAvailable"] + kb.get("SwapFree", 0), kb["MemTotal"]))


def parse_vm_stat(text):
    """RAM that macOS can give to a new program, in bytes."""
    size = int(re.search(r"page size of (\d+)", text)[1])
    return size * sum(int(n) for n in re.findall(r"^Pages (?:free|inactive|speculative):\s+(\d+)", text, re.M))


def memory():
    """Free RAM and free reservable memory, in bytes."""
    if MAC:
        free = parse_vm_stat(output("vm_stat"))
        return free, free + shutil.disk_usage("/").free  # macOS makes swap files as needed
    return parse_meminfo(Path("/proc/meminfo").read_text())[:2]


def total_memory():
    return int(output("sysctl", "-n", "hw.memsize")) if MAC else parse_meminfo(Path("/proc/meminfo").read_text())[2]


def parse_stat(text):
    """State, parent, start (after boot) and used CPU, in clock ticks, from /proc/PID/stat. Its name field may hold spaces and brackets."""
    fields = text[text.rindex(")") + 2:].split()
    return fields[0], int(fields[1]), int(fields[19]), int(fields[11]) + int(fields[12])


def parse_ps_start(text):
    """Start time from 'ps -o stat=,lstart=', or None if the process has ended."""
    state, _, start = text.strip().partition(" ")
    if not start or state.startswith("Z"):
        return None
    return calendar.timegm(time.strptime(" ".join(start.split()), "%a %b %d %H:%M:%S %Y"))


def started(pid):
    if not pid:
        return None
    if MAC:
        return parse_ps_start(output("ps", "-o", "stat=,lstart=", "-p", str(pid)))
    try:
        state, _, ticks, _ = parse_stat(Path(f"/proc/{pid}/stat").read_text(errors="replace"))
    except OSError:
        return None
    if state in "ZX":  # ended, but its parent has not noticed
        return None
    boot = int(re.search(r"^btime (\d+)", Path("/proc/stat").read_text(), re.M)[1])
    return boot + ticks / os.sysconf("SC_CLK_TCK")


def parse_ps_time(text):
    """Seconds from the CPU time that ps prints, such as 1:02.50 or 1:02:03."""
    seconds = 0
    for part in text.strip().split(":"):
        seconds = seconds * 60 + float(part or 0)
    return seconds


def cpu(pid):
    """CPU seconds that a process has used."""
    if MAC:
        return parse_ps_time(output("ps", "-o", "time=", "-p", str(pid)))
    try:
        return parse_stat(Path(f"/proc/{pid}/stat").read_text(errors="replace"))[3] / os.sysconf("SC_CLK_TCK")
    except OSError:
        return 0


def program(path):
    """The name of a program. Claude Code's own file is named after its version."""
    path = path.replace(" (deleted)", "")
    return "claude" if "/claude/versions/" in path else path.rsplit("/", 1)[-1].lstrip("-").lower()


def processes():
    found = {}
    if MAC:
        for line in output("ps", "-axo", "pid=,ppid=,stat=,comm=").splitlines():
            pid, parent, state, path = (line.split(None, 3) + [""])[:4]
            if not state.startswith("Z"):
                found[int(pid)] = (int(parent), program(path))
        return found
    for folder in Path("/proc").iterdir():
        if folder.name.isdigit():
            try:
                state, parent, _, _ = parse_stat((folder / "stat").read_text(errors="replace"))
                name = (folder / "comm").read_text(errors="replace").strip()
                if name != "claude":
                    try:
                        name = os.readlink(folder / "exe")  # 'comm' is cut off after 15 characters
                    except OSError:  # another user's
                        pass
            except (OSError, ValueError):
                continue
            if state not in "ZX":
                found[int(folder.name)] = (parent, program(name))
    return found


def kill(pid):
    """End a program. An emulator leads its own process group, so its helpers end too. Else its netsimd writes a last report
    into the folder that was just removed."""
    try:
        if os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def has_gpu():
    """Whether there is a graphics card that this user may use. A Mac that is a virtual machine has none."""
    if MAC:
        return output("sysctl", "-n", "kern.hv_vmm_present").strip() != "1"
    return any(os.access(card, os.R_OK | os.W_OK) for card in Path("/dev/dri").glob("renderD*"))


def is_arm():
    if MAC:  # Python itself may run translated, and then says x86_64
        return output("sysctl", "-n", "hw.optional.arm64").strip() == "1"
    return platform.machine().lower() in ("arm64", "aarch64")


def notify(text):
    if MAC:
        script = 'on run argv\ndisplay notification (item 1 of argv) with title "Android emulators"\nend run'
        subprocess.run(["osascript", "-e", script, text], capture_output=True, timeout=20)
    else:
        subprocess.run(["notify-send", "Android emulators", text], capture_output=True, timeout=20)


def desktop_entry(mode, command):
    """A Linux .desktop file. Exec has its own quoting, inside the file format's escaping."""
    words = " ".join('"' + re.sub(r'(["`$\\])', r"\\\1", word).replace("%", "%%") + '"' for word in command)
    words = words.replace("\\", "\\\\")
    icon = "input-gaming" if mode == "on" else "phone"
    return (f"[Desktop Entry]\nType=Application\nName=Game mode {mode}\nComment=Android emulators: game mode {mode}\n"
            f"Exec={words}\nIcon={icon}\nTerminal=false\n")


def applescript(command):
    line = " ".join(map(shlex.quote, command)) + " >/dev/null 2>&1 &"
    return 'do shell script "' + line.replace("\\", "\\\\").replace('"', '\\"') + '"'


def shortcuts(script, settings):
    """Programs started from the desktop do not get the terminal's variables, so 'settings' holds the Android folders."""
    made = []
    for mode in ("on", "off"):
        command = ["/usr/bin/env", *(f"{k}={v}" for k, v in settings.items()), sys.executable, str(script), "game", mode]
        if MAC:
            target = Path.home() / "Desktop" / f"Game mode {mode}.app"
            subprocess.run(["osacompile", "-o", str(target), "-e", applescript(command)], check=True, capture_output=True)
            made.append(str(target))
            continue
        folders = [Path.home() / ".local/share/applications"]
        if shutil.which("xdg-user-dir"):
            desktop = Path(output("xdg-user-dir", "DESKTOP").strip())
            if desktop.is_dir() and desktop != Path.home():
                folders.append(desktop)
        for folder in folders:
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / f"game-mode-{mode}.desktop"
            target.write_text(desktop_entry(mode, command), encoding="utf-8")
            target.chmod(0o755)
            made.append(str(target))
    return made
