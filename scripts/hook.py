"""Claude Code PreToolUse hook: stops device commands for emulators that this session has not reserved.
It reads the command text only. It cannot see what a script does."""
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
EMU = f'{"python" if sys.platform == "win32" else "python3"} "{HERE / "emu.py"}"'
HINT = f"Reserve your own emulator first: {EMU} reserve   (options: --play, --api N, --tablet; see the local-android-emulators skill)."
QUICK = re.compile(r"adb|emulator|flutter|gradle|avdmanager|qemu|-avd|kill|stop-process|spps", re.I)
WRAPPERS = {"timeout", "nohup", "env", "time", "exec", "command", "sudo", "start", "start-process", "winpty", "then", "do", "else",
            "if", "while", "until", "!", "&", "{", "(", "xargs", "setsid", "try", "return", "stdbuf", "nice", "gtimeout", "caffeinate", "arch", "ionice", "taskset"}
RUNNERS = {"bash", "sh", "zsh", "dash", "fish", "sg", "pwsh", "powershell", "cmd", "eval", "iex", "invoke-expression", "wsl"}
ADB_NO_DEVICE = {"devices", "version", "help", "start-server", "connect", "disconnect", "mdns", "pair", "keygen", "host-features",
                 "track-devices", "--version", "--help", "server-status"}
ADB_VALUE = {"-s", "-H", "-P", "-L", "-t"}
FLUTTER_DEVICE = {"run", "install", "drive", "attach", "logs", "screenshot"}
FLUTTER_OTHER = re.compile(r"^(chrome|edge|web-server|windows|linux|macos|ios|flutter-tester)$", re.I)
GRADLE_DEVICE = re.compile(r"^(:?[\w.-]+:)*:?(connected[A-Z]\w*|(un)?install(?!Dist|ShadowDist|BootDist|GitHook)[A-Z]\w*)$")
KILLERS = {"taskkill", "stop-process", "kill", "pkill", "killall", "spps"}


