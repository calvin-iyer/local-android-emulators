"""Reserve local Android emulators, so that agents on one PC never share one. Run with --help."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from leases import OFFER_COLAB_AFTER, RESERVE_LIMIT, Leases, Owner, Refused
from machine import NEW_GROUP, NO_WINDOW, Machine

HERE = Path(__file__).resolve().parent
STATE = Path.home() / ".android" / "agent-emulators"
ME = f'python "{HERE / "emu.py"}"'


def open_leases():
    return Leases(Machine(), STATE, STATE / "protected.json")


def project_name():
    here = Path.cwd()
    return next((p for p in [here, *here.parents] if (p / ".git").exists()), here).name


def find_owner(machine, session=None, name=None, pid=None):
    """The agent that runs this: its Claude session, or --owner and --pid for other agents."""
    session = name or session or os.environ.get("CLAUDE_CODE_SESSION_ID")
    pid = pid or (None if name else int(os.environ.get("CLAUDE_PID") or 0))
    if not pid and not name:
        processes, at = machine.processes(), os.getpid()
        for _ in range(12):
            at, _name = processes.get(at, (0, ""))
            if processes.get(at, (0, ""))[1] == "claude.exe":
                pid = at
                break
    started = machine.started(pid) if pid else None
    return Owner(session, pid, started, project_name()) if session and started else None


def ago(machine, then):
    minutes = round((machine.now() - then) / 60)
    return f"{minutes} min" if minutes < 90 else f"{minutes / 60:.1f} h"


def show_ready(leases, lease):
    avd = next(a for a in leases.catalog()["avds"] if a["name"] == lease["avd"])
    print(f"Ready: {lease['serial']}, named {lease['name']} ({avd['about']})")
    if lease["kind"] == "keep":
        print(f"  {avd['protected']}. Its data is kept, so leave its apps and accounts as they are.")
    elif not avd["clean"]:
        print("  Note: this AVD was never cleaned, so apps from earlier work may be on it.")
    print(f"  adb:         adb -s {lease['serial']} ...")
    print(f"  bash:        export ANDROID_SERIAL={lease['serial']}")
    print(f"  PowerShell:  $env:ANDROID_SERIAL = '{lease['serial']}'")
    print(f"  mobile-mcp:  device \"{lease['name']}\"")
    print(f"  When done:   {ME} release" + (f" --label {lease['label']}" if lease["label"] else ""))


def show_status(leases):
    state, machine = leases.status(), leases.machine
    if state["game_mode"]:
        print("GAME MODE IS ON. No emulator may run until the user switches it off.")
    total = len(state["emulators"]) + state["outside_count"]
    print(f"{total} of at most {state['limit']} emulators. Free: {state['free_ram_gb']} GB RAM, {state['free_commit_gb']} GB reservable.")
    for e in state["emulators"]:
        print(f"  {e['serial']}  {e['name']}  {e['state']}  {e['project']}  for {ago(machine, e['created'])}, last used {ago(machine, e['used'])} ago")
    for serial, avd in state["outside"].items():
        print(f"  {serial}  {avd}  started outside this tool")
    silent = state["outside_count"] - len(state["outside"])
    if silent > 0:
        print(f"  {silent} more, started outside this tool, that adb does not see (hung or still starting)")
    for place, waiting in enumerate(state["queue"], 1):
        print(f"  waiting {place}: {waiting['project']} needs {waiting['need']}, for {ago(machine, waiting['created'])}")


def show_catalog(leases):
    found = leases.catalog()
    print("AVDs")
    for a in found["avds"]:
        note = f"PROTECTED: {a['protected']}" if a["protected"] else "clean" if a["clean"] else "not cleaned yet"
        print(f"  {a['name']}: {a['about']}, {a['screen']}. {note}")
    print("Installed images without an AVD (reserve creates one if the type has fewer than 2)")
    for i in found["images"]:
        if not i["has_avd"]:
            print(f"  {i['package']}: {i['about']}")


def background(*args):
    subprocess.Popen([sys.executable, str(HERE / "emu.py"), *args], cwd=STATE, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW | NEW_GROUP)


def game(leases, what):
    if what == "on":
        token, count = leases.game_on()
        if count:
            background("_close", "--token", token)
            text = f"Game mode is on. {count} emulator(s) will close within 2 minutes."
        else:
            text = "Game mode is on. No emulator is running."
    elif what == "off":
        leases.game_off()
        text = "Game mode is off. Agents may use emulators again."
    else:
        print("on" if leases.game()[0] else "off")
        return
    print(text, flush=True)
    leases.machine.notify(text)


def shortcuts():
    """Put 'Game mode on' and 'Game mode off' on the desktop."""
    script = """
