"""Who may use which emulator. All state is in one SQLite file, and every change happens in one transaction."""
import json
import os
import re
import sqlite3
import subprocess
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

MAX_EMULATORS = 4
KEEP_FREE_GB = 10  # at most; less on a PC with little RAM, see keep_free()
KEEP_FREE_SHARE = 0.16  # of all RAM: 10 GB of 64, 2.6 GB of 16
EMULATOR_GB = 6  # measured: 5.3 GB reserved per copy
PORTS = range(5560, 5585, 2)  # not 5554 and 5556, which old notes hard-code
IDLE = 30 * 60
RESERVE_LIMIT = 9 * 60
OFFER_COLAB_AFTER = 15 * 60
WAITER_ACTIVE = 15
WAITER_FORGOTTEN = 10 * 60
ONLINE_LIMIT = 90  # after this long, a start that is not online and uses almost no CPU is hung
HUNG_CPU = 0.2  # of one core
CPU_SAMPLE = 15
QUIET_BOOT = 6 * 60  # the same for one that is online but has not finished
BOOT_LIMIT = 30 * 60  # a slow computer needed over 15 minutes
SETTLE = 60
SAME_START = 3  # seconds; Linux calculates start times from the clock, so they can shift a little
GAME_WARNING = 120
PER_TYPE = 2
SHELLS = {"bash", "sh", "zsh", "dash", "fish", "pwsh", "powershell", "cmd"}
SOFTWARE_GPU = "swiftshader_indirect"  # only a fallback: a Flutter test crashed the emulator with each software mode
OLD_KERNEL = ["-GLDMA", "-GLDMA2"]  # Android 7: without this its kernel panics in goldfish_dma_mmap in most starts

SCHEMA = """
create table if not exists leases(name text primary key, avd text, kind text, port integer unique, owner text, pid integer,
  started real, project text, label text, need text, state text, ending real, emulator integer, emulator_started real,
  worker integer, worker_started real, launched real, created real, used real);
create table if not exists waiting(id integer primary key autoincrement, owner text, pid integer, started real, project text,
  label text, need text, created real, seen real, first integer default 0);
create table if not exists events(owner text, pid integer, started real, label text, text text, at real);
create table if not exists settings(key text primary key, value text);
"""


class Refused(Exception):
    """The request cannot be met. The message tells the agent what to do instead."""


@dataclass
class Owner:
    id: str
    pid: int
    started: float
    project: str = "agent"


def number(api):
    return tuple(int(part) for part in re.findall(r"\d+", api)[:2])


def type_of(item):
    return item["services"], item["form"]


def describe(item):
    services = {"play": "Play Store", "google": "Google APIs", "none": "no Google services"}[item["services"]]
    apps = "32-bit apps only" if item["abi"] == "x86" else "64-bit apps"
    return f"Android API {item['api']}, {services}, {item['form']}, {apps}, {'adb root works' if item['root'] else 'no adb root'}"


