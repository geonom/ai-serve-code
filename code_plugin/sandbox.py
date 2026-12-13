"""Running Python in a sandbox: bubblewrap on Linux, sandbox-exec (Apple's Seatbelt) on macOS. Tests:
tests/test_sandbox.py -- they really run it, on both.

The wall (code_plugin/rules.py keeps the inputs plain):
- bubblewrap: every namespace new (no network at all, own process tree, own hostname), the system's /usr and /etc
  pieces Python needs read-only, the plugin's own environment (Python + pytest) read-only at /opt/venv, the
  workspace the only writable place (/work), /tmp a fresh tmpfs, no home folder, an empty environment, all
  capabilities dropped, the sandbox dies with the plugin;
- limits: wall-clock timeout (the whole process tree is killed), CPU time and file size (prlimit), and through a
  systemd user scope at most TASKS_MAX processes and MEMORY_MAX memory -- where systemd isn't there, address space
  through prlimit instead (and no process cap: then the facts say so).
Each run gets a fresh workspace; what the code wrote there comes back (small text files with their content).

macOS (no namespaces, no bubblewrap): sandbox-exec with a profile made per run (mac_profile) -- everything denied
unless allowed: no network, reading only the system's libraries, the plugin's Python and the run's own folders (not
the home folder; the folders on the way to them only by name), writing only the work folder and its own temp folder,
running only the plugin's Python. The same tool Claude Code, Codex CLI, Chrome and Bazel sandbox with on a Mac; Apple
calls it deprecated and never documented its profile language for others, but offers nothing in its place. Limits
there: wall-clock timeout, CPU time, file size and open files (setrlimit); memory and the number of processes through
a watcher (macOS doesn't enforce an address-space limit, and its process limit counts all of the user's processes),
which ends the run when it passes MEMORY_MAX_BYTES or TASKS_MAX. After each run, any process still working in the
run's folder is ended -- one that left the process group (setsid + double fork) would otherwise outlive it."""
from __future__ import annotations

import asyncio
import os
import resource
import shutil
import signal
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from code_plugin import rules as R

TASKS_MAX = 64
MEMORY_MAX = "4G"                      # the systemd scope's cap: only a backstop behind ADDRESS_SPACE
SLICE = "aiservecode.slice"           # the Linux runs' systemd scopes live here
MEMORY_MAX_BYTES = 2 * 1024 ** 3      # the macOS watcher's cap (resident memory of the run's processes)
WATCH_S = 0.2
PIPE_GRACE_S = 10.0                   # after the program ended: how long its output may still take to close
MAC_EXEC = "/usr/bin/sandbox-exec"
# what Python itself needs to start on macOS, read-only (dyld's shared cache, system libraries, time zones, devices)
MAC_SYSTEM_READ = ("/System", "/usr/lib", "/usr/share", "/private/var/db/dyld", "/private/var/db/timezone",
                   "/Library/Apple/System", "/dev/fd")
MAC_SYSTEM_FILES = ("/dev/null", "/dev/zero", "/dev/random", "/dev/urandom", "/private/etc/localtime")
# what a program may reserve (prlimit --as): beyond it an allocation fails inside the program (MemoryError), so the
# kernel's OOM killer never has to end it -- GNOME told the person "device memory is nearly full" for every such kill
# (2026-12-13, with 64 GB free), whatever slice the run was in
ADDRESS_SPACE = 3 * 1024 ** 3
FILE_SIZE = 50 * 1024 * 1024
MAX_RETURNED_FILES = 20
MAX_RETURNED_TEXT = 40_000
READ_CAP = 1_000_000                  # bytes of each output stream kept in the plugin; the rest is read and dropped


async def _read_capped(stream: asyncio.StreamReader, cap: int) -> Tuple[bytes, int]:
    """(the first `cap` bytes, how many more were dropped) -- reads to the end so the program never blocks on a
    full pipe, but keeps the plugin's own memory small whatever the program prints."""
    kept, dropped = bytearray(), 0
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return bytes(kept), dropped
        room = max(0, cap - len(kept))
        kept += chunk[:room]
        dropped += len(chunk) - min(room, len(chunk))