$shell = New-Object -ComObject WScript.Shell
foreach ($mode in 'on', 'off') {
  $s = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath('Desktop')) "Game mode $mode.lnk"))
  $s.TargetPath = $env:EMU_PYTHON; $s.Arguments = "`"$env:EMU_SCRIPT`" game $mode"
  $s.IconLocation = "$env:SystemRoot\\System32\\shell32.dll," + $(if ($mode -eq 'on') { 137 } else { 131 })
  $s.Description = "Android emulators: game mode $mode"; $s.Save(); $s.FullName
}"""
    env = {**os.environ, "EMU_PYTHON": shutil.which("pythonw") or sys.executable, "EMU_SCRIPT": str(HERE / "emu.py")}
    print(subprocess.run(["powershell.exe", "-NoProfile", "-Command", script], env=env, capture_output=True, text=True).stdout.strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    agent = argparse.ArgumentParser(add_help=False)
    agent.add_argument("--owner", help="for agents other than Claude Code: a name that stays the same")
    agent.add_argument("--pid", type=int, help="for agents other than Claude Code: the id of the agent's process")
    p = commands.add_parser("reserve", parents=[agent], help="get an emulator; run it again to keep waiting")
    p.add_argument("--api", help="37, 36.1, 'latest' (default) or 'lowest'")
    p.add_argument("--play", action="store_true", help="needs the Play Store")
    p.add_argument("--root", action="store_true", help="needs 'adb root'")
    p.add_argument("--tablet", action="store_true")
    p.add_argument("--gpu", choices=["host"], help="draw with the PC's graphics card instead of in software")
    p.add_argument("--feature", action="append", metavar="NAME", help="emulator feature to switch on, such as Vulkan; --feature=-NAME switches it off")
    p.add_argument("--keep", metavar="AVD", help="a protected AVD with its data, such as one that is signed in")
    p.add_argument("--label", default="", help="a name for a second emulator")
    p.add_argument("--wait", type=int, default=RESERVE_LIMIT, metavar="SECONDS", help="give up waiting after this long; default 540")
    p.add_argument("--window", action="store_true", help="show the emulator's window")
    p.add_argument("--json", action="store_true")
    p = commands.add_parser("release", parents=[agent], help="close your emulators and leave the queue")
    p.add_argument("--label", help="only this one")
    p = commands.add_parser("status", parents=[agent], help="emulators, queue, memory and game mode")
    p.add_argument("--json", action="store_true")
    p = commands.add_parser("catalog", help="AVDs and images, with what each can do")
    p.add_argument("--json", action="store_true")
    p = commands.add_parser("cleanup", help="list AVDs above the limit of 2 per type")
    p.add_argument("--delete", nargs="+", metavar="AVD", help="delete these. Only after the user agreed to each name")
    p = commands.add_parser("prepare", parents=[agent], help="WIPE an AVD so that its copies are clean. Only after the user agreed")
    p.add_argument("avd")
    p = commands.add_parser("game", help="game mode: only the user switches it")
    p.add_argument("mode", choices=["on", "off", "status"])
    commands.add_parser("shortcuts", help="put the game mode shortcuts on the desktop")
    p = commands.add_parser("_close")
    p.add_argument("--token")
    args = parser.parse_args()
    leases = open_leases()

    def owner():
        found = find_owner(leases.machine, name=args.owner, pid=args.pid)
        if not found:
            raise Refused("Cannot tell which agent this is. Outside Claude Code, pass --owner NAME and --pid ID of a running process.")
        return found

    if args.action in ("reserve", "prepare"):
        me = owner()
        news = leases.events(me)
        if not getattr(args, "json", False):
            for text in news:
                print(text)
        if args.action == "prepare":
            state, details = leases.prepare(me, args.avd)
        else:
            need = {"api": args.api, "play": args.play, "root": args.root, "tablet": args.tablet, "keep": args.keep,
                    "gpu": args.gpu, "features": sorted(set(args.feature or []))}
            state, details = leases.reserve(me, need, args.label, args.window, args.wait)
        if state == "waiting":
            details["colab"] = details["waited"] >= OFFER_COLAB_AFTER
        if getattr(args, "json", False):
            print(json.dumps({"state": state, "news": news, **details}))
        elif state == "waiting":
            print(f"WAITING, no emulator yet. Place {details['place']}: {details['reason']}. Waited {details['waited'] / 60:.0f} min.")
            print("Run the same command again to keep waiting. Your place is kept for 10 minutes.")
            if details["colab"]:
                print("Or use the colab-android-emulator skill. It costs the user compute units, so ask first.")
        elif args.action == "prepare":
            print(f"{args.avd} is clean.")
        else:
            show_ready(leases, details)
        return 3 if state == "waiting" else 0
    if args.action == "release":
        closed = leases.release(owner(), args.label)
        print(f"Released: {', '.join(closed)}" if closed else "You had no emulator. If you were waiting, you left the queue.")
    elif args.action == "status":
        print(json.dumps(leases.status())) if args.json else show_status(leases)
    elif args.action == "catalog":
        print(json.dumps(leases.catalog())) if args.json else show_catalog(leases)
    elif args.action == "cleanup":
        if args.delete:
            leases.cleanup(args.delete)
            print(f"Deleted: {', '.join(args.delete)}")
        else:
            extra = leases.extras()
            for avd in extra:
                user = leases.in_use(avd["name"])
                print(f"  {avd['name']}: {avd['api']} {avd['services']} {avd['form']}, {leases.machine.size(avd):.1f} GB"
                      + (f", IN USE by {user}" if user else ""))
            print("Ask the user before deleting any of these." if extra else "No AVD is above the limit.")
    elif args.action == "game":
        game(leases, args.mode)
    elif args.action == "shortcuts":
        shortcuts()
    elif args.action == "_close":
        if leases.game_close(args.token):
            leases.machine.notify("All emulators are closed. The PC is free.")
        elif leases.game()[0]:
            leases.machine.notify("Some emulators could not be closed. Run 'Game mode on' again.")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Refused as error:
        sys.exit(f"error: {error}")
