"""grove boot: arm a one-shot resume, so an agent comes back after a reboot.

Unprivileged and fail-closed: it never uses sudo, never reboots, never touches
/boot, the bootloader or system units. `run` consumes the armed state before it
does anything else, so a failure can never leave a reboot loop behind, and it
does nothing at all unless armed and the boot ID has changed since `arm`."""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from grove_aurora import hook

DEFAULT_PROMPT = (
    "The machine rebooted and this session was restored. Check what state the system is in now, "
    "then continue the work you were doing before the reboot."
)
# How long `run` keeps trying, in all, to get herdr up and the prompt delivered.
DEFAULT_TIMEOUT = 600
POLL = 3.0


class BootError(Exception):
    """Something `grove boot` refuses, said plainly."""


# --- where things are (all overridable, so tests never touch the real ones) ---------------

def home() -> Path:
    """The plugin's state folder: ~/.grove/aurora, or GROVE_AURORA_HOME."""
    return Path(os.environ.get("GROVE_AURORA_HOME") or Path.home() / ".grove" / "aurora")


def armed_file() -> Path:
    return home() / "boot.json"


def fired_file() -> Path:
    return home() / "boot.fired.json"


def log_file() -> Path:
    return home() / "boot.log"


def grove_cmd() -> str:
    return os.environ.get("GROVE_AURORA_GROVE") or "grove"


def dev_root() -> Path:
    dev = os.environ.get("GROVE_DEV")
    if not dev:
        raise BootError("GROVE_DEV is not set: run this as `grove boot ...`, which tells the plugin where the dev folder is.")
    return Path(dev)


def boot_id() -> str:
    """This boot's identity: the kernel's boot_id on Linux, kern.boottime on macOS.
    GROVE_AURORA_BOOT_ID stands in for it (tests). Raises when it cannot be told:
    a boot that cannot be told apart from the last must never fire."""
    fake = os.environ.get("GROVE_AURORA_BOOT_ID")
    if fake:
        return fake
    try:
        text = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        if text:
            return text
    except OSError:
        pass
    if sys.platform == "darwin":
        try:
            r = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=5)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    raise BootError("cannot tell this boot's ID on this system, so a reboot could not be told from a re-run.")


# --- state ---------------------------------------------------------------------------------

def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def load_armed() -> dict | None:
    """The armed state, or None when not armed or the file is not one this plugin wrote."""
    s = _read_json(armed_file())
    need = ("repo", "folder", "prompt", "boot_id")
    if not s or not all(isinstance(s.get(k), str) and s.get(k) for k in need):
        return None
    return s


def disarm() -> bool:
    """Remove the armed state; whether there was one."""
    try:
        armed_file().unlink()
        return True
    except FileNotFoundError:
        return False


