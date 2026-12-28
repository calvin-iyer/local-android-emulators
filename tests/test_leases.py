"""Rules of leases.py with a fake PC. Threads stand for agents, and one real second is a minute."""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import leases as rules
from leases import Leases, Owner, Refused
from machine import Machine

SPEED = 60


def avd(name, api, services="google", form="phone", abi="x86_64"):
    return {"name": name, "api": api, "services": services, "form": form, "abi": abi, "root": services != "play",
            "package": f"{api};{services};{form};{abi}", "folder": name, "screen": "1080x2400"}


class FakeMachine:
    def __init__(self):
        self.lock, self.start, self.jump = threading.RLock(), time.monotonic(), 0
        self.free = (60, 60)
        self.live = {4: 1.0}  # pid -> start time
        self.tree = {}  # pid -> (parent, name)
        self.next_pid = 1000
        self.devices = {}  # serial -> [avd name, launch time, qemu pid]
        self.list = [avd("old_google", "24"), avd("new_google", "37.0"), avd("old_play", "24", "play", abi="x86"),
                     avd("new_play", "36.1", "play"), avd("signed_in", "34", "play")]
        self.image_list = [avd("", "35", "play", "tablet")]
        self.total, self.online_after = 64, 5
        self.launched, self.shut_down, self.deleted, self.wiped, self.hang = [], [], [], [], 0
        self.most, self.starting_together = 0, 0

    def now(self): return 1e9 + self.jump + (time.monotonic() - self.start) * SPEED
    def sleep(self, seconds): time.sleep(seconds / SPEED)
    def memory(self): return self.free
    def total_memory(self): return self.total
    gpu = True
    def has_gpu(self): return self.gpu
    def started(self, pid): return self.live.get(pid)
    def cpu(self, pid):
        with self.lock: return sum(self.now() for d in self.devices.values() if d[2] == pid and d[1] <= self.now())  # a hung one uses none
    def processes(self):
        with self.lock: return dict(self.tree)
    def port_free(self, port): return True
    def images(self): return [{k: v for k, v in i.items() if k not in ("name", "folder", "screen")} for i in self.image_list]  # as the real one
    def avds(self): return list(self.list)
    def add_name(self, name, avd): pass
    def forget(self, name): pass
    def keep_evidence(self, name): return " Its exit code was 0x5. Its log: x.log"
    def log(self, name): return "log"
    def drop_snapshots(self, avd): self.wiped.append(avd["name"])
    def delete_avd(self, avd): self.deleted.append(avd["name"]); self.list.remove(avd)
    def create_avd(self, name, image): self.list.append({**image, "name": name})

    def process(self, parent, name):
        with self.lock:
            self.next_pid += 1
            self.live[self.next_pid], self.tree[self.next_pid] = self.now(), (parent, name)
            return self.next_pid

    def launch(self, name, port, flags, window=False):
        with self.lock:
            pid = self.process(1, "emulator.exe")
            qemu = self.process(pid, "qemu-system-x86_64-headless.exe")
            hung = self.hang > 0
            self.hang -= hung
            self.starting_together = max(self.starting_together, 1 + sum(not self.is_online(d) for d in self.devices.values()))
            self.devices[f"emulator-{port}"] = [name, self.now() + (1e9 if hung else 0), qemu]
            self.launched.append((name, tuple(flags)))
            self.most = max(self.most, len(self.devices))
            return pid

    def is_online(self, device): return self.now() - device[1] > self.online_after
    def online(self):
        with self.lock: return [s for s, d in self.devices.items() if self.is_online(d)]
    def avd_of(self, serial): return self.devices.get(serial, [""])[0]
    def booted(self, serial): return serial in self.devices and self.now() - self.devices[serial][1] > 20

    def kill(self, pid):
        with self.lock:
            for child in [p for p, (parent, _) in self.tree.items() if parent == pid] + [pid]:
                self.live.pop(child, None)
                self.tree.pop(child, None)
            self.devices = {s: d for s, d in self.devices.items() if d[2] in self.live}

    def adb(self, *args, serial=None, timeout=15):
        if args[:2] in (("shell", "reboot"), ("emu", "kill")) and serial in self.devices:
            self.shut_down.append((self.devices[serial][0], args[0]))
            self.kill(self.tree[self.devices[serial][2]][0])
        return ""