def _files_in(workdir: Path) -> List[Path]:
    """Every regular file below workdir, never through a link (code inside may link to / or a home folder, and
    this runs on the host)."""
    out = []
    inside = os.path.realpath(workdir) + os.sep    # macOS: the temp folder /var/... is really /private/var/...
    for root, dirs, files in os.walk(workdir, followlinks=False):
        for name in files:
            p = Path(root) / name
            if not p.is_symlink() and p.is_file() and os.path.realpath(p).startswith(inside):
                out.append(p)
    return sorted(out)
VENV = Path(os.environ.get("CODE_PLUGIN_VENV") or Path(sys.prefix))


@dataclass
class RunResult:
    exit_code: Optional[int]
    stdout: str
    stderr: str
    timed_out: bool
    seconds: float
    files: List[Dict[str, object]] = field(default_factory=list)
    output_cut: bool = False
    stopped: Optional[str] = None          # a limit the macOS watcher ended the run for: "memory" | "processes"


def available() -> Optional[str]:
    """None when the sandbox can run here, else why not."""
    if sys.platform == "darwin":
        return None if os.path.exists(MAC_EXEC) else f"{MAC_EXEC} is missing (it comes with macOS)"
    if sys.platform != "linux":
        return "the sandbox needs Linux (bubblewrap) or macOS (sandbox-exec) -- not this system"
    if not shutil.which("bwrap"):
        return "bubblewrap (bwrap) is missing -- install the package bubblewrap"
    return None


_scope_ok: Optional[bool] = None


