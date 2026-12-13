#!/usr/bin/env bash
# Set up the plugin's environment (.venv: FastAPI for the plugin, pytest for the code it runs -- the sandbox sees this
# environment read-only). Needs uv or python3 with venv; on Linux bubblewrap (package bubblewrap), on macOS nothing more
# (sandbox-exec comes with it). Re-running is fine.
set -euo pipefail
cd "$(dirname "$0")"
if command -v uv >/dev/null; then
    [ -x .venv/bin/python ] || uv venv -q --python 3.12 .venv
    uv pip install -q --python .venv/bin/python -r requirements.txt
else
    [ -x .venv/bin/python ] || python3 -m venv .venv
    .venv/bin/pip install -q -r requirements.txt
fi
[ "$(uname -s)" = Darwin ] || command -v bwrap >/dev/null || echo "note: bubblewrap (bwrap) is missing -- install it (e.g. sudo apt install bubblewrap); code can't run without it"
echo "ready"
