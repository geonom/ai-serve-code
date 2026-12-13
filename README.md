# ai-serve-code

A sandbox for running Python code and its tests, as an **agent tool** for [ai-serve](https://github.com/geonom/ai-serve)
(capability `tools`): the assistant -- or another agent through ai-serve's tool hub -- writes a small program and its
tests, runs them here, reads what failed, fixes it and runs again. AGPL-3.0, alpha, Linux and macOS.

| Tool | What it does | Risk |
|---|---|---|
| `run_python` | runs `python <script>` or `pytest` on the files it is given, in a fresh folder; returns exit code, output and the files the program wrote | `execute` -- ai-serve switches it on as "asks first" |

## Install

```bash
# Linux needs bubblewrap: sudo apt install bubblewrap (or your distribution's package); macOS needs nothing more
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
  file, 3 GB address space (a program asking for more gets a MemoryError); through a systemd user scope at most
  64 processes and 4 GB memory as a backstop (without systemd: no process cap -- the plugin's status says which).

### On a Mac

macOS has no namespaces and no bubblewrap. There the plugin uses `sandbox-exec`, Apple's Seatbelt sandbox, with a
profile made for each run: everything is denied unless allowed.
- No network.
- Reading only the system's libraries, the plugin's own Python environment and the run's folders; the folders on the
  way to them only by name, so the home folder can't be listed or read.
- Writing only the work folder and its own temp folder; running only the plugin's Python.

The same mechanism sandboxes [Claude Code](https://code.claude.com/docs/en/sandboxing),
[Codex CLI](https://openai.com/index/inside-the-codex-sandbox/), Chrome and [Bazel](https://bazel.build/docs/sandboxing)
on a Mac. Apple calls `sandbox-exec` deprecated and has never documented its profile language for others, but offers
nothing in its place.

Limits on a Mac: the time asked for, CPU time, 50 MB per file and open files as on Linux. Memory and processes are
watched instead of capped by the system (macOS doesn't enforce a memory limit per process, and its process limit
counts all of the user's processes): a run that passes 2 GB or 64 processes is ended and says so (`stopped`). After
each run, any process still working in its folder is ended.

The files and the command are checked first (`code_plugin/rules.py`, threat model there): plain relative paths, no
hidden folders, only `python` and `pytest`, never `pip` or a server module, a list of arguments (no shell).

## State

Tested: the rules, and the sandbox itself on Linux (`tests/test_sandbox.py` runs real code: no network, no home
folder, no secrets, writable only the work folder, timeout kills child processes, process and memory caps, pytest).
On macOS the same tests run against `sandbox-exec` on GitHub's macOS runner (see *On a Mac*).
