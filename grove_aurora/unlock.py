"""grove boot unlock: let this machine open its encrypted root by itself at boot, so an unattended test boot
does not stop at the disk password. Opt-in; `off` and every failure go back to password only.

The only part of the plugin that uses sudo, and only here, only for `on` and `off`, only when a person runs them.
The passphrase is never seen: the enrol tool asks for it on the terminal (its stdio is the person's).

Boot images are mkinitcpio's (Arch Linux ARM): on a machine without it, or whose HOOKS are not ready, `on` refuses
and says what is missing. HOOKS are never edited.

  on:  build the new boot image to one side (a temp folder), check it holds the hook, keep the old image,
       swap the new one in, enrol the key (unless one is already there: that one is not ours), test that it
       opens the volume, turn on lingering if it is off.
  off: undo whatever is recorded in unlock.json, newest first: linger (only if we set it), the key (only if we
       enrolled it), the image (only if it is still the one we installed).
A step that fails, or a Ctrl-C, runs `off` at once; "password only" is said only when the key is asked about and
is not there. When the undo fails, the state is kept and the message says so."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from grove_aurora import boot, preflight

OLD_SUFFIX = ".grove-aurora-old"
# Per backend: the LUKS token its key leaves in the header, the tool's calls (aurora-sep-cryptenroll's options are DEV,
# --status, --test, --remove, --wipe-slot=sep: the last enrols a NEW key, so it is never an undo), and what the image must hold.
BACKENDS = {
    "aurora": {"token": "aurora-sep", "tool": "aurora-sep-cryptenroll", "marker": "aurora-sep",
               "enrol": lambda d: ["aurora-sep-cryptenroll", d], "test": lambda d: ["aurora-sep-cryptenroll", "--test", d],
               "wipe": lambda d: ["aurora-sep-cryptenroll", "--remove", d]},
    "tpm2": {"token": "systemd-tpm2", "tool": "systemd-cryptenroll", "marker": "tpm2",
             "enrol": lambda d: ["systemd-cryptenroll", "--tpm2-device=auto", d],
             "test": lambda d: ["cryptsetup", "open", "--test-passphrase", "--token-only", d],
             "wipe": lambda d: ["systemd-cryptenroll", "--wipe-slot=tpm2", d]},
}
GIVES_UP = """This lets this machine open its encrypted disk by itself at boot.
What it gives up: whoever can start this machine gets past the disk encryption; only the login screen is left.
The disk is still useless in another machine. The passphrase keeps working. `grove boot unlock off` undoes all of it."""


def state_file() -> Path:
    return boot.home() / "unlock.json"


def load() -> dict | None:
    """The record of what `on` changed, None when there is none; an unreadable one is an error, not "nothing changed"."""
    try:
        text = state_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as e:
        raise boot.BootError(f"cannot read {state_file()} ({e.strerror or e}): look at what `on` changed by hand.") from None
    try:
        state = json.loads(text)
        state["backend"], state["device"], state["image"]  # the keys undo needs
        return state
    except (ValueError, KeyError, TypeError):
        raise boot.BootError(f"{state_file()} is not a record this can read: look at what `on` changed by hand (the image and its .grove-aurora-old, the key, linger), then remove it.") from None


def save(state: dict) -> None:
    boot._write_json(state_file(), state)


def kernel_release() -> str:
    return os.environ.get("GROVE_AURORA_KERNEL") or os.uname().release


class Step(Exception):
    """A privileged step that failed, with its output's last line."""


