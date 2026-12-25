"""grove boot unlock: let this machine open its encrypted root by itself at boot, so an unattended test boot
does not stop at the disk password. Opt-in; `off` and every failure go back to password only.

The only part of the plugin that uses sudo, and only here, only for `on` and `off`, only when a person runs them.
The passphrase is never seen: the enrol tool asks for it on the terminal (its stdio is the person's).

  on:  build the new boot image to one side (a temp folder), check it holds the hook, keep the old image,
       swap the new one in, enrol the key, test that it opens the volume, turn on lingering if it is off.
  off: undo whatever is recorded in unlock.json, newest first: linger (only if we set it), the key, the image.
A step that fails runs `off` at once; when that fails too, the state is kept and the message says so."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from grove_aurora import boot, preflight

OLD_SUFFIX = ".grove-aurora-old"
# Per backend: the tool, how it enrols and wipes a key on the LUKS device, and what the new image must contain.
BACKENDS = {
    "aurora": {"tool": "aurora-sep-cryptenroll", "enrol": lambda d: ["aurora-sep-cryptenroll", d],
               "wipe": lambda d: ["aurora-sep-cryptenroll", "--wipe", d], "marker": "aurora-sep"},
    "tpm2": {"tool": "systemd-cryptenroll", "enrol": lambda d: ["systemd-cryptenroll", "--tpm2-device=auto", d],
             "wipe": lambda d: ["systemd-cryptenroll", "--wipe-slot=tpm2", d], "marker": "tpm2"},
}
GIVES_UP = """This lets this machine open its encrypted disk by itself at boot.
What it gives up: whoever can start this machine gets past the disk encryption; only the login screen is left.
The disk is still useless in another machine. The passphrase keeps working. `grove boot unlock off` undoes all of it."""


def state_file() -> Path:
    return boot.home() / "unlock.json"


def load() -> dict | None:
    try:
        return json.loads(state_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save(state: dict) -> None:
    boot._write_json(state_file(), state)


def kernel_release() -> str:
    return os.environ.get("GROVE_AURORA_KERNEL") or os.uname().release


class Step(Exception):
    """A privileged step that failed, with its output's last line."""


