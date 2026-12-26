#!/usr/bin/env python3
"""One pool of build job tokens for every build on this machine.

    build_jobserver.py start [--tokens N]   run the server in the background
    build_jobserver.py status               show free tokens and running builds
    build_jobserver.py stop
    build_jobserver.py --version

The server owns a FIFO that holds N tokens, in the form GNU Make 4.4 and Ninja
1.13 understand: a build takes a token before each job beyond its first and puts
it back afterwards. The `ninja` script beside this file joins builds to it.

State lives in ~/.cache/build-jobserver ($XDG_CACHE_HOME/build-jobserver, or
$BUILD_JOBSERVER_DIR). It avoids $TMPDIR, which differs between sandboxes.

    server.lock  locked while the server lives, so a reused pid cannot fake one
    server.json  the server's pid, FIFO, size and version
    fifo         the tokens
    clients/     one locked file per build that holds a token
    pool.lock    held while a build takes its first token and its client file, and
                 while the server counts both

A build killed with SIGKILL never returns its tokens, and the server cannot tell
who held them. When no client file is locked every token must be back, so the
server then restores the pool to N. While builds overlap without a gap, a lost
token stays lost. A restarted server keeps the FIFO of builds still running.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
import termios
import time
from pathlib import Path

VERSION = "0.1.0"
RECONCILE_SECONDS = 5.0


def state_directory() -> Path:
    if override := os.environ.get("BUILD_JOBSERVER_DIR"):
        return Path(override)
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "build-jobserver"


def default_tokens() -> int:
    return (os.cpu_count() or 1) + 2  # Ninja's own default width.


def is_fifo(path: Path) -> bool:
    try:
        return stat.S_ISFIFO(path.stat().st_mode)
    except OSError:
        return False


def locked(path: Path) -> bool:
    """Whether a living process holds the lock. False when the file is missing."""
    try:
        with open(path, encoding="utf-8") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return False
            except BlockingIOError:
                return True
    except OSError:
        return False


@contextlib.contextmanager
def pool_lock(root: Path):
    with open(root / "pool.lock", "w", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def server_record(root: Path) -> dict | None:
    """The record of a running server whose FIFO exists."""
    if not locked(root / "server.lock"):
        return None
    try:
        record = json.loads((root / "server.json").read_text(encoding="utf-8"))
        return record if is_fifo(Path(record["fifo"])) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def clients(root: Path) -> list[Path]:
    return [path for path in (root / "clients").glob("[0-9]*") if locked(path)]


def free_tokens(descriptor: int) -> int:
    # macOS reports 0 for a descriptor opened read-write.
    buffer = fcntl.ioctl(descriptor, termios.FIONREAD, b"\0" * 4)
    return int.from_bytes(buffer, sys.byteorder)


def reconcile(root: Path, reader: int, writer: int, tokens: int) -> int:
    """Restore the pool to its size when no build runs. Returns the change."""
    with pool_lock(root):
        if clients(root):
            return 0
        for abandoned in (root / "clients").glob("[0-9]*"):
            abandoned.unlink()
        change = tokens - free_tokens(reader)
        if change > 0:
            os.write(writer, b"+" * change)
        elif change < 0:
            os.read(reader, -change)
        return change


def serve(root: Path, tokens: int) -> int:
    (root / "clients").mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = open(root / "server.lock", "w", encoding="utf-8")

    def acquired() -> bool:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    # A client that checks for a server holds this lock for a moment.
    if not wait_until(acquired, 1):
        print("build-jobserver: another server is running", file=sys.stderr)
        return 0

    fifo = root / "fifo"
    with pool_lock(root):
        # Running builds still hold tokens of an earlier server's FIFO, and a new
        # one beside it would let new builds run on top of them.
        if not (is_fifo(fifo) and clients(root)):
            fifo.unlink(missing_ok=True)
            os.mkfifo(fifo, 0o600)
        writer = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
        reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    reconcile(root, reader, writer, tokens)
    unnamed = root / "server.json.new"
    unnamed.write_text(json.dumps(
        {"pid": os.getpid(), "fifo": str(fifo), "tokens": tokens, "version": VERSION}) + "\n", encoding="utf-8")
    unnamed.replace(root / "server.json")
    print(f"{time.strftime('%F %T')} version {VERSION} serving {tokens} tokens at {fifo}", flush=True)

    def stop(_signum: int, _frame: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        while True:
            time.sleep(RECONCILE_SECONDS)
            if change := reconcile(root, reader, writer, tokens):
                print(f"{time.strftime('%F %T')} idle pool was off by {-change}; restored to {tokens}", flush=True)
    finally:
        (root / "server.json").unlink(missing_ok=True)
        with pool_lock(root):
            if not clients(root):
                fifo.unlink(missing_ok=True)


def status(root: Path) -> int:
    record = server_record(root)
    if not record:
        print(f"build-jobserver: not running (state in {root}); builds run on their own")
        return 3
    descriptor = os.open(record["fifo"], os.O_RDONLY | os.O_NONBLOCK)
    free = free_tokens(descriptor)
    os.close(descriptor)
    running = clients(root)
    print(f"build-jobserver {record.get('version', '(unversioned)')}: pid {record['pid']}, {free} of {record['tokens']} tokens free, {len(running)} builds")
    for client in running:
        print(f"  pid {client.name}  {client.read_text(encoding='utf-8').strip()}")
    return 0


def start(root: Path, tokens: int) -> int:
    if not server_record(root):
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(root / "server.log", "a", encoding="utf-8") as log:
            subprocess.Popen([sys.executable, os.path.abspath(__file__), "serve", "--tokens", str(tokens)],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        if not wait_until(lambda: server_record(root)):
            print(f"build-jobserver: the server did not start; see {root / 'server.log'}", file=sys.stderr)
            return 1
    return status(root)


def stop(root: Path) -> int:
    record = server_record(root)
    if not record:
        return status(root) and 0
    os.kill(record["pid"], signal.SIGTERM)
    if not wait_until(lambda: not locked(root / "server.lock")):
        print(f"build-jobserver: pid {record['pid']} did not stop", file=sys.stderr)
        return 1
    print("build-jobserver: stopped")
    return 0


def wait_until(condition, seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="One pool of build job tokens for every build on this machine.")
    parser.add_argument("--version", action="version", version=f"build-jobserver {VERSION}")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (("start", "run the server in the background"), ("serve", "run the server in this process")):
        command = commands.add_parser(name, help=text)
        command.add_argument("--tokens", type=int, default=default_tokens(),
                             help="build jobs allowed at once on this machine (default: %(default)s)")
    commands.add_parser("status", help="show free tokens and running builds; exit 3 when no server runs")
    commands.add_parser("stop", help="stop the server; running builds keep their tokens")
    options = parser.parse_args()
    if getattr(options, "tokens", 1) < 1:
        parser.error("--tokens must be at least 1")
    root = state_directory()
    if options.command in ("start", "serve"):
        return {"start": start, "serve": serve}[options.command](root, options.tokens)
    return {"status": status, "stop": stop}[options.command](root)


if __name__ == "__main__":
    sys.exit(main())
