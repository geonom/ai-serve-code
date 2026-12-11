"""What run_code accepts (code_plugin/rules.py, pure) -- written before the rules. The files and the command come
from a language model, which may have been talked into anything by what it read: only plain relative paths inside
the workspace, only Python and pytest as programs, sizes and times bounded."""
import pytest

from code_plugin import rules as R


def test_files_are_relative_paths_inside_the_workspace():
    assert R.check_files({"main.py": "print(1)", "pkg/util.py": "x = 1", "tests/test_a.py": ""}) == {
        "main.py": "print(1)", "pkg/util.py": "x = 1", "tests/test_a.py": ""}


@pytest.mark.parametrize("path", [
    "/etc/passwd", "../x.py", "a/../../x.py", "a/./b.py", "", ".", "a//b.py", "~/x.py", "a\\b.py", "x\0.py",
    ".git/config", "a/.ssh/id", "x" * 300, "con:", "a/" * 20 + "b.py", "sp ace.py\n",
])
def test_paths_that_could_escape_or_hide(path):
    with pytest.raises(R.Refused):
        R.check_files({path: "x"})


def test_sizes():
    with pytest.raises(R.Refused):
        R.check_files({f"f{i}.py": "" for i in range(R.MAX_FILES + 1)})
    with pytest.raises(R.Refused):
        R.check_files({"big.py": "x" * (R.MAX_TOTAL_BYTES + 1)})
    with pytest.raises(R.Refused):
        R.check_files("main.py")
    with pytest.raises(R.Refused):
        R.check_files({"main.py": 3})


@pytest.mark.parametrize("command,argv", [
    (["python", "main.py"], ["python", "main.py"]),
    (["python", "-m", "pkg.tool", "--n", "3"], ["python", "-m", "pkg.tool", "--n", "3"]),
    (["pytest", "-q"], ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]),
    (["pytest", "-q", "tests/test_a.py"], ["python", "-m", "pytest", "-q", "tests/test_a.py", "-p", "no:cacheprovider"]),
    (["python", "-c", "print(2)"], ["python", "-c", "print(2)"]),
])
def test_commands(command, argv):
    assert R.check_command(command) == argv


@pytest.mark.parametrize("command", [
    [], ["bash", "-c", "id"], ["sh"], ["/usr/bin/python3", "x.py"], ["python3", "x.py"], ["pip", "install", "x"],
    ["python", "-m", "pip", "install", "requests"], ["python", "-m", "venv", "v"], ["python", "../x.py"],
    ["python", "/etc/x.py"], "python main.py", ["python", 3], ["python", "x\0"], ["pytest", "--rootdir=/"],
    ["python", "-m", "http.server"], ["python", "a" * 5000],
])
def test_refused_commands(command):
    with pytest.raises(R.Refused):
        R.check_command(command)


def test_limits_are_bounded():
    assert R.check_timeout(None) == R.DEFAULT_TIMEOUT_S
    assert R.check_timeout(5) == 5
    for bad in (0, -1, R.MAX_TIMEOUT_S + 1, "10", True):
        with pytest.raises(R.Refused):
            R.check_timeout(bad)


def test_output_is_cut():
    text, cut = R.cut_output("a" * (R.MAX_OUTPUT_CHARS + 50))
    assert cut and len(text) < R.MAX_OUTPUT_CHARS + 100 and "cut" in text
    assert R.cut_output("short") == ("short", False)
