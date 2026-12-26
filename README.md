# build-jobserver

One limit on running build jobs for a whole machine. Several builds at once, in
any number of projects and checkouts, share a pool of N job tokens instead of
each starting one job per core. Two builds of the same tree run one after the other.

It uses the GNU Make jobserver protocol, which Ninja 1.13 and GNU Make 4.4
already speak, so there is no cost per compile. A wrapper named `ninja` joins
each build to the pool. macOS and Linux; Python 3.9 or later.

```sh
git clone --branch v0.1.0 https://github.com/MikeMarcin/build-jobserver
cd build-jobserver
./install.py               # N = cores + 2; choose with --tokens N
build-jobserver status
./install.py --uninstall
```

Everything goes into your home directory. The server starts at login, through
launchd on macOS and a systemd user service on Linux; without systemd, run
`build-jobserver start` yourself. systemd stops the service when you log out,
unless you run `loginctl enable-linger`.

To upgrade, check out a newer version and run `./install.py` again, with the same
`--tokens` if you chose one. Running builds keep their tokens.

## Which builds join

- Any build that finds `ninja` on `PATH`, once `~/.local/bin` comes first. The
  project needs no change. CMake records Ninja's path in a build tree, so a tree
  made earlier joins after `cmake --fresh`.
- A build started by a joined build shares its tokens.

A project can also choose the wrapper itself when it is installed, by setting
`CMAKE_MAKE_PROGRAM` to `~/.local/share/build-jobserver/ninja`. That covers
existing trees and programs with a short `PATH`, such as IDEs.

A project should not require or bundle this tool. Without it the same build runs
with plain Ninja, so a CMake preset with `"jobs": 8` stays bounded either way.

## What a joined build does

- It waits for its first token, then takes one more for each further job.
- `-j N` and `cmake --build --parallel N` do not change that. `-j 1` still
  builds one job at a time.
- With no server, an older Ninja, or a sandbox that blocks the pool, it uses the
  job count it was given, or at most 8. A missing server never stops a build.
- `BUILD_JOBSERVER=OFF` runs one build outside the pool, to measure build time.

## One build at a time in a tree

Two Ninjas in one build tree overwrite each other's outputs. A second build
therefore waits until the first ends, also when no server runs. A build may still
build its own tree from one of its jobs. The lock is the file
`.build-jobserver.lock` in the tree; it holds no state, so you can delete it when
no build runs.

`BUILD_JOBSERVER=OFF` and a machine without `python3` skip this lock, and a
configure does not take it.

## What the limit does not cover

`ctest -j`, threads inside one job, CMake's compiler probes (one at a time per
configure), Xcode and Visual Studio builds, a Make started directly, and a
nested Make that is given its own `-j`.

A build killed with `SIGKILL` loses its tokens. The server restores them the next
time no build runs.

## Tests

`python3 -m unittest discover -s tests` uses private pools and touches neither
the installed server nor your home directory.
