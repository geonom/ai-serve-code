"""The sandbox for real (code_plugin/sandbox.py: bubblewrap on Linux, sandbox-exec on macOS): what code inside can
and can't do. Skipped where the sandbox can't run (no bwrap; another system)."""
import ast
import os
import pathlib
import re
import sys
import time

import pytest

from code_plugin import rules as R
from code_plugin import sandbox as S

MAC = sys.platform == "darwin"
real = pytest.mark.skipif(S.available() is not None, reason=S.available() or "")


async def run(code=None, files=None, command=None, timeout=20):
    files = dict(files or {})
    if code is not None:
        files["main.py"] = code
    return await S.run(files, R.check_command(command or ["python", "main.py"]), timeout)


@real
async def test_it_runs_python_and_returns_output():
    r = await run("print('hello'); import sys; print('oops', file=sys.stderr); raise SystemExit(3)")
    assert r.stdout == "hello\n" and "oops" in r.stderr and r.exit_code == 3 and not r.timed_out


@real
async def test_no_network():
    r = await run("import socket\n"
                  "try:\n    socket.create_connection(('1.1.1.1', 53), timeout=3); print('CONNECTED')\n"
                  "except OSError as e:\n    print('blocked', type(e).__name__)\n"
                  "print(socket.gethostname())")
    assert "blocked" in r.stdout and "CONNECTED" not in r.stdout
    if not MAC:                                   # macOS has no own hostname for a process
        assert "sandbox" in r.stdout


@real
async def test_no_home_folder_and_no_secrets(monkeypatch):
    monkeypatch.setenv("SOME_SECRET", "s3cr3t")
    home = os.path.expanduser("~")
    r = await run("import os, pathlib\n"
                  f"print(os.path.exists({home + '/.ssh'!r}), os.path.exists('/mnt'), os.path.exists('/root'))\n"
                  "print(sorted(os.environ))\n"
                  "print(pathlib.Path.home())\n"
                  "try:\n"
                  f"    print(sorted(os.listdir({home!r})) if os.path.isdir({home!r}) else [])\n"
                  "except PermissionError:\n    print([])")
    lines = r.stdout.splitlines()
    assert lines[0] == "False False False"
    assert "SOME_SECRET" not in lines[1] and "s3cr3t" not in r.stdout
    assert lines[2] == "/work" or (MAC and lines[2].endswith("/work"))      # macOS: the fresh folder itself
    # the home folder shows nothing -- except, when Python itself lives there (uv's own Python), the one path to it
    on_the_way = {pathlib.Path(f).relative_to(home).parts[0] for f in S._python_folders(S.VENV / "bin" / "python")
                  if f.startswith(home + os.sep)}
    assert set(ast.literal_eval(lines[3])) <= on_the_way


@real
async def test_only_the_workspace_is_writable():
    venv = str(S.VENV) if MAC else "/opt/venv"
    home = os.path.expanduser("~")
    r = await run("import os, tempfile\n"
                  f"for p in ('/usr/evil', '/etc/evil', {venv + '/evil'!r}, {home + '/evil'!r}):\n"
                  "    try:\n        open(p, 'w').write('x'); print('WROTE', p)\n"
                  "    except OSError:\n        print('refused', p)\n"
                  "open('out.txt', 'w').write('result 42')\n"
                  "open(os.path.join(tempfile.gettempdir(), 'scratch'), 'w').write('fine')\n")
    assert "WROTE" not in r.stdout and r.stdout.count("refused") == 4 and r.exit_code == 0, r.stderr
    assert not os.path.exists(os.path.join(home, "evil"))
    assert {"path": "out.txt", "bytes": 9, "text": "result 42"} in r.files
    assert not any(f["path"] == "main.py" for f in r.files)          # unchanged inputs don't come back


@real
async def test_a_timeout_kills_everything():
    started = time.monotonic()
    r = await run("import subprocess, sys, time\n"
                  "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
                  "while True: time.sleep(1)", timeout=2)
    assert r.timed_out and r.exit_code is None and time.monotonic() - started < 10