async def _scope_works() -> bool:
    global _scope_ok
    if _scope_ok is None:
        if not shutil.which("systemd-run"):
            _scope_ok = False
        else:
            p = await asyncio.create_subprocess_exec(
                "systemd-run", "--user", "--scope", "--quiet", "-p", f"TasksMax={TASKS_MAX}", "true",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            _scope_ok = (await p.wait()) == 0
    return _scope_ok


def _bwrap_args(workdir: Path) -> List[str]:
    args = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
            "--hostname", "sandbox", "--clearenv",
            "--ro-bind", "/usr", "/usr", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--tmpfs", "/etc", "--ro-bind", str(VENV.resolve()), "/opt/venv",
            "--bind", str(workdir), "/work", "--chdir", "/work",
            "--setenv", "PATH", "/opt/venv/bin:/usr/bin:/bin", "--setenv", "HOME", "/work",
            "--setenv", "LANG", "C.UTF-8", "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            "--setenv", "PYTHONUNBUFFERED", "1", "--setenv", "TMPDIR", "/tmp"]
    for link, target in (("/bin", "usr/bin"), ("/lib", "usr/lib"), ("/lib64", "usr/lib64"), ("/sbin", "usr/sbin")):
        if os.path.islink(link):
            args += ["--symlink", target, link]
        elif os.path.isdir(link):
            args += ["--ro-bind", link, link]
    for f in ("/etc/ld.so.cache", "/etc/localtime", "/etc/alternatives"):
        if os.path.exists(f):
            args += ["--ro-bind", f, f]
    args += ["--remount-ro", "/etc"]
    # a Python that lives outside /usr (uv's, pyenv's ...): its install folders read-only, at the same places
    for folder in _python_folders(VENV / "bin" / "python"):
        args += ["--ro-bind", folder, folder]
    # the folders bubblewrap made on the way to those binds (/home/<user>/... for uv's Python) were writable in its own
    # root (found by the tests on GitHub's runner, 2026-12-13: /home/runner/evil could be written -- only inside, but
    # nothing outside /work and /tmp is meant to be): the root read-only, /work and /tmp stay writable (own mounts)
    args += ["--remount-ro", "/"]
    return args


def _python_folders(python: Path) -> List[str]:
    """The folders the venv's python link passes through on its way to the real interpreter, outside /usr: each
    link target's install folder (<prefix>/bin/python -> <prefix>), and symlinked folders on the way together with
    their targets. Found in CI 2026-12-11: uv reaches its own Python through a symlinked folder
    (cpython-3.12-linux -> cpython-3.12.16-linux); binding only the final folder left the link dangling inside."""
    found: List[str] = []

    def add(path: str) -> None:
        path = os.path.normpath(path)
        if (os.path.isabs(path) and path != "/usr" and not path.startswith("/usr/") and len(Path(path).parts) >= 3
                and os.path.exists(path) and path not in found):
            found.append(path)

    current = str(python)
    for _ in range(40):                       # a link chain, never a loop
        if not os.path.islink(current):
            break
        target = os.readlink(current)
        current = os.path.normpath(os.path.join(os.path.dirname(current), target))
        add(str(Path(current).parent.parent))
        for ancestor in Path(current).parents:
            if ancestor.is_symlink():
                add(str(ancestor))
                add(os.path.realpath(ancestor))
    add(str(Path(os.path.realpath(python)).parent.parent))
    return found


def _sb(path: str) -> str:
    """A path as a string in the profile language: quoted, backslash and quote escaped."""
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ancestors(path: str) -> List[str]:
    out, cur = [], os.path.dirname(path)
    while cur and cur != "/":
        out.append(cur)
        cur = os.path.dirname(cur)
    return ["/"] + sorted(out, key=len)


MAC_LINKS = ("/etc", "/var", "/tmp")   # macOS's links into /private: looking at them is needed, nothing behind them


def mac_profile(work: str, tmp: str, read: List[str], run: List[str]) -> str:
    """The sandbox-exec profile for one run (paths real, as the kernel sees them: /private/var, not /var). `run`:
    the Python installation folders whose programs may start (python.org's framework Python starts its Python.app
    from its bin/python3.12, GitHub's macOS runner 2026-12-13)."""
    folders = [work, tmp] + list(read)
    ways: List[str] = []
    for f in folders + list(run):
        for a in _ancestors(f):
            if a not in ways and a not in folders:
                ways.append(a)
    ways += [link for link in MAC_LINKS if link not in ways]
    lines = [
        "(version 1)",
        "(deny default)",
        "(deny network*)",
        "(allow process-fork)",
        "(allow process-exec " + " ".join(f"(subpath {_sb(r)})" for r in run) + ")" if run else "",
        "(allow signal (target same-sandbox))",
        "(allow process-info* (target same-sandbox))",
        "(allow sysctl-read)",
        "(allow file-read-metadata " + " ".join(f"(literal {_sb(a)})" for a in ways) + ")",
        # "/" itself: the loader reads it at start (without it Python aborted at once, GitHub's macOS runner
        # 2026-12-13) -- the names of the top folders, as on Linux; nothing below
        '(allow file-read-data (literal "/"))',
        "(allow file-read* " + " ".join(f"(subpath {_sb(d)})" for d in MAC_SYSTEM_READ)
        + " " + " ".join(f"(literal {_sb(f)})" for f in MAC_SYSTEM_FILES) + ")",
        "(allow file-read* " + " ".join(f"(subpath {_sb(d)})" for d in folders) + ")",
        f"(allow file-write* (subpath {_sb(work)}) (subpath {_sb(tmp)}) (literal \"/dev/null\"))",
        "(allow file-ioctl (literal \"/dev/null\"))",
    ]
    return "\n".join(line for line in lines if line) + "\n"


def _mac_command(workdir: Path, tmpdir: Path, argv: List[str]) -> List[str]:
    python = VENV / "bin" / "python"
    real_python = os.path.realpath(python)
    read = [os.path.realpath(VENV)] + [os.path.realpath(f) for f in _python_folders(python)] \
        + [os.path.realpath(Path(real_python).parent.parent)]
    read = list(dict.fromkeys(read))
    runnable = list(dict.fromkeys([os.path.realpath(VENV / "bin"), os.path.realpath(Path(real_python).parent.parent)]))
    profile = mac_profile(os.path.realpath(workdir), os.path.realpath(tmpdir), read, runnable)
    return [MAC_EXEC, "-p", profile, "--", str(python), *argv[1:]]


def _user_processes() -> int:
    import psutil
    uid = os.getuid()
    n = 0
    for p in psutil.process_iter(["uids"]):
        try:
            if p.info["uids"] and p.info["uids"].real == uid:
                n += 1
        except psutil.Error:
            pass
    return n


def _mac_limits(timeout_s: int, nproc: Optional[int] = None):
    """setrlimit for the sandboxed program. RLIMIT_NPROC counts all of this user's processes on macOS, so it is set
    to how many run now plus TASKS_MAX: only the sandboxed processes are held to it (a fork burst faster than the
    watcher looks -- 500 in a blink on GitHub's runner, 2026-12-13 -- fails after about TASKS_MAX)."""
    def apply() -> None:
        if nproc:
            resource.setrlimit(resource.RLIMIT_NPROC, (nproc, nproc))
        resource.setrlimit(resource.RLIMIT_CPU, (timeout_s + 5, timeout_s + 5))
        resource.setrlimit(resource.RLIMIT_FSIZE, (FILE_SIZE, FILE_SIZE))
        resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    return apply


def _footprint(p) -> int:
    """macOS: a process's footprint (what Activity Monitor shows: also its compressed and swapped-out memory --
    resident memory stayed low while a program filled gigabytes, GitHub's runner 2026-12-13), else resident memory."""
    try:
        import ctypes
        lib = ctypes.CDLL("/usr/lib/libproc.dylib")
        buf = ctypes.create_string_buffer(256)                 # struct rusage_info_v2
        if lib.proc_pid_rusage(ctypes.c_int(p.pid), ctypes.c_int(2), buf) == 0:
            return int.from_bytes(buf.raw[72:80], "little")     # ri_phys_footprint: after uuid[16] and 7 uint64
    except (OSError, AttributeError):
        pass
    return p.memory_info().rss


async def _watch(pid: int, stopped: List[str]) -> None:
    """macOS: ends the run when its processes together hold more than MEMORY_MAX_BYTES or number more than
    TASKS_MAX. Runs until cancelled."""
    import psutil
    while True:
        try:
            root = psutil.Process(pid)
            tree = [root] + root.children(recursive=True)
            rss = 0
            for p in tree:
                try:
                    rss += _footprint(p)
                except psutil.Error:
                    pass
        except psutil.Error:
            return
        why = "memory" if rss > MEMORY_MAX_BYTES else "processes" if len(tree) > TASKS_MAX else None
        if why:
            stopped.append(why)
            _kill_all(pid, tree)
            return
        await asyncio.sleep(WATCH_S)


def _kill_all(pgid: int, tree=()) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    for p in tree:
        try:
            p.kill()
        except Exception:
            pass


def _end_strays(folder: Path) -> None:
    """Every process of this user still working in the run's folder (cwd inside it): ended."""
    import psutil
    base = os.path.realpath(folder) + os.sep
    me = os.getpid()
    for p in psutil.process_iter(["pid"]):
        if p.pid == me:
            continue
        try:
            cwd = p.cwd()
        except (psutil.Error, OSError):
            continue
        if cwd and (os.path.realpath(cwd) + os.sep).startswith(base):
            try:
                p.kill()
            except psutil.Error:
                pass


async def run(files: Dict[str, str], argv: List[str], timeout_s: int,
              keep_workdir: Optional[Path] = None) -> RunResult:
    """Run argv (checked by rules.check_command: "python" first) in a fresh workspace holding `files`."""
    why = available()
    if why:
        raise RuntimeError(why)
    base = Path(tempfile.mkdtemp(prefix="ai-serve-code-"))
    workdir = base / "work"
    workdir.mkdir()
    try:
        for rel, content in files.items():
            target = workdir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        before = {p: p.stat().st_mtime_ns for p in _files_in(workdir)}
        mac = sys.platform == "darwin"
        preexec = None
        if mac:
            tmpdir = base / "tmp"
            tmpdir.mkdir()
            cmd = _mac_command(workdir, tmpdir, argv)
            env = {"PATH": f"{VENV}/bin:/usr/bin:/bin", "HOME": os.path.realpath(workdir), "LANG": "C",
                   "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1",
                   "TMPDIR": os.path.realpath(tmpdir)}
            preexec = _mac_limits(timeout_s, await asyncio.to_thread(_user_processes) + TASKS_MAX)
            cwd: Optional[str] = str(workdir)
        else:
            inner = _bwrap_args(workdir) + ["--", "/opt/venv/bin/python", *argv[1:]]
            limits = ["prlimit", f"--cpu={timeout_s + 5}", f"--fsize={FILE_SIZE}", "--nofile=256", "--core=0",
                      f"--as={ADDRESS_SPACE}"]
            if await _scope_works():
                # own slice, not app.slice (a run isn't a desktop app); the memory cap that counts is ADDRESS_SPACE
                cmd = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--slice={SLICE}",
                       "-p", f"TasksMax={TASKS_MAX}",
                       "-p", f"MemoryMax={MEMORY_MAX}", "-p", "MemorySwapMax=0", "--", *limits, "--", *inner]
            else:
                cmd = [*limits, "--", *inner]
            env = {"PATH": "/usr/bin:/bin", **{k: v for k, v in os.environ.items()
                                                if k in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")}}
            cwd = None
        loop = asyncio.get_running_loop()
        started = loop.time()
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE, start_new_session=True,
                                                    env=env, cwd=cwd, preexec_fn=preexec)
        stopped: List[str] = []
        watcher = asyncio.ensure_future(_watch(proc.pid, stopped)) if mac else None
        timed_out = False
        reading = asyncio.ensure_future(asyncio.gather(_read_capped(proc.stdout, READ_CAP),
                                                       _read_capped(proc.stderr, READ_CAP)))
        # the exit code, not proc.wait(): in Python 3.12 wait() also waits for the output pipes to close, and a process
        # that left the group keeps them open (GitHub's macOS runner 2026-12-13: the run waited 600 s for one)
        deadline = loop.time() + timeout_s
        while proc.returncode is None and loop.time() < deadline:
            await asyncio.sleep(0.05)
        if proc.returncode is None:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)       # the whole tree: scope, prlimit, bwrap, its namespace
            except ProcessLookupError:
                pass
        if watcher is not None:
            watcher.cancel()
        if mac:
            # the program ended (or ran out of time): so does everything it left -- also a process that left its
            # group and kept the output open (found on GitHub's runner 2026-12-13: the run waited 600 s for it)
            _kill_all(proc.pid)
            await asyncio.to_thread(_end_strays, base)
        try:
            await asyncio.wait_for(proc.wait(), PIPE_GRACE_S)
        except asyncio.TimeoutError:
            pass
        try:
            (out, dropped_out), (err, dropped_err) = await asyncio.wait_for(reading, PIPE_GRACE_S)
        except asyncio.TimeoutError:
            reading.cancel()
            out, dropped_out, err, dropped_err = b"", 0, b"[the output stayed open after the program ended]", 0
        if stopped:
            timed_out = False
        seconds = round(loop.time() - started, 2)
        stdout, cut1 = R.cut_output(out.decode("utf-8", errors="replace"))
        stderr, cut2 = R.cut_output(err.decode("utf-8", errors="replace"))
        if dropped_out:
            stdout, cut1 = stdout + f"\n[... {dropped_out} more bytes not kept]", True
        if dropped_err:
            stderr, cut2 = stderr + f"\n[... {dropped_err} more bytes not kept]", True
        changed = []
        for p in _files_in(workdir):
            if before.get(p) == p.stat().st_mtime_ns:
                continue
            rel = str(p.relative_to(workdir))
            if "__pycache__" in rel or len(changed) >= MAX_RETURNED_FILES:
                continue
            entry: Dict[str, object] = {"path": rel, "bytes": p.stat().st_size}
            if p.stat().st_size <= MAX_RETURNED_TEXT:
                try:
                    entry["text"] = p.read_text(encoding="utf-8")
                except (UnicodeDecodeError, OSError):
                    pass
            changed.append(entry)
        if keep_workdir is not None:
            shutil.copytree(workdir, keep_workdir, dirs_exist_ok=True, symlinks=True)
        if stopped:
            stderr += f"\n[ended: the run passed its {'memory' if stopped[0] == 'memory' else 'process'} limit]"
        return RunResult(exit_code=None if timed_out or stopped else proc.returncode, stdout=stdout, stderr=stderr,
                         timed_out=timed_out, seconds=seconds, files=changed, output_cut=cut1 or cut2,
                         stopped=stopped[0] if stopped else None)
    finally:
        shutil.rmtree(base, ignore_errors=True)