def without_documents(text):
    """Leave out text that is only data: heredocs and PowerShell here-strings."""
    text = re.sub(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?\n\s*\2(?=\n|$)", r"\3", text, flags=re.S)
    return re.sub(r"@(['\"])\r?\n.*?\n\1@", "''", text, flags=re.S)


def tokens(text):
    """Split shell text into commands, each a list of words. Good enough for bash and PowerShell."""
    text = without_documents(text)
    text = re.sub(r"\\\r?\n|`\r?\n", " ", text)
    commands, words, word, quote, i, inner = [], [], None, None, 0, []

    def end_word():
        nonlocal word
        if word is not None:
            words.append(word)
        word = None

    def end_command():
        nonlocal words
        end_word()
        if words:
            commands.append(words)
        words = []

    while i < len(text):
        c = text[i]
        if quote:
            if c == quote:
                quote = None
            else:
                if quote == '"' and text.startswith("$(", i):
                    depth, j = 1, i + 2
                    while j < len(text) and depth:
                        depth += {"(": 1, ")": -1}.get(text[j], 0)
                        j += 1
                    inner.append(text[i + 2:j - 1])
                    word += text[i:j]
                    i = j
                    continue
                if quote == '"' and c == "\\" and text[i + 1:i + 2] in ('"', "\\", "$", "`"):
                    i += 1
                    c = text[i]
                word += c
        elif c in "'\"":
            quote, word = c, word or ""
        elif c == "#" and word is None:
            i = text.find("\n", i)
            if i < 0:
                break
            continue
        elif c in ";|\n)}" or (c == "&" and (words or word)) or c == "`" or text.startswith("$(", i):
            if c == "&" and text[i - 1:i] in ("<", ">"):
                word = (word or "") + c
            else:
                end_command()
                i += c == "$"
        elif c in " \t\r":
            end_word()
        elif c in "({" and word is None:
            end_command()
        else:
            word = (word or "") + c
        i += 1
    end_command()
    for part in inner:
        commands += tokens(part)
    return commands


def program(word):
    name = re.split(r"[\\/]", word)[-1].lower()
    name = re.sub(r"\.(exe|bat|cmd|ps1)$", "", name)
    variable = re.fullmatch(r"\$(?:env:)?\{?(\w+)\}?", name)
    return "adb" if variable and variable[1] == "adb" else name


class Check:
    def __init__(self, text, leases, mine, emulators):
        self.leases, self.mine, self.emulators = leases, mine, emulators
        self.variables = dict(re.findall(r"(?:^|[\s;&(])\$?(?:env:)?(\w+)\s*=\s*['\"]?([^\s'\";&]+)", text, re.I))
        self.used, self.problem = [], None

    def value(self, text):
        for _ in range(3):
            text = re.sub(r"\$(?:env:)?\{?(\w+)\}?", lambda m: self.variables.get(m[1], m[0]), text)
        return text

    def other_server(self, port=None):
        port = self.value(port or self.variables.get("ANDROID_ADB_SERVER_PORT") or os.environ.get("ANDROID_ADB_SERVER_PORT", "5037"))
        return port != "5037"  # the Colab emulator skill

    def refuse(self, text):
        self.problem = self.problem or f"{text} {HINT}"

    def device(self, wanted, what):
        """Check the device that a command names, by serial or AVD name."""
        if not wanted:
            if self.emulators:
                held = f" Yours: {', '.join(l['serial'] for l in self.mine)}." if self.mine else ""
                self.refuse(f"This {what} command names no device, so it could reach another agent's emulator.{held}")
            return
        for name in self.value(wanted).split(","):
            lease = next((l for l in self.leases if name in (l["serial"], l["name"])), None)
            if lease and lease in self.mine:
                self.used.append(lease["name"])
            elif lease:
                self.refuse(f"{name} is reserved by another agent ({lease['project']}).")
            elif "$" in name:
                if not self.mine:
                    self.refuse(f"This {what} command picks its device with {name}, and you have no reservation.")
            elif name.startswith("emulator-") or name.startswith("lease-"):
                self.refuse(f"{name} is not reserved by you.")

    def adb(self, words):
        serial, i, port, host = None, 0, None, None
        while i < len(words) and words[i].startswith("-"):
            if words[i] in ("-d",):
                return
            if words[i] in ADB_VALUE and i + 1 < len(words):
                serial = words[i + 1] if words[i] == "-s" else serial
                port = words[i + 1] if words[i] == "-P" else port
                i += 1
            elif words[i] in ("--version", "--help"):
                return
            i += 1
        action = words[i] if i < len(words) else ""
        if self.other_server(port):
            return
        if action == "kill-server":
            return self.refuse("'adb kill-server' disconnects every agent's emulator.")
        if action in ADB_NO_DEVICE or (not action and not serial):
            return
        self.device(serial or self.variables.get("ANDROID_SERIAL"), "adb")

    def flutter(self, words):
        action = next((w for w in words if not w.startswith("-")), "")
        if action == "emulators" and any(w.startswith("--launch") or w.startswith("--create") for w in words):
            return self.refuse("Emulators are started only through a reservation.")
        if action not in FLUTTER_DEVICE and not (action == "test" and any("integration_test" in w for w in words)):
            return
        device = next((words[i + 1] for i, w in enumerate(words[:-1]) if w in ("-d", "--device-id")), None)
        device = device or next((w.split("=", 1)[1] for w in words if w.startswith("--device-id=")), None)
        if not self.other_server() and not (device and FLUTTER_OTHER.match(device)):
            self.device(device, "flutter")

    def gradle(self, words):
        if any(GRADLE_DEVICE.match(w) for w in words) and not self.other_server():
            self.device(self.variables.get("ANDROID_SERIAL"), "Gradle")
            if self.problem and "names no device" in self.problem:
                self.problem = self.problem.replace("names no device", "does not set ANDROID_SERIAL")

    def run(self, text, depth=0):
        for words in tokens(text):
            while words and (words[0].lower() in WRAPPERS or re.match(r"^\$?(env:)?\w+\+?=", words[0]) or
                             re.fullmatch(r"-\w+|\d+[smh]?|=", words[0]) or (words[1:2] == ["="] and len(words) > 2)):
                assigned = re.match(r"^\$?(?:env:)?\w+\+?=(.*)", words[0], re.S)
                if assigned and re.match(r"^\S*(adb|flutter)(\.exe|\.bat)?\s", assigned[1] + " ") and depth < 4:
                    self.run(assigned[1], depth + 1)
                words = words[2:] if words[1:2] == ["="] else words[1:]
            if not words:
                continue
            name, rest = program(words[0]), words[1:]
            if name in RUNNERS and depth < 4:
                for word in rest:
                    if " " in word:
                        self.run(word, depth + 1)
                index = next((i for i, w in enumerate(rest) if w.lower() in ("/c", "-c", "-command", "/k")), None)
                if index is not None and len(rest) > index + 2:
                    self.run(" ".join(rest[index + 1:]), depth + 1)
            elif name == "adb":
                self.adb(rest)
            elif name == "flutter":
                self.flutter(rest)
            elif name in ("gradlew", "gradle"):
                self.gradle(rest)
            elif name == "emulator" or name.startswith("qemu-system"):
                if any("-avd" in w.split() or w.startswith("@") for w in rest):
                    self.refuse("Emulators are started only through a reservation, so that agents do not collide.")
            elif name == "avdmanager" and {"create", "delete", "move"} & set(rest):
                self.refuse(f"AVDs are managed with {EMU} (reserve creates one if needed, cleanup removes extras).")
            elif name in KILLERS:
                target = " ".join(rest).lower()
                if re.search(r"\b(qemu|emulator|adb)", target) or self.pids(rest):
                    self.refuse(f"This would stop emulators that other agents may use. To close your own: {EMU} release.")
        text = without_documents(text)
        if (re.search(r"(get-process|gps|pgrep|pidof|\bps\b|get-ciminstance)[^;\n]*(qemu|emulator)[^;\n]*\|[^;\n]*(stop-process|spps|kill|terminate)", text, re.I)
                or re.search(r"\bkill\b[^;\n]*(\$\(|`)\s*(pgrep|pidof|ps)\b[^)`\n]*(qemu|emulator)", text)):
            self.refuse(f"This would stop emulators that other agents may use. To close your own: {EMU} release.")

    def pids(self, words):
        return {int(n) for w in words for n in re.findall(r"\d+", w)} & set(self.emulators)


def decide(tool, data, leases, mine, emulators):
    """Returns (problem or None, names of reservations that the command uses)."""
    check = Check(str(data.get("command", "")), leases, mine, emulators)
    if tool.startswith("mcp__"):
        name = str(data.get("device") or "")
        if any(name in (l["name"], l["serial"]) for l in leases) or name.startswith("emulator-") or name in data.get("_avds", ()):
            check.device(name, "mobile-mcp")
            if name in data.get("_avds", ()) and not check.used:
                check.refuse(f"{name} is not reserved by you.")
    else:
        check.run(str(data.get("command", "")))
    return check.problem, check.used


def main():
    event = json.load(sys.stdin)
    tool, data = event.get("tool_name", ""), event.get("tool_input") or {}
    if not tool.startswith("mcp__") and not QUICK.search(str(data.get("command", ""))):
        return
    if tool.startswith("mcp__") and not data.get("device"):
        return
    from emu import open_leases, find_owner
    leases = open_leases()
    owner = find_owner(leases.machine, event.get("session_id"))
    rows = [{**r, "serial": f"emulator-{r['port']}"} for r in leases.rows("select * from leases")]
    mine = [r for r in rows if owner and leases.is_same(r, owner)]
    processes = leases.machine.processes()
    emulators = [pid for pid, (_, name) in processes.items() if name.startswith(("qemu-system", "emulator"))]
    if tool.startswith("mcp__"):
        data = {**data, "_avds": [p.stem for p in leases.machine.avd_home.glob("*.ini")]}
    problem, used = decide(tool, data, rows, mine, emulators)
    news = leases.events(owner) if owner and (problem or used) else []
    for name in set(used):
        leases.touch(name)
    on, deadline = leases.game()
    if on and used:
        news.append(f"The user switched on game mode. Your emulator closes in {max(0, round(deadline - time.time()))} seconds.")
    if on and problem:
        news.append("Game mode is on: no emulator can start until the user switches it off.")
    if problem:
        answer = {"permissionDecision": "deny", "permissionDecisionReason": " ".join([*news, problem])}
    elif news:
        answer = {"additionalContext": " ".join(news)}
    else:
        return
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **answer}}))


if __name__ == "__main__":
    try:
        main()
    except Exception:  # a fault here must not stop all work
        try:
            with open(Path.home() / ".android" / "agent-emulators" / "hook-errors.log", "a", encoding="utf-8") as log:
                log.write(f"{time.ctime()}\n{traceback.format_exc()}\n")
        except OSError:
            pass
