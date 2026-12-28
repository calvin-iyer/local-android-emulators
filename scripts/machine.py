"""Everything that touches Windows, adb and the Android SDK. Tests replace Machine with a fake one."""
import ctypes
import os
import re
import shutil
import socket
import stat
import subprocess
import time
from ctypes import wintypes
from pathlib import Path

SDK = Path(os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
           or Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk")
AVD_HOME = Path(os.environ.get("ANDROID_AVD_HOME") or Path.home() / ".android" / "avd")
NO_WINDOW = 0x08000000
NEW_GROUP = 0x00000200
SERVICES = {"google_apis_playstore": "play", "google_apis": "google"}

kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.OpenProcess.restype = wintypes.HANDLE
kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel.CloseHandle.argtypes = [wintypes.HANDLE]
kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]


class MemoryStatus(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
        (name, ctypes.c_ulonglong) for name in ("total", "free", "total_commit", "free_commit", "a", "b", "c")]


class ProcessEntry(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                ("name", wintypes.WCHAR * 260)]


kernel.Process32FirstW.argtypes = kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]


def ini(path):
    """Read a 'key=value' file. Some of these have spaces around '='."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    return {k.strip(): v.strip() for k, sep, v in (line.partition("=") for line in lines) if sep}


def folder_size(folder):
    return sum(f.stat().st_size for f in folder.rglob("*") if f.is_file())


class Machine:
    avd_home = AVD_HOME
    tmp = AVD_HOME.parent / "agent-emulators-tmp"  # the emulator keeps all changed data here, which can be many GB

    def now(self):
        return time.time()

    def sleep(self, seconds):
        time.sleep(seconds)

    def memory(self):
        """Free RAM and free reservable memory (RAM plus page file), in GB."""
        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        kernel.GlobalMemoryStatusEx(ctypes.byref(status))
        return status.free / 2**30, status.free_commit / 2**30

    def total_memory(self):
        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        kernel.GlobalMemoryStatusEx(ctypes.byref(status))
        return status.total / 2**30

    def started(self, pid):
        """When this process started, or None if it is not running. Tells a process from a later one with the same id."""
        handle = kernel.OpenProcess(0x1000, False, pid or 0)
        if not handle:
            return None
        try:
            code, times = wintypes.DWORD(), [wintypes.FILETIME() for _ in range(4)]
            kernel.GetExitCodeProcess(handle, ctypes.byref(code))
            if code.value != 259 or not kernel.GetProcessTimes(handle, *map(ctypes.byref, times)):
                return None
            return ((times[0].dwHighDateTime << 32) + times[0].dwLowDateTime) / 1e7 - 11644473600
        finally:
            kernel.CloseHandle(handle)

    def processes(self):
        snapshot, found = kernel.CreateToolhelp32Snapshot(2, 0), {}
        entry = ProcessEntry()
        entry.size = ctypes.sizeof(entry)
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            found[entry.pid] = (entry.parent, entry.name.lower())
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
        kernel.CloseHandle(snapshot)
        return found

    def adb(self, *args, serial=None, timeout=15):
        """Output of an adb command on this computer's own server, or '' if it failed."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("ANDROID_ADB_SERVER") and k != "ANDROID_SERIAL"}
        command = [str(SDK / "platform-tools" / "adb.exe"), *(["-s", serial] if serial else []), *args]
        try:
            return subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  timeout=timeout, env=env, creationflags=NO_WINDOW).stdout.strip()
        except (subprocess.TimeoutExpired, OSError):
            return ""

    def online(self):
        """Serials of emulators that adb can talk to."""
        return re.findall(r"^(emulator-\d+)\s+device\b", self.adb("devices"), re.M)

    def avd_of(self, serial):
        return (self.adb("emu", "avd", "name", serial=serial).splitlines() or [""])[0].strip()

    def booted(self, serial):
        """Started, with the home or lock screen drawn. Just after 'boot completed' the screen is still black."""
        if self.adb("shell", "getprop", "sys.boot_completed", serial=serial) != "1":
            return False
        focus = re.findall(r"mCurrentFocus=Window\{(.*)\}", self.adb("shell", "dumpsys", "window", serial=serial))
        return any("FallbackHome" not in window and "KeyguardScrim" not in window for window in focus)

    def port_free(self, port):
        for p in (port, port + 1):
            with socket.socket() as s:
                try:
                    s.bind(("127.0.0.1", p))
                except OSError:
                    return False
        return True

    def launch(self, name, port, flags, window=False):
        """Start an emulator that outlives this process. Returns its process id."""
        tmp = self.tmp / name
        tmp.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "TEMP": str(tmp), "TMP": str(tmp), "ANDROID_AVD_HOME": str(self.avd_home)}
        command = [str(SDK / "emulator" / "emulator.exe"), "-avd", name, "-port", str(port), "-no-audio", "-no-boot-anim",
                   *([] if window else ["-no-window"]), *flags]
        with open(tmp / "emulator.log", "w") as log:
            return subprocess.Popen(command, env=env, cwd=tmp, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    creationflags=NO_WINDOW | NEW_GROUP).pid

    def log(self, name):
        try:
            return (self.tmp / name / "emulator.log").read_text(errors="replace")[-1500:]
        except OSError:
            return "(no log)"

    def kill(self, pid):
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, creationflags=NO_WINDOW)

    def add_name(self, name, avd):
        """A second name for an AVD. The device then reports this name, so tools can tell copies apart."""
        source = ini(self.avd_home / f"{avd}.ini")
        (self.avd_home / f"{name}.ini").write_text(
            f"avd.ini.encoding=UTF-8\npath={source['path']}\ntarget={source.get('target', '')}\n", encoding="utf-8")

    def forget(self, name):
        """Remove the extra name and the temporary data of a closed copy."""
        if name.startswith("lease-"):
            (self.avd_home / f"{name}.ini").unlink(missing_ok=True)
        shutil.rmtree(self.tmp / name, ignore_errors=True)

    def images(self):
        found = []
        for file in sorted((SDK / "system-images").glob("*/*/*/source.properties")):
            info = ini(file)
            folder = file.parent
            tags = info.get("SystemImage.TagId", folder.parent.name).split(",")
            services = next((SERVICES[t] for t in tags if t in SERVICES), "none")
            found.append({
                "package": ";".join(["system-images", *folder.relative_to(SDK / "system-images").parts]),
                "api": folder.parts[-3].removeprefix("android-"), "services": services,
                "form": "tablet" if any("tablet" in t for t in [*tags, folder.parent.name]) else "phone",
                "abi": info.get("SystemImage.Abi", folder.name), "root": services != "play",
            })
        return found

    def avds(self):
        images, found = {i["package"]: i for i in self.images()}, []
        for file in sorted(self.avd_home.glob("*.ini")):
            if file.stem.startswith("lease-"):
                continue
            folder = Path(ini(file).get("path", ""))
            config = ini(folder / "config.ini")
            package = ";".join(re.split(r"[\\/]+", config.get("image.sysdir.1", "").strip("\\/")))
            image = images.get(package)
            if image:
                found.append({**image, "name": file.stem, "folder": str(folder),
                              "screen": f"{config.get('hw.lcd.width')}x{config.get('hw.lcd.height')}"})
        return found

    def size(self, avd):
        return folder_size(Path(avd["folder"])) / 2**30

    def create_avd(self, name, image):
        device = "medium_tablet" if image["form"] == "tablet" else "pixel_6"
        env = {**os.environ, "ANDROID_AVD_HOME": str(self.avd_home)}
        result = subprocess.run([str(SDK / "cmdline-tools" / "latest" / "bin" / "avdmanager.bat"), "create", "avd", "-n", name,
                                 "-k", image["package"], "-d", device], input="no\n", capture_output=True, text=True,
                                timeout=120, env=env, creationflags=NO_WINDOW)
        if not (self.avd_home / f"{name}.ini").exists():
            raise OSError(f"avdmanager could not create the AVD:\n{result.stdout[-500:]}{result.stderr[-500:]}")

    def delete_avd(self, avd):
        folder = Path(avd["folder"])
        if folder.suffix != ".avd" or not (folder / "config.ini").exists():
            raise OSError(f"{folder} does not look like an AVD, so it was not deleted")
        def writable(remove, path, error):  # the emulator marks some of its files read-only
            if not isinstance(error, PermissionError):
                raise error
            os.chmod(path, stat.S_IWRITE)
            remove(path)
        shutil.rmtree(folder, onexc=writable)
        (self.avd_home / f"{avd['name']}.ini").unlink()

    def drop_snapshots(self, avd):
        """Saved states of an AVD that is being wiped. They hold the old data."""
        shutil.rmtree(Path(avd["folder"]) / "snapshots", ignore_errors=True)

    def notify(self, text):
        script = r"""
$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(1)
$t = $x.GetElementsByTagName('text')
$null = $t.Item(0).AppendChild($x.CreateTextNode('Android emulators')); $null = $t.Item(1).AppendChild($x.CreateTextNode($env:EMU_TEXT))
$id = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id).Show([Windows.UI.Notifications.ToastNotification]::new($x))
"""
        try:
            subprocess.run(["powershell.exe", "-NoProfile", "-Command", script], env={**os.environ, "EMU_TEXT": text},
                           capture_output=True, timeout=20, creationflags=NO_WINDOW)
        except (subprocess.TimeoutExpired, OSError):
            pass
