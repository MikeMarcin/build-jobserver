#!/usr/bin/env python3
"""Install the build jobserver for this user, or remove it.

    install.py [--tokens N]
    install.py --uninstall

Copies the tool to ~/.local/share/build-jobserver, links `ninja` and
`build-jobserver` in ~/.local/bin, and runs the server at login: a launchd agent
on macOS, a systemd user service on Linux. Run it again to upgrade.
"""

from __future__ import annotations

import argparse
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import build_jobserver as server

SOURCE = Path(__file__).resolve().parent
FILES = ("ninja", "jobserver_ninja.py", "build_jobserver.py")
LABEL = "local.build-jobserver"
HOME = Path.home()
TOOL = HOME / ".local/share/build-jobserver"
LINKS = {HOME / ".local/bin/ninja": TOOL / "ninja", HOME / ".local/bin/build-jobserver": TOOL / "build_jobserver.py"}
AGENT = HOME / "Library/LaunchAgents" / f"{LABEL}.plist"
UNIT = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config") / "systemd/user/build-jobserver.service"


def ours(link: Path) -> bool:
    return link.is_symlink() and Path(os.readlink(link)) == LINKS[link]


def succeeds(*command: str) -> bool:
    try:
        return subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except OSError:
        return False


def systemctl(*arguments: str) -> bool:
    return succeeds("systemctl", "--user", *arguments)


def service_python() -> str:
    """The system's Python when it is new enough: a package manager removes its
    own old versions, and the server would no longer start."""
    system = "/usr/bin/python3"
    # Without the developer tools, macOS answers this path with a dialog.
    present = sys.platform != "darwin" or succeeds("xcode-select", "-p")
    if present and succeeds(system, "-c", "import sys; sys.exit(sys.version_info < (3, 9))"):
        return system
    return sys.executable


def quoted(text: str) -> str:
    """One word of a systemd unit file."""
    for special, escaped in (("\\", "\\\\"), ('"', '\\"'), ("%", "%%")):
        text = text.replace(special, escaped)
    return f'"{text}"'


def stop_server() -> None:
    """Stop the server, whether a service or `build-jobserver start` runs it."""
    state = server.state_directory()
    if sys.platform == "darwin" and AGENT.exists():
        succeeds("launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}")
        server.wait_until(lambda: not server.locked(state / "server.lock"))
    elif sys.platform.startswith("linux") and UNIT.exists():
        systemctl("disable", "--now", UNIT.name)
    if server.server_record(state):
        server.stop(state)


def start_service(tokens: int) -> bool:
    """Run the server now and at each login. False when this system has neither
    launchd nor a systemd user session."""
    state = server.state_directory()
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    command = [service_python(), str(TOOL / "build_jobserver.py"), "serve", "--tokens", str(tokens)]
    if sys.platform == "darwin":
        log = str(state / "server.log")
        AGENT.parent.mkdir(parents=True, exist_ok=True)
        AGENT.write_bytes(plistlib.dumps({
            "Label": LABEL,
            "ProgramArguments": command,
            "EnvironmentVariables": {"BUILD_JOBSERVER_DIR": str(state)},
            "RunAtLoad": True, "KeepAlive": True,
            "StandardOutPath": log, "StandardErrorPath": log,
        }))
        subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(AGENT)])
        return True
    if not (sys.platform.startswith("linux") and systemctl("show-environment")):
        return False
    UNIT.parent.mkdir(parents=True, exist_ok=True)
    UNIT.write_text(
        "[Unit]\nDescription=One pool of build job tokens for this machine\nStartLimitIntervalSec=0\n\n"
        f"[Service]\nExecStart={' '.join(quoted(word).replace('$', '$$') for word in command)}\n"
        f"Environment={quoted(f'BUILD_JOBSERVER_DIR={state}')}\nRestart=always\nRestartSec=5\n\n"
        "[Install]\nWantedBy=default.target\n", encoding="utf-8")
    systemctl("daemon-reload")
    subprocess.run(["systemctl", "--user", "enable", "--now", UNIT.name])
    return True


def install(tokens: int) -> int:
    taken = [str(link) for link in LINKS if os.path.lexists(link) and not ours(link)]
    if taken:
        print(f"install: not replacing {', '.join(taken)}", file=sys.stderr)
        return 1
    TOOL.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        # Replace each file at once: a build may be starting from the old copy.
        shutil.copy2(SOURCE / name, TOOL / f"{name}.new")
        (TOOL / f"{name}.new").replace(TOOL / name)
    for link, target in LINKS.items():
        link.parent.mkdir(parents=True, exist_ok=True)
        if not ours(link):
            link.symlink_to(target)
    stop_server()
    if start_service(tokens):
        state = server.state_directory()
        if not server.wait_until(lambda: server.server_record(state)):
            where = state / "server.log" if sys.platform == "darwin" else f"journalctl --user -u {UNIT.name}"
            print(f"install: the server did not start; see {where}", file=sys.stderr)
            return 1
        server.status(state)
    else:
        print("Installed. Run `build-jobserver start` at login to turn the limit on.")
    first = shutil.which("ninja")
    if first != str(HOME / ".local/bin/ninja"):
        print(f"install: PATH finds {first} first; put {HOME / '.local/bin'} before it", file=sys.stderr)
    return 0


def uninstall() -> int:
    stop_server()
    AGENT.unlink(missing_ok=True)
    if UNIT.exists():
        UNIT.unlink()
        systemctl("daemon-reload")
    for link in LINKS:
        if ours(link):
            link.unlink()
    for name in FILES:
        (TOOL / name).unlink(missing_ok=True)
    print("Removed. Build trees configured with the wrapper need one `cmake --fresh`.")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Install the build jobserver for this user, or remove it.")
    parser.add_argument("--tokens", type=int, default=server.default_tokens(),
                        help="build jobs allowed at once on this machine (default: %(default)s)")
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--version", action="version", version=f"build-jobserver {server.VERSION}")
    options = parser.parse_args()
    if options.tokens < 1:
        parser.error("--tokens must be at least 1")
    sys.exit(uninstall() if options.uninstall else install(options.tokens))
