"""grove boot preflight: read-only checks, before a test boot, that what should bring the machine back is in place.

Every check is a read: nothing is written to /sys, no sudo, no change to systemd, and no watchdog
device is opened (opening one arms it on many drivers). The one thing that runs code is the extra
checks file of the repo being tested, which the person asked for by naming that repo."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from grove_aurora import boot, hook

PASS, WARN, FAIL, SKIP = "pass", "warn", "fail", "n/a"
# The repo being tested lists its own checks here, so device-specific ones never live in this plugin.
EXTRA_FILE = ".grove-aurora-preflight.json"
EXTRA_TIMEOUT = 30
LOW_SPACE = 1 << 30  # 1 GiB: warn
MIN_SPACE = 100 << 20  # 100 MiB: fail


def check(name: str, status: str, detail: str) -> dict:
    return {"name": name, "status": status, "detail": detail}


def sys_root() -> Path:
    """Where /sys is (GROVE_AURORA_SYS stands in for it, tests)."""
    return Path(os.environ.get("GROVE_AURORA_SYS") or "/sys")


def _systemctl(*args: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None


def check_boot_id() -> dict:
    try:
        return check("boot-id", PASS, f"readable ({boot.boot_id()})")
    except boot.BootError as e:
        return check("boot-id", FAIL, str(e))


def check_hook() -> dict:
    h = hook.status()
    if not h["installed"]:
        return check("hook", FAIL, "the login hook is not installed (grove boot install)")
    if h["method"] == "systemd":
        r = _systemctl("--user", "is-enabled", hook.UNIT)
        if r is None:
            return check("hook", WARN, f"{h['path']} is installed; systemctl did not answer, so whether it is enabled is unknown")
        if r.returncode != 0:
            return check("hook", FAIL, f"{h['path']} is installed but not enabled (grove boot install)")
    return check("hook", PASS, f"{h['method']} ({h['path']})")


def linux() -> bool:
    """The watchdog checks are about /sys/class/watchdog and systemd, which only Linux has."""
    return sys.platform.startswith("linux")


def check_watchdog_device() -> dict:
    if not linux():
        return check("watchdog-device", SKIP, f"not applicable on {sys.platform} (no /sys/class/watchdog)")
    devs = sorted(p.name for p in (sys_root() / "class" / "watchdog").glob("watchdog*"))
    if not devs:
        return check("watchdog-device", FAIL, "no hardware watchdog (nothing under /sys/class/watchdog)")
    return check("watchdog-device", PASS, ", ".join(devs))


def _usec(value: str) -> int | None:
    """systemd's property value: microseconds as a number, or 'infinity'; None when it is neither."""
    value = value.strip()
    if value == "infinity":
        return 0  # no watchdog, like 0
    return int(value) if value.isdigit() else None


def check_systemd_watchdog() -> list[dict]:
    if not linux():
        return [check("systemd-watchdog", SKIP, f"not applicable on {sys.platform} (no systemd)")]
    r = _systemctl("show", "-p", "RuntimeWatchdogUSec", "-p", "RebootWatchdogUSec")
    if r is None or r.returncode != 0:
        return [check("systemd-watchdog", WARN, "systemctl show did not answer, so systemd's watchdog settings are unknown")]
    props = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    out = []
    for key, name, why in (
        ("RuntimeWatchdogUSec", "systemd-runtime-watchdog", "systemd does not feed a watchdog, so a hung system is not reset"),
        ("RebootWatchdogUSec", "systemd-reboot-watchdog", "a reboot that hangs is not reset"),
    ):
        usec = _usec(props.get(key, ""))
        if usec is None:
            out.append(check(name, WARN, f"{key} is not in systemctl show"))
        elif usec == 0:
            out.append(check(name, WARN, f"{key} is off: {why}"))
        else:
            out.append(check(name, PASS, f"{key}={usec / 1e6:g}s"))
    return out


def check_network() -> dict:
    return check("network", PASS, "a route exists") if boot.network_up() else check("network", FAIL, "no network route: the resume waits for one")


def check_herdr() -> dict:
    if not shutil.which("herdr"):
        return check("herdr", FAIL, "herdr is not on PATH")
    if boot.herdr_up():
        return check("herdr", PASS, "running")
    return check("herdr", WARN, "installed but not running (the resume starts it)")


def check_space() -> dict:
    try:
        free = shutil.disk_usage(Path.home()).free
    except OSError as e:
        return check("home-space", WARN, f"cannot tell: {e.strerror or e}")
    text = f"{free / (1 << 30):.1f} GiB free in the home folder"
    return check("home-space", FAIL if free < MIN_SPACE else WARN if free < LOW_SPACE else PASS, text)


