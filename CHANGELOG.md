# Changelog

## 0.1.0

First release.

- One pool of build job tokens for every Ninja build on a macOS or Linux
  machine, with a server that starts at login.
- One build at a time in each build tree.
- Builds still run, with a bounded job count, when no server runs.
