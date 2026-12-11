"""What run_code accepts (pure; tests tests/test_rules.py).

Threat model: the files and the command come from a language model, and the model may have been talked into
anything by a web page, a mail or a document it read. The sandbox (code_plugin/sandbox.py: bubblewrap -- no network,
no home folder, the system read-only, only the workspace writable, limits on time, memory, processes and file sizes)
is the real wall; these rules keep the inputs plain so that nothing reaches the sandbox that wasn't meant to:
- files: relative paths inside the workspace only -- no absolute paths, no `..`, no hidden folders (`.git`, `.ssh`),
  no backslashes or control characters; at most MAX_FILES files and MAX_TOTAL_BYTES together;
- the command: a list of arguments (never a shell string), only `python` (the plugin's own interpreter) and `pytest`
  (run as `python -m pytest`); never pip/venv (installing would need the network anyway) or a server module;
  script paths inside the workspace;
- time between 1 s and MAX_TIMEOUT_S; output cut at MAX_OUTPUT_CHARS."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

MAX_FILES = 100
MAX_TOTAL_BYTES = 2 * 1024 * 1024
MAX_PATH = 200
MAX_DEPTH = 8
MAX_ARGS = 40
MAX_ARG_CHARS = 2000
DEFAULT_TIMEOUT_S = 30
MAX_TIMEOUT_S = 300
MAX_OUTPUT_CHARS = 60_000
_SEGMENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$")
REFUSED_MODULES = {"pip", "venv", "ensurepip", "http.server", "smtpd", "xmlrpc.server", "idlelib", "pydoc"}


class Refused(ValueError):
    pass


def _check_path(path: Any) -> str:
    if not isinstance(path, str) or not path or len(path) > MAX_PATH:
        raise Refused(f"invalid file path {path!r}")
    parts = path.split("/")
    if len(parts) > MAX_DEPTH:
        raise Refused(f"{path}: nested too deeply")
    for part in parts:
        if not _SEGMENT.match(part) or part in (".", ".."):
            raise Refused(f"{path!r}: only plain relative paths (letters, digits, _ . -), no hidden folders")
    return path


def check_files(files: Any) -> Dict[str, str]:
    if not isinstance(files, dict):
        raise Refused("files: an object {relative path: text}")
    if len(files) > MAX_FILES:
        raise Refused(f"at most {MAX_FILES} files")
    total = 0
    out = {}
    for path, content in files.items():
        _check_path(path)
        if not isinstance(content, str):
            raise Refused(f"{path}: the content must be text")
        total += len(content.encode("utf-8"))
        out[path] = content
    if total > MAX_TOTAL_BYTES:
        raise Refused(f"the files are larger than {MAX_TOTAL_BYTES // 1024 // 1024} MB together")
    return out


def _check_arg(arg: Any) -> str:
    if not isinstance(arg, str) or len(arg) > MAX_ARG_CHARS or "\0" in arg:
        raise Refused(f"invalid argument {arg!r:.60}")
    return arg


def check_command(command: Any) -> List[str]:
    """The command as the sandbox runs it (argv, `python` meaning the plugin's interpreter)."""
    if not isinstance(command, list) or not command or len(command) > MAX_ARGS:
        raise Refused('command: a list like ["python", "main.py"] or ["pytest", "-q"]')
    args = [_check_arg(a) for a in command]
    program, rest = args[0], args[1:]
    if program == "pytest":
        if any(a.startswith("--rootdir") or a.startswith("--basetemp") or a.startswith("-p") for a in rest):
            raise Refused("pytest: --rootdir, --basetemp and -p are not allowed")
        for a in rest:
            if not a.startswith("-"):
                _check_path(a.split("::")[0])
        return ["python", "-m", "pytest", *rest, "-p", "no:cacheprovider"]
    if program != "python":
        raise Refused('only "python" and "pytest" can be run')
    if rest[:1] == ["-m"]:
        module = rest[1] if len(rest) > 1 else ""
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]{0,99}", module) or module in REFUSED_MODULES \
                or module.split(".")[0] in {"pip", "venv", "ensurepip"}:
            raise Refused(f"module {module!r} can't be run here")
        return ["python", *rest]
    if rest[:1] == ["-c"]:
        return ["python", *rest]
    if not rest:
        raise Refused("name the script to run, e.g. main.py")
    _check_path(rest[0])
    return ["python", *rest]


def check_timeout(value: Any) -> int:
    if value is None:
        return DEFAULT_TIMEOUT_S
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_TIMEOUT_S:
        raise Refused(f"timeout_s: 1 to {MAX_TIMEOUT_S}")
    return value


def cut_output(text: str) -> Tuple[str, bool]:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text, False
    return text[:MAX_OUTPUT_CHARS] + f"\n[... cut: {len(text) - MAX_OUTPUT_CHARS} more characters]", True
