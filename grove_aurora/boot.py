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
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from grove_aurora import hook, track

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


def record_file() -> Path:
    return home() / "boots.json"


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


# --- the boot record -----------------------------------------------------------------------

def load_record() -> dict:
    return track.load(_read_json, record_file())


def save_record(rec: dict) -> None:
    rec["boots"] = rec["boots"][-track.MAX_BOOTS:]
    _write_json(record_file(), rec)


def notify(title: str, body: str) -> None:
    """grove notify to the owner's phone; it never blocks and a failure is only logged."""
    try:
        subprocess.Popen([grove_cmd(), "notify", title, body], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        log(f"could not send a notification: {e}")


def track_boot() -> dict:
    """Record this boot, once (the hook may run more than once a boot). Returns what it found:
    {"hung": bool, "loop": dict|None, "new_loop": bool}."""
    bid = boot_id()
    rec = load_record()
    found = {"hung": False, "loop": rec["crash_loop"], "new_loop": False}
    if any(b.get("boot_id") == bid for b in rec["boots"]):
        entry = next(b for b in rec["boots"] if b.get("boot_id") == bid)
        found["hung"] = bool(entry.get("hung_before"))
        return found
    armed = load_armed()
    now = time.time()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    missed = track.missed_test_boots(armed, bid)
    hung = missed > 0
    if hung:
        # Boots that never reached the hook have no entry of their own: leave a stand-in for each, so they count towards a loop.
        for _ in range(missed):
            rec["boots"].append({"boot_id": "", "time": stamp, "ts": now, "kernel": "", "armed": True, "ok": False, "hung": True})
        log(f"hung boot: {armed['repo']}/{armed['folder']} was armed, but its test boot never reached the hook ({missed} boot(s) did not); the machine came back another way.")
    rec["boots"].append({"boot_id": bid, "time": stamp, "ts": now, "kernel": track.kernel(),
                         "armed": bool(armed and armed["boot_id"] != bid), "ok": False, "hung_before": hung})
    found["hung"] = hung
    if rec["crash_loop"] is None:
        loop = track.find_loop(rec)
        if loop:
            rec["crash_loop"] = found["loop"] = loop
            found["new_loop"] = True
    save_record(rec)
    if found["new_loop"]:
        log(f"crash loop: {loop['boots']} boots within {loop['minutes']} minutes with no good mark; `grove boot arm` refuses until `grove boot clear`.")
        notify("Boot crash loop", f"{loop['boots']} boots within {loop['minutes']} minutes and none came up. grove boot arm is refused until grove boot clear.")
    return found


def mark_ok() -> bool:
    """Mark this boot as having come up. False when the boot ID cannot be told."""
    bid = boot_id()
    rec = load_record()
    entry = next((b for b in rec["boots"] if b.get("boot_id") == bid), None)
    if entry is None:
        entry = {"boot_id": bid, "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "ts": time.time(),
                 "kernel": track.kernel(), "armed": False, "ok": False}
        rec["boots"].append(entry)
    entry["ok"] = True
    entry["ok_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    entry["ok_ts"] = time.time()
    save_record(rec)
    return True


HUNG_NOTE = (
    "NOTE: the test boot you armed never came up. It hung or crashed before the login hook ran, and the "
    "machine came back another way (a dead-man or a person). Do not assume your test boot ran: check what "
    "this boot is (uname -r, the boot log) before you continue."
)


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


def own_session() -> str:
    """The agent session of the herdr pane this runs in (the conversation being armed), or ''. Best effort."""
    pane = os.environ.get("HERDR_PANE_ID")
    snap = herdr_snapshot() if pane else None
    for p in (snap or {}).get("panes", []):
        if p.get("pane_id") == pane:
            return str((p.get("agent_session") or {}).get("value") or "")
    return ""


def pane_target(pane_id: str) -> dict:
    """What `arm --pane` records: the agent conversation in a herdr pane, wherever it works (a launcher or a
    desk is in no worktree). herdr brings the conversation back itself; it is found again by its session, so
    another agent that has the pane by then never gets the prompt."""
    pane_id = pane_id or os.environ.get("HERDR_PANE_ID", "")
    if not pane_id:
        raise BootError("--pane: not inside a herdr pane; name one (--pane <id>).")
    snap = herdr_snapshot()
    if snap is None:
        raise BootError("--pane: herdr does not answer.")
    pane = next((p for p in snap.get("panes", []) if p.get("pane_id") == pane_id), None)
    if pane is None:
        raise BootError(f"--pane: herdr has no pane {pane_id}.")
    session = str((pane.get("agent_session") or {}).get("value") or "")
    if not pane.get("agent") or not session:
        raise BootError(f"--pane: herdr knows no agent session in {pane_id}, so it could not be found again after a reboot.")
    label = next((w.get("label") for w in snap.get("workspaces", []) if w.get("workspace_id") == pane.get("workspace_id")), None)
    return {"target": "session", "repo": "herdr", "folder": str(label or pane_id), "agent": pane["agent"],
            "session": session, "pane": pane_id, "cwd": str(pane.get("foreground_cwd") or pane.get("cwd") or "")}


def named(state: dict) -> str:
    """The armed target in words."""
    if state.get("target") == "session":
        return f"the {state.get('agent') or 'agent'} session in \"{state['folder']}\""
    return f"{state['repo']}/{state['folder']}"


def cmd_arm(args) -> int:
    loop = load_record()["crash_loop"]
    if loop:
        raise BootError(f"a crash loop is recorded ({loop['boots']} boots within {loop['minutes']} minutes, none came up, "
                        f"detected {loop['detected_at']}): not arming. See `grove boot history`; a person clears it with `grove boot clear`.")
    if (args.repo is None) != (args.folder is None):
        raise BootError("give --repo and --folder together, or neither (the worktree you are in).")
    if getattr(args, "pane", None) is not None:
        if args.repo or args.agent:
            raise BootError("give --pane, or a worktree (--repo, --folder, --agent), not both.")
        target = pane_target(args.pane)
        path = Path(target["cwd"] or Path.home())
    else:
        repo, folder = (args.repo, args.folder) if args.repo else current_worktree()
        if not (SAFE.match(repo) and SAFE.match(folder)):
            raise BootError(f"{repo}/{folder} is not a repo and worktree folder name.")
        path = dev_root() / repo / folder
        if not path.is_dir():
            raise BootError(f"no worktree {path}.")
        target = {"repo": repo, "folder": folder, "agent": args.agent or recorded_agent(path), "session": own_session()}
    if getattr(args, "agent_args", None) is not None:
        from grove_aurora import agentargs  # imports this module

        target = agentargs.arm_target(target, agentargs.parse(args.agent_args), args.agent)
    prompt = read_prompt(args)
    from grove_aurora import preflight  # imports this module: loaded here, not at the top

    checks = preflight.run_checks(path, quick=not args.preflight)
    bad = preflight.failed(checks)
    if bad and args.preflight:
        print(preflight.render(checks), file=sys.stderr)
        raise BootError(f"preflight failed ({len(bad)}): not armed. Fix it, or arm without --preflight.")
    if bad:
        print(f"Preflight would fail ({', '.join(c['name'] for c in bad)}): see `grove boot preflight`.", file=sys.stderr)
    before = load_armed()
    state = {
        **target,
        "branch": _git(path, "symbolic-ref", "--short", "-q", "HEAD"),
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
    if before and named(before) != named(state):
        print(f"This replaces what was armed: {named(before)} gets nothing (one resume can be armed at a time).", file=sys.stderr)
    if state.get("target") == "session":
        print(f"Armed {named(state)}: after the next reboot, once herdr has resumed it, it gets the prompt, once.")
    else:
        print(f"Armed {named(state)}: after the next reboot it is restored and its {state['agent'] or 'agent'} gets the prompt, once.")
    h = hook.status()
    if not h["installed"]:
        print("Nothing will run after the reboot yet: the hook is not installed (grove boot install).", file=sys.stderr)
    return 0


def cmd_preflight(args) -> int:
    from grove_aurora import preflight

    return preflight.cmd_preflight(args)


# --- status / disarm -----------------------------------------------------------------------

def status_data() -> dict:
    from grove_aurora import deadman

    armed = load_armed()
    try:
        now = boot_id()
    except BootError:
        now = ""
    rec = load_record()
    here = next((b for b in rec["boots"] if b.get("boot_id") == now), None)
    out: dict = {"armed": bool(armed), "boot_id": now, "hook": hook.status(), "last": _read_json(fired_file()),
                 "hung_boot": bool(here and here.get("hung_before")), "crash_loop": rec["crash_loop"],
                 "deadman": deadman.status_summary()}
    if armed:
        out.update({k: armed.get(k, "") for k in ("repo", "folder", "branch", "agent", "armed_at", "target", "session")})
        out["prompt"] = armed["prompt"]
        out["agent_args"] = armed.get("agent_args") or []
        out["rebooted"] = armed["boot_id"] != now
    return out


def cmd_status(args) -> int:
    d = status_data()
    if args.json:
        print(json.dumps(d))
        return 0
    if d["armed"]:
        where = named(d) if d["target"] == "session" else f"{named(d)} ({d['branch'] or 'detached'})"
        print(f"armed: {where}, agent {d['agent'] or 'as grove picks'}, since {d['armed_at']}")
        print("  " + ("the machine has rebooted since: `grove boot run` fires" if d["rebooted"] else "no reboot since: nothing fires yet"))
        first = d["prompt"].splitlines()[0]
        print(f"  prompt: {first[:100]}{'...' if len(first) > 100 or d['prompt'] != first else ''}")
        if d["agent_args"]:
            print(f"  agent arguments: {shlex.join(map(str, d['agent_args']))}")
    else:
        print("not armed")
    last = d["last"]
    if last:
        print(f"last run: {last.get('result', '?')} for {last.get('repo')}/{last.get('folder')} at {last.get('finished_at') or last.get('fired_at')}"
              + (f": {last['detail']}" if last.get("detail") else ""))
    if d["hung_boot"]:
        print("hung boot: the armed test boot never came up; the machine came back another way")
    if d["crash_loop"]:
        c = d["crash_loop"]
        print(f"crash loop: {c['boots']} boots within {c['minutes']} minutes, none came up (since {c['detected_at']}); arm is refused until `grove boot clear`")
    dm = d.get("deadman") or {}
    if dm.get("armed"):
        print(f"deadman: armed for {dm['minutes']}m (deadline {dm['deadline_at']})")
    h = d["hook"]
    print("hook: " + (f"{h['method']} ({h['path']})" if h["installed"] else "not installed (grove boot install)"))
    return 0


def cmd_history(args) -> int:
    rec = load_record()
    if args.json:
        print(json.dumps({"boots": rec["boots"], "crash_loop": rec["crash_loop"]}))
        return 0
    if not rec["boots"]:
        print("no boots recorded yet")
    for b in rec["boots"]:
        if b.get("hung"):
            print(f"{b.get('time')}  (a boot that never reached the hook: hung or crashed)")
            continue
        flags = ["armed" if b.get("armed") else "", "ok" if b.get("ok") else "no good mark"]
        print(f"{b.get('time')}  {b.get('boot_id')}  kernel {b.get('kernel') or '?'}  " + ", ".join(f for f in flags if f))
    if rec["crash_loop"]:
        print("crash loop recorded: `grove boot clear` once a person has looked")
    return 0


def cmd_ok(args) -> int:
    mark_ok()
    print("Marked this boot as up.")
    return 0


def cmd_clear(args) -> int:
    rec = load_record()
    if not rec["crash_loop"]:
        print("No crash loop recorded.")
        return 0
    rec["crash_loop"] = None
    rec["cleared_ts"] = time.time()  # boots before now no longer count towards a new one
    save_record(rec)
    print("Cleared: `grove boot arm` works again.")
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


HERDR_UNIT = "grove-herdr-server"


def start_herdr() -> None:
    """herdr's headless server, detached so it outlives this run (grove open then restores the workspace in it).
    Under systemd it is started as a transient user unit of its own, so the server and every agent in it live
    outside grove-aurora-boot.service's cgroup: stopping, restarting or reinstalling that unit cannot take them
    with it. Without systemd-run (or when it refuses) it is a detached child, as before."""
    home().mkdir(parents=True, exist_ok=True)
    log_path = home() / "herdr-server.log"
    exe = shutil.which("systemd-run")
    if exe:
        try:
            r = subprocess.run([exe, "--user", "--quiet", "--collect", f"--unit={HERDR_UNIT}", "--description=herdr server (started by grove boot)",
                                f"--setenv=PATH={os.environ.get('PATH', '')}", f"--property=StandardOutput=append:{log_path}",
                                f"--property=StandardError=append:{log_path}", "--", "herdr", "server"],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            if r.returncode == 0:
                log(f"herdr server started as {HERDR_UNIT}.service, outside the boot unit's cgroup")
                return
            log(f"systemd-run could not start herdr ({(r.stderr.strip().splitlines() or [r.returncode])[-1]}): starting it as a child instead")
        except (OSError, subprocess.TimeoutExpired) as e:
            log(f"systemd-run could not start herdr ({e}): starting it as a child instead")
    with open(log_path, "ab") as out:
        subprocess.Popen(["herdr", "server"], stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)


# --- herdr restoring its panes -------------------------------------------------------------

SETTLE = 3  # polls in a row with nothing changed: herdr has finished restoring
SETTLE_ABSENT = 5  # ... when the worktree's workspace is not there at all (a late one must not be started twice)
RESTORE_WAIT = 180  # at most this long, in all, for herdr to finish restoring
SESSION_WAIT = 420  # ... and for a conversation armed with --pane to be back


def herdr_snapshot() -> dict | None:
    """herdr's live snapshot (read-only), or None when it cannot be read."""
    try:
        r = subprocess.run(["herdr", "api", "snapshot"], capture_output=True, text=True, timeout=20)
        snap = json.loads(r.stdout)["result"]["snapshot"] if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return None
    return snap if isinstance(snap, dict) else None


def target_agents(snap: dict, state: dict) -> tuple[bool, list[dict]]:
    """(the worktree's herdr workspace exists, its panes that run an agent). Armed with --pane: the panes that
    hold that very conversation, and nothing else."""
    if state.get("target") == "session":
        mine = [p for p in snap.get("panes", []) if p.get("agent") and (p.get("agent_session") or {}).get("value") == state["session"]]
        return bool(mine), mine
    label = f"{state['folder']} ({state['repo']})"
    ids = {w.get("workspace_id") for w in snap.get("workspaces", []) if w.get("label") == label}
    return bool(ids), [p for p in snap.get("panes", []) if p.get("workspace_id") in ids and p.get("agent")]


def wait_restored(state: dict, deadline: float) -> None:
    """herdr answers before it has restored its panes: grove open then fails on a pane that is not there yet,
    or starts a second agent next to the one about to appear. Wait until the worktree's workspace has an agent
    whose state is known, or herdr's snapshot has stopped changing (nothing more is coming). A listed agent counts only once its pane's
    screen reads, the same twice in a row (GH-21). Reading the
    snapshot sends nothing. A herdr that cannot give one is not waited for (as before)."""
    whole = state.get("target") == "session"  # only herdr brings it back: nothing to fall back to, so a quiet snapshot does not end the wait
    stop = min(deadline, time.monotonic() + (SESSION_WAIT if whole else RESTORE_WAIT))
    last, same, last_text = None, 0, None
    while True:
        snap = herdr_snapshot()
        if snap is None:
            log("herdr's snapshot cannot be read: not waiting for its restore")
            return
        exists, agents = target_agents(snap, state)
        if any(p.get("agent_status") not in (None, "unknown") for p in agents):
            # The snapshot lists the agent before its pane can be read or typed into (GH-21): done only when
            # the pane's screen reads, and reads the same twice in a row.
            pane = pick_pane(snap, state)
            text = pane_text(pane["pane_id"]) if pane else None
            if text is not None and text == last_text:
                log("herdr has restored the worktree's agent")
                return
            last_text = text
            if time.monotonic() >= stop:
                log("the worktree's agent is listed but its screen was not readable and steady in time: going on")
                return
            time.sleep(POLL)
            continue
        view = json.dumps([snap.get("workspaces"), snap.get("panes")], sort_keys=True, default=str)
        same = same + 1 if view == last else 0
        last = view
        if not whole and snap.get("workspaces") and same >= (SETTLE if exists else SETTLE_ABSENT):
            log("herdr's restore has settled" + ("" if exists else ": the worktree has no workspace to restore"))
            return
        if time.monotonic() >= stop:
            log("herdr's restore did not settle in time: going on")
            return
        time.sleep(POLL)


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
    rec.pop("agent_args", None)  # used once, forgotten with the arm
    _write_json(fired_file(), rec)
    log(f"{result}: {state['repo']}/{state['folder']}" + (f": {detail}" if detail else ""))


# grove open's refusals that say, or by their place in its code mean, that nothing was typed: a busy
# agent, a workspace whose agent is not seen yet, herdr not answering. Only these are worth another try;
# anything else (an unknown repo or folder, a bad agent) will not change, and an exit that is not one
# of these may come after the prompt went in, where a second try would type it twice.
NOT_SENT = re.compile(r"nothing was sent|could not say what runs|No agent in ", re.I)


# Errors that come from grove open or herdr and leave open whether the prompt was typed ("pane ... not found"
# comes from sending text OR from pressing Enter after it; a start that "timed out" may still have started the
# agent with the prompt). Never retried blindly: the agent's own screen is read first (settle_unclear).
UNCLEAR = re.compile(r"HerdrError|herdr:|timed out|would not open|not found|encoded safely", re.I)
UNCLEAR_TRIES = 3
SETTLE_WAIT = 90  # seconds to look for the agent after an unclear error


def prompt_file() -> Path:
    return home() / "boot-prompt.txt"


def write_prompt(prompt: str) -> Path:
    """The full prompt, exactly, in a private file the agent is told to read."""
    path = prompt_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(prompt)
    os.chmod(path, 0o600)
    return path


def typed_line(token: str, path: Path, prompt: str) -> str:
    """What is typed: one line, never a multi-line paste (grove open refuses one as an agent argument, and an
    agent may show one as a placeholder). The token is unique to this firing, so the screen shows whether
    this firing's line is there, never an earlier boot's. A short one-line prompt is typed in full after the
    token: an agent that asks before reading a file outside its worktree (tried with claude in its default
    permission mode) would stop at a pointer. Anything else points at the private file."""
    one = prompt.strip()
    if "\n" not in one and len(one) <= 500:
        return f"[{token}] {one}"
    return f"[{token}] The machine rebooted and this session was restored. Read {path} and carry out what it says: it is the message armed before the reboot."


def _squash(text: str) -> str:
    return " ".join(text.split())


PROMPT_MARK = "❯"  # the agent's input marker: what stands after the last one is the input box (claude's), the rest is scrollback
AGY_BOX = re.compile(r"^[ \t]*>(?=\s|$)", re.M)  # Antigravity's: a line that starts with ">", its box being the last one


def in_input_box(screen: str, marker: str, agent: str | None = None) -> bool | None:
    """Whether marker stands in the agent's input box; None when the box cannot be told apart."""
    if agent == "agy":
        starts = [m.end() for m in AGY_BOX.finditer(screen)]
        return marker in screen[starts[-1]:] if starts else None
    return marker in screen.rsplit(PROMPT_MARK, 1)[1] if PROMPT_MARK in screen else None


def pane_text(pane_id: str) -> str | None:
    """The pane's recent screen as text; None when it cannot be read."""
    try:
        r = subprocess.run(["herdr", "pane", "read", pane_id, "--source", "recent-unwrapped", "--lines", "800"],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def screen_read(pane_id: str, marker: str, agent: str | None = None) -> tuple[int, bool | None] | None:
    """(how many times marker is on the pane's recent screen and scrollback, whether it stands in the input
    box); None when the screen cannot be read. In the box only if it stands after the last prompt marker;
    None when the screen has no prompt marker (an agent whose box cannot be told apart)."""
    out = pane_text(pane_id)
    if out is None:
        return None
    return _squash(out).count(marker), in_input_box(out, marker, agent)


def screen_count(pane_id: str, marker: str) -> int | None:
    """How many times marker is on the pane's recent screen and scrollback; None when it cannot be read."""
    got = screen_read(pane_id, marker)
    return None if got is None else got[0]


def press_enter(pane_id: str) -> bool:
    try:
        return subprocess.run(["herdr", "pane", "send-keys", pane_id, "Enter"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


AGENT_RANK = ["blocked", "working", "done", "idle", "unknown"]  # grove's: most needs-you first


def pick_pane(snap: dict, state: dict) -> dict | None:
    """The agent pane that belongs to the armed conversation: the one with the session recorded at arm, else
    the way grove open chooses (of the armed kind, the one that least needs you)."""
    agents = target_agents(snap, state)[1]
    if state.get("agent"):
        agents = [p for p in agents if p.get("agent") == state["agent"]] or agents
    session = state.get("session")
    if session:
        mine = [p for p in agents if (p.get("agent_session") or {}).get("value") == session]
        if mine:
            return mine[0]
    agents.sort(key=lambda p: AGENT_RANK.index(p.get("agent_status")) if p.get("agent_status") in AGENT_RANK else len(AGENT_RANK))
    return agents[-1] if agents else None


def busy_now(state: dict) -> bool | None:
    """Whether the armed agent is working before grove open runs (a line typed then waits behind its turn);
    None when herdr cannot say."""
    snap = herdr_snapshot()
    if snap is None:
        return None
    pane = pick_pane(snap, state)
    return bool(pane and pane.get("agent_status") == "working")


def settle_unclear(state: dict, token: str, busy_before: bool | None, deadline: float) -> tuple[str, str]:
    """After an error that leaves open whether the line was typed and submitted: look at the armed agent.
    ("sent", what was seen) only when the token is on its screen and it is working, seen now, after the send:
    an agent that was already working on something else counts once it has been seen idle. Token on the screen
    of an idle agent (given a few polls, so a fast start is not missed): Enter once, then look again.
    ("not_sent", ...): only when nothing in this call hinted at the line: the agent was idle before the send, is
    idle without the token on two reads, and the token was never seen, no Enter pressed, no turn started.
    Everything else is
    ("unknown", why), which the caller fails on and never retries. Also used after a grove open that exited 0:
    Enter pressed again on each look while the line sits in an idle agent's input (GH-19)."""
    stop = min(deadline, time.monotonic() + SETTLE_WAIT)
    idle_seen, idle_polls, pressed, after, absent = False, 0, False, 0, 0
    seen = worked = False  # any hint in this call that the line was typed: the token on a screen, a turn started
    while True:
        snap = herdr_snapshot()
        if snap is None:
            return "unknown", "herdr's snapshot cannot be read"
        pane = pick_pane(snap, state)
        status = pane.get("agent_status") if pane else None
        if pane and status not in (None, "unknown"):
            # What the snapshot says is evidence however the screen reads: take it before any `continue` or return
            idle = status in ("idle", "done")
            idle_seen = idle_seen or idle
            worked = worked or (status in ("working", "blocked") and busy_before is False)
            got = screen_read(pane["pane_id"], token, pane.get("agent"))
            if got is None:  # a pane just restored may not read yet: look again until the settle time is over
                if time.monotonic() >= stop:
                    return "unknown", "the agent's screen cannot be read"
                time.sleep(POLL)
                continue
            n, in_box = got
            seen = seen or n > 0
            if n and status == "working" and (busy_before is False or idle_seen):
                return "sent", "the token is on the agent's screen and the agent is working"
            if n and status == "blocked" and busy_before is False:
                return "sent", "the token is on the agent's screen and the agent, idle before the send, is blocked: it took the line and asks something"
            if n and idle and in_box is False and busy_before is not None:
                return "sent", "the token is in the agent's scrollback, not its input box, and the agent is idle: the turn is already over"
            if n and idle:
                idle_polls += 1
                if pressed:
                    after += 1
                    if after >= 3:
                        return "unknown", "the token is in an idle agent's input and Enter did not submit it"
                if pressed or idle_polls >= 2:
                    # Enter on a line that is still in the input cannot type it twice, so it is pressed again on
                    # each look: a freshly restored agent may not take keys at once (GH-19).
                    if not press_enter(pane["pane_id"]):
                        return "unknown", "the token is in an idle agent's input and Enter could not be pressed"
                    pressed = True
            elif not n and idle:
                absent += 1
                if absent >= 2:
                    if busy_before is not False:
                        return "unknown", "the agent was busy (or not known to be idle) before the send, and the token never showed"
                    if seen or pressed or worked:
                        return "unknown", "the token or a turn was seen earlier, now the token is gone: it may have been typed"
                    return "not_sent", "the agent was idle before the send, is idle now, and the token was never on its screen"
            else:
                absent = 0
        if time.monotonic() >= stop:
            return "unknown", "the agent never showed the token with the agent working"
        time.sleep(POLL)


def deliver(state: dict, deadline: float) -> tuple[bool, str]:
    """grove open <repo> <folder> --prompt-file -: restores the worktree's workspace (starting its agent with
    the line as its first message) or types the line into the idle agent already there. grove open works from
    inside herdr only, which a login hook is not: HERDR_ENV=1 says herdr is up, as it now is. The line is a
    token and the prompt (a pointer to the private file for a long or multi-line one). Retried only while the line was certainly
    not sent: grove's own refusals that come before any typing, and an unclear error only once the agent
    shows it was not typed. An exit 0 is settled the same way, since Enter may have been lost. An unclear error that is not settled is a failure."""
    cmd = [grove_cmd(), "open", state["repo"], state["folder"], "--no-focus", "--prompt-file", "-"]
    if state.get("agent"):
        cmd += ["--agent", state["agent"]]
    env = {**os.environ, "HERDR_ENV": "1"}
    token = "resume-" + secrets.token_hex(3)
    text = typed_line(token, write_prompt(state["prompt"]), state["prompt"])
    busy_before = busy_now(state)
    why = "grove open did not run"
    unclear = 0
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return False, f"gave up: {why}"
        wait = int(min(left, 300))
        try:
            r = subprocess.run([*cmd, "--wait", str(wait)], input=text, capture_output=True, text=True, env=env, timeout=wait + 60)
        except subprocess.TimeoutExpired:
            verdict, seen = settle_unclear(state, token, busy_before, deadline)
            if verdict == "sent":
                return True, f"grove open did not finish, but {seen}"
            return False, "grove open did not finish; the prompt may have been sent, so it is not tried again"
        except OSError as e:
            return False, f"grove open could not run: {e}"
        if r.returncode == 0:
            # Exit 0 only says the line was typed: Enter may have been lost (an agent just restored does not take
            # keys at once), leaving it unsent in the input box. Same evidence as after an unclear error.
            said = (r.stdout.strip().splitlines() or ["done"])[-1]
            # grove open waits for an idle agent before it types, so whatever the agent was doing before does not count
            verdict, seen = settle_unclear(state, token, False, deadline)
            if verdict == "sent":
                return True, f'grove open reported "{said}", and {seen}'
            return False, f'grove open reported "{said}", but {seen if verdict != "not_sent" else "the token never showed on the agent"} (not tried again)'
        err = r.stderr.strip()
        why = (err.splitlines() or [f"exit {r.returncode}"])[-1]
        if NOT_SENT.search(err):
            time.sleep(min(POLL, max(0.0, deadline - time.monotonic())))
            continue
        if not UNCLEAR.search(err):
            return False, why
        verdict, seen = settle_unclear(state, token, busy_before, deadline)
        if verdict == "sent":
            return True, f'grove open said "{why}", but {seen}'
        unclear += 1
        if verdict != "not_sent" or unclear >= UNCLEAR_TRIES:
            return False, f"{why} ({seen}; not tried again)" if verdict != "not_sent" else why
        time.sleep(min(POLL, max(0.0, deadline - time.monotonic())))


def deliver_session(state: dict, deadline: float) -> tuple[bool, str]:
    """Armed with --pane: type the line into the resumed conversation itself, once it is idle. grove open knows
    worktrees only. The same evidence as in deliver, and typed again only when it certainly was not the first time."""
    token = "resume-" + secrets.token_hex(3)
    text = typed_line(token, write_prompt(state["prompt"]), state["prompt"])
    tries, why = 0, "it did not come back in herdr"
    while time.monotonic() < deadline:
        pane = pick_pane(herdr_snapshot() or {}, state)
        if pane is None or pane.get("agent_status") not in ("idle", "done"):
            why = f"its agent is {pane.get('agent_status') or 'unknown'}: nothing was sent" if pane else "it is not in herdr: nothing was sent"
            time.sleep(POLL)
            continue
        try:
            r = subprocess.run(["herdr", "agent", "prompt", pane["pane_id"], text], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
            said = "" if r.returncode == 0 else (r.stderr.strip().splitlines() or [f"exit {r.returncode}"])[-1]
        except (OSError, subprocess.TimeoutExpired) as e:
            said = str(e)
        verdict, seen = settle_unclear(state, token, False, deadline)
        if verdict == "sent":
            return True, seen
        tries += 1
        why = f"{said + ': ' if said else ''}{seen}"
        if verdict != "not_sent" or tries >= UNCLEAR_TRIES:
            return False, f"{why} (not tried again)"
        time.sleep(POLL)
    return False, f"gave up: {why}"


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


def _plan_hook(state: dict, found: dict, sent: bool) -> None:
    """Record the firing against its boot plan step, if it had one. Never raises: a resume that failed
    early must still leave the step resume-failed (and the owner told), not armed. If recording fails,
    resume-failed is tried once more, and the owner is told either way. (If even that cannot be written,
    `plan status` and `plan run` see from the boot ID that the arm is stale: plan.effective_results.)"""
    sid = state.get("plan_step")
    if not sid:
        return
    try:
        from grove_aurora import plan

        plan.on_resume(state, found, sent)
        return
    except Exception as e:
        log(f"could not record the plan step: {e}")
    repo, folder = state.get("repo", ""), state.get("folder", "")
    detail = "the resume's own bookkeeping failed"
    try:
        from grove_aurora import plan

        plan.set_state(repo, folder, sid, plan.RESUME_FAILED, detail)
    except Exception as e:
        log(f"could not record resume-failed either: {e}")
        detail += "; it could not be written, so `grove boot plan status` works the step out from the boot ID"
    notify("Boot plan stopped", f'{repo}/{folder}: boot "{sid}" resume-failed. {detail}.')


def _conclude(state: dict, found: dict, result: str, detail: str, sent: bool) -> None:
    """The one place a firing ends: its result file, then its plan step. Every way `run` can end after the
    arm was consumed comes through here, and neither half can stop the other, raise, or be cut short by a
    stop signal (a second SIGTERM must not leave the step armed). It never reboots and never prompts."""
    held = {}
    try:
        held = {n: signal.signal(n, signal.SIG_IGN) for n in (signal.SIGTERM, signal.SIGHUP)}
    except ValueError:  # not the main thread
        pass
    try:
        try:
            finish(state, result, detail)
        except Exception as e:
            log(f"could not write the result: {e}")
        _plan_hook(state, found, sent)
        if result == "failed" and not state.get("plan_step") and not found.get("loop"):  # a plan step, and a crash loop, tell the owner themselves
            notify("Boot resume failed", f"{state.get('repo', '')}/{state.get('folder', '')}: {detail or 'the resume failed'}. Nothing is armed; the agent may not have been given its prompt.")
    finally:
        for n, h in held.items():
            signal.signal(n, h)


def _run(args) -> int:
    try:
        found = track_boot()
    except BootError as e:
        log(f"not recorded: {e}")
        found = {"hung": False, "loop": None}
    except OSError as e:  # the record must never stop a resume
        log(f"could not write the boot record: {e}")
        found = {"hung": False, "loop": None}
    state = consume()
    if state is None:
        return 0
    sent, result, detail = False, "failed", "stopped before it finished"
    try:  # from here the arm is gone: whatever happens, _conclude records it
        if found["hung"]:
            state["prompt"] = HUNG_NOTE + "\n\n" + state["prompt"]
        if found["loop"]:
            state["prompt"] = (f"NOTE: a boot crash loop is recorded ({found['loop']['boots']} boots within {found['loop']['minutes']} minutes, none came up). "
                               "Another arm is refused until a person clears it.\n\n" + state["prompt"])
        state["fired_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        log(f"rebooted: resuming {state['repo']}/{state['folder']} (disarmed first)")
        deadline = time.monotonic() + args.timeout
        if not args.no_network_check:
            while not network_up():
                if time.monotonic() >= deadline:
                    _conclude(state, found, "failed", "the network did not come up", False)
                    return 1
                time.sleep(POLL)
        started = False
        while not herdr_up():
            if time.monotonic() >= deadline:
                _conclude(state, found, "failed", "herdr did not come up", False)
                return 1
            if not started:
                start_herdr()
                started = True
            time.sleep(POLL)
        wait_restored(state, deadline)
        note, not_applied = "", False
        if state.get("agent_args"):
            from grove_aurora import agentargs

            note, not_applied = agentargs.apply(state, deadline)
            log(note)
        sent, detail = (deliver_session if state.get("target") == "session" else deliver)(state, deadline)
        if note:
            detail = f"{detail}; {note}"
        if not_applied and sent:
            notify("Boot resume: agent arguments not applied", f"{named(state)}: it got its prompt, but {note}.")
        result = "delivered" if sent else "failed"
    except SystemExit as e:
        _conclude(state, found, "failed", f"stopped (signal {e.code - 128}) before it finished" if isinstance(e.code, int) and e.code > 128 else "stopped before it finished", sent)
        raise
    except BaseException as e:  # disarmed already: record why, never retry
        _conclude(state, found, "failed", f"{type(e).__name__}: {e}", sent)
        raise
    _conclude(state, found, result, detail, sent)
    if sent:
        try:
            mark_ok()  # the agent has its prompt: this boot came up
        except (BootError, OSError) as e:
            log(f"could not mark this boot: {e}")
        from grove_aurora import deadman

        try:
            deadman.cancel_on_resume()
        except (BootError, OSError) as e:
            log(f"could not cancel deadman on resume: {e}")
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
    a.add_argument("--pane", nargs="?", const="", metavar="<pane>", help="instead of a worktree: the agent conversation in this herdr pane (default: the pane you are in), wherever it works; herdr must resume it itself")
    a.add_argument("--agent-args", metavar="<args>", help="options to bring the conversation back with (--agent-args=\"--model x\"): run restarts it with them; ones that may turn permission prompts off need `allow-args` first")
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
    h = sub.add_parser("history", help="the boot record: each boot the hook saw, and whether it came up")
    h.add_argument("--json", action="store_true")
    h.set_defaults(fn=cmd_history)
    o = sub.add_parser("ok", help="mark this boot as having come up")
    o.set_defaults(fn=cmd_ok)
    c = sub.add_parser("clear", help="clear a recorded crash loop, so arm works again (a person's call)")
    c.set_defaults(fn=cmd_clear)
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
    from grove_aurora import agentargs, deadman, plan, unlock

    al = sub.add_parser("allow-args", help="let --agent-args turn an agent's permission prompts off, on this machine (a person's call)")
    al.add_argument("agent", nargs="?", metavar="<agent>", help=f"{', '.join(agentargs.AGENTS)}; without it, what is allowed")
    al.add_argument("--off", action="store_true", help="take the allowance back")
    al.set_defaults(fn=agentargs.cmd_allow)

    pl = sub.add_parser("plan", help="multi-boot plan runner: run, status, record, reset")
    plan.add_subcommands(pl)
    ul = sub.add_parser("unlock", help="opt-in: open the encrypted root at boot by itself: status, on, off")
    unlock.add_subcommands(ul)
    dm = sub.add_parser("deadman", help="connectivity dead-man's switch: arm, status, cancel, verify, check, watch")
    deadman.add_subcommands(dm)
    return p


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    try:
        return args.fn(args)
    except (BootError, hook.HookError) as e:
        print(f"grove boot: {e}", file=sys.stderr)
        return 1


