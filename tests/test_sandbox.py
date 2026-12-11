"""The sandbox for real (code_plugin/sandbox.py, bubblewrap): what code inside can and can't do. Skipped where the
sandbox can't run (not Linux, no bwrap)."""
import os
import time

import pytest

from code_plugin import rules as R
from code_plugin import sandbox as S

pytestmark = pytest.mark.skipif(S.available() is not None, reason=S.available() or "")


async def run(code=None, files=None, command=None, timeout=20):
    files = dict(files or {})
    if code is not None:
        files["main.py"] = code
    return await S.run(files, R.check_command(command or ["python", "main.py"]), timeout)


async def test_it_runs_python_and_returns_output():
    r = await run("print('hello'); import sys; print('oops', file=sys.stderr); raise SystemExit(3)")
    assert r.stdout == "hello\n" and "oops" in r.stderr and r.exit_code == 3 and not r.timed_out


async def test_no_network():
    r = await run("import socket\n"
                  "try:\n    socket.create_connection(('1.1.1.1', 53), timeout=3); print('CONNECTED')\n"
                  "except OSError as e:\n    print('blocked', type(e).__name__)\n"
                  "print(socket.gethostname())")
    assert "blocked" in r.stdout and "CONNECTED" not in r.stdout and "sandbox" in r.stdout


async def test_no_home_folder_and_no_secrets(monkeypatch):
    monkeypatch.setenv("SOME_SECRET", "s3cr3t")
    home = os.path.expanduser("~")
    r = await run("import os, pathlib\n"
                  f"print(os.path.exists({home!r}), os.path.exists('/mnt'), os.path.exists('/root'))\n"
                  "print(sorted(os.environ))\n"
                  "print(pathlib.Path.home())")
    lines = r.stdout.splitlines()
    assert lines[0] == "False False False"
    assert "SOME_SECRET" not in lines[1] and "s3cr3t" not in r.stdout
    assert lines[2] == "/work"


async def test_only_the_workspace_is_writable():
    r = await run("import os\n"
                  "for p in ('/usr/evil', '/etc/evil', '/opt/venv/evil'):\n"
                  "    try:\n        open(p, 'w').write('x'); print('WROTE', p)\n"
                  "    except OSError:\n        print('refused', p)\n"
                  "open('out.txt', 'w').write('result 42')\n"
                  "open('/tmp/scratch', 'w').write('fine')\n")
    assert "WROTE" not in r.stdout and r.stdout.count("refused") == 3
    assert {"path": "out.txt", "bytes": 9, "text": "result 42"} in r.files
    assert not any(f["path"] == "main.py" for f in r.files)          # unchanged inputs don't come back


async def test_a_timeout_kills_everything():
    started = time.monotonic()
    r = await run("import subprocess, sys, time\n"
                  "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
                  "while True: time.sleep(1)", timeout=2)
    assert r.timed_out and r.exit_code is None and time.monotonic() - started < 10


async def test_process_count_is_limited():
    r = await run("import os, time\nn = 0\n"
                  "try:\n"
                  "    for _ in range(500):\n"
                  "        if os.fork() == 0:\n            time.sleep(5); os._exit(0)\n"
                  "        n += 1\n"
                  "except OSError:\n    pass\n"
                  "print(n)\nos._exit(0)", timeout=30)
    n = int(r.stdout.strip() or 0)
    if await S._scope_works():
        assert n < S.TASKS_MAX
    else:
        pytest.skip(f"no systemd user scope here (forked {n})")


async def test_memory_is_limited():
    r = await run("try:\n    b = bytearray(6 * 1024 ** 3); print('GOT IT')\nexcept MemoryError:\n    print('refused')",
                  timeout=60)
    assert "GOT IT" not in r.stdout


async def test_pytest_runs_the_tests():
    r = await run(files={"calc.py": "def add(a, b):\n    return a + b\n",
                         "tests/test_calc.py": "from calc import add\n\ndef test_add():\n    assert add(2, 2) == 4\n\n"
                                               "def test_wrong():\n    assert add(2, 2) == 5\n"},
                  command=["pytest", "-q"])
    assert r.exit_code == 1 and "1 failed, 1 passed" in r.stdout
    assert not any(".pytest_cache" in f["path"] for f in r.files)


async def test_output_is_cut():
    r = await run(f"print('x' * {R.MAX_OUTPUT_CHARS + 1000})")
    assert r.output_cut and "cut" in r.stdout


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
