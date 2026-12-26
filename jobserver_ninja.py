"""Run Ninja as a client of build_jobserver.py. Started by the `ninja` script.

Ninja runs its first job without a token and takes one for each further job, so
this process holds one token for the whole build. Ninja ignores a jobserver when
given -j, so -j is dropped unless it asks for a single job.

Two Ninjas in one build tree overwrite each other's outputs, so every build,
joined or not, first locks .build-jobserver.lock in its tree. These are record
locks: they belong to one process, survive exec, and a command that Ninja leaves
running in the background does not keep them.

    byte 0  the build, from before it starts until it ends
    byte 1  the Ninja that a joined build started, in case that build is killed
"""

from __future__ import annotations

import contextlib
import fcntl
import getopt
import os
import re
import select
import signal
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

import build_jobserver as server

FALLBACK_JOBS = 8
# CMake clears MAKEFLAGS while it configures, so a build that regenerates itself
# would lose the pool and wait for a token that its own parent holds.
INHERITED = "BUILD_JOBSERVER_FIFO"
# The trees that the builds around this one have locked, one to a line.
LOCKED_TREES = "BUILD_JOBSERVER_TREES"


def usable(fifo: str) -> bool:
    # MAKEFLAGS cannot carry a path with a space.
    return bool(fifo) and not re.search(r"\s", fifo) and server.is_fifo(Path(fifo))


def split_jobs(arguments: list[str]) -> tuple[list[str], str | None, str | None]:
    """The arguments without -j, the last job count and the build tree. Ninja
    reads clustered options and options after targets, as gnu_getopt does."""
    try:
        options, targets = getopt.gnu_getopt(
            arguments, "d:f:j:k:l:nt:vw:C:h", ["help", "version", "verbose", "quiet"])
    except getopt.GetoptError:
        return arguments, None, None  # Ninja reports the error itself.
    kept, jobs, tree = [], None, "."
    for name, value in options:
        if name == "-j":
            jobs = value
            continue
        if name == "-C":
            tree = value
        kept.extend([name, value] if value else [name])
    return [*kept, *(["--"] if targets else []), *targets], jobs, tree


def claim(descriptor: int, byte: int) -> None:
    """Lock the tree's byte for this process, which holds it across exec."""
    fcntl.lockf(descriptor, fcntl.LOCK_EX, 1, byte)
    os.ftruncate(descriptor, 0)
    os.pwrite(descriptor, b"%d\n" % os.getpid(), 0)


def lock_tree(tree: Path | None, nested: bool) -> int | None:
    """Wait until no other build runs in the tree. None when there is nothing to
    lock: no such tree, a file system without locks, or a tree that a build
    around this one has locked."""
    if tree is None:
        return None
    descriptor = None
    try:
        descriptor = os.open(tree / ".build-jobserver.lock", os.O_RDWR | os.O_CREAT, 0o666)
        try:
            for byte in (0, 1):
                fcntl.lockf(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, byte)
        except (BlockingIOError, PermissionError):
            if nested:
                os.close(descriptor)
                return None
            holder = os.pread(descriptor, 20, 0).decode().strip() or "unknown"
            say(f"another build runs in {tree} (pid {holder}); waiting")
            for byte in (0, 1):
                fcntl.lockf(descriptor, fcntl.LOCK_EX, 1, byte)
        fcntl.lockf(descriptor, fcntl.LOCK_UN, 1, 1)
        claim(descriptor, 0)
        os.set_inheritable(descriptor, True)
        return descriptor
    except OSError:
        if descriptor is not None:
            os.close(descriptor)
        return None


def say(text: str) -> None:
    print(f"build-jobserver: {text}", file=sys.stderr, flush=True)


