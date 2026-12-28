"""The parts that touch this computer, run for real on Windows, macOS and Linux. No Android SDK is needed."""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import emu
import machine
from machine import Machine, system

SLEEP = [sys.executable, "-c", "import time; time.sleep(60)"]
POSIX = sys.platform != "win32"
MAC = sys.platform == "darwin"


def until(condition, seconds=15):
    end = time.time() + seconds
    while not condition() and time.time() < end:
        time.sleep(0.1)
    return condition()


class System(unittest.TestCase):
    def setUp(self):
        self.pc = Machine()

    def child(self, command=None):
        child = subprocess.Popen(command or SLEEP)
        self.addCleanup(lambda: (child.kill(), child.wait()))
        return child

    def test_memory(self):
        ram, reservable = self.pc.memory()
        self.assertTrue(0.05 < ram <= self.pc.total_memory() < 10000, (ram, self.pc.total_memory()))
        self.assertGreater(reservable, 0.05)

    def test_start_time(self):
        before = time.time()
        child = self.child()
        self.assertLess(abs(self.pc.started(child.pid) - before), 3)
        self.assertEqual(self.pc.started(child.pid), self.pc.started(child.pid))
        self.assertIsNone(self.pc.started(None))
        self.assertIsNone(self.pc.started(2**22 + 12345))

    def test_cpu(self):
        idle, busy = self.child(), self.child([sys.executable, "-c", "while True: pass"])
        self.assertTrue(until(lambda: self.pc.cpu(busy.pid) > 1))
        self.assertLess(self.pc.cpu(idle.pid), 1)

    def test_processes(self):
        child = self.child()
        parent, name = self.pc.processes()[child.pid]
        self.assertEqual(parent, os.getpid())
        self.assertIn("python", name)

    def test_kill_and_an_end_that_the_parent_has_not_noticed(self):
        child = self.child()
        self.pc.kill(child.pid)
        self.assertTrue(until(lambda: self.pc.started(child.pid) is None))
        self.assertTrue(until(lambda: child.pid not in self.pc.processes()))
        self.pc.kill(child.pid)  # already gone

    @unittest.skipUnless(POSIX, "macOS and Linux")
    def test_kill_ends_the_helpers_of_an_emulator_and_nothing_else(self):
        leader = subprocess.Popen(["bash", "-c", "sleep 61 & echo $!; wait"], stdout=subprocess.PIPE, text=True, start_new_session=True)
        helper, member = int(leader.stdout.readline()), self.child()
        self.pc.kill(leader.pid)
        leader.communicate(timeout=10)
        self.assertTrue(until(lambda: self.pc.started(helper) is None))
        self.pc.kill(member.pid)  # in the group of this test, which must survive
        self.assertTrue(until(lambda: self.pc.started(member.pid) is None))

    def test_port(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            self.assertFalse(self.pc.port_free(s.getsockname()[1]))

    @unittest.skipUnless(POSIX, "macOS and Linux")
    def test_port_is_free_again_right_after_use(self):
        with socket.socket() as server, socket.socket() as client:
            port = 5698  # below the range that systems give out by themselves, since port_free also checks the next one
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # as the emulator does; Linux needs it on both sides
            server.bind(("127.0.0.1", port))
            server.listen()
            client.connect(("127.0.0.1", port))
            server.accept()[0].close()  # this side closes first, so its port lingers
            client.recv(1)
        self.assertTrue(self.pc.port_free(port))

    @unittest.skipUnless(POSIX, "macOS and Linux")
    def test_shell_is_found_by_name(self):
        child = self.child(["bash", "-c", "sleep 60; true"])
        self.assertTrue(until(lambda: self.pc.processes().get(child.pid, (0, ""))[1] == "bash"))

    @unittest.skipUnless(POSIX, "macOS and Linux")
    def test_long_program_name(self):
        with tempfile.TemporaryDirectory() as folder:
            program, source = Path(folder) / "qemu-system-x86_64-headless", Path(folder) / "a.c"
            source.write_text("#include <unistd.h>\nint main(void) { sleep(60); return 0; }\n")
            subprocess.run(["cc", str(source), "-o", str(program)], check=True)
            child = self.child([str(program)])
            self.assertTrue(until(lambda: self.pc.processes().get(child.pid, (0, ""))[1] == program.name))

    def test_images_for_this_processor(self):
        with tempfile.TemporaryDirectory() as folder:
            for abi in ("x86", "x86_64", "arm64-v8a", "armeabi-v7a"):
                image = Path(folder) / "system-images" / "android-34" / "google_apis" / abi
                image.mkdir(parents=True)
                (image / "source.properties").write_text(f"SystemImage.Abi={abi}\nSystemImage.TagId=google_apis\n")
            with mock.patch.object(machine, "SDK", Path(folder)):
                for arm, abis in ((True, {"arm64-v8a"}), (False, {"x86", "x86_64"})):
                    with mock.patch.object(system, "is_arm", lambda: arm):
                        self.assertEqual({i["abi"] for i in self.pc.images()}, abis)

    @unittest.skipUnless(POSIX, "a script cannot stand in for emulator.exe")
    def test_launch_outlives_its_command_and_keeps_its_data_apart(self):
        """A fake emulator, started by a process that ends and whose process group is then killed."""
        with tempfile.TemporaryDirectory() as folder:
            fake = Path(folder) / "sdk" / "emulator" / "emulator"
            fake.parent.mkdir(parents=True)
            fake.write_text('#!/bin/bash\necho "$TMPDIR|$*"\nsleep 60; true\n')
            fake.chmod(0o755)
            code = (f"import sys, time; sys.path.insert(0, {str(Path(machine.__file__).parent)!r}); import machine; "
                    "print(machine.Machine().launch('lease-x', 5560, ['-read-only']), flush=True); time.sleep(30)")
            env = {**os.environ, "ANDROID_HOME": str(Path(folder) / "sdk"), "ANDROID_AVD_HOME": str(Path(folder) / "avd")}
            starter = subprocess.Popen([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, text=True, start_new_session=True)
            pid = int(starter.stdout.readline())
            self.addCleanup(self.pc.kill, pid)
            tmp = Path(folder) / "agent-emulators-tmp" / "lease-x"
            self.assertTrue(until(lambda: (tmp / "emulator.log").read_text()))
            os.killpg(starter.pid, 9)
            starter.communicate(timeout=20)
            time.sleep(0.5)
            self.assertIsNotNone(self.pc.started(pid))
            self.assertEqual((tmp / "emulator.log").read_text().strip(),
                             f"{tmp}|-avd lease-x -port 5560 -no-audio -no-boot-anim -no-window -read-only")
            self.pc.kill(pid)

    def test_data_is_removed_although_a_helper_still_writes(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(Machine, "tmp", Path(folder)), \
                mock.patch.object(Machine, "avd_home", Path(folder)):
            data = Path(folder) / "lease-x"
            (data / "sub").mkdir(parents=True)
            remove, calls = shutil.rmtree, []
            def rmtree(path, **options):
                remove(path, **options)
                calls.append(path)
                if len(calls) == 1:
                    data.mkdir()
            with mock.patch.object(machine.shutil, "rmtree", rmtree):
                self.pc.forget("lease-x")
            self.assertFalse(data.exists())

    def test_evidence_of_an_emulator_that_ended_is_kept(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(Machine, "tmp", Path(folder)), mock.patch.object(machine, "KEPT_LOGS", 2):
            for number in range(4):
                (Path(folder) / f"lease-{number}").mkdir()
                (Path(folder) / f"lease-{number}" / "emulator.log").write_text("log")
                if not POSIX:
                    child = self.child([sys.executable, "-c", "import os, time; time.sleep(1); os._exit(0xC0000005 - 2**32)"])
                    self.pc.record_exit(f"lease-{number}", child.pid)
                text = self.pc.keep_evidence(f"lease-{number}")
                self.pc.forget(f"lease-{number}")
                time.sleep(0.05)
            self.assertEqual(sorted(p.name for p in (Path(folder) / "ended-by-itself").iterdir()), ["lease-2", "lease-3"])
            self.assertEqual("the emulator crashed" in text, not POSIX)
            self.assertEqual(Path(text.split("Its log: ")[1]).read_text(), "log")

    def test_graphics_card(self):
        import system_posix
        for mac, virtual, cards, expected in ((True, "0\n", [], True), (True, "1\n", [], False), (True, "", [], True),
                                              (False, "", [], False), (False, "", [__file__], True)):
            with self.subTest(mac=mac, virtual=virtual, cards=cards), mock.patch.object(system_posix, "MAC", mac), \
                    mock.patch.object(system_posix, "output", return_value=virtual), mock.patch.object(Path, "glob", return_value=cards):
                self.assertEqual(system_posix.has_gpu(), expected)

    def test_sweep(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(Machine, "tmp", Path(folder) / "tmp"), \
                mock.patch.object(Machine, "avd_home", Path(folder)):
            for name in ("lease-left", "lease-running", "lease-new", "other"):
                (Path(folder) / "tmp" / name).mkdir(parents=True)
                if name != "lease-new":
                    os.utime(Path(folder) / "tmp" / name, (1e9, 1e9))
            (Path(folder) / "lease-running.ini").write_text("")
            self.pc.sweep()
            self.assertEqual({p.name for p in (Path(folder) / "tmp").iterdir()}, {"lease-running", "lease-new", "other"})

    def test_avd_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            self.assertEqual(machine.avd_folder({"ANDROID_USER_HOME": folder}), Path.home() / ".android" / "avd")
            (home / "avd").mkdir()
            self.assertEqual(machine.avd_folder({"ANDROID_USER_HOME": folder}), home / "avd")
            self.assertEqual(machine.avd_folder({"ANDROID_AVD_HOME": "x", "ANDROID_USER_HOME": folder}), Path("x"))

    def test_first_avd_gets_its_folder(self):
        def avdmanager(command, env, **_):  # the real one uses another folder if this one is missing
            if Path(env["ANDROID_AVD_HOME"]).is_dir():
                (Path(env["ANDROID_AVD_HOME"]) / "x.ini").write_text("")
            return mock.Mock(stdout="", stderr="")
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(Machine, "avd_home", Path(folder) / "a" / "avd"), \
                mock.patch.object(machine.subprocess, "run", avdmanager):
            self.pc.create_avd("x", {"form": "phone", "package": "p"})

    def test_read_only_files_of_an_avd_are_deleted(self):
        with tempfile.TemporaryDirectory() as folder:
            avd = Path(folder) / "x.avd"
            avd.mkdir()
            (avd / "config.ini").write_text("a=b")
            (avd / "pstore.bin").write_text("x")
            (avd / "pstore.bin").chmod(0o444)
            (Path(folder) / "x.ini").write_text("path=x")
            with mock.patch.object(Machine, "avd_home", Path(folder)):
                self.pc.delete_avd({"name": "x", "folder": str(avd)})
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_owner_is_found_without_variables(self):
        tree = {os.getpid(): (50, "python3"), 50: (60, "zsh"), 60: (1, "claude")}
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "s"}), mock.patch.object(Machine, "processes", lambda _: tree), \
                mock.patch.object(Machine, "started", lambda _, pid: 5.0 if pid == 60 else None):
            os.environ.pop("CLAUDE_PID", None)
            self.assertEqual(emu.find_owner(self.pc).pid, 60)


@unittest.skipUnless(MAC or shutil.which("gio") or os.environ.get("CI") and POSIX, "macOS, or Linux with 'gio' (package libglib2.0-bin)")
class Shortcuts(unittest.TestCase):
    def test_shortcuts_run_the_command(self):
        """Make the real shortcuts, for a folder with awkward characters, and start one."""
        with tempfile.TemporaryDirectory() as home:
            folder = Path(home) / 'My "own" $folder 100%'
            folder.mkdir()
            (Path(home) / "Desktop").mkdir()
            script, result = folder / "fake emu.py", Path(home) / "result.txt"
            script.write_text(f"import os, sys\nopen({str(result)!r}, 'w').write(os.environ['ANDROID_HOME'] + '|' + ' '.join(sys.argv[1:]))\n")
            with mock.patch.dict(os.environ, {"HOME": home}):
                made = system.shortcuts(script, {"ANDROID_HOME": str(folder)})
            self.assertTrue(made)
            for path in made:
                self.assertTrue(Path(path).exists(), path)
            on = next(p for p in made if "on." in Path(p).name)
            subprocess.run(["open", on] if MAC else ["gio", "launch", on], check=True, timeout=30)
            self.assertTrue(until(lambda: result.exists() and result.read_text(), 30))
            self.assertEqual(result.read_text(), f"{folder}|game on")


@unittest.skipUnless(POSIX, "macOS and Linux")
class Parsing(unittest.TestCase):
    def test_linux(self):
        text = "MemTotal: 16000 kB\nMemFree: 1 kB\nMemAvailable:    9000 kB\nSwapTotal: 4000 kB\nSwapFree: 3000 kB\n"
        self.assertEqual(system.parse_meminfo(text), (9000 * 1024, 12000 * 1024, 16000 * 1024))
        fields = " ".join(["S", "77"] + ["0"] * 9 + ["30", "12"] + ["0"] * 6 + ["4242"] + ["0"] * 5)
        self.assertEqual(system.parse_stat(f"12 (tmux: a) b) {fields}"), ("S", 77, 4242, 42))

    def test_macos(self):
        text = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:      100.\nPages active:    900.\n"
                "Pages inactive:  200.\nPages speculative: 30.\nPages purgeable: 7.\n")
        self.assertEqual(system.parse_vm_stat(text), 330 * 16384)
        self.assertEqual((system.parse_ps_time("   1:02.50\n"), system.parse_ps_time("1:00:01"), system.parse_ps_time("")), (62.5, 3601, 0))
        self.assertEqual(system.parse_ps_start("Ss   Mon Dec 28 12:00:05 2026\n"), 1798459205)
        self.assertIsNone(system.parse_ps_start("Z    Mon Dec 28 12:00:05 2026"))
        self.assertIsNone(system.parse_ps_start(""))

    def test_program_names(self):
        self.assertEqual(system.program("/Users/a/.local/share/claude/versions/2.1.358"), "claude")
        self.assertEqual(system.program("-zsh"), "zsh")


if __name__ == "__main__":
    unittest.main()