@real
async def test_process_count_is_limited():
    r = await run("import os, time\nn = 0\n"
                  "try:\n"
                  "    for _ in range(500):\n"
                  "        if os.fork() == 0:\n            time.sleep(5); os._exit(0)\n"
                  "        n += 1\n"
                  "except OSError:\n    pass\n"
                  "print(n)\nos._exit(0)", timeout=30)
    n = int(r.stdout.strip() or 0)
    if MAC:                                           # the watcher ends the run once it counts too many
        # RLIMIT_NPROC: the user's processes when the run began plus TASKS_MAX; the others come and go meanwhile
        assert r.stopped == "processes" or n < S.TASKS_MAX + 16, (n, r.stopped)
    elif await S._scope_works():
        assert n < S.TASKS_MAX
    else:
        pytest.skip(f"no systemd user scope here (forked {n})")


@real
async def test_memory_is_limited():
    # memory really used (random, so macOS can't compress it away), not only reserved: 6 GB in 256 MB pieces
    r = await run("import os\nkept = []\n"
                  "try:\n    for _ in range(24):\n        kept.append(os.urandom(256 * 1024 ** 2))\n    print('GOT IT')\n"
                  "except MemoryError:\n    print('refused')", timeout=60)
    assert "GOT IT" not in r.stdout
    if MAC:
        assert r.stopped == "memory", (r.stdout, r.stderr)
    else:
        # refused inside the program (MemoryError), not killed by the kernel: GNOME reports every OOM kill in the
        # session as "device memory is nearly full" (2026-12-13)
        assert "refused" in r.stdout and r.exit_code == 0, (r.stdout, r.stderr)


@real
async def test_pytest_runs_the_tests():
    r = await run(files={"calc.py": "def add(a, b):\n    return a + b\n",
                         "tests/test_calc.py": "from calc import add\n\ndef test_add():\n    assert add(2, 2) == 4\n\n"
                                               "def test_wrong():\n    assert add(2, 2) == 5\n"},
                  command=["pytest", "-q"])
    assert r.exit_code == 1 and "1 failed, 1 passed" in r.stdout
    assert not any(".pytest_cache" in f["path"] for f in r.files)


@real
async def test_output_is_cut():
    r = await run(f"print('x' * {R.MAX_OUTPUT_CHARS + 1000})")
    assert r.output_cut and "cut" in r.stdout


@real
async def test_endless_output_stays_small_in_the_plugin(monkeypatch):
    # Found in review 2026-12-11: communicate() kept all output in the plugin's own memory, outside the sandbox's
    # limits. Now at most READ_CAP bytes per stream are kept; the rest is read and dropped.
    monkeypatch.setattr(S, "READ_CAP", 200_000)
    kept = []
    real = S._read_capped

    async def spy(stream, cap):
        data, dropped = await real(stream, cap)
        kept.append((len(data), dropped))
        return data, dropped

    monkeypatch.setattr(S, "_read_capped", spy)
    r = await run("import sys\nfor _ in range(200): sys.stdout.write('y' * 100_000)\nprint('END')")
    assert r.exit_code == 0 and r.output_cut and "END" not in r.stdout
    assert max(kept) == (200_000, 20_000_004 - 200_000)            # stdout; stderr kept nothing


@real
async def test_a_symlinked_folder_is_not_followed_when_collecting_files(tmp_path):
    # Code may link out of /work (ln -s /home/x h); collecting the changed files happens on the host, where the link
    # would point into the real home folder. Links are never followed, a linked file's target never read.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "key.txt").write_text("secret")
    r = await run(f"import os\nos.symlink({str(outside)!r}, 'h')\nos.symlink({str(outside / 'key.txt')!r}, 'k')\n"
                  "open('made.txt', 'w').write('mine')")
    assert [f["path"] for f in r.files] == ["made.txt"]
    assert "secret" not in str(r.files)


