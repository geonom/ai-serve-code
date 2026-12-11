# ai-serve-code

A sandbox for running Python code and its tests, as an **agent tool** for [ai-serve](https://github.com/geonom/ai-serve)
(capability `tools`): the assistant -- or another agent through ai-serve's tool hub -- writes a small program and its
tests, runs them here, reads what failed, fixes it and runs again. AGPL-3.0, alpha, Linux only for now.

| Tool | What it does | Risk |
|---|---|---|
| `run_python` | runs `python <script>` or `pytest` on the files it is given, in a fresh folder; returns exit code, output and the files the program wrote | `execute` -- ai-serve switches it on as "asks first" |

## Install

```bash
# needs bubblewrap: sudo apt install bubblewrap (or your distribution's package)
./ai-serve plugin add https://github.com/geonom/ai-serve-code
./ai-serve restart
```

Then switch the tool on in ai-serve's dashboard (*Access & API → Tools for agents*).

## The sandbox

Each run starts in an empty folder with only the files it was given. Inside
([bubblewrap](https://github.com/containers/bubblewrap), `code_plugin/sandbox.py`):

- no network at all, its own process tree and hostname, all capabilities dropped, an empty environment (no secrets);
- the system's `/usr` and the plugin's own Python environment (standard library + pytest) read-only; no home folder,
  no `/mnt`, no `/root`; `/etc` holds only what Python needs, read-only; only the work folder and a fresh `/tmp` are
  writable;
- limits: the time asked for (1-300 s, default 30) -- then the whole process tree is killed --, CPU time, 50 MB per
  file; through a systemd user scope at most 64 processes and 2 GB memory (without systemd: 4 GB address space and no
  process cap -- the plugin's status says which).

The files and the command are checked first (`code_plugin/rules.py`, threat model there): plain relative paths, no
hidden folders, only `python` and `pytest`, never `pip` or a server module, a list of arguments (no shell).

## State

Tested: the rules, and the sandbox itself on Linux (`tests/test_sandbox.py` runs real code: no network, no home
folder, no secrets, writable only the work folder, timeout kills child processes, process and memory caps, pytest).
Not available on macOS yet.