def sudo(*argv: str) -> str:
    """Run argv as root and return its output. stdin and the terminal stay the person's (sudo's prompt)."""
    try:
        r = subprocess.run(["sudo", *argv], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    except OSError as e:
        raise Step(f"{argv[0]}: {e.strerror or e}") from None
    out = (r.stdout or "").strip()
    if r.returncode:
        raise Step(f"{argv[0]} failed (exit {r.returncode}){': ' + out.splitlines()[-1] if out else ''}")
    return out


def sudo_enrol(argv: list[str]) -> None:
    """The enrol tool talks to the person on the terminal (the passphrase): its output is not captured."""
    try:
        r = subprocess.run(["sudo", *argv])
    except OSError as e:
        raise Step(f"{argv[0]}: {e.strerror or e}") from None
    if r.returncode:
        raise Step(f"{argv[0]} failed (exit {r.returncode})")


def key_present(backend: str, device: str) -> bool:
    """Whether the LUKS header on `device` holds a token of this backend's kind (what `--remove` / `--wipe-slot` would remove)."""
    try:
        tokens = json.loads(sudo("cryptsetup", "luksDump", "--dump-json-metadata", device)).get("tokens", {})
        return any(isinstance(t, dict) and t.get("type") == BACKENDS[backend]["token"] for t in tokens.values())
    except (ValueError, AttributeError):
        raise Step(f"cannot read the LUKS tokens of {device}") from None


# --- what this machine is: refused, with the reason, when it is not ready ------------------------

def backend_for() -> tuple[str, str, str]:
    """(backend, the LUKS device, the root's mapping name), or BootError saying why not. Reads only."""
    if not preflight.linux():
        raise boot.BootError("unlock is for Linux.")
    dev = preflight._root_device()
    backing = preflight.luks_backing(dev) if dev and dev != "?" else None
    if not backing:
        raise boot.BootError("the root volume is not LUKS-encrypted (or cannot be read): nothing to unlock.")
    mapping = preflight._luks_name(dev)
    if preflight.aurora_hook() and shutil.which(BACKENDS["aurora"]["tool"]):
        return "aurora", f"/dev/{backing}", mapping
    if shutil.which(BACKENDS["tpm2"]["tool"]):
        try:
            crypttab = (preflight.root_fs() / "etc" / "crypttab").read_text()
        except OSError:
            crypttab = ""
        if not preflight.crypttab_tpm2(mapping, crypttab):
            raise boot.BootError("add tpm2-device=auto to the root's line in /etc/crypttab first (grove does not edit it), then run this again.")
        return "tpm2", f"/dev/{backing}", mapping
    raise boot.BootError("no way to enrol a key here: neither aurora-sep (aurora-sep-luks) nor systemd-cryptenroll is installed.")


def mkinitcpio_hooks() -> list[str]:
    """The HOOKS of mkinitcpio's configuration, in file order: /etc/mkinitcpio.conf, then mkinitcpio.conf.d/*.conf;
    HOOKS=(...) replaces what came before, HOOKS+=(...) appends to it."""
    files = [preflight.root_fs() / "etc/mkinitcpio.conf", *sorted((preflight.root_fs() / "etc/mkinitcpio.conf.d").glob("*.conf"))]
    found: list[str] = []
    for f in files:
        try:
            for m in re.finditer(r"^\s*HOOKS(\+?)=\(([^)]*)\)", f.read_text(), re.M):
                found = [*found, *m.group(2).split()] if m.group(1) else m.group(2).split()
        except OSError:
            pass
    return found


def image_plan(backend: str) -> Path:
    """The boot image `on` would replace, or BootError saying what this machine lacks. Reads only."""
    root = preflight.root_fs()
    if not shutil.which("mkinitcpio"):
        raise boot.BootError("this builds mkinitcpio images (Arch Linux ARM) and there is no mkinitcpio here: nothing was changed.")
    try:
        pkgbase = (root / "usr/lib/modules" / kernel_release() / "pkgbase").read_text().strip()
        preset = (root / "etc/mkinitcpio.d" / f"{pkgbase}.preset").read_text()
    except OSError:
        raise boot.BootError(f"cannot find the preset of kernel {kernel_release()} (its pkgbase in /usr/lib/modules, then /etc/mkinitcpio.d/<pkgbase>.preset): nothing was changed.") from None
    if re.search(r"^\s*default_uki=", preset, re.M):
        raise boot.BootError("the kernel's preset builds a unified kernel image (default_uki): that is not supported, nothing was changed.")
    m = re.search(r"""^\s*default_image=["']?([^"'\s]+)""", preset, re.M)
    if not m:
        raise boot.BootError("the kernel's preset has no default_image: nothing was changed.")
    hooks = mkinitcpio_hooks()
    missing = [h for h in ("systemd", "sd-encrypt") if h not in hooks]
    if backend == "aurora" and "aurora-sep" not in hooks:
        missing.append("aurora-sep")
    if missing:
        raise boot.BootError(f"mkinitcpio's HOOKS lack {', '.join(missing)} (a systemd-based image; grove does not edit HOOKS): nothing was changed.")
    if backend == "aurora" and hooks.index("aurora-sep") > hooks.index("sd-encrypt"):
        raise boot.BootError("in mkinitcpio's HOOKS aurora-sep must come before sd-encrypt (grove does not edit HOOKS): nothing was changed.")
    return root / m.group(1).lstrip("/")


# --- undo ---------------------------------------------------------------------------------------

def undone(state: dict) -> str:
    """What is true once everything grove changed is undone: password only, unless a key of this kind was there before."""
    if state.get("theirs"):
        return f"what grove changed is undone; a key ({state['backend']}) that was there before still opens this disk"
    return "back to password only"


def undo(state: dict) -> list[str]:
    """Put back what `state` says was changed, newest first; each step is tried whatever the others did.
    Returns what could not be undone (and keeps the record then). The key is gone only when the header is asked and says so."""
    bad = []
    be, device = BACKENDS[state["backend"]], state["device"]
    image, old = Path(state["image"]), Path(state["image"] + OLD_SUFFIX)
    if state.get("linger"):
        try:
            sudo("loginctl", "disable-linger", state["linger"])
            state["linger"] = ""
        except Step as e:
            bad.append(str(e))
    if state.get("key"):  # "yes": enrolled; "maybe": the enrol started and may have added a keyslot before it failed
        failure = None
        try:
            sudo(*be["wipe"](device))
        except Step as e:
            failure = e
        try:
            left = key_present(state["backend"], device)
        except Step as e:
            bad.append(f"cannot tell whether the key is still enrolled ({e})")
        else:
            if left:
                bad.append(f"the key is still enrolled ({failure or 'removing it did nothing'})")
            else:
                state["key"] = ""
    if state.get("new_copied"):
        try:
            sudo("rm", "-f", str(image) + ".new")
            state["new_copied"] = False
        except Step as e:
            bad.append(str(e))
    if state.get("image_replaced"):
        try:
            if state.get("image_sha") and sudo("sha256sum", str(image)).split()[0] != state["image_sha"]:
                print(f"The boot image {image} changed since it was installed here (a kernel or package update): left as it is. "
                      f"The old one, for an older kernel, stays at {old}.")
            else:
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


# --- the commands -------------------------------------------------------------------------------

def cmd_on(args) -> int:
    if load():
        raise boot.BootError("already on (or a try left state behind): `grove boot unlock off` first.")
    backend, device, _ = backend_for()
    image = image_plan(backend)
    try:
        found = image.is_file()
    except OSError as e:
        raise boot.BootError(f"cannot read {image} ({e.strerror or e}).") from None
    if not found:
        raise boot.BootError(f"no boot image {image}.")
    print(GIVES_UP)
    if not args.yes:
        try:
            if input("Type yes to go on: ").strip().lower() != "yes":
                raise EOFError
        except (EOFError, KeyboardInterrupt):
            raise boot.BootError("not turned on.") from None
    be = BACKENDS[backend]
    try:
        theirs = key_present(backend, device)  # a key already there is not ours: not enrolled again, never removed by `off`
    except Step as e:
        raise boot.BootError(f"{e}: nothing was changed.") from None
    except KeyboardInterrupt:
        raise boot.BootError("interrupted: nothing was changed.") from None
    linger = preflight.check_linger()["status"]
    linger_wanted = linger == preflight.WARN and not args.no_linger
    state = {"backend": backend, "device": device, "image": str(image), "started": time.strftime("%Y-%m-%d %H:%M:%S"),
             "image_replaced": False, "old_kept": False, "new_copied": False, "image_sha": "", "key": "", "linger": "", "theirs": theirs}
    boot.home().mkdir(parents=True, exist_ok=True)
    side = Path(tempfile.mkdtemp(prefix="unlock-", dir=boot.home()))
    new = side / image.name
    try:
        # 1. to one side: build, and check it holds what it needs. Nothing on the machine has changed yet.
        sudo("mkinitcpio", "-k", kernel_release(), "-g", str(new))
        if be["marker"] not in sudo("lsinitcpio", str(new)):
            raise Step(f"the new boot image does not hold {be['marker']}")
        # 2. from here something changes: recorded first, so `off` can undo it.
        save(state)
        # Every step is recorded BEFORE it runs, and `undo` copes with a step that did not (fully) happen:
        # a copy that fails half way, or a Ctrl-C just before or after a step, leaves nothing the record does not name.
        state["old_kept"] = True
        save(state)
        sudo("cp", "-p", str(image), str(image) + OLD_SUFFIX)
        state["new_copied"] = True
        save(state)
        sudo("cp", str(new), str(image) + ".new")
        state["image_replaced"] = True  # undo puts the old image back (a no-op swap when the mv never ran)
        save(state)
        sudo("mv", str(image) + ".new", str(image))
        state["new_copied"] = False
        save(state)
        state["image_sha"] = sudo("sha256sum", str(image)).split()[0]
        save(state)
        if theirs:
            print(f"A {backend} key is already enrolled on {device}: not enrolling another, and `off` will not remove it.")
        else:
            state["key"] = "maybe"
            save(state)
            print(f"Enrolling the key on {device}: the tool asks for the disk passphrase.")
            sudo_enrol(be["enrol"](device))
            state["key"] = "yes"
            save(state)
        sudo(*be["test"](device))
        if linger_wanted:
            user = preflight.pwd.getpwuid(os.getuid()).pw_name
            state["linger"] = user
            save(state)
            sudo("loginctl", "enable-linger", user)
    except (Step, KeyboardInterrupt) as e:
        print(f"grove boot unlock: {'interrupted' if isinstance(e, KeyboardInterrupt) else e}; undoing what it changed.", file=sys.stderr)
        try:
            bad = undo(state) if state_file().exists() else []
        except KeyboardInterrupt:
            bad = ["interrupted again while undoing"]
            save(state)
        if bad:
            print(f"grove boot unlock: NOT undone: {'; '.join(bad)}. Run `grove boot unlock off` once that is fixed.", file=sys.stderr)
        else:
            print(f"grove boot unlock: {undone(state)}.", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(side, ignore_errors=True)
    print(f"On ({backend}). The key opened the volume. A real reboot has not been tried yet: have the passphrase to hand for the first one. Lingering: {'turned on' if state['linger'] else 'was already on' if linger == preflight.PASS else 'not changed (off, or the login hook is not installed as a systemd unit)'}.")
    return 0


def cmd_off(args) -> int:
    state = load()
    if not state:
        print("Nothing to undo: grove has changed nothing.")
        return 0
    bad = undo(state)
    if bad:
        print(f"grove boot unlock: NOT undone: {'; '.join(bad)}", file=sys.stderr)
        return 1
    print(f"Off: what `on` changed is back as it was ({undone(state)}).")
    return 0


def cmd_status(args) -> int:
    state = load()
    if state:
        print(f"unlock: on ({state['backend']} on {state['device']}, since {state['started']})")
    else:
        dev = preflight._root_device()
        backing = preflight.luks_backing(dev) if dev and dev != "?" else None
        shows = f"sudo cryptsetup luksDump /dev/{backing}" if backing else "sudo cryptsetup luksDump <the root's LUKS device>"
        print(f"unlock: not turned on by grove (a key from before, or from another tool, may still open the disk: `{shows}` lists the tokens)")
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
    f = sub.add_parser("off", help="remove the key we enrolled, put the old boot image back if still ours, turn off the linger setting we set")
    f.set_defaults(fn=cmd_off)
