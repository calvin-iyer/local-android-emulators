"""Runs real emulators through the whole life of a reservation. For a test machine only: it switches game mode on and
closes every emulator. Needs the Android SDK, a system image and hardware acceleration. Takes about 10 minutes on Linux."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

if os.environ.get("CI") != "true":
    sys.exit("This closes every emulator on the computer, so it runs only where CI=true.")

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
from machine import SDK, Machine, system

pc = Machine()
ENV = {**os.environ, "CLAUDE_CODE_SESSION_ID": "mine", "CLAUDE_PID": str(os.getpid())}


def emu(*args, ok=(0,)):
    begin = time.time()
    result = subprocess.run([sys.executable, str(SCRIPTS / "emu.py"), *args], env=ENV, capture_output=True, text=True, timeout=900)
    print(f"$ emu.py {' '.join(args)}   ({time.time() - begin:.0f} s, exit {result.returncode})\n{result.stdout}{result.stderr}", flush=True)
    assert result.returncode in ok
    return result.stdout


def reserve(*args):
    while True:
        answer = json.loads(emu("reserve", "--json", *args, ok=(0, 3)))
        if answer["state"] == "ready":
            return answer


def hook(command, session="mine", pid=None):
    event = {"tool_name": "Bash", "tool_input": {"command": command}, "session_id": session}
    env = {**ENV, "CLAUDE_CODE_SESSION_ID": session, "CLAUDE_PID": str(pid or os.getpid())}
    answer = subprocess.run([sys.executable, str(SCRIPTS / "hook.py")], input=json.dumps(event), env=env, capture_output=True, text=True).stdout
    return "deny" in answer


def users_of(folder):
    """Programs that have this folder as their temporary folder (Linux)."""
    found = {}
    for file in Path("/proc").glob("[0-9]*/environ"):
        try:
            if f"TMPDIR={folder}\0".encode() in file.read_bytes():
                found[int(file.parent.name)] = (file.parent / "cmdline").read_bytes().replace(b"\0", b" ").decode()[:300]
        except OSError:
            pass
    return found


def qemus():
    return [pid for pid, (_, name) in pc.processes().items() if name.startswith("qemu-system")]


print(f"RAM free {pc.memory()[0]:.1f} of {pc.total_memory():.1f} GB, ARM: {system.is_arm()}, SDK: {SDK}")
emu("catalog")
one = reserve("--label", "one")
print({pid: p for pid, p in pc.processes().items() if "qemu" in p[1] or "emulator" in p[1]})
assert len(qemus()) == 1 and json.loads(emu("status", "--json"))["outside_count"] == 0, "its own emulator counts as an outsider"
assert pc.adb("shell", "getprop", "sys.boot_completed", serial=one["serial"]) == "1"
assert pc.avd_of(one["serial"]) == one["name"]
command = f"adb -s {one['serial']} shell ls"
assert not hook(command)
stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
assert hook(command, "other", stranger.pid)
assert hook(f"kill {qemus()[0]}") and hook("pkill -f qemu")
stranger.kill()

SLOW = sys.platform == "darwin"  # GitHub's Mac has memory for one emulator, and needs 10 minutes per start
if not SLOW:
    two = reserve("--label", "two")
    assert len(qemus()) == 2 and one["serial"] != two["serial"]
    pc.adb("shell", "touch", "/data/local/tmp/only-in-one", serial=one["serial"])
    assert "only-in-one" in pc.adb("shell", "ls", "/data/local/tmp", serial=one["serial"])
    assert "only-in-one" not in pc.adb("shell", "ls", "/data/local/tmp", serial=two["serial"])
    print("Data next to the AVDs:", {f.name: sum(x.stat().st_size for x in f.rglob("*") if x.is_file()) >> 20 for f in pc.tmp.iterdir()}, "MB")
    assert any(f.name.endswith(".qcow2") or f.stat().st_size > 2**20 for f in (pc.tmp / one["name"]).rglob("*") if f.is_file())

    folder = pc.tmp / two["name"]
    print("Programs:", users_of(folder), "\nFiles:", [str(f.relative_to(folder)) for f in folder.rglob("*")], flush=True)
    emu("release", "--label", "two")
    for _ in range(12):
        print(f"{time.time():.1f}", folder.exists() and [folder.stat().st_mtime, *folder.rglob("*")], users_of(folder), flush=True)
        time.sleep(0.5)
    left = [str(f) for f in (pc.tmp / two["name"]).rglob("*")]
    sockets = subprocess.run("(ss -tanp || netstat -anp tcp) 2>/dev/null | grep -E '556[0-9]'", shell=True, capture_output=True, text=True).stdout
    print("Left behind:", left, "\nSockets:\n" + sockets, "\nProcesses:", {pid: p for pid, p in pc.processes().items() if p[0] == 1}, flush=True)
    assert len(qemus()) == 1
    assert not (pc.tmp / two["name"]).exists()
    assert pc.port_free(two["port"])

emu("game", "on")
assert "game mode" in json.loads(emu("reserve", "--json", "--wait", "5", ok=(3,)))["reason"]
end = time.time() + 200
while qemus() and time.time() < end:
    time.sleep(2)
assert not qemus(), "game mode left an emulator running"
emu("game", "off")
emu("release")
if not SLOW:
    reserve()
    emu("release")
    assert not qemus()
print("ALL OK")