class Leases:
    def __init__(self, machine, folder, protected_file):
        self.machine, self.folder, self.protected_file = machine, Path(folder), Path(protected_file)
        self.folder.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.folder / "state.db", timeout=60)) as db:
            db.execute("pragma journal_mode=wal")
            db.executescript(SCHEMA)

    @contextmanager
    def change(self):
        with closing(sqlite3.connect(self.folder / "state.db", timeout=60, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("begin immediate")
            try:
                yield db
            except BaseException:
                db.execute("rollback")
                raise
            db.execute("commit")

    def rows(self, query, *values):
        with closing(sqlite3.connect(self.folder / "state.db", timeout=60)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(query, values)]

    @staticmethod
    def user_list(file):
        """AVD names and reasons, written by the user."""
        try:
            return dict(json.loads(file.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            raise Refused(f"Cannot read this list of AVDs, so nothing is changed: {file}: {error}")

    def protected(self):
        """Never copied, wiped or deleted."""
        return self.user_list(self.protected_file)

    def uncounted(self):
        """Not counted in the limit per type: protected AVDs, and extra versions the user agreed to."""
        return {**self.user_list(self.protected_file.with_name("extra.json")), **self.protected()}

    # Owners

    def is_same(self, row, owner):
        # /clear and /resume change the session id but not the process.
        return row["owner"] == owner.id or (row["pid"] == owner.pid and abs(row["started"] - owner.started) < SAME_START)

    def alive(self, pid, started):
        now = self.machine.started(pid)
        return now is not None and abs(now - (started or 0)) < SAME_START

    def mine(self, owner, label=None):
        return [r for r in self.rows("select * from leases order by created")
                if self.is_same(r, owner) and (label is None or r["label"] == label)]

    def events(self, owner):
        """Why this agent lost emulators. Each message is given once."""
        with self.change() as db:
            found = [r for r in db.execute("select rowid, * from events order by at") if self.is_same(r, owner)]
            for row in found:
                db.execute("delete from events where rowid=?", (row["rowid"],))
        return [row["text"] for row in found]

    # Emulator processes

    def qemus(self, processes):
        """On Windows the emulator starts qemu as a child process. On macOS and Linux it turns into qemu and keeps its id."""
        return {pid: parent for pid, (parent, name) in processes.items() if name.startswith("qemu-system")}

    def running(self, lease, processes):
        return self.alive(lease["emulator"], lease["emulator_started"]) or lease["emulator"] in self.qemus(processes).values()

    def cpu(self, lease):
        qemus = self.qemus(self.machine.processes())
        return sum(self.machine.cpu(pid) for pid in {lease["emulator"], *(p for p, parent in qemus.items() if parent == lease["emulator"])})

    def outsiders(self, leases=None):
        """Emulators started without this tool: how many, and which AVDs they use."""
        leases = self.rows("select * from leases") if leases is None else leases
        ours = {lease["emulator"] for lease in leases}
        count = sum(not {pid, parent} & ours for pid, parent in self.qemus(self.machine.processes()).items())
        if not count:
            return 0, {}
        ports = {f"emulator-{lease['port']}" for lease in leases}
        return count, {s: self.machine.avd_of(s) for s in self.machine.online() if s not in ports}

    def is_busy(self, lease, processes):
        """Whether the owner still runs a command that it started after it got this emulator, such as a long test."""
        for pid, (parent, name) in processes.items():
            if name.removesuffix(".exe") not in SHELLS or (self.machine.started(pid) or 0) < lease["created"]:
                continue
            seen = set()
            while parent and parent not in seen:
                if parent == lease["pid"]:
                    return True
                seen.add(parent)
                parent = processes.get(parent, (0, ""))[0]
        return False

    # Ending reservations

    def purge(self):
        """End reservations whose owner or emulator is gone, and forget waiting agents that left."""
        now, processes = self.machine.now(), self.machine.processes()
        doomed = []
        for lease in self.rows("select * from leases"):
            worker = self.alive(lease["worker"], lease["worker_started"])
            if lease["state"] == "closing":
                if not worker:
                    doomed.append((lease, None))
            elif not self.alive(lease["pid"], lease["started"]):
                doomed.append((lease, None))
            elif lease["state"] == "starting" and not worker and now - lease["created"] > ONLINE_LIMIT:
                doomed.append((lease, "its start was interrupted"))
            elif lease["emulator"] and not self.running(lease, processes) and (lease["state"] == "ready" or not worker):
                doomed.append((lease, "the emulator closed by itself or was closed outside this tool." + self.machine.keep_evidence(lease["name"])))
            elif not worker and now - lease["used"] > IDLE and not self.is_busy(lease, processes):
                doomed.append((lease, f"it was not used for {IDLE // 60} minutes"))
        for lease, reason in doomed:
            self.end(lease, reason)
        with self.change() as db:
            for row in db.execute("select * from waiting").fetchall():
                if not self.alive(row["pid"], row["started"]) or (not row["first"] and now - row["seen"] > WAITER_FORGOTTEN):
                    db.execute("delete from waiting where id=?", (row["id"],))
            db.execute("delete from events where at<?", (now - 86400,))

    def me(self):
        return os.getpid(), self.machine.started(os.getpid())

    def end(self, lease, reason=None, requeue=False):
        """Close a reservation's emulator, then free its place. Returns False if someone else is already doing it."""
        now = self.machine.now()
        with self.change() as db:
            row = db.execute("select * from leases where name=? and created=?", (lease["name"], lease["created"])).fetchone()
            if not row or (row["state"] == "closing" and self.alive(row["worker"], row["worker_started"])):
                return False
            db.execute("update leases set state='closing', worker=?, worker_started=? where name=?", (*self.me(), row["name"]))
            if reason:
                db.execute("insert into events values(?,?,?,?,?,?)", (row["owner"], row["pid"], row["started"], row["label"],
                           f"Your emulator {row['name']} was closed: {reason.rstrip('.')}.", now))
            if requeue and row["kind"] != "prepare":
                db.execute("insert into waiting(owner,pid,started,project,label,need,created,seen,first) values(?,?,?,?,?,?,?,?,1)",
                           (row["owner"], row["pid"], row["started"], row["project"], row["label"], row["need"], row["created"], 0))
        self.close(dict(row))
        with self.change() as db:
            db.execute("delete from leases where name=?", (row["name"],))
        return True

    def close(self, lease):
        def gone():
            return not self.running(lease, self.machine.processes())
        if lease["emulator"] and lease["kind"] != "copy" and not gone():  # keeps its data, so shut Android down properly
            self.machine.adb("shell", "reboot", "-p", serial=f"emulator-{lease['port']}")
            self.wait(gone, 60)
        if lease["emulator"] and not gone():
            if self.alive(lease["emulator"], lease["emulator_started"]):
                self.machine.kill(lease["emulator"])
            for pid, parent in self.qemus(self.machine.processes()).items():
                if parent == lease["emulator"]:
                    self.machine.kill(pid)
            if not self.wait(gone, 20):
                raise Refused(f"{lease['name']} could not be closed. Its place stays taken. Run the command again.")
        self.machine.forget(lease["name"])

    def wait(self, condition, seconds):
        deadline = self.machine.now() + seconds
        while not condition():
            if self.machine.now() > deadline:
                return False
            self.machine.sleep(1)
        return True

    def release(self, owner, label=None):
        self.purge()  # so that the log of an emulator that crashed is kept, and its agent is told
        with self.change() as db:
            for row in db.execute("select * from waiting").fetchall():
                if self.is_same(row, owner) and label in (None, row["label"]):
                    db.execute("delete from waiting where id=?", (row["id"],))
        return [lease["name"] for lease in self.mine(owner, label) if self.end(lease)]

    def touch(self, name):
        with self.change() as db:
            db.execute("update leases set used=? where name=?", (self.machine.now(), name))

    # Choosing a device

    def choices(self, need):
        """AVDs that meet a need, best first. Refuses a need that no AVD can ever meet."""
        avds, protected = self.machine.avds(), self.protected()
        special = need.get("keep") or need.get("prepare")
        if special:
            found = [a for a in avds if a["name"] == special]
            if not found:
                raise Refused(f"There is no AVD '{special}'. Run 'catalog' to see them.")
            if need.get("keep") and special not in protected:
                raise Refused(f"{special} is not a protected AVD, so its data is not kept. Reserve by need instead.")
            if need.get("prepare") and special in protected:
                raise Refused(f"{special} is protected ({protected[special]}), so it is never wiped.")
            return found
        found = self.matching([a for a in avds if a["name"] not in protected], need)
        if not found:
            raise Refused("No AVD fits: " + json.dumps(need))
        return found

    @staticmethod
    def matching(items, need):
        found = [i for i in items if i["form"] == ("tablet" if need.get("tablet") else "phone")
                 and (not need.get("play") or i["services"] == "play") and (not need.get("root") or i["root"])]
        api = need.get("api") or "latest"
        if api not in ("latest", "lowest"):
            found = [i for i in found if i["api"] == api or number(i["api"]) == number(api) or number(i["api"])[:1] == number(api)]
        elif found:
            # The newest or oldest of the type that fits best, not of any type.
            best = min((["google", "none", "play"].index(i["services"]) for i in found))
            found = [i for i in found if ["google", "none", "play"].index(i["services"]) == best]
            edge = (max if api == "latest" else min)(number(i["api"]) for i in found)
            found = [i for i in found if number(i["api"]) == edge]
        return sorted(found, key=lambda i: (["google", "none", "play"].index(i["services"]), i["abi"] == "x86", i.get("name", i["package"])))

    def ensure_avd(self, need):
        """Create an AVD if none fits but an installed image does. Returns the name of an AVD that must be prepared first."""
        try:
            chosen = self.choices(need)
        except Refused:
            if need.get("keep") or need.get("prepare"):
                raise
            chosen = None
        if chosen:
            created = {r["key"] for r in self.rows("select key from settings where key like 'created:%'")}
            return chosen[0]["name"] if f"created:{chosen[0]['name']}" in created else None
        images = self.matching(self.machine.images(), need)
        if not images:
            raise Refused("No AVD and no installed system image fits this need. Run 'catalog' to see what is here. Installing "
                          "another image is a download of several GB, so ask the user first.")
        image, uncounted = images[0], self.uncounted()
        name = f"agents_{image['form']}_{image['services']}_api_{image['api']}"
        same = [a["name"] for a in self.machine.avds() if type_of(a) == type_of(image) and a["name"] not in uncounted]
        if len(same) >= PER_TYPE and name not in uncounted:
            raise Refused(f"No AVD fits, and there are already {len(same)} AVDs of this type ({', '.join(same)}), which is the "
                          f"limit. Use one of those versions, or ask the user to replace one or to allow '{name}' in extra.json.")
        with self.change() as db:  # a second agent with the same need waits here, then finds the AVD
            if name not in [a["name"] for a in self.machine.avds()]:
                try:
                    self.machine.create_avd(name, image)
                except (OSError, subprocess.SubprocessError) as error:
                    raise Refused(f"An AVD for {image['package']} could not be created: {error}")
                db.execute("insert or replace into settings values(?,?)", (f"created:{name}", "1"))
        return name

    def keep_free(self):
        return min(KEEP_FREE_GB, self.machine.total_memory() * KEEP_FREE_SHARE)

    def blocked(self, db, need, outside):
        """Why nothing can start for this need now, or the AVD to start. Returns (avd, reason)."""
        if self.setting(db, "game") == "on":
            return None, "game mode is on, so no emulator may run until the user switches it off"
        leases = db.execute("select * from leases").fetchall()
        if any(lease["state"] == "starting" for lease in leases):
            return None, "another emulator is starting, and they start one at a time"
        count, foreign = outside
        if len(leases) + count >= MAX_EMULATORS:
            return None, f"{len(leases) + count} emulators are running, which is the limit"
        pending = EMULATOR_GB * sum(lease["state"] == "booting" for lease in leases)
        ram, commit = self.machine.memory()
        if min(ram, commit) - pending - EMULATOR_GB < self.keep_free():
            return None, (f"not enough memory: {ram:.0f} GB RAM and {commit:.0f} GB reservable memory are free, and "
                          f"{self.keep_free() + EMULATOR_GB:.0f} GB must be")
        whole = bool(need.get("keep") or need.get("prepare"))
        reason = ""
        for avd in self.choices(need):
            users = [lease for lease in leases if lease["avd"] == avd["name"]]
            if avd["name"] in foreign.values():
                reason = f"{avd['name']} is running outside this tool"
            elif [u for u in users if whole or u["kind"] != "copy"]:
                reason = f"{avd['name']} is used by {users[0]['project']}"
            else:
                return avd, None
        return None, reason

    @staticmethod
    def setting(db, key):
        row = db.execute("select value from settings where key=?", (key,)).fetchone()
        return row[0] if row else None

    # Reserving

    def reserve(self, owner, need, label="", window=False, limit=RESERVE_LIMIT):
        """Returns ('ready', lease) or ('waiting', details). Running it again continues where it stopped."""
        need = {k: v for k, v in need.items() if v}
        deadline = self.machine.now() + limit
        if not need.get("prepare"):
            new = self.ensure_avd(need)
            if new:
                state, details = self.prepare(owner, new, limit, only_new=True)
                if state != "ready":
                    return state, details
        while True:
            self.purge()
            outside = self.outsiders()
            with self.change() as db:
                done = need.get("only_new") and self.setting(db, f"created:{need['prepare']}") is None
                lease, details = (None, None) if done else self.take_turn(db, owner, need, label, outside)
            if done:  # another agent prepared it meanwhile
                self.release(owner, label)
                return "ready", None
            if lease:
                done = self.start(lease, window, deadline)
                if done:
                    return "ready", done
                details = {"reason": "the emulator is still starting", "place": 0, "waited": 0}
            if self.machine.now() >= deadline:
                return "waiting", details
            self.machine.sleep(3)

    def take_turn(self, db, owner, need, label, outside):
        now = self.machine.now()
        for row in db.execute("select * from leases").fetchall():
            if self.is_same(row, owner) and row["label"] == label:
                if row["state"] == "closing":
                    return None, {"reason": "your last emulator is still closing", "place": 0, "waited": 0}
                if json.loads(row["need"]) != need:
                    raise Refused(f"You already have {row['name']}, reserved with {row['need']}. Run 'release' first, or pass "
                                  "--label NAME for a second emulator.")
                db.execute("update leases set used=?, worker=?, worker_started=? where name=?", (now, *self.me(), row["name"]))
                return dict(row), None
        rows = db.execute("select * from waiting order by first desc, created, id").fetchall()
        me = next((r for r in rows if self.is_same(r, owner) and r["label"] == label), None)
        if me:
            db.execute("update waiting set seen=?, need=? where id=?", (now, json.dumps(need), me["id"]))
        else:
            db.execute("insert into waiting(owner,pid,started,project,label,need,created,seen) values(?,?,?,?,?,?,?,?)",
                       (owner.id, owner.pid, owner.started, owner.project, label, json.dumps(need), now, now))
        ahead = rows[:rows.index(me)] if me else rows
        details = {"place": len(ahead) + 1, "waited": now - me["created"] if me else 0}
        for row in ahead:
            if now - row["seen"] < WAITER_ACTIVE:
                try:
                    avd, _ = self.blocked(db, json.loads(row["need"]), outside)
                except Refused:
                    continue
                if avd:
                    return None, {**details, "reason": f"{row['project']} is next"}
        avd, reason = self.blocked(db, need, outside)
        if not avd:
            return None, {**details, "reason": reason}
        taken = {lease["port"] for lease in db.execute("select port from leases")}
        last = int(self.setting(db, "last_port") or 0)  # go round, so that a script with an old serial does not reach a new owner
        port = next((p for p in sorted(PORTS, key=lambda p: (p <= last, p)) if p not in taken and self.machine.port_free(p)), None)
        if not port:
            return None, {**details, "reason": "no free port"}
        kind = "keep" if need.get("keep") else "prepare" if need.get("prepare") else "copy"
        project = re.sub(r"[^a-z0-9]+", "-", owner.project.lower()).strip("-")[:24] or "agent"
        lease = {"name": f"lease-{project}-{uuid.uuid4().hex[:4]}" if kind == "copy" else avd["name"], "avd": avd["name"],
                 "kind": kind, "port": port, "owner": owner.id, "pid": owner.pid, "started": owner.started,
                 "project": owner.project, "label": label, "need": json.dumps(need), "state": "starting", "ending": None,
                 "emulator": None, "emulator_started": None, "worker": self.me()[0], "worker_started": self.me()[1],
                 "launched": None, "created": now, "used": now}
        db.execute("insert or replace into settings values('last_port',?)", (str(port),))
        db.execute(f"insert into leases({','.join(lease)}) values({','.join('?' * len(lease))})", tuple(lease.values()))
        db.execute("delete from waiting where id=?", (me["id"] if me else db.execute("select max(id) from waiting").fetchone()[0],))
        return lease, None

    def launch(self, lease, window, retry=False):
        need = json.loads(lease["need"])
        features = list(need.get("features", []))
        gpu = need.get("gpu") or ("software" if retry or not self.machine.has_gpu() else "host")
        flags = ["-gpu", {"software": SOFTWARE_GPU}.get(gpu, gpu), "-no-snapshot", *{"copy": ["-read-only"], "keep": [], "prepare": ["-wipe-data"]}[lease["kind"]]]
        if number(next(a["api"] for a in self.machine.avds() if a["name"] == lease["avd"])) < number("26"):
            features += OLD_KERNEL
        if features:
            flags += ["-feature", ",".join(features)]
        if lease["kind"] == "copy":
            self.machine.add_name(lease["name"], lease["avd"])
        pid = self.machine.launch(lease["name"], lease["port"], flags, window)
        lease.update(emulator=pid, emulator_started=self.machine.started(pid), launched=self.machine.now())
        with self.change() as db:
            db.execute("update leases set emulator=?, emulator_started=?, launched=? where name=?",
                       (pid, lease["emulator_started"], lease["launched"], lease["name"]))

    def start(self, lease, window, deadline):
        """Bring a reservation to 'ready'. Returns None if the deadline comes first."""
        serial, tries, sample = f"emulator-{lease['port']}", 0, None
        try:
            if not lease["emulator"]:
                self.launch(lease, window)
        except BaseException as error:
            self.end(lease)
            raise Refused(f"The emulator could not be started: {error}") if isinstance(error, OSError) else error
        while True:
            now = self.machine.now()
            current = self.rows("select * from leases where name=? and created=?", lease["name"], lease["created"])
            if not current or current[0]["state"] == "closing":
                return None
            state = current[0]["state"]
            if state == "ready":
                return {**current[0], "serial": serial}
            dead = not self.running(lease, self.machine.processes())
            if state == "starting" and serial in self.machine.online():
                name = self.machine.avd_of(serial)
                if name == lease["name"]:
                    state = "booting"
                    self.set_state(lease, state)
                elif name:
                    self.end(lease)
                    raise Refused(f"{serial} answered as '{name}' instead of {lease['name']}. The reservation was cancelled.")
            if state == "booting" and self.machine.booted(serial):
                self.set_state(lease, "ready")
                continue
            hung = False
            if now - lease["launched"] > (ONLINE_LIMIT if state == "starting" else QUIET_BOOT) - CPU_SAMPLE:
                sample = sample or (now, self.cpu(lease))
                if now - sample[0] >= CPU_SAMPLE:
                    used = self.cpu(lease)
                    hung, sample = (used - sample[1]) / (now - sample[0]) < HUNG_CPU, (now, used)
            if dead or (hung and state == "starting"):
                tries += 1
                if tries > 1:
                    log = self.machine.log(lease["name"])
                    self.end(lease)
                    raise Refused(f"The emulator did not start in 2 tries. The end of its log:\n{log}")
                self.close({**lease, "kind": "copy"})
                sample = None
                self.launch(lease, window, retry=True)
            elif hung or now - lease["launched"] > BOOT_LIMIT:
                self.end(lease)
                raise Refused(f"Android did not finish starting in {(now - lease['launched']) / 60:.0f} minutes.")
            if now >= deadline:
                return None
            self.machine.sleep(1)

    def set_state(self, lease, state):
        with self.change() as db:
            db.execute("update leases set state=?, used=? where name=? and state!='closing'",
                       (state, self.machine.now(), lease["name"]))

    # AVDs

    def prepare(self, owner, name, limit=RESERVE_LIMIT, only_new=False):
        """Wipe an AVD and start it once, so that its copies are clean and start fast."""
        state, lease = self.reserve(owner, {"prepare": name, "only_new": only_new}, label=f"prepare {name}", limit=limit)
        if state != "ready" or not lease:
            return state, lease
        self.machine.sleep(SETTLE)  # the first start still installs and optimizes in the background
        with self.change() as db:  # before the place is free, or the next agent in the queue would wipe it again
            db.execute("delete from settings where key=?", (f"created:{name}",))
            db.execute("insert or replace into settings values(?,?)", (f"prepared:{name}", str(self.machine.now())))
        self.end(lease)
        self.machine.drop_snapshots(next(a for a in self.machine.avds() if a["name"] == name))
        return "ready", lease

    def catalog(self):
        protected, avds = self.protected(), self.machine.avds()
        prepared = {r["key"].split(":", 1)[1] for r in self.rows("select key from settings where key like 'prepared:%'")}
        used = {a["package"] for a in avds}
        return {"avds": [{**a, "about": describe(a), "protected": protected.get(a["name"]), "clean": a["name"] in prepared}
                         for a in avds],
                "images": [{**i, "about": describe(i), "has_avd": i["package"] in used} for i in self.machine.images()]}

    def extras(self):
        """AVDs above the limit. Each type keeps its lowest and its latest Android version."""
        uncounted, types = self.uncounted(), {}
        for avd in self.machine.avds():
            if avd["name"] not in uncounted:
                types.setdefault(type_of(avd), []).append(avd)
        extra = []
        for avds in types.values():
            avds.sort(key=lambda a: (number(a["api"]), a["name"]))
            extra += avds[1:-1] if PER_TYPE == 2 else avds[PER_TYPE:]
        return extra

    def in_use(self, name, outside=None):
        lease = next((r for r in self.rows("select * from leases") if r["avd"] == name), None)
        if lease:
            return lease["project"]
        return "a program outside this tool" if name in (outside or self.outsiders())[1].values() else None

    def cleanup(self, names):
        """Delete extra AVDs. Every name is checked before the first one is deleted."""
        self.purge()
        extra = {a["name"]: a for a in self.extras()}
        for name in names:
            if name in self.protected():
                raise Refused(f"{name} is protected ({self.protected()[name]}). Nothing was deleted.")
            if name not in extra:
                raise Refused(f"{name} is not above the limit of {PER_TYPE} per type. Nothing was deleted.")
            user = self.in_use(name)
            if user:
                raise Refused(f"{name} is in use by {user}. Nothing was deleted.")
        for name in names:
            with self.change() as db:  # nobody can start it meanwhile
                if db.execute("select 1 from leases where avd=?", (name,)).fetchone():
                    raise Refused(f"{name} was just taken, so it was not deleted.")
                self.machine.delete_avd(extra[name])
                db.execute("delete from settings where key in (?,?)", (f"created:{name}", f"prepared:{name}"))

    # Game mode

    def game(self):
        found = {r["key"]: r["value"] for r in self.rows("select * from settings where key like 'game%'")}
        return found.get("game") == "on", float(found.get("game_deadline") or 0)

    def game_on(self, warning=GAME_WARNING):
        """Block new emulators now. Returns a token for game_close and how many emulators run."""
        token, now = uuid.uuid4().hex, self.machine.now()
        with self.change() as db:
            on = self.setting(db, "game") == "on"
            deadline = min(now + warning, float(self.setting(db, "game_deadline"))) if on else now + warning
            for key, value in {"game": "on", "game_token": token, "game_deadline": deadline}.items():
                db.execute("insert or replace into settings values(?,?)", (key, str(value)))
            db.execute("update leases set ending=? where state!='closing'", (deadline,))
        return token, len(self.qemus(self.machine.processes()))

    def game_close(self, token):
        """Close everything once the warning time is over. Returns whether the PC is free."""
        def current():
            found = {r["key"]: r["value"] for r in self.rows("select * from settings where key like 'game%'")}
            return found.get("game") == "on" and found.get("game_token") == token
        while current() and self.machine.now() < self.game()[1] and self.qemus(self.machine.processes()):
            self.machine.sleep(1)
        for _ in range(5):
            if not current():
                return False
            for lease in self.rows("select * from leases order by kind='keep'"):
                try:
                    self.end(lease, "the user switched on game mode. Run your 'reserve' command again: you are first in the "
                             "queue once game mode is off", requeue=True)
                except Refused:
                    pass
            count, foreign = self.outsiders()
            for serial in foreign:
                self.machine.adb("emu", "kill", serial=serial)
            if count:
                self.wait(lambda: not self.qemus(self.machine.processes()), 30)
            for pid in self.qemus(self.machine.processes()):
                self.machine.kill(pid)
            if self.wait(lambda: not self.qemus(self.machine.processes()), 5) and not self.rows("select 1 from leases"):
                return True
        return False

    def game_off(self):
        with self.change() as db:
            db.execute("insert or replace into settings values('game','off')")
            db.execute("update leases set ending=null")

    def status(self):
        self.purge()
        ram, commit = self.machine.memory()
        on, deadline = self.game()
        outside = self.outsiders()
        return {"game_mode": on, "closes_at": deadline if on else None, "free_ram_gb": round(ram, 1),
                "free_commit_gb": round(commit, 1), "limit": MAX_EMULATORS,
                "emulators": [{**{k: r[k] for k in ("name", "avd", "project", "owner", "label", "state", "created", "used")},
                               "serial": f"emulator-{r['port']}"} for r in self.rows("select * from leases order by created")],
                "outside": outside[1], "outside_count": outside[0],
                "queue": [{k: r[k] for k in ("project", "owner", "label", "need", "created", "first")}
                          for r in self.rows("select * from waiting order by first desc, created, id")]}
