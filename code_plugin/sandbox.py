"""Running Python in a sandbox (Linux, bubblewrap). Tests: tests/test_sandbox.py -- they really run it.

The wall (code_plugin/rules.py keeps the inputs plain):
- bubblewrap: every namespace new (no network at all, own process tree, own hostname), the system's /usr and /etc
  pieces Python needs read-only, the plugin's own environment (Python + pytest) read-only at /opt/venv, the
  workspace the only writable place (/work), /tmp a fresh tmpfs, no home folder, an empty environment, all
  capabilities dropped, the sandbox dies with the plugin;
- limits: wall-clock timeout (the whole process tree is killed), CPU time and file size (prlimit), and through a
  systemd user scope at most TASKS_MAX processes and MEMORY_MAX memory -- where systemd isn't there, address space
  through prlimit instead (and no process cap: then the facts say so).
Each run gets a fresh workspace; what the code wrote there comes back (small text files with their content)."""
from __future__ import annotations

import asyncio
import os
import shutil
import signal
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from code_plugin import rules as R

TASKS_MAX = 64
MEMORY_MAX = "2G"
ADDRESS_SPACE = 4 * 1024 ** 3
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
    for root, dirs, files in os.walk(workdir, followlinks=False):
        for name in files:
            p = Path(root) / name
            if not p.is_symlink() and p.is_file() and os.path.realpath(p).startswith(str(workdir) + os.sep):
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


def available() -> Optional[str]:
    """None when the sandbox can run here, else why not."""
    if sys.platform != "linux":
        return "the sandbox needs Linux (bubblewrap) -- not available on this system yet"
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
        inner = _bwrap_args(workdir) + ["--", "/opt/venv/bin/python", *argv[1:]]
        limits = ["prlimit", f"--cpu={timeout_s + 5}", f"--fsize={FILE_SIZE}", "--nofile=256", "--core=0"]
        if await _scope_works():
            cmd = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "-p", f"TasksMax={TASKS_MAX}",
                   "-p", f"MemoryMax={MEMORY_MAX}", "-p", "MemorySwapMax=0", "--", *limits, "--", *inner]
        else:
            cmd = [*limits, f"--as={ADDRESS_SPACE}", "--", *inner]
        loop = asyncio.get_running_loop()
        started = loop.time()
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE, start_new_session=True,
                                                    env={"PATH": "/usr/bin:/bin",
                                                         **{k: v for k, v in os.environ.items()
                                                            if k in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")}})
        timed_out = False
        reading = asyncio.ensure_future(asyncio.gather(_read_capped(proc.stdout, READ_CAP),
                                                       _read_capped(proc.stderr, READ_CAP), proc.wait()))
        done, _ = await asyncio.wait({reading}, timeout=timeout_s)
        if not done:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)       # the whole tree: scope, prlimit, bwrap, its namespace
            except ProcessLookupError:
                pass
        (out, dropped_out), (err, dropped_err), _ = await reading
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
        return RunResult(exit_code=None if timed_out else proc.returncode, stdout=stdout, stderr=stderr,
                         timed_out=timed_out, seconds=seconds, files=changed, output_cut=cut1 or cut2)
    finally:
        shutil.rmtree(base, ignore_errors=True)
