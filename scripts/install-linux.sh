#!/usr/bin/env bash
set -euo pipefail

mode="${1:---client}"

if [[ "$(uname -s)" != Linux || $# -gt 1 ]]; then
    echo "Usage on Linux: $0 [--client | --host-headless | --overlay]" >&2
    exit 2
fi
script="$(readlink -f -- "${BASH_SOURCE[0]}")"
root="$(cd -- "$(dirname -- "$script")/.." && pwd -P)"
state="${APOLLO_WARP_STATE_DIR:-$HOME/.config/apollo-warp}"
bin="$HOME/.local/bin"
need() {
    command -v "$1" >/dev/null || { echo "Install $1 and rerun." >&2; exit 1; }
}
need python3

if [[ "$mode" == --wait-x ]]; then
    for ((i=0; i<50; i++)); do
        if xdpyinfo >/dev/null 2>&1; then exit 0; fi
        sleep 0.2
    done
    echo "Xvfb :95 did not become ready." >&2
    exit 1
fi

if [[ "$mode" == --headless-agent ]]; then
    exec python3 "$root/apollo_warp/cli.py" --state-dir "$state" serve-agent --backend linux --headless
fi

if [[ "$mode" == --overlay || "$mode" == overlay ]]; then
    exec python3 "$root/apollo_warp/cli.py" --state-dir "$state" overlay
fi

if [[ "$mode" != --client && "$mode" != --host-headless ]]; then
    echo "Usage: $0 [--client | --host-headless | --overlay]" >&2
    exit 2
fi

umask 077
mkdir -p "$bin"
if [[ -e "$bin/apollo-warp" && ! -L "$bin/apollo-warp" ]]; then
    echo "$bin/apollo-warp already exists and is not a symlink." >&2
    exit 1
fi
ln -sfn "$root/bin/apollo-warp" "$bin/apollo-warp"

if [[ "$mode" == --client ]]; then
    python3 - "$root" <<'PY'
import shutil
import sys
import tkinter

sys.path.insert(0, sys.argv[1])
from apollo_warp.client import moonlight_command
if not shutil.which(moonlight_command()[0]):
    sys.exit("Install Moonlight Qt (native or Flatpak) and rerun.")
PY
    moonlight_config="${XDG_CONFIG_HOME:-$HOME/.config}/Moonlight Game Streaming Project/Moonlight.conf"
    configs=(--config "$moonlight_config")
    flatpak_config="$HOME/.var/app/com.moonlight_stream.Moonlight/config/Moonlight Game Streaming Project/Moonlight.conf"
    if [[ -f "$flatpak_config" ]] ||
       { command -v flatpak >/dev/null && flatpak info com.moonlight_stream.Moonlight >/dev/null 2>&1; }; then
        configs+=(--config "$flatpak_config")
    fi
    "$bin/apollo-warp" "${configs[@]}" configure-client --preset 2560x1440@120
    if [[ -e "$bin/apollo-warp-overlay" && ! -L "$bin/apollo-warp-overlay" ]]; then
        echo "$bin/apollo-warp-overlay already exists and is not a symlink." >&2
        exit 1
    fi
    ln -sfn "$script" "$bin/apollo-warp-overlay"
    applications="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
    mkdir -p "$applications"
    python3 - "$script" "$applications/apollo-warp-overlay.desktop" <<'PY'
import sys
from pathlib import Path

script, destination = sys.argv[1:]
escaped = "".join("\\" + char if char in '\\"$`' else char for char in script)
escaped = escaped.replace("%", "%%").replace("\\", "\\\\")
Path(destination).write_text(
    '[Desktop Entry]\nType=Application\nName=ApolloWarp Overlay\n'
    f'Exec="{escaped}" --overlay\nTerminal=false\nCategories=Network;RemoteAccess;\n',
    encoding="utf-8",
)
PY
    echo "Launch ApolloWarp Overlay from the application menu or run $bin/apollo-warp-overlay --overlay."
    exit 0
fi

if [[ "$EUID" -eq 0 ]]; then
    echo "Run the headless installer as the unprivileged desktop account." >&2
    exit 1
fi
for executable in Xvfb xdpyinfo xauth xclip sunshine systemctl; do need "$executable"; done
wm="${APOLLO_WARP_WM:-openbox}"
need "$wm"
systemctl --user show-environment >/dev/null
if systemctl --user is-active --quiet sunshine.service; then
    echo "Stop the existing sunshine.service before starting the headless instance." >&2
    exit 1
fi
mkdir -p "$state/sunshine/credentials" "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
auth="$state/Xauthority"
if [[ ! -s "$auth" ]]; then
    touch "$auth"
    chmod 600 "$auth"
    cookie="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
    xauth -f "$auth" add :95 . "$cookie"
fi
sunshine_dir="$state/sunshine"
python="$(command -v python3)"
if [[ -f "$state/agent.json" ]]; then
    "$python" "$root/apollo_warp/cli.py" --state-dir "$state" provision-host "$sunshine_dir" --headless --settings "$state/agent.json"
else
    "$python" "$root/apollo_warp/cli.py" --state-dir "$state" provision-host "$sunshine_dir" --headless
fi

"$python" - "$sunshine_dir" "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user" "$script" "$state" "$wm" <<'PY'
import os
import shutil
import sys
from pathlib import Path

sunshine, units, script, state, wm = sys.argv[1:]
root = Path(sunshine).resolve()
conf = root / "sunshine.conf"
apps = root / "apps.json"
sys.path.insert(0, str(Path(script).parents[1]))
from apollo_warp.config import MIRROR, read_json, write_json, atomic_write

data = read_json(apps, {})
data["apps"] = [app for app in data["apps"] if app.get("name") != MIRROR]
write_json(apps, data)
values = {
    "capture": "x11",
    "file_apps": root / "apps.json",
    "file_state": root / "sunshine_state.json",
    "pkey": root / "credentials/cakey.pem",
    "cert": root / "credentials/cacert.pem",
    "log_path": root / "sunshine.log",
    "av1_mode": 0,
    "hevc_mode": 0,
    "credentials_file": root / ("warp-credentials.json" if (root / "warp-credentials.json").exists()
                                else "sunshine_state.json"),
}
lines = conf.read_text(encoding="utf-8").splitlines()
lines = [line for line in lines if line.partition("=")[0].strip() not in values]
atomic_write(conf, ("\n".join(lines + [f"{key} = {value}" for key, value in values.items()]) + "\n").encode())


def unit_arg(value, expand_dollar=False):
    value = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if expand_dollar:
        value = value.replace("$", "$$")
    return f'"{value}"'


def command(*args):
    return " ".join(unit_arg(arg, expand_dollar=True) for arg in args)


def unit(name, sections):
    path = Path(units) / f"apollo-warp-{name}.service"
    atomic_write(path, (sections.strip() + "\n").encode())


auth = Path(state).resolve() / "Xauthority"
environment = f"""Environment=DISPLAY=:95
Environment={unit_arg(f'XAUTHORITY={auth}')}
Environment={unit_arg(f'APOLLO_WARP_STATE_DIR={Path(state).resolve()}')}
Environment={unit_arg('PATH=' + os.environ['PATH'])}
Restart=on-failure
RestartSec=2
"""
part = """PartOf=apollo-warp-agent.service
"""
requires_x = """Requires=apollo-warp-xvfb.service
After=apollo-warp-xvfb.service
"""
unit("xvfb", f"""
[Unit]
Description=ApolloWarp virtual display :95
{part}
[Service]
{environment}
ExecStart={command(shutil.which("Xvfb"), ":95", "-screen", "0", "3840x2160x24", "-nolisten", "tcp", "-auth", auth)}
ExecStartPost={command(script, "--wait-x")}
""")
unit("desktop", f"""
[Unit]
Description=ApolloWarp headless window manager
{requires_x}{part}
[Service]
{environment}
ExecStart={command(shutil.which(wm))}
""")
unit("sunshine", f"""
[Unit]
Description=ApolloWarp Sunshine stream host
{requires_x}{part}After=apollo-warp-desktop.service apollo-warp-agent.service
[Service]
{environment}
WorkingDirectory={unit_arg(root)}
ExecStart={command(shutil.which("sunshine"), conf)}
""")
unit("agent", f"""
[Unit]
Description=ApolloWarp host agent on port 28495
{requires_x}Wants=apollo-warp-desktop.service apollo-warp-sunshine.service
[Service]
{environment}
ExecStart={command(script, "--headless-agent")}
[Install]
WantedBy=default.target
""")
PY

systemctl --user daemon-reload
systemctl --user enable apollo-warp-agent.service
systemctl --user restart apollo-warp-agent.service
for service in agent xvfb desktop sunshine; do
    systemctl --user is-active "apollo-warp-$service.service"
done
for ((i=0; i<20; i++)); do
    if "$python" - "$root" "$state" <<'PYHEALTH'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from apollo_warp.client import ClientError, agent_request
from apollo_warp.config import AGENT_PORT, read_json

token = read_json(Path(sys.argv[2]) / "agent.json", {}).get("token", "")
try:
    agent_request("127.0.0.1", AGENT_PORT, "/api/status", timeout=1, token=token)
except ClientError:
    sys.exit(1)
PYHEALTH
    then break; fi
    sleep 0.25
done
if [[ "$i" -eq 20 ]]; then
    echo "The host agent did not answer on port 28495. Check journalctl --user -u apollo-warp-agent." >&2
    exit 1
fi
echo "Headless services installed. Open Sunshine's local web UI to finish initial setup if needed."
