"""The login hook that runs `grove boot run`: a systemd user unit, or a desktop autostart
entry. User level only: files under ~/.config and `systemctl --user`, never sudo, never a
system unit. The hook is harmless while nothing is armed: `grove boot run` then does nothing."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

UNIT = "grove-aurora-boot.service"
DESKTOP = "grove-aurora-boot.desktop"


class HookError(Exception):
    pass


def config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def unit_path() -> Path:
    return config_home() / "systemd" / "user" / UNIT


def desktop_path() -> Path:
    return config_home() / "autostart" / DESKTOP


def _grove() -> str:
    exe = os.environ.get("GROVE_AURORA_GROVE") or shutil.which("grove")
    if not exe:
        raise HookError("grove is not on PATH: install grove first.")
    if any(c in exe for c in "\n\r"):
        raise HookError("the grove path has a line break in it.")
    return os.path.abspath(exe)


def _plugin_argv() -> list[str]:
    """This plugin's own program, for the unit to run as its main process: `grove-aurora` on PATH,
    else this interpreter running the package. Either takes the arguments grove would pass it."""
    exe = shutil.which("grove-aurora")
    return [os.path.abspath(exe)] if exe else [sys.executable, "-m", "grove_aurora"]


def _systemd_quote(s: str) -> str:
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{s}"' if any(c in s for c in " \t'\"") else s


def _systemd_env(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def _desktop_quote(s: str) -> str:
    esc = "".join("\\" + c if c in '"`$\\' else c for c in s).replace("%", "%%")
    return f'"{esc}"' if any(c in s for c in " \t'\"`$\\<>~|&;*?#()") else esc


def render_unit(grove: str, path_env: str, plugin: list[str] | None = None) -> str:
    plugin = plugin or _plugin_argv()
    return (
        "[Unit]\n"
        "Description=grove boot: resume an armed agent after a reboot\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        # The herdr server this starts, and the workspace grove open restores in it, are meant to
        # outlive `grove boot run`. With the default KillMode=control-group systemd would kill the
        # whole cgroup when run exits, and the agent with it: only the main process is its to stop.
        "KillMode=process\n"
        f"Environment={_systemd_env('PATH=' + path_env)}\n"
        f"Environment={_systemd_env('GROVE_AURORA_GROVE=' + grove)}\n"
        # The plugin itself is the main process, not grove with the plugin as its child: with
        # KillMode=process systemd's stop signal (TimeoutStartSec, a logout) goes to the main
        # process only, and grove does not pass it on, so `run` would never record a result.
        f"ExecStart={' '.join(_systemd_quote(a) for a in plugin)} grove-plugin run boot run\n"
        "TimeoutStartSec=20min\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def render_desktop(grove: str) -> str:
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=grove boot\n"
        "Comment=Resume an armed agent after a reboot\n"
        f"Exec={_desktop_quote(grove)} boot run\n"
        "Terminal=false\n"
        "NoDisplay=true\n"
        "X-GNOME-Autostart-enabled=true\n"
    )


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HookError(f"systemctl --user {' '.join(args)}: {e}") from None


def install(method: str = "auto") -> str:
    if method == "auto":
        method = "systemd" if shutil.which("systemctl") else "autostart"
    grove = _grove()
    if method == "systemd":
        if not shutil.which("systemctl"):
            raise HookError("systemctl is not on PATH: try --method autostart.")
        path = unit_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_unit(grove, os.environ.get("PATH", ""), _plugin_argv()), encoding="utf-8")
        for step in (("daemon-reload",), ("enable", UNIT)):  # enable, not --now: nothing runs until the next login
            r = _systemctl(*step)
            if r.returncode:
                raise HookError(f"systemctl --user {' '.join(step)} failed: {(r.stderr or r.stdout).strip()} (the unit file is at {path})")
        return f"Installed {path}: `grove boot run` runs at login, and does nothing unless armed."
    path = desktop_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_desktop(grove), encoding="utf-8")
    return f"Installed {path}: `grove boot run` runs at login, and does nothing unless armed."


def uninstall() -> str:
    done = []
    if unit_path().exists():
        if shutil.which("systemctl"):
            _systemctl("disable", UNIT)
        unit_path().unlink()
        if shutil.which("systemctl"):
            _systemctl("daemon-reload")
        done.append(str(unit_path()))
    if desktop_path().exists():
        desktop_path().unlink()
        done.append(str(desktop_path()))
    return "Removed " + ", ".join(done) + "." if done else "No hook was installed."


def status() -> dict:
    for method, path in (("systemd", unit_path()), ("autostart", desktop_path())):
        if path.exists():
            return {"installed": True, "method": method, "path": str(path)}
    return {"installed": False, "method": "", "path": ""}