def take_lease(root: Path) -> tuple[Path, int]:
    """Count this build as a client while the descriptor, or a copy that Ninja
    inherits, is open. A build still waiting for its first token must not be a
    client: it would keep the server from restoring lost tokens."""
    lease = root / "clients" / str(os.getpid())
    descriptor = os.open(lease, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    os.write(descriptor, os.getcwd().encode() + b"\n")
    return lease, descriptor


def take_token(root: Path, descriptor: int) -> tuple[bytes, Path, int] | None:
    """A token and its lease. None when the pool is empty."""
    with server.pool_lock(root):
        try:
            token = os.read(descriptor, 1)
        except BlockingIOError:
            return None
        if not token:
            return None
        try:
            return (token, *take_lease(root))
        except OSError:
            os.write(descriptor, token)
            raise


def join(root: Path, tree: Path | None, nested: bool) -> tuple[int | None, tuple[str, int, bytes, Path, int] | None]:
    """Wait for the tree and a token. No token when no server runs, or a sandbox
    blocks the pool."""
    told = False
    while True:
        lock = lock_tree(tree, nested)
        try:
            record = server.server_record(root)
            if not record or not usable(record["fifo"]):
                return lock, None
            descriptor = os.open(record["fifo"], os.O_RDWR | os.O_NONBLOCK)
            if taken := take_token(root, descriptor):
                return lock, (record["fifo"], descriptor, *taken)
        except OSError:
            return lock, None
        # Never wait for a token with the tree locked: a job that holds the last
        # token may itself be a build that waits for this tree.
        if lock is not None:
            os.close(lock)
        if not told:
            say("every build job on this machine is taken; waiting")
            told = True
        # Look again each second: a restarted server may have made a new FIFO.
        select.select([descriptor], [], [], 1.0)
        os.close(descriptor)


def main() -> int:
    ninja = os.environ["BUILD_JOBSERVER_NINJA"]
    arguments, jobs, directory = split_jobs(sys.argv[1:])
    serial = ["-j", "1"] if jobs == "1" else []
    tree = Path(directory).resolve() if directory is not None and os.path.isdir(directory) else None
    around = os.environ.get(LOCKED_TREES, "").splitlines()
    nested = str(tree) in around
    if tree is not None and not nested:
        os.environ[LOCKED_TREES] = "\n".join([*around, str(tree)])

    def run_alone() -> NoReturn:
        width = jobs if jobs is not None else str(min(FALLBACK_JOBS, os.cpu_count() or 1))
        os.execv(ninja, [ninja, "-j", width, *arguments])

    version = re.match(r"(\d+)\.(\d+)", subprocess.run([ninja, "--version"], capture_output=True, text=True).stdout)
    if not version or (int(version[1]), int(version[2])) < (1, 13):
        lock_tree(tree, nested)
        run_alone()

    named = re.findall(r"--jobserver-auth=fifo:(\S+)", os.environ.get("MAKEFLAGS", ""))
    for inherited in (*named[-1:], os.environ.get(INHERITED, "")):
        if usable(inherited):
            # The job that started this build holds the token for its first job.
            os.environ["MAKEFLAGS"] = f" --jobserver-auth=fifo:{inherited}"
            os.environ[INHERITED] = inherited
            lock_tree(tree, nested)
            os.execv(ninja, [ninja, *serial, *arguments])

    lock, joined = join(server.state_directory(), tree, nested)
    if joined is None:
        run_alone()
    fifo, descriptor, token, lease, lease_descriptor = joined
    child = None
    early = []

    def forward(signum: int, _frame: object) -> None:
        if child is None:
            early.append(signum)  # Ninja may already run, before Popen returns.
        else:
            child.send_signal(signum)

    def claim_for_ninja() -> None:
        if lock is not None:
            with contextlib.suppress(OSError):
                claim(lock, 1)

    try:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(signum, forward)
        environment = {**os.environ, "MAKEFLAGS": f" --jobserver-auth=fifo:{fifo}", INHERITED: fifo}
        child = subprocess.Popen(
            [ninja, *serial, *arguments], env=environment, preexec_fn=claim_for_ninja,
            pass_fds=(lease_descriptor, *(() if lock is None else (lock,))))
        for signum in early:
            child.send_signal(signum)
        code = child.wait()
        # A killed Ninja leaves its commands running. They still hold the lease,
        # and the server removes it once they exit.
        if code >= 0:
            lease.unlink(missing_ok=True)
    finally:
        os.write(descriptor, token)
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:  # While it waited.
        sys.exit(130)
