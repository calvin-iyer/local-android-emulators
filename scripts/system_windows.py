"""What differs on Windows: memory, processes, notifications and desktop shortcuts."""
import ctypes
import os
import shutil
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path

NO_WINDOW = 0x08000000
NEW_GROUP = 0x00000200
QUIET = {"creationflags": NO_WINDOW}  # for commands whose output is read
DETACHED = {"creationflags": NO_WINDOW | NEW_GROUP}  # for programs that outlive this one
SDK = Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk"
ADB, EMULATOR, AVDMANAGER = "adb.exe", "emulator.exe", "avdmanager.bat"
TEMP_VARIABLES = ("TEMP", "TMP")
REUSE_PORT = False  # on Windows this would allow a port that another program listens on

kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.OpenProcess.restype = wintypes.HANDLE
kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel.CloseHandle.argtypes = [wintypes.HANDLE]
kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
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


def memory_status():
    status = MemoryStatus()
    status.length = ctypes.sizeof(status)
    kernel.GlobalMemoryStatusEx(ctypes.byref(status))
    return status


def memory():
    """Free RAM and free reservable memory (RAM plus page file), in bytes."""
    status = memory_status()
    return status.free, status.free_commit


def total_memory():
    return memory_status().total


def wait_for_end(pid):
    """Wait until a process ends. Returns its exit code, or None if it cannot be told."""
    handle = kernel.OpenProcess(0x00101000, False, pid)
    if not handle:
        return None
    try:
        code = wintypes.DWORD()
        kernel.WaitForSingleObject(handle, 0xFFFFFFFF)
        return code.value if kernel.GetExitCodeProcess(handle, ctypes.byref(code)) else None
    finally:
        kernel.CloseHandle(handle)


def process_times(pid):
    """Start time and used CPU seconds, or None if the process is not running."""
    handle = kernel.OpenProcess(0x1000, False, pid or 0)
    if not handle:
        return None
    try:
        code, times = wintypes.DWORD(), [wintypes.FILETIME() for _ in range(4)]
        kernel.GetExitCodeProcess(handle, ctypes.byref(code))
        if code.value != 259 or not kernel.GetProcessTimes(handle, *map(ctypes.byref, times)):
            return None
        begin, _, in_kernel, in_program = (((t.dwHighDateTime << 32) + t.dwLowDateTime) / 1e7 for t in times)
        return begin - 11644473600, in_kernel + in_program
    finally:
        kernel.CloseHandle(handle)


def started(pid):
    return (process_times(pid) or (None,))[0]


def cpu(pid):
    return (process_times(pid) or (0, 0))[1]


def processes():
    snapshot, found = kernel.CreateToolhelp32Snapshot(2, 0), {}
    entry = ProcessEntry()
    entry.size = ctypes.sizeof(entry)
    more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
    while more:
        found[entry.pid] = (entry.parent, entry.name.lower())
        more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    kernel.CloseHandle(snapshot)
    return found


def kill(pid):
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, **QUIET)


def has_gpu():
    return True  # if it cannot be used, the second try draws in software


def is_arm():
    return os.environ.get("PROCESSOR_ARCHITEW6432", os.environ.get("PROCESSOR_ARCHITECTURE", "")).upper() == "ARM64"


def notify(text):
    script = r"""
$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(1)
$t = $x.GetElementsByTagName('text')
$null = $t.Item(0).AppendChild($x.CreateTextNode('Android emulators')); $null = $t.Item(1).AppendChild($x.CreateTextNode($env:EMU_TEXT))
$id = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id).Show([Windows.UI.Notifications.ToastNotification]::new($x))
"""
    subprocess.run(["powershell.exe", "-NoProfile", "-Command", script], env={**os.environ, "EMU_TEXT": text},
                   capture_output=True, timeout=20, **QUIET)


def shortcuts(script, _settings):
    command = """
$shell = New-Object -ComObject WScript.Shell
foreach ($mode in 'on', 'off') {
  $s = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath('Desktop')) "Game mode $mode.lnk"))
  $s.TargetPath = $env:EMU_PYTHON; $s.Arguments = "`"$env:EMU_SCRIPT`" game $mode"
  $s.IconLocation = "$env:SystemRoot\\System32\\shell32.dll," + $(if ($mode -eq 'on') { 137 } else { 131 })
  $s.Description = "Android emulators: game mode $mode"; $s.Save(); $s.FullName
}"""
    env = {**os.environ, "EMU_PYTHON": shutil.which("pythonw") or sys.executable, "EMU_SCRIPT": str(script)}
    result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", command], env=env, capture_output=True, text=True)
    return result.stdout.split("\n")