def check_crash_loop() -> list[dict]:
    """Reads the record of hung-boot and crash-loop tracking (bareridge/grove-aurora#5), crashloop.json in the
    state folder: {"looping": true, "detail": "..."}. Skipped (no check at all) while that record is not
    there or not readable, so this works before #5 lands and for anyone who never uses it."""
    rec = boot._read_json(boot.home() / "crashloop.json")
    if rec is None or not isinstance(rec.get("looping"), bool):
        return []
    detail = rec["detail"] if isinstance(rec.get("detail"), str) and rec["detail"] else ("a crash loop is recorded" if rec["looping"] else "none recorded")
    return [check("crash-loop", FAIL if rec["looping"] else PASS, detail)]


def extra_checks(worktree: Path | None) -> list[dict]:
    """The repo's own checks: {"checks": [{"name": ..., "command": [...]}]} in EXTRA_FILE, each run in
    the worktree. Exit 0 passes, 2 warns, anything else fails; its last output line is the detail."""
    if worktree is None:
        return []
    path = worktree / EXTRA_FILE
    if not path.is_file():
        return []
    try:
        items = json.loads(path.read_text(encoding="utf-8"))["checks"]
        if not isinstance(items, list):
            raise TypeError
    except (OSError, ValueError, KeyError, TypeError):
        return [check(EXTRA_FILE, FAIL, 'not readable as {"checks": [{"name": ..., "command": [...]}]}')]
    out = []
    for i, item in enumerate(items):
        cmd = item.get("command") if isinstance(item, dict) else None
        if not (isinstance(cmd, list) and cmd and all(isinstance(c, str) for c in cmd)):
            out.append(check(f"extra-{i + 1}", FAIL, f"{EXTRA_FILE}: check {i + 1} has no command list"))
            continue
        name = f"extra-{item['name']}" if isinstance(item.get("name"), str) and item["name"] else f"extra-{i + 1}"
        try:
            r = subprocess.run(cmd, cwd=worktree, capture_output=True, text=True, timeout=EXTRA_TIMEOUT, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            out.append(check(name, FAIL, f"did not finish in {EXTRA_TIMEOUT} s"))
            continue
        except OSError as e:
            out.append(check(name, FAIL, f"could not run: {e.strerror or e}"))
            continue
        lines = (r.stdout.strip() or r.stderr.strip()).splitlines()
        detail = lines[-1] if lines else f"exit {r.returncode}"
        out.append(check(name, PASS if r.returncode == 0 else WARN if r.returncode == 2 else FAIL, detail))
    return out


def run_checks(worktree: Path | None, quick: bool = False) -> list[dict]:
    """quick leaves out the herdr check (it starts a process) and the repo's extra checks (they run its commands):
    it is the hint `arm` prints, which must not do either unasked."""
    return [
        check_hook(),
        check_boot_id(),
        check_watchdog_device(),
        *check_systemd_watchdog(),
        check_network(),
        *([] if quick else [check_herdr()]),
        check_space(),
        *check_crash_loop(),
        *([] if quick else extra_checks(worktree)),
    ]


def failed(checks: list[dict]) -> list[dict]:
    return [c for c in checks if c["status"] == FAIL]


def resolve_worktree(repo: str | None, folder: str | None) -> Path | None:
    """The worktree whose extra checks apply: the one named, else the one the working directory is in, else none."""
    if (repo is None) != (folder is None):
        raise boot.BootError("give --repo and --folder together, or neither (the worktree you are in).")
    if repo:
        if not (boot.SAFE.match(repo) and boot.SAFE.match(folder)):
            raise boot.BootError(f"{repo}/{folder} is not a repo and worktree folder name.")
        path = boot.dev_root() / repo / folder
        if not path.is_dir():
            raise boot.BootError(f"no worktree {path}.")
        return path
    try:
        repo, folder = boot.current_worktree()
    except boot.BootError:
        return None
    return boot.dev_root() / repo / folder


def render(checks: list[dict]) -> str:
    mark = {PASS: "pass", WARN: "WARN", FAIL: "FAIL", SKIP: "n/a"}
    lines = [f"{mark[c['status']]:4}  {c['name']}: {c['detail']}" for c in checks]
    bad, warn = len(failed(checks)), sum(c["status"] == WARN for c in checks)
    na = sum(c["status"] == SKIP for c in checks)
    tail = f" ({na} not applicable here)" if na else ""
    lines.append((f"{len(checks)} checks: {bad} failed, {warn} warned." if bad or warn else f"{len(checks)} checks: all pass.") + tail)
    return "\n".join(lines)


def cmd_preflight(args) -> int:
    checks = run_checks(resolve_worktree(args.repo, args.folder))
    if args.json:
        print(json.dumps({"ok": not failed(checks), "checks": checks}))
    else:
        print(render(checks))
    return 1 if failed(checks) else 0