def log(message: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}"
    print(line, file=sys.stderr)
    try:
        home().mkdir(parents=True, exist_ok=True)
        with open(log_file(), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# --- arm -----------------------------------------------------------------------------------

def _git(path: Path, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def current_worktree() -> tuple[str, str]:
    """(repo, folder) of the worktree the working directory is in, under GROVE_DEV."""
    dev = Path(os.path.realpath(dev_root()))
    try:
        parts = Path(os.path.realpath(os.getcwd())).relative_to(dev).parts
    except ValueError:
        parts = ()
    if len(parts) < 2 or parts[1] == "main":
        raise BootError(f"not inside a worktree under {dev} (main is the base clone): give --repo and --folder.")
    return parts[0], parts[1]


def recorded_agent(path: Path) -> str:
    """The agent kind grove last started in the worktree (grove-agent in its own git folder), or ''."""
    gitdir = _git(path, "rev-parse", "--absolute-git-dir")
    try:
        return (Path(gitdir) / "grove-agent").read_text(encoding="utf-8").strip() if gitdir else ""
    except OSError:
        return ""


SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def read_prompt(args) -> str:
    if args.prompt is not None and args.prompt_file is not None:
        raise BootError("give --prompt or --prompt-file, not both.")
    text = args.prompt
    if args.prompt_file is not None:
        try:
            text = sys.stdin.read() if args.prompt_file == "-" else Path(args.prompt_file).read_text(encoding="utf-8")
        except OSError as e:
            raise BootError(f"--prompt-file {args.prompt_file}: {e.strerror or e}") from None
    if text is None:
        return DEFAULT_PROMPT
    if not text.strip():
        raise BootError("the prompt is empty.")
    return text.strip()


def cmd_arm(args) -> int:
    if (args.repo is None) != (args.folder is None):
        raise BootError("give --repo and --folder together, or neither (the worktree you are in).")
    repo, folder = (args.repo, args.folder) if args.repo else current_worktree()
    if not (SAFE.match(repo) and SAFE.match(folder)):
        raise BootError(f"{repo}/{folder} is not a repo and worktree folder name.")
    path = dev_root() / repo / folder
    if not path.is_dir():
        raise BootError(f"no worktree {path}.")
    prompt = read_prompt(args)
    from grove_aurora import preflight  # imports this module: loaded here, not at the top

    checks = preflight.run_checks(path, quick=not args.preflight)
    bad = preflight.failed(checks)
    if bad and args.preflight:
        print(preflight.render(checks), file=sys.stderr)
        raise BootError(f"preflight failed ({len(bad)}): not armed. Fix it, or arm without --preflight.")
    if bad:
        print(f"Preflight would fail ({', '.join(c['name'] for c in bad)}): see `grove boot preflight`.", file=sys.stderr)
    agent = args.agent or recorded_agent(path)
    state = {
        "repo": repo,
        "folder": folder,
        "branch": _git(path, "symbolic-ref", "--short", "-q", "HEAD"),
        "agent": agent,
        "prompt": prompt,
        "boot_id": boot_id(),
        "armed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    _write_json(armed_file(), state)
    # A stale record of the last firing would read as this arming's: drop it.
    try:
        fired_file().unlink()
    except FileNotFoundError:
        pass
    print(f"Armed {repo}/{folder}: after the next reboot it is restored and its {agent or 'agent'} gets the prompt, once.")
    h = hook.status()
    if not h["installed"]:
        print("Nothing will run after the reboot yet: the hook is not installed (grove boot install).", file=sys.stderr)
    return 0


def cmd_preflight(args) -> int:
    from grove_aurora import preflight

    return preflight.cmd_preflight(args)


# --- status / disarm -----------------------------------------------------------------------

def status_data() -> dict:
    armed = load_armed()
    try:
        now = boot_id()
    except BootError:
        now = ""
    out: dict = {"armed": bool(armed), "boot_id": now, "hook": hook.status(), "last": _read_json(fired_file())}
    if armed:
        out.update({k: armed.get(k, "") for k in ("repo", "folder", "branch", "agent", "armed_at")})
        out["prompt"] = armed["prompt"]
        out["rebooted"] = armed["boot_id"] != now
    return out


def cmd_status(args) -> int:
    d = status_data()
    if args.json:
        print(json.dumps(d))
        return 0
    if d["armed"]:
        print(f"armed: {d['repo']}/{d['folder']} ({d['branch'] or 'detached'}), agent {d['agent'] or 'as grove picks'}, since {d['armed_at']}")
        print("  " + ("the machine has rebooted since: `grove boot run` fires" if d["rebooted"] else "no reboot since: nothing fires yet"))
        first = d["prompt"].splitlines()[0]
        print(f"  prompt: {first[:100]}{'...' if len(first) > 100 or d['prompt'] != first else ''}")
    else:
        print("not armed")
    last = d["last"]
    if last:
        print(f"last run: {last.get('result', '?')} for {last.get('repo')}/{last.get('folder')} at {last.get('finished_at') or last.get('fired_at')}"
              + (f": {last['detail']}" if last.get("detail") else ""))
    h = d["hook"]
    print("hook: " + (f"{h['method']} ({h['path']})" if h["installed"] else "not installed (grove boot install)"))
    return 0


def cmd_disarm(args) -> int:
    print("Disarmed." if disarm() else "Not armed.")
    return 0


# --- run -----------------------------------------------------------------------------------

def network_up() -> bool:
    """A route off this machine exists. A UDP connect sends nothing: it only asks the routing table."""
    for family, addr in ((socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1")):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as s:
                s.connect((addr, 9))
            return True
        except OSError:
            continue
    return False


def herdr_up() -> bool:
    try:
        r = subprocess.run(["herdr", "status", "server"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and re.search(r"status:\s*running", r.stdout) is not None


def start_herdr() -> None:
    """herdr's headless server, detached so it outlives this run (grove open then restores the workspace in it)."""
    home().mkdir(parents=True, exist_ok=True)
    with open(home() / "herdr-server.log", "ab") as out:
        subprocess.Popen(["herdr", "server"], stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)


def consume() -> dict | None:
    """Take the armed state, if it is armed and this is a new boot: it is gone from boot.json
    before anything else happens (an atomic rename, so two hooks racing fire once). None when
    there is nothing to do."""
    state = load_armed()
    if not state:
        log("not armed: nothing to do.")
        return None
    if state["boot_id"] == boot_id():
        log("armed, but this is the boot it was armed in: nothing to do (no reboot yet).")
        return None
    try:
        os.replace(armed_file(), fired_file())
    except OSError:
        log("another run took the armed state: nothing to do.")
        return None
    return state


def finish(state: dict, result: str, detail: str = "") -> None:
    rec = {**state, "result": result, "detail": detail, "fired_at": state.get("fired_at"), "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    rec.pop("prompt", None)
    _write_json(fired_file(), rec)
    log(f"{result}: {state['repo']}/{state['folder']}" + (f": {detail}" if detail else ""))


# grove open's refusals that say, or by their place in its code mean, that nothing was typed: a busy
# agent, a workspace whose agent is not seen yet, herdr not answering. Only these are worth another try;
# anything else (an unknown repo or folder, a bad agent) will not change, and an exit that is not one
# of these may come after the prompt went in, where a second try would type it twice.
NOT_SENT = re.compile(r"nothing was sent|could not say what runs|No agent in ", re.I)


def deliver(state: dict, deadline: float) -> tuple[bool, str]:
    """grove open <repo> <folder> --prompt-file -: restores the worktree's workspace (starting its agent with
    the prompt as its first message) or types the prompt into the idle agent already there. grove open
    works from inside herdr only, which a login hook is not: HERDR_ENV=1 says herdr is up, as it now is.
    Retried only while the prompt was certainly not sent."""
    cmd = [grove_cmd(), "open", state["repo"], state["folder"], "--no-focus", "--prompt-file", "-"]
    if state.get("agent"):
        cmd += ["--agent", state["agent"]]
    env = {**os.environ, "HERDR_ENV": "1"}
    why = "grove open did not run"
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return False, f"gave up: {why}"
        wait = int(min(left, 300))
        try:
            r = subprocess.run([*cmd, "--wait", str(wait)], input=state["prompt"], capture_output=True, text=True, env=env, timeout=wait + 60)
        except subprocess.TimeoutExpired:
            return False, "grove open did not finish; the prompt may have been sent, so it is not tried again"
        except OSError as e:
            return False, f"grove open could not run: {e}"
        if r.returncode == 0:
            return True, (r.stdout.strip().splitlines() or [""])[-1]
        err = r.stderr.strip()
        why = (err.splitlines() or [f"exit {r.returncode}"])[-1]
        if not NOT_SENT.search(err):
            return False, why
        time.sleep(min(POLL, max(0.0, deadline - time.monotonic())))


def _terminated(signum, frame):
    raise SystemExit(128 + signum)


def cmd_run(args) -> int:
    # A stop (systemd's TimeoutStartSec, a logout) must still leave a result in boot.fired.json.
    previous = {n: signal.signal(n, _terminated) for n in (signal.SIGTERM, signal.SIGHUP)}
    try:
        return _run(args)
    finally:
        for n, h in previous.items():
            signal.signal(n, h)


def _run(args) -> int:
    state = consume()
    if state is None:
        return 0
    state["fired_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    try:
        log(f"rebooted: resuming {state['repo']}/{state['folder']} (disarmed first)")
        deadline = time.monotonic() + args.timeout
        if not args.no_network_check:
            while not network_up():
                if time.monotonic() >= deadline:
                    finish(state, "failed", "the network did not come up")
                    return 1
                time.sleep(POLL)
        started = False
        while not herdr_up():
            if time.monotonic() >= deadline:
                finish(state, "failed", "herdr did not come up")
                return 1
            if not started:
                start_herdr()
                started = True
            time.sleep(POLL)
        sent, detail = deliver(state, deadline)
    except SystemExit as e:
        finish(state, "failed", f"stopped (signal {e.code - 128}) before it finished" if isinstance(e.code, int) and e.code > 128 else "stopped before it finished")
        raise
    except BaseException as e:  # disarmed already: record why, never retry
        finish(state, "failed", f"{type(e).__name__}: {e}")
        raise
    finish(state, "delivered" if sent else "failed", detail)
    return 0 if sent else 1


# --- install / uninstall -------------------------------------------------------------------

def cmd_install(args) -> int:
    print(hook.install(args.method))
    return 0


def cmd_uninstall(args) -> int:
    print(hook.uninstall())
    return 0


# --- the command line ----------------------------------------------------------------------

def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="grove boot", description="Arm a one-shot resume, so an agent comes back after a reboot.")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("arm", help="record the worktree, its agent, a prompt and this boot's ID")
    a.add_argument("--prompt", metavar="<text>", help="what the agent is told when it is back (a default says to check the state and continue)")
    a.add_argument("--prompt-file", metavar="<path>", help="--prompt from a file (- for stdin)")
    a.add_argument("--repo", metavar="<repo>", help="the repo (with --folder); default: the worktree you are in")
    a.add_argument("--folder", metavar="<folder>", help="the worktree's folder (with --repo)")
    a.add_argument("--agent", metavar="<agent>", help="the agent kind; default: the one grove last started there")
    a.add_argument("--preflight", action="store_true", help="run the preflight checks first and refuse to arm on a fail")
    a.set_defaults(fn=cmd_arm)
    pf = sub.add_parser("preflight", help="read-only checks that what should bring the machine back is in place")
    pf.add_argument("--json", action="store_true")
    pf.add_argument("--repo", metavar="<repo>", help="the repo (with --folder) whose extra checks run; default: the worktree you are in")
    pf.add_argument("--folder", metavar="<folder>", help="the worktree's folder (with --repo)")
    pf.set_defaults(fn=cmd_preflight)
    s = sub.add_parser("status", help="what is armed, the last run, and whether the hook is installed")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_status)
    d = sub.add_parser("disarm", help="forget the armed resume")
    d.set_defaults(fn=cmd_disarm)
    r = sub.add_parser("run", help="the hook's entry point: does nothing unless armed and the machine has rebooted")
    r.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, metavar="<seconds>", help=f"give up after this long (default {DEFAULT_TIMEOUT})")
    r.add_argument("--no-network-check", action="store_true", help="do not wait for a network route first")
    r.set_defaults(fn=cmd_run)
    i = sub.add_parser("install", help="add the login hook (a systemd user unit, or a desktop autostart entry), user level only")
    i.add_argument("--method", choices=["auto", "systemd", "autostart"], default="auto")
    i.set_defaults(fn=cmd_install)
    u = sub.add_parser("uninstall", help="remove the login hook")
    u.set_defaults(fn=cmd_uninstall)
    return p


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    try:
        return args.fn(args)
    except (BootError, hook.HookError) as e:
        print(f"grove boot: {e}", file=sys.stderr)
        return 1


