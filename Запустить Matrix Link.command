#!/bin/zsh
set -eu

project_dir="$(cd -- "$(dirname -- "$0")" && pwd)"
workspace_dir="$(cd -- "$project_dir/../.." && pwd)"
if [[ "${project_dir:h:t}" == "outputs" && -d "$workspace_dir/work" ]]; then
    venv="$workspace_dir/work/venv"
else
    venv="$project_dir/work/venv"
fi
url="http://127.0.0.1:8765/"

if /usr/bin/curl --noproxy '*' -fsS --max-time 1 "${url}api/status" | /usr/bin/grep -q '"telemetry"'; then
    /usr/bin/open "$url"
    exit 0
fi
if [[ ! -x "$venv/bin/python" ]]; then
    mkdir -p -- "${venv:h}"
    python3 -m venv "$venv"
fi
if ! "$venv/bin/python" -c 'import serial' 2>/dev/null; then
    "$venv/bin/python" -m pip install -r "$project_dir/requirements.txt"
fi

(sleep 1 && /usr/bin/open "$url") &
exec "$venv/bin/python" -u "$project_dir/bridge.py"
