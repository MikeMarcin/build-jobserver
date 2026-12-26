"""Prove the limit against private pools."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


TOOL = Path(__file__).resolve().parents[1]
WRAPPER = TOOL / "ninja"
NINJA = shutil.which("ninja")
TIMEOUT = 90
sys.path.insert(0, str(TOOL))

import build_jobserver as server  # noqa: E402
import jobserver_ninja as client  # noqa: E402


class Pool:
    def __init__(self, test: unittest.TestCase, root: Path, tokens: int) -> None:
        self.root, self.tokens = root, tokens
        self.start()
        test.addCleanup(self.kill)

    def start(self) -> None:
        self.process = subprocess.Popen(
            [sys.executable, str(TOOL / "build_jobserver.py"), "serve", "--tokens", str(self.tokens)],
            env=os.environ | {"BUILD_JOBSERVER_DIR": str(self.root)}, stdout=subprocess.DEVNULL)
        assert server.wait_until(lambda: (server.server_record(self.root) or {}).get("pid") == self.process.pid)

    def kill(self) -> None:
        self.process.kill()
        self.process.wait()

    def take(self, count: int) -> int:
        """Tokens taken from the pool, up to count."""
        descriptor = os.open(self.root / "fifo", os.O_RDWR | os.O_NONBLOCK)
        try:
            return len(os.read(descriptor, count))
        except BlockingIOError:
            return 0
        finally:
            os.close(descriptor)

    def free(self) -> int:
        descriptor = os.open(self.root / "fifo", os.O_RDONLY | os.O_NONBLOCK)
        try:
            return server.free_tokens(descriptor)
        finally:
            os.close(descriptor)

    def leases(self) -> int:
        return len(server.clients(self.root))


@unittest.skipIf(os.name == "nt" or NINJA is None, "needs POSIX and ninja")
class JobserverTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.live = self.root / "live"
        self.live.mkdir()
        self.environment = {
            key: value for key, value in os.environ.items()
            if key not in ("MAKEFLAGS", "BUILD_JOBSERVER_NINJA", "BUILD_JOBSERVER", client.INHERITED)
        } | {"BUILD_JOBSERVER_DIR": str(self.root / "pool")}

    def tree(self, name: str, jobs: int, command: str | None = None) -> Path:
        """A tree whose jobs each record how many jobs run beside them."""
        tree = self.root / name
        tree.mkdir(parents=True)
        command = command or (
            f"touch {self.live}/{name}.$out; ls {self.live} | wc -l >> {self.root}/peaks; "
            f"sleep 0.15; rm {self.live}/{name}.$out; touch $out")
        (tree / "build.ninja").write_text(
            f"rule r\n  command = {command}\n"
            + "".join(f"build o{index}: r\n" for index in range(jobs)))
        return tree

    def start(self, tree: Path, *arguments: str, **environment: str) -> subprocess.Popen:
        build = subprocess.Popen([str(WRAPPER), *arguments], cwd=tree, env=self.environment | environment,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        self.addCleanup(self.end, build)
        return build

    def end(self, build: subprocess.Popen) -> None:
        """Leave nothing running after a failed test."""
        try:
            os.killpg(build.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        build.communicate()

    def appears(self, name: str) -> Path:
        self.assertTrue(server.wait_until((self.root / name).exists, TIMEOUT), name)
        return self.root / name

    def finish(self, build: subprocess.Popen, code: int = 0) -> str:
        output, _ = build.communicate(timeout=TIMEOUT)
        self.assertEqual(build.returncode, code, output)
        return output

    def peak(self) -> int:
        return max(int(line) for line in (self.root / "peaks").read_text().split())

    def test_concurrent_builds_stay_within_the_pool(self) -> None:
        pool = Pool(self, self.root / "pool", 3)
        builds = [self.start(self.tree(name, 9), "-j", "20") for name in ("a", "b")]
        for build in builds:
            self.finish(build)
        self.assertEqual(self.peak(), 3)
        self.assertEqual((pool.free(), pool.leases()), (3, 0))

    def test_a_serial_request_stays_serial(self) -> None:
        pool = Pool(self, self.root / "pool", 3)
        self.finish(self.start(self.tree("a", 4), "-vj1"))
        self.assertEqual(self.peak(), 1)
        self.assertEqual(pool.free(), 3)

    def test_failure_and_signals_return_every_token(self) -> None:
        pool = Pool(self, self.root / "pool", 3)
        self.finish(self.start(self.tree("fail", 3, "false")), 1)
        for number in (signal.SIGTERM, signal.SIGINT):
            build = self.start(self.tree(f"stop{number}", 3, f"touch {self.root}/up{number}; sleep 30"))
            self.appears(f"up{number}")
            build.send_signal(number)
            self.finish(build, 130)
        self.assertEqual((pool.free(), pool.leases()), (3, 0))

    def test_a_signal_during_the_start_of_ninja_is_not_lost(self) -> None:
        Pool(self, self.root / "pool", 1)
        slow = ("import subprocess, sys, time; start = subprocess.Popen.__init__\n"
                "def init(self, *a, **k):\n    start(self, *a, **k)\n    time.sleep(1)\n"
                "subprocess.Popen.__init__ = init\n"
                f"sys.path.insert(0, {str(TOOL)!r}); import jobserver_ninja; sys.exit(jobserver_ninja.main())")
        build = subprocess.Popen([sys.executable, "-c", slow], cwd=self.tree("a", 1, f"touch {self.root}/up; sleep 30"),
                                 env=self.environment | {"BUILD_JOBSERVER_NINJA": str(WRAPPER)}, start_new_session=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(self.end, build)
        self.appears("up")
        build.send_signal(signal.SIGTERM)
        began = time.monotonic()
        self.finish(build, 130)
        self.assertLess(time.monotonic() - began, 25)

    def test_one_build_at_a_time_in_a_tree(self) -> None:
        # The command makes no output, so each build runs every job.
        tree = self.tree("a", 2, f"touch {self.live}/$$$$; ls {self.live} | wc -l >> {self.root}/peaks; "
                                 f"sleep 0.3; rm {self.live}/$$$$")
        for case in ("no server", "a pool"):
            with self.subTest(case=case):
                if case == "a pool":
                    Pool(self, self.root / "pool", 6)
                (self.root / "peaks").write_text("")
                builds = [self.start(tree.parent, "-j1", "-C", "a"), self.start(tree, "-j1"), self.start(tree, "-j1")]
                output = "".join(self.finish(build) for build in builds)
                self.assertEqual(self.peak(), 1)
                self.assertEqual(len((self.root / "peaks").read_text().split()), 6)
                self.assertRegex(output, r"another build runs in \S+/a \(pid \d+\); waiting")

    def test_a_build_may_build_its_own_tree(self) -> None:
        Pool(self, self.root / "pool", 1)
        tree = self.tree("a", 0)
        (tree / "build.ninja").write_text(
            f"rule again\n  command = env -u MAKEFLAGS {WRAPPER} -C {tree} inner\nrule r\n  command = touch $out\n"
            "build outer: again\nbuild inner: r\n")
        self.finish(self.start(tree, "outer"))
        self.assertTrue((tree / "inner").exists())

    def test_builds_that_need_each_others_token_and_tree_both_finish(self) -> None:
        # The first build holds the only token, and its job builds the tree that
        # the second build wants before it gets a token.
        Pool(self, self.root / "pool", 1)
        shared = self.tree("shared", 1, "touch $out")
        first = self.start(self.tree("a", 1, f"touch {self.root}/up; while ! [ -e {self.root}/go ]; do sleep 0.05; done; "
                                             f"{WRAPPER} -C {shared}"))
        self.appears("up")
        second = self.start(shared)
        self.assertIn("every build job", second.stdout.readline())
        (self.root / "go").touch()
        self.finish(first)
        self.finish(second)

    def test_a_tree_stays_locked_for_ninja_but_not_for_what_it_leaves_behind(self) -> None:
        pool = Pool(self, self.root / "pool", 4)
        with self.subTest(case="the wrapper is killed and Ninja still runs"):
            tree = self.tree("a", 1, f"touch {self.root}/up; sleep 2; touch {self.root}/done; touch $out")
            build = self.start(tree)
            self.appears("up")
            build.kill()
            self.assertIn("another build runs", self.finish(self.start(tree)))
            self.assertTrue((self.root / "done").exists())
        with self.subTest(case="a command leaves a process running"):
            tree = self.tree("b", 1, "(sleep 60 >/dev/null 2>&1 &) ; touch $out")
            self.finish(self.start(tree))
            began = time.monotonic()
            self.assertNotIn("another build runs", self.finish(self.start(tree)))
            self.assertLess(time.monotonic() - began, 30)
        self.assertIsNotNone(pool)

    def test_a_killed_ninja_keeps_its_lease_for_running_commands(self) -> None:
        pool = Pool(self, self.root / "pool", 2)
        build = self.start(self.tree("a", 1, f"echo $$PPID > {self.root}/ninja.tmp; "
                                              f"mv {self.root}/ninja.tmp {self.root}/ninja; sleep 1; touch $out"))
        os.kill(int(self.appears("ninja").read_text()), signal.SIGKILL)
        self.finish(build, 137)
        self.assertEqual(pool.leases(), 1)

    def test_restarts_neither_strand_waiting_builds_nor_widen_the_pool(self) -> None:
        pool = Pool(self, self.root / "pool", 1)
        running = self.start(self.tree("a", 3))
        self.assertTrue(server.wait_until(lambda: pool.leases() == 1))
        waiting = self.start(self.tree("b", 3))
        self.assertIn("waiting", waiting.stdout.readline())
        self.assertEqual(pool.leases(), 1, "a waiting build must not hold off the server's refill")
        pool.kill()
        pool.start()
        self.finish(running)
        self.finish(waiting)
        self.assertEqual(self.peak(), 1)

    def test_an_idle_pool_regains_lost_tokens(self) -> None:
        pool = Pool(self, self.root / "pool", 3)
        self.assertEqual(pool.take(3), 3)
        self.assertTrue(server.wait_until(lambda: pool.free() == 3))

    def test_a_refill_never_counts_a_token_that_a_build_is_taking(self) -> None:
        pool = Pool(self, self.root / "pool", 1)
        pool.kill()
        pool.root.joinpath("server.lock").touch()
        descriptor = os.open(pool.root / "fifo", os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, descriptor)
        os.write(descriptor, b"+")
        with server.pool_lock(pool.root):
            self.assertEqual(os.read(descriptor, 1), b"+")
            refill = subprocess.Popen([sys.executable, "-c", (
                "import os, sys, build_jobserver as s; from pathlib import Path; r = Path(sys.argv[1]);"
                "print(s.reconcile(r, os.open(r/'fifo', os.O_RDONLY | os.O_NONBLOCK), os.open(r/'fifo', os.O_RDWR), 1))"),
                str(pool.root)], cwd=TOOL, stdout=subprocess.PIPE, text=True)
            time.sleep(0.5)
            _, lease = client.take_lease(pool.root)
        self.addCleanup(os.close, lease)
        self.assertEqual(refill.communicate(timeout=TIMEOUT)[0].strip(), "0")

    @unittest.skipIf(shutil.which("cmake") is None, "cmake is unavailable")
    def test_regeneration_and_nested_builds_need_only_one_token(self) -> None:
        # CMake clears MAKEFLAGS while it configures, and the legacy try_compile
        # signature builds outside CMakeScratch.
        pool = Pool(self, self.root / "pool", 1)
        source, build = self.root / "source", self.root / "tree"
        source.mkdir()
        (source / "main.c").write_text("int main(void) { return 0; }\n")
        (source / "CMakeLists.txt").write_text(
            "cmake_minimum_required(VERSION 3.28)\nproject(p C)\n"
            "try_compile(works ${CMAKE_BINARY_DIR}/probe ${CMAKE_SOURCE_DIR}/main.c)\n"
            "execute_process(COMMAND ${CMAKE_MAKE_PROGRAM} -C ${CMAKE_SOURCE_DIR}/nested COMMAND_ERROR_IS_FATAL ANY)\n"
            "add_executable(p main.c)\n")
        self.tree("source/nested", 2, "touch $out")
        self.run_cmake("-S", source, "-B", build, "-G", "Ninja", f"-DCMAKE_MAKE_PROGRAM={WRAPPER}")
        time.sleep(1)
        (source / "CMakeLists.txt").touch()
        self.run_cmake("--build", build, "--parallel", "8")
        self.assertTrue((build / "p").exists())
        self.assertEqual(pool.free(), 1)

    def run_cmake(self, *arguments: object, **environment: str) -> str:
        result = subprocess.run(["cmake", *map(str, arguments)], env=self.environment | environment,
                                capture_output=True, text=True, timeout=TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def arguments(self, *given: str, version: str = "1.13.2", cwd: Path | None = None, **environment: str) -> str:
        """What the wrapper passes to Ninja."""
        fake = self.root / "fake-ninja"
        fake.write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo {version} || echo "$@"\n')
        fake.chmod(0o755)
        return self.finish(self.start(cwd or self.root, *given, BUILD_JOBSERVER_NINJA=str(fake), **environment)).strip()

    def test_builds_outside_the_pool_stay_bounded(self) -> None:
        width = min(8, os.cpu_count() or 1)
        with self.subTest(case="no server"):
            self.assertEqual(self.arguments("all"), f"-j {width} -- all")
            self.assertEqual(self.arguments("-j", "4", "all"), "-j 4 -- all")
        with self.subTest(case="a stale inherited pool"):
            self.assertEqual(self.arguments(MAKEFLAGS=f"--jobserver-auth=fifo:{self.root}/gone"), f"-j {width}")
        Pool(self, self.root / "pool", 2)
        with self.subTest(case="old Ninja, even inside a joined build"):
            self.assertEqual(self.arguments("-j4", version="1.12.1",
                                            MAKEFLAGS=f"--jobserver-auth=fifo:{self.root}/pool/fifo"), "-j 4")
        with self.subTest(case="opt out"):
            self.assertEqual(self.arguments("-j4", BUILD_JOBSERVER="OFF"), "-j4")
        with self.subTest(case="a sandbox that blocks the pool"):
            (self.root / "pool/clients").chmod(0o500)
            self.assertEqual(self.arguments("-j4"), "-j 4")
            (self.root / "pool/clients").chmod(0o700)

    def test_queries_and_probes_do_not_wait_for_a_full_pool(self) -> None:
        pool = Pool(self, self.root / "pool", 1)
        build = self.start(self.tree("a", 1, "sleep 3; touch $out"))
        self.assertTrue(server.wait_until(lambda: pool.leases() == 1))
        self.assertEqual(self.arguments("-t", "targets"), "-t targets")
        self.assertEqual(self.arguments("--version"), "1.13.2")
        for directory in ("CMakeFiles/CMakeScratch/TryCompile-1", "CMakeFiles/CMakeTmp"):
            probe = self.root / directory
            probe.mkdir(parents=True)
            self.assertEqual(self.arguments("-v", "cmTC_1", cwd=probe), "-v cmTC_1")
        self.assertIsNone(build.poll(), "the pool was still full")
        self.finish(build)

    def test_wrappers_on_path_are_not_mistaken_for_ninja(self) -> None:
        other = self.root / "other"
        links = self.root / "bin"
        other.mkdir()
        links.mkdir()
        for name in ("ninja", "jobserver_ninja.py", "build_jobserver.py"):
            shutil.copy2(TOOL / name, other)
        tree = self.tree("a", 1, "touch $out")
        for installed in (WRAPPER, other / "ninja"):
            with self.subTest(installed=installed):
                (links / "ninja").unlink(missing_ok=True)
                (links / "ninja").symlink_to(installed)
                path = os.pathsep.join([str(links), str(other), str(TOOL), os.environ["PATH"]])
                self.assertRegex(self.finish(self.start(self.root, "--version", PATH=path)), r"^\d+\.\d+")
                self.finish(self.start(tree, PATH=path))
        with self.subTest(case="another copy is named as Ninja"):
            self.finish(self.start(tree, BUILD_JOBSERVER_NINJA=str(other / "ninja")))

    def test_job_options_are_read_as_ninja_reads_them(self) -> None:
        for given, expected in (
            (["-vj4", "a"], (["-v", "--", "a"], "4", ".")),
            (["a", "-j", "1", "-j8"], (["--", "a"], "8", ".")),
            (["-C", "-j1", "-k0"], (["-C", "-j1", "-k", "0"], None, "-j1")),
            (["--", "-j4"], (["--", "-j4"], None, ".")),
            (["--quiet"], (["--quiet"], None, ".")),
        ):
            with self.subTest(arguments=given):
                self.assertEqual(client.split_jobs(given), expected)

    def install(self, platform: str, *arguments: str) -> subprocess.CompletedProcess:
        """Run install.py in a private home, with stand-ins for the service managers."""
        self.home = self.root / "home"
        self.calls = self.root / "calls"
        fakes = self.root / "fakes"
        fakes.mkdir(exist_ok=True)
        for name in ("launchctl", "systemctl", "xcode-select"):
            (fakes / name).write_text(
                f'#!/bin/sh\necho {name} "$@" >> {self.calls}\ncase "$*" in\n'
                f'  *enable*|*bootstrap*) case "$*" in *disable*) act=stop ;; *) act="start --tokens 2" ;; esac ;;\n'
                f'  *bootout*) act=stop ;;\n  *) exit 0 ;;\nesac\n'
                f'exec {sys.executable} {self.home}/.local/share/build-jobserver/build_jobserver.py $act >/dev/null\n')
            (fakes / name).chmod(0o755)
        return subprocess.run(
            [sys.executable, "-c", f"import sys; sys.platform = {platform!r}; import runpy; sys.argv = ['install.py', *sys.argv[1:]];"
             "runpy.run_path('install.py', run_name='__main__')", *arguments],
            cwd=TOOL, capture_output=True, text=True, timeout=TIMEOUT,
            env=self.environment | {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config"),
                                    "PATH": f"{fakes}:{os.environ['PATH']}"})

    def test_install_upgrade_and_uninstall_leave_other_files_alone(self) -> None:
        self.addCleanup(lambda: server.server_record(self.root / "pool") and server.stop(self.root / "pool"))
        for platform, service, start in (
            ("darwin", "Library/LaunchAgents/local.build-jobserver.plist", "launchctl bootstrap"),
            ("linux", ".config/systemd/user/build-jobserver.service", "systemctl --user enable --now"),
        ):
            with self.subTest(platform=platform):
                bin_directory = self.root / "home/.local/bin"
                bin_directory.mkdir(parents=True, exist_ok=True)
                (bin_directory / "other").write_text("")
                first = self.install(platform)
                self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
                self.assertIn(start, self.calls.read_text())
                pid = server.server_record(self.root / "pool")["pid"]
                self.assertEqual(self.install(platform).returncode, 0, "installing again upgrades")
                self.assertNotEqual(server.server_record(self.root / "pool")["pid"], pid, "the new version runs")
                written = (self.home / service).read_text()
                self.assertIn(str(self.root / "pool"), written)
                link = bin_directory / "ninja"
                self.assertRegex(self.finish(self.start(self.root, "--version", PATH=f"{bin_directory}:{os.environ['PATH']}")), r"^\d+\.")
                self.assertEqual(self.install(platform, "--uninstall").returncode, 0)
                self.assertEqual([path.name for path in bin_directory.iterdir()], ["other"])
                self.assertFalse((self.home / service).exists())
                self.assertIsNone(server.server_record(self.root / "pool"))
                link.write_text("someone else's")
                self.assertEqual(self.install(platform).returncode, 1)
                self.assertEqual(link.read_text(), "someone else's")
                link.unlink()

    def test_the_running_version_is_reported(self) -> None:
        pool = Pool(self, self.root / "pool", 1)
        run = lambda *arguments: subprocess.run(  # noqa: E731
            [sys.executable, str(TOOL / "build_jobserver.py"), *arguments], env=self.environment, capture_output=True, text=True)
        self.assertEqual(run("--version").stdout.strip(), f"build-jobserver {server.VERSION}")
        self.assertIn(f"build-jobserver {server.VERSION}: pid {pool.process.pid}", run("status").stdout)
        self.assertIn(f"## {server.VERSION}\n", (TOOL / "CHANGELOG.md").read_text())


if __name__ == "__main__":
    unittest.main()