class Case(unittest.TestCase):
    def setUp(self):
        self.pc, self.folder = FakeMachine(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        protected = Path(self.folder) / "protected.json"
        protected.write_text(json.dumps({"signed_in": "Play Games"}))
        self.leases = Leases(self.pc, self.folder, protected)
        # Each 'reserve' is a process that ends when the call returns.
        local, reserve = threading.local(), self.leases.reserve
        self.leases.me = lambda: (getattr(local, "pid", 4), self.pc.live.get(getattr(local, "pid", 4), 1.0))
        def as_process(*args, **options):
            outer, local.pid = getattr(local, "pid", None), self.pc.process(1, "python.exe")
            try: return reserve(*args, **options)
            finally:
                self.pc.kill(local.pid)
                if outer: local.pid = outer
                else: del local.pid
        self.leases.reserve = as_process

    def agent(self, name):
        pid = self.pc.process(1, "claude.exe")
        return Owner(name, pid, self.pc.live[pid], name)

    def ready(self, owner, limit=600, label="", **need):
        state, lease = self.leases.reserve(owner, need, label=label, limit=limit)
        self.assertEqual(state, "ready", lease)
        return lease

    def waits(self, owner, words, limit=1, **need):
        state, details = self.leases.reserve(owner, need, limit=limit)
        self.assertEqual(state, "waiting")
        self.assertIn(words, details["reason"])
        return details

    def together(self, *actions):
        errors = []
        def run(action):
            try: action()
            except BaseException as error: errors.append(error)
        threads = [threading.Thread(target=run, args=(a,)) for a in actions]
        [t.start() for t in threads]; [t.join() for t in threads]
        if errors: raise errors[0]

    def test_every_agent_gets_its_own_emulator(self):
        held, seen, lock = set(), [], threading.Lock()
        def work(owner):
            lease = self.ready(owner, limit=6000)
            with lock:
                self.assertNotIn(lease["serial"], held)
                held.add(lease["serial"]); seen.append(lease["name"])
            end = time.monotonic() + 30
            while self.pc.most < 4 and time.monotonic() < end: time.sleep(0.01)  # on a slow computer the first ends before the fourth starts
            self.pc.sleep(10)
            with lock: held.discard(lease["serial"])
            self.leases.release(owner)
        self.together(*[lambda o=self.agent(f"a{n}"): work(o) for n in range(8)])
        self.assertEqual(len(set(seen)), 8)
        self.assertEqual((self.pc.most, self.pc.starting_together), (4, 1))
        self.assertTrue(all("-read-only" in flags for _, flags in self.pc.launched))

    def test_queue_is_in_order(self):
        rules.MAX_EMULATORS, order = 1, []
        self.addCleanup(setattr, rules, "MAX_EMULATORS", 4)
        first = self.agent("first"); self.ready(first)
        def work(owner):
            self.ready(owner, limit=6000); order.append(owner.id); self.leases.release(owner)
        threads = []
        for n in "abc":
            threads.append(threading.Thread(target=work, args=(self.agent(n),))); threads[-1].start()
            end = time.monotonic() + 30
            while n not in [w["owner"] for w in self.leases.rows("select owner from waiting")] and time.monotonic() < end: time.sleep(0.01)
            self.pc.sleep(8)
        self.leases.release(first)
        [t.join() for t in threads]
        self.assertEqual(order, ["a", "b", "c"])

    def test_signed_in_avd_serves_one_agent_and_does_not_block_others(self):
        a, b, c = map(self.agent, "abc")
        self.assertEqual(self.ready(a, keep="signed_in")["name"], "signed_in")
        self.waits(b, "signed_in is used by a", keep="signed_in")
        self.ready(c)
        self.leases.release(a)
        self.assertEqual(self.pc.shut_down, [("signed_in", "shell")], "must shut down properly to save its data")
        name, flags = self.pc.launched[0]
        self.assertNotIn("-wipe-data", flags); self.assertNotIn("-read-only", flags)

    def test_protected_avd_is_never_offered_wiped_or_deleted(self):
        a = self.agent("a")
        for action in (lambda: self.leases.reserve(a, {"api": "34", "play": True}), lambda: self.leases.prepare(a, "signed_in"),
                       lambda: self.leases.cleanup(["signed_in"])):
            with self.assertRaises(Refused): action()
        self.leases.protected_file.write_text("broken")
        for action in (lambda: self.leases.prepare(a, "signed_in"), lambda: self.leases.cleanup(["signed_in"])):
            with self.assertRaises(Refused): action()
        self.assertEqual((self.pc.deleted, self.pc.wiped, self.pc.launched), ([], [], []))

    def test_need_picks_the_right_avd(self):
        for need, name in [({}, "new_google"), ({"api": "lowest"}, "old_google"), ({"play": True}, "new_play"),
                           ({"play": True, "api": "lowest"}, "old_play"), ({"api": "36"}, "new_play"), ({"api": "37"}, "new_google"),
                           ({"api": "24"}, "old_google"), ({"root": True}, "new_google")]:
            self.assertEqual(self.leases.choices(need)[0]["name"], name, need)
        for need in ({"api": "30"}, {"play": True, "root": True}, {"keep": "new_play"}, {"keep": "nothing"}):
            with self.assertRaises(Refused): self.leases.reserve(self.agent("x"), need)

    def test_small_pc_keeps_less_memory_free(self):
        self.pc.total, self.pc.free = 16, (9, 9); self.ready(self.agent("a"))
        self.pc.free = (8, 8); self.waits(self.agent("b"), "not enough memory")

    def test_protected_list_may_be_missing_but_not_unreadable(self):
        self.leases.protected_file.unlink(); self.assertEqual(self.leases.protected(), {})
        self.leases.protected_file.write_text("{broken")
        with self.assertRaisesRegex(Refused, "nothing is changed"): self.leases.protected()

    def test_memory_limit(self):
        a, b = map(self.agent, "ab")
        for self.pc.free in ((15.9, 60), (60, 15.9)):
            self.waits(a, "not enough memory")
        self.pc.free = (16, 16); self.ready(a)
        self.pc.free = (15, 15); self.waits(b, "not enough memory")

    def test_starting_emulators_count_before_they_use_memory(self):
        a, b = map(self.agent, "ab")
        self.pc.free = (21, 21)
        self.pc.booted = lambda serial: False
        while [lease["state"] for lease in self.leases.mine(a)] != ["booting"]:  # a slow computer needs several calls
            self.assertEqual(self.leases.reserve(a, {}, limit=2)[0], "waiting")
        self.waits(b, "not enough memory")

    def test_failed_avd_creation_is_explained(self):
        self.pc.create_avd = mock.Mock(side_effect=OSError("no space"))
        with self.assertRaisesRegex(Refused, "no space"):
            self.ready(self.agent("a"), tablet=True, play=True)

    def test_emulator_that_turns_into_qemu(self):
        """macOS and Linux: the emulator's own process becomes qemu, so there is no child."""
        def launch(name, port, flags, window=False):
            pid = self.pc.process(1, "qemu-system-aarch64-headless")
            self.pc.devices[f"emulator-{port}"] = [name, self.pc.now(), pid]
            return pid
        self.pc.launch = launch
        a = self.agent("a"); lease = self.ready(a)
        self.assertEqual(self.leases.outsiders(), (0, {}))
        self.pc.process(1, "qemu-system-aarch64-headless")
        self.assertEqual(self.leases.outsiders()[0], 1)
        self.leases.release(a)
        self.assertIsNone(self.pc.started(lease["emulator"]))

    def test_outside_emulators_count(self):
        rules.MAX_EMULATORS = 1
        self.addCleanup(setattr, rules, "MAX_EMULATORS", 4)
        self.pc.launch("new_google", 5554, [])
        self.waits(self.agent("a"), "1 emulators are running", limit=10)

    def test_avd_running_outside_is_not_copied(self):
        self.pc.launch("new_google", 5554, []); self.pc.sleep(10)
        self.waits(self.agent("a"), "outside this tool")

    def test_dead_owner_and_reused_pid(self):
        for n, reuse in enumerate((False, True)):
            a = self.agent(f"a{n}"); lease = self.ready(a)
            if reuse: self.pc.live[a.pid] = self.pc.now() + 99
            else: del self.pc.live[a.pid]
            self.leases.purge()
            self.assertEqual(self.leases.rows("select * from leases"), [])
            self.assertNotIn(lease["serial"], self.pc.devices)

    def test_idle_emulator_is_released_unless_a_command_runs(self):
        a = self.agent("a"); self.ready(a)
        claude_helper = self.pc.process(a.pid, "node.exe")
        self.pc.jump += 29 * 60; self.leases.purge(); self.assertEqual(len(self.leases.mine(a)), 1)
        shell = self.pc.process(claude_helper, "bash.exe")
        self.pc.jump += 60 * 60; self.leases.purge(); self.assertEqual(len(self.leases.mine(a)), 1, "a test still runs")
        self.pc.kill(shell); self.leases.purge(); self.assertEqual(self.leases.mine(a), [])
        self.assertIn("not used for 30 minutes", self.leases.events(a)[0])
        self.assertEqual(self.leases.events(a), [])

    def test_shell_from_before_the_reservation_does_not_count_as_a_command(self):
        a = self.agent("a"); self.pc.process(a.pid, "cmd.exe"); self.pc.jump += 60; self.ready(a)
        self.pc.jump += 31 * 60; self.leases.purge(); self.assertEqual(self.leases.mine(a), [])

    def test_abandoned_while_booting(self):
        a = self.agent("a"); self.pc.booted = lambda serial: False; self.leases.reserve(a, {}, limit=8)
        self.pc.jump += 31 * 60; self.leases.purge(); self.assertEqual(self.leases.mine(a), [])

    def test_killed_reserve_continues(self):
        a, b = map(self.agent, "ab")
        self.pc.online_after = 1e6
        self.leases.reserve(a, {}, limit=2)
        self.pc.online_after = 5
        first = self.leases.mine(a)[0]
        self.assertEqual(first["state"], "starting")
        self.assertEqual(self.ready(a)["name"], first["name"])
        self.assertEqual(len(self.pc.launched), 1)

    def test_killed_reserve_does_not_block_others_for_long(self):
        a, b = map(self.agent, "ab")
        self.pc.hang = 1; self.leases.reserve(a, {}, limit=2)
        self.waits(b, "start one at a time")
        self.pc.jump += 91; self.ready(b); self.assertEqual(self.leases.mine(a), [])

    def test_android_7_starts_without_the_feature_that_makes_its_kernel_panic(self):
        self.pc.list.append({**self.pc.list[0], "name": "old", "api": "24"})
        self.ready(self.agent("a"), api="24"); self.ready(self.agent("b"), api="latest")
        self.assertEqual(["-GLDMA,-GLDMA2" in flags for _, flags in self.pc.launched], [True, False])

    def test_slow_boot_gets_more_time_than_a_quiet_one(self):
        self.pc.booted = lambda serial: False
        for busy, minutes in ((True, "3"), (False, "1")):
            if not busy:
                self.pc.cpu = lambda pid: 0
            with mock.patch.object(rules, "QUIET_BOOT", 60), mock.patch.object(rules, "BOOT_LIMIT", 180), \
                    self.assertRaisesRegex(Refused, f"finish starting in {minutes} minutes"):
                self.leases.reserve(self.agent("a"), {}, limit=2000)
            self.assertEqual(self.leases.rows("select * from leases"), [])

    def test_slow_start_is_not_taken_for_a_hung_one(self):
        self.pc.online_after = 200
        self.ready(self.agent("a")); self.assertEqual(len(self.pc.launched), 1)

    def test_hung_start_is_retried_once(self):
        self.pc.hang = 1; self.ready(self.agent("a")); self.assertEqual(len(self.pc.launched), 2)
        self.pc.hang = 2
        with self.assertRaisesRegex(Refused, "2 tries"): self.leases.reserve(self.agent("b"), {}, limit=600)
        self.assertEqual(len(self.leases.rows("select * from leases")), 1)

    def test_serial_is_not_given_out_again_soon(self):
        a, seen = self.agent("a"), []
        for _ in range(14):
            seen.append(self.ready(a)["serial"]); self.leases.release(a)
        self.assertEqual(len(set(seen[:13])), 13); self.assertEqual(seen[13], seen[0])

    def test_emulator_that_closed_is_reported(self):
        a = self.agent("a"); lease = self.ready(a); self.pc.kill(lease["emulator"]); self.leases.purge()
        self.assertRegex(self.leases.events(a)[0], r"closed by itself.*tool\. Its exit code was 0x5\. Its log: x\.log\.$"); self.assertEqual(self.leases.mine(a), [])

    def test_crash_is_reported_when_the_agent_only_releases(self):
        a = self.agent("a"); lease = self.ready(a); self.pc.kill(lease["emulator"])
        self.assertEqual(self.leases.release(a), []); self.assertRegex(self.leases.events(a)[0], "closed by itself")

    def test_crash_is_noticed_while_the_command_that_reserved_still_runs(self):
        a = self.agent("a"); lease = self.ready(a)
        with self.leases.change() as db: db.execute("update leases set worker=?, worker_started=?", (a.pid, a.started))
        self.pc.kill(lease["emulator"]); self.leases.purge(); self.assertRegex(self.leases.events(a)[0], "closed by itself")

    def test_new_session_id_in_the_same_process_keeps_the_emulator(self):
        a = self.agent("a"); lease = self.ready(a)
        self.assertEqual(self.ready(Owner("after-clear", a.pid, a.started, "a"))["name"], lease["name"])
        self.assertEqual(self.leases.mine(self.agent("other")), [])

    def test_second_emulator_needs_a_label(self):
        a = self.agent("a"); one = self.ready(a)
        self.assertEqual(self.ready(a)["name"], one["name"])
        with self.assertRaisesRegex(Refused, "already have"): self.leases.reserve(a, {"play": True})
        self.assertNotEqual(self.ready(a, label="two", play=True)["name"], one["name"])
        self.leases.release(a, "two"); self.assertEqual(len(self.leases.mine(a)), 1)

    def test_game_mode(self):
        a, b, late = map(self.agent, ("a", "b", "late"))
        self.ready(a, keep="signed_in"); self.ready(b); self.pc.launch("mine", 5554, []); self.pc.sleep(10)
        token, running = self.leases.game_on()
        self.assertEqual(running, 3)
        self.waits(late, "game mode is on")
        begun = self.pc.now()
        self.assertTrue(self.leases.game_close(token))
        self.assertGreater(self.pc.now() - begun, 100, "must leave the warning time")
        self.assertEqual(self.pc.devices, {})
        self.assertIn(("signed_in", "shell"), self.pc.shut_down)
        self.assertIn("game mode", self.leases.events(b)[0])
        self.waits(b, "game mode is on")
        self.leases.game_off()
        self.assertEqual([w["project"] for w in self.leases.status()["queue"]], ["a", "b", "late"])
        self.ready(b)

    def test_game_mode_switched_off_in_time(self):
        a = self.agent("a"); self.ready(a); token, _ = self.leases.game_on(warning=6000)
        closer = threading.Thread(target=self.leases.game_close, args=(token,)); closer.start()
        self.pc.sleep(20); self.leases.game_off(); closer.join()
        self.assertEqual(len(self.leases.mine(a)), 1); self.assertIsNone(self.leases.mine(a)[0]["ending"])

    def test_game_mode_during_a_start(self):
        a, result = self.agent("a"), []
        worker = threading.Thread(target=lambda: result.append(self.leases.reserve(a, {}, limit=200))); worker.start()
        end = time.monotonic() + 30
        while not self.pc.launched and time.monotonic() < end: time.sleep(0.01)
        token, _ = self.leases.game_on(warning=0); self.assertTrue(self.leases.game_close(token)); worker.join()
        self.assertEqual(result[0][0], "waiting"); self.assertEqual(self.pc.devices, {})

    def test_cleanup_keeps_lowest_and_latest(self):
        self.pc.list += [avd("mid_google", "29"), avd("twin_google", "37.0"), avd("tab1", "35", "play", "tablet")]
        self.assertEqual({a["name"] for a in self.leases.extras()}, {"mid_google", "new_google"})
        with self.assertRaisesRegex(Refused, "not above the limit"): self.leases.cleanup(["mid_google", "old_google"])
        self.assertEqual(self.pc.deleted, [])
        a = self.agent("a"); self.ready(a)
        with self.assertRaisesRegex(Refused, "in use by a"): self.leases.cleanup(["new_google"])
        self.leases.release(a); self.leases.cleanup(["mid_google"]); self.assertEqual(self.pc.deleted, ["mid_google"])

    def test_avd_is_created_and_prepared_once(self):
        a, b = map(self.agent, "ab")
        self.together(lambda: self.ready(a, limit=6000, tablet=True), lambda: self.ready(b, limit=6000, tablet=True))
        self.assertEqual(sum("-wipe-data" in flags for _, flags in self.pc.launched), 1)
        self.assertEqual(len([x for x in self.pc.list if x["form"] == "tablet"]), 1)

    def test_no_third_avd_of_a_type(self):
        self.pc.image_list = [avd("", "30")]
        with self.assertRaisesRegex(Refused, "which is the limit"): self.leases.reserve(self.agent("a"), {"api": "30"})

    def test_extra_version_that_the_user_agreed_to(self):
        self.pc.image_list = [avd("", "30"), avd("", "29")]
        name = "agents_phone_google_api_30"
        self.leases.protected_file.with_name("extra.json").write_text(json.dumps({name: "agreed"}))
        self.assertEqual(self.ready(self.agent("a"), api="30")["avd"], name)
        self.assertEqual(self.leases.extras(), [])
        with self.assertRaisesRegex(Refused, "which is the limit"): self.leases.reserve(self.agent("b"), {"api": "29"})
        self.leases.release(self.agent("c"))
        with self.assertRaisesRegex(Refused, "not above the limit"): self.leases.cleanup([name])

    def test_graphics_options_reach_the_emulator(self):
        self.pc.list.append(avd("older_google", "23"))
        self.ready(self.agent("a")); self.ready(self.agent("b"), gpu="host", features=["Vulkan"]); self.ready(self.agent("c"), api="lowest", features=["X"])
        found = [(f[f.index("-gpu") + 1], f[f.index("-feature") + 1] if "-feature" in f else None) for _, f in self.pc.launched]
        self.assertEqual(found, [("host", None), ("host", "Vulkan"), ("host", "X,-GLDMA,-GLDMA2")])

    def test_software_drawing_only_as_a_fallback(self):
        def drawn(): return [f[f.index("-gpu") + 1] for _, f in self.pc.launched]
        self.pc.hang = 1; self.ready(self.agent("a")); self.assertEqual(drawn(), ["host", "swiftshader_indirect"])
        self.pc.hang = 1; self.ready(self.agent("b"), gpu="host"); self.assertEqual(drawn()[2:], ["host", "host"])
        self.pc.gpu = False; self.ready(self.agent("c")); self.ready(self.agent("d"), gpu="software")
        self.assertEqual(drawn()[4:], ["swiftshader_indirect"] * 2)

    def test_avd_with_a_read_only_file_is_deleted_completely(self):
        machine, home = Machine.__new__(Machine), Path(self.folder)
        machine.avd_home, folder = home, home / "x.avd"
        (folder / "data").mkdir(parents=True)
        for file in (folder / "config.ini", home / "x.ini", folder / "data" / "pstore.bin"): file.write_text("")
        os.chmod(folder / "data" / "pstore.bin", 0o444)
        machine.delete_avd({"name": "x", "folder": str(folder)})
        self.assertFalse(folder.exists() or (home / "x.ini").exists())

    def test_ready_means_that_the_screen_is_drawn(self):
        machine = Machine.__new__(Machine)
        for boot, focus, expected in [  # as printed by Android 7 and 16
                ("", "", False), ("1", "null", False), ("1", "Window{a2be615 u0 KeyguardScrim}", False),
                ("1", "Window{1 u0 com.android.settings/com.android.settings.FallbackHome}", False),
                ("1", "Window{d61f96b u0 com.android.launcher3/com.android.launcher3.Launcher}", True)]:
            machine.adb = lambda *args, **_: boot if "getprop" in args else f"  mCurrentFocus={focus}\n  mFocusedApp=x"
            self.assertEqual(machine.booted("emulator-5560"), expected, focus)


if __name__ == "__main__":
    unittest.main()