def test_every_folder_on_the_way_to_python_is_bound(tmp_path):
    # Found in CI 2026-12-11: uv's own Python is reached through a symlinked folder (cpython-3.12-linux -> cpython-
    # 3.12.16-linux); binding only the final folder left the venv's link dangling inside the sandbox.
    real = tmp_path / "cpython-3.12.16" / "bin"
    real.mkdir(parents=True)
    (real / "python3.12").write_text("")
    (tmp_path / "cpython-3.12").symlink_to(tmp_path / "cpython-3.12.16")
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").symlink_to(tmp_path / "cpython-3.12" / "bin" / "python3.12")
    folders = S._python_folders(venv_bin / "python")
    assert str(tmp_path / "cpython-3.12") in folders and str(tmp_path / "cpython-3.12.16") in folders


def test_a_python_under_usr_needs_no_extra_folder():
    assert not any(f == "/usr" or f.startswith("/usr/") for f in S._python_folders(pathlib.Path("/usr/bin/python3")))


@real
@pytest.mark.skipif(not MAC, reason="Linux: the run's own process namespace ends with it (and a pid printed inside "
                                    "names another process outside -- never signal it)")
async def test_a_process_that_slips_away_is_ended_with_the_run():
    # A child that leaves the run's process group and its parent (setsid + double fork) would outlive the run on a
    # Mac, where there is no own process namespace. Each run ends every process still working in its folder.
    r = await run("import os, time\n"
                  "if os.fork() == 0:\n"
                  "    os.setsid()\n"
                  "    if os.fork() == 0:\n"
                  "        open('pid', 'w').write(str(os.getpid())); time.sleep(600)\n"
                  "    os._exit(0)\n"
                  "time.sleep(1)\nprint(open('pid').read())", timeout=20)
    pid = int(r.stdout.strip())
    for _ in range(20):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(pid, 9)
        pytest.fail(f"process {pid} outlived its run")


@real
async def test_reading_outside_is_refused(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("s3cr3t")
    r = await run(f"try:\n    print(open({str(secret)!r}).read())\nexcept OSError as e:\n    print('refused', type(e).__name__)")
    assert "s3cr3t" not in r.stdout and "refused" in r.stdout


# ---------------------------------------------------------------- the macOS profile itself (pure, runs everywhere)

def test_the_mac_profile_denies_by_default_and_opens_only_its_folders():
    p = S.mac_profile(work="/private/var/folders/x/work", tmp="/private/var/folders/x/tmp",
                      read=["/Users/a/venv", "/Users/a/.local/share/uv/python/cpython-3.12"],
                      run=["/Users/a/venv/bin", "/Users/a/.local/share/uv/python/cpython-3.12"])
    assert p.startswith("(version 1)\n(deny default)")
    assert "network" not in p.replace("(deny network*)", "")         # nothing opens the network
    assert '(allow file-write* (subpath "/private/var/folders/x/work") (subpath "/private/var/folders/x/tmp")' in p
    assert '(subpath "/Users/a/venv")' in p and '(subpath "/Users")' not in p
    meta = next(line for line in p.splitlines() if line.startswith("(allow file-read-metadata"))
    assert '(literal "/Users")' in meta and '(literal "/Users/a")' in meta          # the way there by name only
    assert "subpath" not in meta
    assert '(allow process-exec (subpath "/Users/a/venv/bin") (subpath "/Users/a/.local/share/uv/python/cpython-3.12"))' in p
    assert '(literal "/etc")' in meta and '(literal "/private")' in meta


def test_a_path_cant_break_out_of_its_string():
    p = S.mac_profile(work='/w") (allow default) ("', tmp="/t", read=[], run=[])
    assert re.search(r'(?<!\\)"\) \(allow default\)', p) is None       # every quote of the path escaped
    assert '(subpath "/w\\") (allow default) (\\"")' in p
