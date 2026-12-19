"""grove boot deadman: a connectivity dead-man's switch for test boots.

Unprivileged and fail-closed: it never uses sudo, never reboots by its own choice, and never
keeps machine-specific commands in this repository. Before arming, the owner configures a
recovery command in `~/.grove/aurora/deadman.config.json` and verifies it on that machine.
On Linux, the default kernel stays on the known-good stable kernel (test kernels are one-shot
booted), so a plain reboot configured by the owner returns to the stable kernel.

The switch fires once the N-minute window expires if no good mark has been recorded OR
`grove boot preflight`'s network reachability check fails. Once the agent is back and
`preflight`'s network check passes, the resume step cancels it."""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from grove_aurora import boot, preflight

RECOVERY_TIMEOUT = 60
POLL = 3.0
FORBIDDEN_EXECUTABLES = frozenset({"sudo", "su", "doas", "pkexec"})


# --- where things are (all under boot.home(), so tests stay sandboxed) ---------------------

def config_file() -> Path:
    return boot.home() / "deadman.config.json"


def armed_file() -> Path:
    return boot.home() / "deadman.json"


def fired_file() -> Path:
    return boot.home() / "deadman.fired.json"


def verified_file() -> Path:
    return boot.home() / "deadman.verified.json"


def machine_id() -> str:
    """This machine's identity, so a verification from another machine never counts here.
    GROVE_AURORA_MACHINE_ID stands in for it (tests)."""
    fake = os.environ.get("GROVE_AURORA_MACHINE_ID")
    if fake:
        return fake
    for path in (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")):
        try:
            text = path.read_text(encoding="utf-8").strip()
            if text:
                return text
        except OSError:
            continue
    host = (platform.node() or socket.gethostname()).strip()
    if host:
        return host
    raise boot.BootError("cannot determine this machine's ID for deadman verification.")


def _format_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")


# --- config / verification / state ---------------------------------------------------------

def _validate_command(cmd: object, name: str) -> list[str]:
    if not (isinstance(cmd, list) and cmd and all(isinstance(c, str) for c in cmd) and cmd[0].strip()):
        raise boot.BootError(f"{name} must be a non-empty list of strings.")
    exe = Path(cmd[0]).name.lower()
    if exe in FORBIDDEN_EXECUTABLES:
        raise boot.BootError(f"{name} must stay unprivileged and must not invoke {exe}.")
    return list(cmd)


def load_config() -> dict:
    """Load and validate the owner's machine-local deadman config."""
    path = config_file()
    data = boot._read_json(path)
    if data is None:
        raise boot.BootError(
            f"deadman recovery is not configured: create {path} with "
            '{"recovery_command": [...]} (machine-local config, never in this repo).'
        )
    cfg: dict = {"recovery_command": _validate_command(data.get("recovery_command"), "recovery_command")}
    for key in ("arm_command", "cancel_command"):
        if key in data and data[key] is not None:
            cfg[key] = _validate_command(data[key], key)
    if isinstance(data.get("note"), str):
        cfg["note"] = data["note"]
    return cfg


def load_verified() -> dict | None:
    v = boot._read_json(verified_file())
    if not v:
        return None
    if not (
        isinstance(v.get("machine"), str) and v["machine"]
        and isinstance(v.get("verified_at"), str) and v["verified_at"]
        and isinstance(v.get("recovery_command"), list) and v["recovery_command"]
        and all(isinstance(c, str) for c in v["recovery_command"])
    ):
        return None
    return v


def verification_status(cfg: dict | None) -> tuple[bool, str]:
    if cfg is None:
        return False, "recovery command is not configured"
    v = load_verified()
    if v is None:
        return False, "recovery path has not been verified on this machine yet: run `grove boot deadman verify`"
    if v["machine"] != machine_id():
        return False, "verification record is from a different machine: run `grove boot deadman verify` on this machine"
    if v["recovery_command"] != cfg["recovery_command"]:
        return False, "recovery_command changed since last verification: run `grove boot deadman verify`"
    return True, f"verified at {v['verified_at']} ({v.get('method', 'tested')})"


def load_armed() -> dict | None:
    """The armed deadman state, or None when not armed or the file is not one this plugin wrote."""
    s = boot._read_json(armed_file())
    if not s:
        return None
    if not (
        isinstance(s.get("minutes"), (int, float)) and not isinstance(s.get("minutes"), bool) and s["minutes"] > 0
        and isinstance(s.get("armed_ts"), (int, float)) and not isinstance(s.get("armed_ts"), bool)
        and isinstance(s.get("deadline_ts"), (int, float)) and not isinstance(s.get("deadline_ts"), bool)
        and isinstance(s.get("boot_id"), str) and s["boot_id"]
        and isinstance(s.get("armed_at"), str) and s["armed_at"]
        and isinstance(s.get("deadline_at"), str) and s["deadline_at"]
    ):
        return None
    try:
        _validate_command(s.get("recovery_command"), "recovery_command")
    except boot.BootError:
        return None
    return s


def has_good_mark(armed: dict, current_boot: str | None = None) -> bool:
    """Whether a good mark applies to this armed deadman: on a new boot, any ok mark on that boot;
    on the same boot it was armed in, only a mark recorded at or after arming."""
    bid = current_boot if current_boot is not None else boot.boot_id()
    rec = boot.load_record()
    entry = next((b for b in rec["boots"] if b.get("boot_id") == bid), None)
    if entry is None or not entry.get("ok"):
        return False
    if bid != armed["boot_id"]:
        return True
    ok_ts = entry.get("ok_ts")
    if not isinstance(ok_ts, (int, float)):
        ok_ts = boot.track.parse_stamp(entry.get("ok_at", ""))
    return bool(ok_ts >= armed["armed_ts"])


# --- command execution ---------------------------------------------------------------------

def _expand_arm_command(cmd: list[str], minutes: int) -> list[str]:
    return [arg.replace("{minutes}", str(minutes)) for arg in cmd]


def _run_command(cmd: list[str], extra_env: dict[str, str], timeout: int = RECOVERY_TIMEOUT) -> tuple[bool, int | None, str]:
    """Run an owner-configured command directly (no shell, no privilege escalation)."""
    validated = _validate_command(cmd, "command")
    try:
        r = subprocess.run(
            validated,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            env={**os.environ, **extra_env},
        )
    except subprocess.TimeoutExpired:
        return False, None, f"timed out after {timeout}s"
    except OSError as e:
        return False, None, f"could not run: {e.strerror or e}"
    lines = (r.stderr.strip() or r.stdout.strip()).splitlines()
    detail = lines[-1] if lines else ("" if r.returncode == 0 else f"exit {r.returncode}")
    return r.returncode == 0, r.returncode, detail


# --- core operations -----------------------------------------------------------------------

def verify(record_only: bool = False) -> dict:
    """Test (or record) the configured recovery command on this machine."""
    cfg = load_config()
    cmd = cfg["recovery_command"]
    bid = boot.boot_id()
    mid = machine_id()
    if record_only:
        exe = cmd[0]
        exists = bool(shutil.which(exe)) or (Path(exe).is_file() and os.access(exe, os.X_OK))
        if not exists:
            raise boot.BootError(f"recovery_command executable not found or not executable: {exe}")
        method = "recorded"
    else:
        ok, _rc, detail = _run_command(cmd, {"GROVE_AURORA_DEADMAN_VERIFY": "1"})
        if not ok:
            raise boot.BootError(f"recovery verification failed ({detail}); deadman remains unverified.")
        method = "tested"
    record = {
        "machine": mid,
        "recovery_command": cmd,
        "verified_at": boot.time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "boot_id": bid,
        "method": method,
    }
    boot._write_json(verified_file(), record)
    return record


def arm(minutes: int) -> dict:
    """Arm the dead-man's switch for `minutes`, refusing unless configured and verified here."""
    if not (isinstance(minutes, int) and not isinstance(minutes, bool) and minutes > 0):
        raise boot.BootError("--minutes must be a positive integer.")
    cfg = load_config()
    ok, why = verification_status(cfg)
    if not ok:
        raise boot.BootError(f"cannot arm deadman: {why}.")
    bid = boot.boot_id()
    now = boot.time.time()
    deadline_ts = now + minutes * 60
    verified = load_verified()
    state = {
        "minutes": minutes,
        "armed_at": boot.time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "armed_ts": now,
        "deadline_at": _format_ts(deadline_ts),
        "deadline_ts": deadline_ts,
        "boot_id": bid,
        "machine": machine_id(),
        "recovery_command": cfg["recovery_command"],
        "verified_at": verified["verified_at"] if verified else "",
    }
    boot._write_json(armed_file(), state)
    try:
        fired_file().unlink()
    except FileNotFoundError:
        pass
    if "arm_command" in cfg:
        cmd = _expand_arm_command(cfg["arm_command"], minutes)
        cmd_ok, _rc, detail = _run_command(
            cmd,
            {
                "GROVE_AURORA_DEADMAN_MINUTES": str(minutes),
                "GROVE_AURORA_DEADMAN_DEADLINE": state["deadline_at"],
                "GROVE_AURORA_DEADMAN_BOOT_ID": bid,
            },
        )
        if not cmd_ok:
            try:
                armed_file().unlink()
            except FileNotFoundError:
                pass
            raise boot.BootError(f"arm_command failed: {detail}")
    boot.log(f"deadman armed for {minutes}m (deadline {state['deadline_at']})")
    return state


def cancel(reason: str = "cancelled", strict_cancel_cmd: bool = True) -> bool:
    """Cancel an armed deadman switch; returns whether one was armed."""
    armed = load_armed()
    try:
        armed_file().unlink()
    except FileNotFoundError:
        return False
    if not armed:
        return False
    raw_cfg = boot._read_json(config_file())
    cancel_cmd = None
    if isinstance(raw_cfg, dict) and raw_cfg.get("cancel_command") is not None:
        cancel_cmd = _validate_command(raw_cfg["cancel_command"], "cancel_command")
    finished_at = boot.time.strftime("%Y-%m-%dT%H:%M:%S%z")
    if cancel_cmd is not None:
        cmd_ok, rc, detail = _run_command(
            cancel_cmd,
            {
                "GROVE_AURORA_DEADMAN_REASON": reason,
                "GROVE_AURORA_DEADMAN_BOOT_ID": armed["boot_id"],
            },
        )
        if not cmd_ok:
            boot._write_json(
                fired_file(),
                {
                    **armed,
                    "result": "cancel_failed",
                    "detail": detail or reason,
                    "returncode": rc,
                    "finished_at": finished_at,
                },
            )
            boot.log(f"deadman cancel_command failed: {detail}")
            if strict_cancel_cmd:
                raise boot.BootError(f"deadman state removed, but cancel_command failed: {detail}")
            return True
    boot._write_json(
        fired_file(),
        {**armed, "result": "cancelled", "detail": reason, "finished_at": finished_at},
    )
    boot.log(f"deadman cancelled: {reason}")
    return True


def cancel_on_resume() -> dict:
    """Called by `grove boot run` after the agent has its prompt and the boot is marked ok.
    Cancels the deadman only on a new boot and only if preflight's network check passes."""
    armed = load_armed()
    if not armed:
        return {"cancelled": False, "reason": "not_armed"}
    bid = boot.boot_id()
    if armed["boot_id"] == bid:
        return {"cancelled": False, "reason": "same_boot"}
    net = preflight.check_network()
    if net["status"] != preflight.PASS:
        boot.log(f"deadman NOT cancelled on resume: preflight network check failed ({net['detail']})")
        return {"cancelled": False, "reason": "network_failed", "network": net}
    cancel(reason="resume: agent back and preflight network check passed", strict_cancel_cmd=False)
    return {"cancelled": True, "reason": "resumed", "network": net}


def check_once() -> dict:
    """Evaluate the deadman switch once. Fires atomically if expired and either no good mark
    is recorded or preflight's network check fails; cancels cleanly if healthy."""
    armed = load_armed()
    if not armed:
        return {"armed": False, "action": "none", "ok": True}
    now = boot.time.time()
    expired = now >= armed["deadline_ts"]
    remaining = max(0.0, armed["deadline_ts"] - now)
    bid = boot.boot_id()
    good_mark = has_good_mark(armed, current_boot=bid)
    net = preflight.check_network()
    network_ok = net["status"] == preflight.PASS
    if good_mark and network_ok:
        cancel(reason="good mark recorded and preflight network check passed", strict_cancel_cmd=False)
        return {
            "armed": False,
            "action": "cancelled",
            "ok": True,
            "good_mark": True,
            "network_ok": True,
            "detail": "good mark recorded and network reachable",
        }
    if not expired:
        return {
            "armed": True,
            "action": "waiting",
            "ok": True,
            "remaining_seconds": remaining,
            "good_mark": good_mark,
            "network_ok": network_ok,
        }
    reasons: list[str] = []
    messages: list[str] = []
    if not good_mark:
        reasons.append("timeout")
        messages.append(f"no good mark within {armed['minutes']} minute(s)")
    if not network_ok:
        reasons.append("network")
        messages.append(f"preflight network check failed ({net['detail']})")
    try:
        os.replace(armed_file(), fired_file())
    except OSError:
        return {"armed": False, "action": "none", "ok": True, "detail": "already consumed"}
    fired_at = boot.time.strftime("%Y-%m-%dT%H:%M:%S%z")
    cmd_ok, rc, cmd_detail = _run_command(
        armed["recovery_command"],
        {
            "GROVE_AURORA_DEADMAN_REASON": ",".join(reasons),
            "GROVE_AURORA_DEADMAN_MINUTES": str(armed["minutes"]),
            "GROVE_AURORA_DEADMAN_BOOT_ID": bid,
        },
    )
    detail = "; ".join(messages) + (f": {cmd_detail}" if cmd_detail else "")
    boot._write_json(
        fired_file(),
        {
            **armed,
            "result": "fired" if cmd_ok else "failed",
            "reasons": reasons,
            "detail": detail,
            "fired_at": fired_at,
            "finished_at": boot.time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "returncode": rc,
        },
    )
    boot.log(f"deadman {'fired' if cmd_ok else 'fire failed'} ({','.join(reasons)}): {detail}")
    return {
        "armed": False,
        "action": "fired" if cmd_ok else "failed",
        "ok": cmd_ok,
        "reasons": reasons,
        "detail": detail,
        "returncode": rc,
    }


def _terminated(signum, frame):
    raise SystemExit(128 + signum)


def watch(poll: float = POLL) -> dict:
    """Poll until the deadman is cancelled or fires."""
    if poll <= 0:
        raise boot.BootError("--poll must be positive.")
    previous = {n: signal.signal(n, _terminated) for n in (signal.SIGTERM, signal.SIGHUP)}
    try:
        while True:
            res = check_once()
            if res["action"] != "waiting":
                return res
            delay = min(poll, max(0.0, res["remaining_seconds"]))
            if delay > 0:
                boot.time.sleep(delay)
    finally:
        for n, h in previous.items():
            signal.signal(n, h)


# --- status --------------------------------------------------------------------------------

def status_data() -> dict:
    """Read-only snapshot of deadman state (never cancels or fires)."""
    armed = load_armed()
    config_error = ""
    try:
        cfg = load_config()
    except boot.BootError as e:
        cfg = None
        config_error = str(e)
    try:
        mid = machine_id()
    except boot.BootError:
        mid = ""
    try:
        bid = boot.boot_id()
    except boot.BootError:
        bid = ""
    verified, verified_detail = verification_status(cfg)
    net = preflight.check_network()
    out: dict = {
        "armed": bool(armed),
        "configured": cfg is not None,
        "config_path": str(config_file()),
        "recovery_command": cfg["recovery_command"] if cfg else None,
        "verified": verified,
        "verified_detail": verified_detail,
        "machine": mid,
        "boot_id": bid,
        "network": net,
        "last": boot._read_json(fired_file()),
    }
    if config_error:
        out["config_error"] = config_error
    if armed:
        now = boot.time.time()
        expired = now >= armed["deadline_ts"]
        good_mark = has_good_mark(armed, current_boot=bid) if bid else False
        out.update(
            {
                "minutes": armed["minutes"],
                "armed_at": armed["armed_at"],
                "armed_ts": armed["armed_ts"],
                "deadline_at": armed["deadline_at"],
                "deadline_ts": armed["deadline_ts"],
                "armed_boot_id": armed["boot_id"],
                "rebooted": bool(bid) and armed["boot_id"] != bid,
                "remaining_seconds": max(0.0, armed["deadline_ts"] - now),
                "expired": expired,
                "good_mark": good_mark,
                "would_fire": expired and (not good_mark or net["status"] != preflight.PASS),
            }
        )
    return out


def status_summary() -> dict:
    """Compact summary for `grove boot status`."""
    armed = load_armed()
    if not armed:
        return {"armed": False}
    return {
        "armed": True,
        "minutes": armed["minutes"],
        "deadline_at": armed["deadline_at"],
        "armed_at": armed["armed_at"],
        "armed_boot_id": armed["boot_id"],
    }


# --- command line --------------------------------------------------------------------------

def cmd_arm(args) -> int:
    state = arm(args.minutes)
    print(f"Deadman armed for {state['minutes']}m (deadline {state['deadline_at']}).")
    return 0


def cmd_status(args) -> int:
    d = status_data()
    if args.json:
        print(json.dumps(d))
        return 0
    if d["armed"]:
        print(f"armed: {d['minutes']}m, deadline {d['deadline_at']} ({d['remaining_seconds']:.0f}s left)")
        print(f"  boot: {'rebooted since arm' if d['rebooted'] else 'same boot as arm'}; good mark: {'yes' if d['good_mark'] else 'no'}")
        if d["would_fire"]:
            print("  expired: would fire on next check")
    else:
        print("not armed")
    print(f"config: {d['config_path']}" + (f" ({' '.join(d['recovery_command'])})" if d["configured"] else " (not configured)"))
    print(f"verified: {'yes' if d['verified'] else 'no'} ({d['verified_detail']})")
    print(f"network: {d['network']['status']} ({d['network']['detail']})")
    last = d["last"]
    if last:
        print(
            f"last: {last.get('result', '?')} at {last.get('finished_at') or last.get('fired_at')}"
            + (f": {last['detail']}" if last.get("detail") else "")
        )
    return 0


def cmd_cancel(args) -> int:
    print("Deadman cancelled." if cancel() else "Deadman was not armed.")
    return 0


def cmd_verify(args) -> int:
    v = verify(record_only=args.record)
    print(f"Deadman recovery verified on {v['machine']} ({v['method']}): {' '.join(v['recovery_command'])}")
    return 0


def cmd_check(args) -> int:
    res = check_once()
    if args.json:
        print(json.dumps(res))
    else:
        action = res["action"]
        if action == "none":
            print("not armed")
        elif action == "waiting":
            print(f"waiting: {res['remaining_seconds']:.0f}s remaining (good mark: {'yes' if res['good_mark'] else 'no'}, network: {'up' if res['network_ok'] else 'down'})")
        elif action == "cancelled":
            print(f"cancelled: {res['detail']}")
        else:
            print(f"{action}: {res['detail']}")
    return 0 if res.get("ok", True) else 1


def cmd_watch(args) -> int:
    res = watch(poll=args.poll)
    print(f"{res['action']}" + (f": {res['detail']}" if res.get("detail") else ""))
    return 0 if res.get("ok", True) else 1


def add_subcommands(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="deadman_cmd", required=True)
    a = sub.add_parser("arm", help="arm the connectivity dead-man's switch (refuses unless verified on this machine)")
    a.add_argument("--minutes", type=int, required=True, metavar="<N>", help="fire if unrecovered after N minutes")
    a.set_defaults(fn=cmd_arm)
    s = sub.add_parser("status", help="show deadman state, verification, and network reachability (read-only)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_status)
    c = sub.add_parser("cancel", help="cancel the armed deadman switch")
    c.set_defaults(fn=cmd_cancel)
    v = sub.add_parser("verify", help="verify the configured recovery command on this machine")
    v.add_argument("--record", action="store_true", help="record manual verification after checking the executable exists")
    v.set_defaults(fn=cmd_verify)
    chk = sub.add_parser("check", help="evaluate the deadman switch once and fire if expired and unhealthy")
    chk.add_argument("--json", action="store_true")
    chk.set_defaults(fn=cmd_check)
    w = sub.add_parser("watch", help="poll until the deadman is cancelled or fires")
    w.add_argument("--poll", type=float, default=POLL, metavar="<seconds>", help=f"poll interval in seconds (default {POLL:g})")
    w.set_defaults(fn=cmd_watch)
