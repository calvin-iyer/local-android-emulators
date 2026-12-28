"""Everything that touches the computer, adb and the Android SDK. Tests replace Machine with a fake one."""
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    import system_windows as system
else:
    import system_posix as system

SDK = Path(os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or system.SDK)


def avd_folder(variables):
    """Where the AVDs are. The variables are the ones that the emulator itself reads."""
    if variables.get("ANDROID_AVD_HOME"):
        return Path(variables["ANDROID_AVD_HOME"])
    for name in ("ANDROID_USER_HOME", "ANDROID_EMULATOR_HOME"):
        if variables.get(name) and (Path(variables[name]) / "avd").is_dir():
            return Path(variables[name]) / "avd"
    return Path.home() / ".android" / "avd"


AVD_HOME = avd_folder(os.environ)
KEPT_LOGS = 10
MEANINGS = {"0xc0000005": " (access violation: the emulator crashed)", "0x1": " (it was ended by another program, or it gave up with an error)"}
SERVICES = {"google_apis_playstore": "play", "google_apis": "google"}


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
        """Free RAM and free reservable memory, in GB."""
        return tuple(n / 2**30 for n in system.memory())

    def total_memory(self):
        return system.total_memory() / 2**30

    def started(self, pid):
        """When this process started, or None if it is not running. Tells a process from a later one with the same id."""
        return system.started(pid)

    def processes(self):
        """Running processes: id -> (parent's id, program name in lower case)."""
        return system.processes()

    def cpu(self, pid):
        """CPU seconds that this process has used."""
        return system.cpu(pid)

    def has_gpu(self):
        return system.has_gpu()

    def adb(self, *args, serial=None, timeout=15):
        """Output of an adb command on this computer's own server, or '' if it failed."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("ANDROID_ADB_SERVER") and k != "ANDROID_SERIAL"}
        command = [str(SDK / "platform-tools" / system.ADB), *(["-s", serial] if serial else []), *args]
        try:
            return subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  timeout=timeout, env=env, **system.QUIET).stdout.strip()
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
                if system.REUSE_PORT:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    s.bind(("127.0.0.1", p))
                except OSError:
                    return False
        return True

    def launch(self, name, port, flags, window=False):
        """Start an emulator that outlives this process. Returns its process id."""
        tmp = self.tmp / name
        tmp.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, **{name: str(tmp) for name in system.TEMP_VARIABLES}, "ANDROID_AVD_HOME": str(self.avd_home)}
        command = [str(SDK / "emulator" / system.EMULATOR), "-avd", name, "-port", str(port), "-no-audio", "-no-boot-anim",
                   *([] if window else ["-no-window"]), *flags]
        (tmp / "exit-code.txt").unlink(missing_ok=True)
        with open(tmp / "emulator.log", "w") as log:
            pid = subprocess.Popen(command, env=env, cwd=tmp, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   **system.DETACHED).pid
        if hasattr(system, "wait_for_end"):
            subprocess.Popen([sys.executable, str(Path(__file__).with_name("emu.py")), "_watch", name, str(pid)], cwd=self.tmp,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **system.DETACHED)
        return pid

    def log(self, name):
        try:
            return (self.tmp / name / "emulator.log").read_text(errors="replace")[-1500:]
        except OSError:
            return "(no log)"

    def record_exit(self, name, pid):
        """Runs beside an emulator (Windows only) and notes its exit code, which nobody can ask for afterwards."""
        code = system.wait_for_end(pid)
        if code is not None and (self.tmp / name).is_dir():
            (self.tmp / name / "exit-code.txt").write_text(f"{code:#x}")

    def keep_evidence(self, name):
        """Save the log of an emulator that ended by itself. Returns what is known, for the agent."""
        source, target = self.tmp / name, self.tmp / "ended-by-itself" / name
        try:
            target.mkdir(parents=True, exist_ok=True)
            for _ in range(20):  # the note about the exit code may still be on its way
                if (source / "exit-code.txt").exists() or not hasattr(system, "wait_for_end"):
                    break
                time.sleep(0.1)
            for file in ("emulator.log", "exit-code.txt"):
                if (source / file).exists():
                    shutil.copy(source / file, target / file)
            for old in sorted(target.parent.iterdir(), key=lambda f: f.stat().st_mtime)[:-KEPT_LOGS]:
                shutil.rmtree(old, ignore_errors=True)
            code = target / "exit-code.txt"
            text = f" Its exit code was {code.read_text()}{MEANINGS.get(code.read_text(), '')}." if code.exists() else ""
            return f"{text} Its log: {target / 'emulator.log'}"
        except OSError:
            return ""

    def kill(self, pid):
        system.kill(pid)

    def add_name(self, name, avd):
        """A second name for an AVD. The device then reports this name, so tools can tell copies apart."""
        source = ini(self.avd_home / f"{avd}.ini")
        (self.avd_home / f"{name}.ini").write_text(
            f"avd.ini.encoding=UTF-8\npath={source['path']}\ntarget={source.get('target', '')}\n", encoding="utf-8")

    def forget(self, name):
        """Remove the extra name and the temporary data of a closed copy."""
        if name.startswith("lease-"):
            (self.avd_home / f"{name}.ini").unlink(missing_ok=True)
        for _ in range(30):  # helpers of the emulator still write here while they end
            shutil.rmtree(self.tmp / name, ignore_errors=True)
            if not (self.tmp / name).exists():
                break
            time.sleep(0.1)
        self.sweep()

    def sweep(self):
        """Remove folders of copies that are gone. The netsimd of an emulator that crashed writes a last report after 'forget'."""
        for folder in self.tmp.glob("lease-*"):
            if not (self.avd_home / f"{folder.name}.ini").exists() and time.time() - folder.stat().st_mtime > 60:
                shutil.rmtree(folder, ignore_errors=True)

    def images(self):
        """Installed system images that can run on this computer's processor."""
        found, usable = [], ("arm64-v8a",) if system.is_arm() else ("x86_64", "x86")
        for file in sorted((SDK / "system-images").glob("*/*/*/source.properties")):
            info = ini(file)
            folder = file.parent
            if info.get("SystemImage.Abi", folder.name) not in usable:
                continue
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
        self.avd_home.mkdir(parents=True, exist_ok=True)  # else avdmanager silently uses another folder
        device = "medium_tablet" if image["form"] == "tablet" else "pixel_6"
        env = {**os.environ, "ANDROID_AVD_HOME": str(self.avd_home)}
        result = subprocess.run([str(SDK / "cmdline-tools" / "latest" / "bin" / system.AVDMANAGER), "create", "avd", "-n", name,
                                 "-k", image["package"], "-d", device], input="no\n", capture_output=True, text=True,
                                timeout=120, env=env, **system.QUIET)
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
        if sys.version_info >= (3, 12):
            shutil.rmtree(folder, onexc=writable)
        else:
            shutil.rmtree(folder, onerror=lambda remove, path, info: writable(remove, path, info[1]))
        (self.avd_home / f"{avd['name']}.ini").unlink()

    def drop_snapshots(self, avd):
        """Saved states of an AVD that is being wiped. They hold the old data."""
        shutil.rmtree(Path(avd["folder"]) / "snapshots", ignore_errors=True)

    def notify(self, text):
        try:
            system.notify(text)
        except (subprocess.TimeoutExpired, OSError):  # for example a Linux without notify-send
            pass

    def shortcuts(self, script):
        return system.shortcuts(script, {"ANDROID_HOME": str(SDK), "ANDROID_AVD_HOME": str(self.avd_home)})