def sudo(*argv: str) -> str:
    """Run argv as root; returns its last output line. stdin and the terminal stay the person's (sudo's and the enrol tool's prompts)."""
    try:
        r = subprocess.run(["sudo", *argv], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    except OSError as e:
        raise Step(f"{argv[0]}: {e.strerror or e}") from None
    lines = (r.stdout or "").strip().splitlines()
    if r.returncode:
        raise Step(f"{argv[0]} failed (exit {r.returncode}){': ' + lines[-1] if lines else ''}")
    return "\n".join(lines)


def backend_for() -> tuple[str, str]:
    """(backend, the LUKS device) for this machine, or BootError saying why not. Reads only."""
    if not preflight.linux():
        raise boot.BootError("unlock is for Linux.")
    dev = preflight._root_device()
    backing = preflight.luks_backing(dev) if dev and dev != "?" else None
    if not backing:
        raise boot.BootError("the root volume is not LUKS-encrypted (or cannot be read): nothing to unlock.")
    if preflight.aurora_hook() and shutil.which(BACKENDS["aurora"]["tool"]):
        return "aurora", f"/dev/{backing}"
    if shutil.which(BACKENDS["tpm2"]["tool"]):
        try:
            crypttab = (preflight.root_fs() / "etc" / "crypttab").read_text()
        except OSError:
            crypttab = ""
        if not preflight.crypttab_tpm2(preflight._luks_name(dev), crypttab):
            raise boot.BootError("add tpm2-device=auto to the root's line in /etc/crypttab first (grove does not edit it), then run this again.")
        return "tpm2", f"/dev/{backing}"
    raise boot.BootError("no way to enrol a key here: neither aurora-sep (aurora-sep-luks) nor systemd-cryptenroll is installed.")


def undo(state: dict) -> list[str]:
    """Put back what `state` says was changed, newest first; each step is tried whatever the others did. Returns what could not be undone."""
    bad = []
    user_dev, image, old = state["device"], Path(state["image"]), Path(state["image"] + OLD_SUFFIX)
    if state.get("linger"):
        try:
            sudo("loginctl", "disable-linger", state["linger"])
            state["linger"] = ""
        except Step as e:
            bad.append(str(e))
    if state.get("key"):
        try:
            sudo(*BACKENDS[state["backend"]]["wipe"](user_dev))
            state["key"] = ""
        except Step as e:
            if state["key"] == "maybe":  # the enrol itself failed: there may be nothing to wipe
                state["key"] = ""
            else:
                bad.append(str(e))
    if state.get("image_replaced"):
        try:
            sudo("mv", str(old), str(image))
            state["image_replaced"] = False
        except Step as e:
            bad.append(str(e))
    elif state.get("old_kept"):
        try:
            sudo("rm", "-f", str(old))
            state["old_kept"] = False
        except Step as e:
            bad.append(str(e))
    if bad:
        save(state)
    else:
        state_file().unlink(missing_ok=True)
    return bad


def cmd_on(args) -> int:
    if load():
        raise boot.BootError("already on (or a try left state behind): `grove boot unlock off` first.")
    backend, device = backend_for()
    print(GIVES_UP)
    if not args.yes:
        try:
            if input("Type yes to go on: ").strip().lower() != "yes":
                raise EOFError
        except EOFError:
            raise boot.BootError("not turned on.") from None
    be = BACKENDS[backend]
    image = preflight.root_fs() / "boot" / f"initrd.img-{kernel_release()}"
    if not image.is_file():
        raise boot.BootError(f"no boot image {image}.")
    linger_wanted = preflight.check_linger()["status"] == preflight.WARN and not args.no_linger
    state = {"backend": backend, "device": device, "image": str(image), "started": time.strftime("%Y-%m-%d %H:%M:%S"),
             "image_replaced": False, "old_kept": False, "key": "", "linger": ""}
    side = Path(tempfile.mkdtemp(prefix="unlock-", dir=boot.home()))
    new = side / image.name
    try:
        # 1. to one side: build, and check it holds what it needs. Nothing on the machine has changed yet.
        sudo("update-initramfs", "-c", "-k", kernel_release(), "-b", str(side))
        if be["marker"] not in sudo("lsinitramfs", str(new)):
            raise Step(f"the new boot image does not hold {be['marker']}")
        # 2. from here something changes: recorded first, so `off` can undo it.
        save(state)
        sudo("cp", "-p", str(image), str(image) + OLD_SUFFIX)
        state["old_kept"] = True
        sudo("cp", str(new), str(image) + ".new")
        sudo("mv", str(image) + ".new", str(image))
        state["image_replaced"] = True
        state["key"] = "maybe"  # until the enrol tool says it is done
        save(state)
        print(f"Enrolling the key on {device}: the tool asks for the disk passphrase.")
        sudo_enrol(be["enrol"](device))
        state["key"] = "yes"
        save(state)
        sudo("cryptsetup", "open", "--test-passphrase", "--token-only", device)
        if linger_wanted:
            user = preflight.pwd.getpwuid(os.getuid()).pw_name
            sudo("loginctl", "enable-linger", user)
            state["linger"] = user
            save(state)
    except Step as e:
        print(f"grove boot unlock: {e}; going back to password only.", file=sys.stderr)
        bad = undo(state) if state_file().exists() else []
        if bad:
            print(f"grove boot unlock: NOT back to password only: {'; '.join(bad)}. Run `grove boot unlock off` once that is fixed.", file=sys.stderr)
        else:
            print("grove boot unlock: back to password only.", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(side, ignore_errors=True)
    print(f"On ({backend}). The key opened the volume. Lingering: {'turned on' if state['linger'] else 'was already on' if not linger_wanted else 'not changed'}.")
    return 0


def sudo_enrol(argv: list[str]) -> None:
    """The enrol tool talks to the person on the terminal (the passphrase): its output is not captured."""
    try:
        r = subprocess.run(["sudo", *argv])
    except OSError as e:
        raise Step(f"{argv[0]}: {e.strerror or e}") from None
    if r.returncode:
        raise Step(f"{argv[0]} failed (exit {r.returncode})")


def cmd_off(args) -> int:
    state = load()
    if not state:
        print("Nothing to undo: password only.")
        return 0
    bad = undo(state)
    if bad:
        print(f"grove boot unlock: NOT back to password only: {'; '.join(bad)}", file=sys.stderr)
        return 1
    print("Off: the key, the old boot image and the linger setting are back as they were. Password only.")
    return 0


def cmd_status(args) -> int:
    state = load()
    if state:
        print(f"unlock: on ({state['backend']} on {state['device']}, since {state['started']})")
    else:
        print("unlock: off (password only)")
    enc = preflight.check_root_encryption()
    print(f"{enc['name']}: {enc['detail']}")
    lg = preflight.check_linger()
    print(f"{lg['name']}: {lg['detail']}")
    return 0


def add_subcommands(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="unlock_cmd", required=True)
    s = sub.add_parser("status", help="whether the root is encrypted, whether it opens by itself, lingering (reads only)")
    s.set_defaults(fn=cmd_status)
    o = sub.add_parser("on", help="let this machine open its encrypted root at boot (says what that gives up first)")
    o.add_argument("--yes", action="store_true", help="do not ask for a typed yes")
    o.add_argument("--no-linger", action="store_true", help="leave lingering as it is")
    o.set_defaults(fn=cmd_on)
    f = sub.add_parser("off", help="remove the key, put the old boot image back, turn off the linger setting we set")
    f.set_defaults(fn=cmd_off)
