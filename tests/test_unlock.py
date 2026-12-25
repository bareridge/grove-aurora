"""grove boot unlock, sandboxed: a fake sudo that runs fake tools, a fake root folder for /boot, /proc, /sys.
No test touches a real disk, boot image, keyslot, linger setting or sudo."""
from __future__ import annotations

import getpass
import os
import stat
import sys

import pytest

from grove_aurora import boot, preflight, unlock
from test_preflight import LUKS, ok, set_root  # noqa: F401  (the `ok` fixture: a healthy machine)

# One fake for every tool: it logs its call, fails when `fail.<tool>[.<n>]` exists in FAKE_DIR, and does what the real one would to the fake root.
TOOL = """#!{py}
import os, shutil, sys
d, root = os.environ["FAKE_DIR"], os.environ["GROVE_AURORA_ROOTFS"]
tool, a = os.path.basename(sys.argv[0]), sys.argv[1:]
def has(n): return os.path.exists(os.path.join(d, n))
def under(p): return os.path.realpath(p).startswith(os.path.realpath(root)) or p.startswith(os.path.realpath(os.environ["GROVE_AURORA_HOME"]))
# the guard: a fake never writes outside the sandbox
if tool in ("mv", "cp", "rm") and not all(under(x) for x in a if not x.startswith("-")): print("OUTSIDE THE SANDBOX", a, file=sys.stderr); sys.exit(99)
n = 1 + sum(1 for l in (open(os.path.join(d, "tools.log")).read().splitlines() if has("tools.log") else []) if l.split()[0] == tool)
with open(os.path.join(d, "tools.log"), "a") as f: f.write(" ".join([tool] + a) + "\\n")
if has("fail." + tool) or has("fail.%s.%d" % (tool, n)): print(tool, "failed", file=sys.stderr); sys.exit(1)
key = os.path.join(d, "keyslot")
if tool == "mv": os.replace(a[0], a[1])
elif tool == "cp": shutil.copy(a[-2], a[-1])
elif tool == "rm": [os.path.exists(x) and os.remove(x) for x in a if not x.startswith("-")]
elif tool == "update-initramfs":
    out = os.path.join(a[a.index("-b") + 1], "initrd.img-" + a[a.index("-k") + 1]); open(out, "w").write("NEW IMAGE")
elif tool == "lsinitramfs": print(open(os.path.join(d, "initramfs.list")).read() if has("initramfs.list") else "init\\nusr/lib/aurora-sep/hook\\ntpm2")
elif tool in ("aurora-sep-cryptenroll", "systemd-cryptenroll"):
    if any("wipe" in x for x in a): os.path.exists(key) and os.remove(key)
    else: open(key, "w").close()
elif tool == "cryptsetup":
    if not os.path.exists(key) or has("key_wont_open"): print("no key opens it", file=sys.stderr); sys.exit(2)
elif tool == "loginctl":
    p = os.path.join(root, "var/lib/systemd/linger", sys.argv[0] and os.environ["USER_FOR_FAKE"])
    if a[0] == "enable-linger": open(p, "w").close()
    else: os.path.exists(p) and os.remove(p)
"""
SUDO = """#!{py}
import os, sys
d = os.environ["FAKE_DIR"]
with open(os.path.join(d, "sudo.log"), "a") as f: f.write(" ".join(sys.argv[1:]) + "\\n")
os.execvp(sys.argv[1], sys.argv[1:])
"""


def _exe(path, body):
    path.write_text(body.format(py=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.fixture
def box(ok, monkeypatch):  # noqa: F811
    """An encrypted root (LUKS on sda2) with the aurora hook, the fake tools on PATH, the current image and linger off."""
    set_root(ok, "/dev/mapper/cryptroot", LUKS, "cryptroot UUID=abc none luks\n", hook=True)
    _exe(ok.bin / "sudo", SUDO)
    for t in ("mv", "cp", "rm", "update-initramfs", "lsinitramfs", "aurora-sep-cryptenroll", "systemd-cryptenroll", "cryptsetup", "loginctl"):
        _exe(ok.bin / t, TOOL)
    monkeypatch.setenv("USER_FOR_FAKE", getpass.getuser())
    monkeypatch.setenv("GROVE_AURORA_KERNEL", "6.8.0-aurora")
    ok.image = ok.rootfs / "boot/initrd.img-6.8.0-aurora"
    ok.image.parent.mkdir(parents=True)
    ok.image.write_text("OLD IMAGE")
    ok.linger = ok.rootfs / "var/lib/systemd/linger" / getpass.getuser()
    ok.linger.unlink()
    ok.key = ok.fake / "keyslot"
    ok.tools = lambda: [l.split()[0] for l in (ok.fake / "tools.log").read_text().splitlines()] if (ok.fake / "tools.log").exists() else []
    ok.sudos = lambda: ok.calls("sudo.log")
    return ok


def password_only(box):
    """The machine as it was: the old image, no key, no linger we set, nothing left over for `off`."""
    assert box.image.read_text() == "OLD IMAGE"
    assert not box.key.exists() and not box.linger.exists()
    assert not unlock.state_file().exists()
    assert not list(box.image.parent.glob("*grove*"))


def test_status_is_read_only_and_off(box, capsys):
    assert boot.main(["unlock", "status"]) == 0
    assert "password only" in capsys.readouterr().out
    assert box.sudos() == []


def test_on_says_what_it_gives_up_and_needs_a_yes(box, capsys, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda *_: "no")
    assert boot.main(["unlock", "on"]) == 1
    out = capsys.readouterr().out
    assert "gets past the disk encryption" in out and "login screen" in out and "useless in another machine" in out
    assert box.sudos() == []
    password_only(box)


@pytest.mark.parametrize("setup,why", [
    (lambda b: set_root(b, "/dev/sda2"), "not encrypted"),
    (lambda b: [unlock_tool.unlink() for unlock_tool in (b.bin / "aurora-sep-cryptenroll", b.bin / "systemd-cryptenroll")], "no enrol tool"),
])
def test_on_refuses_before_anything_when_it_cannot_help(box, capsys, setup, why):
    setup(box)
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert box.sudos() == [] and not unlock.state_file().exists()


def test_tpm2_needs_it_named_in_crypttab(box, capsys):
    set_root(box, "/dev/mapper/cryptroot", LUKS, "cryptroot UUID=abc none luks\n")  # no aurora hook, no tpm2 option
    (box.bin / "aurora-sep-cryptenroll").unlink()
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert "crypttab" in capsys.readouterr().err and box.sudos() == []


def test_on_aurora(box, capsys):
    assert boot.main(["unlock", "on", "--yes"]) == 0
    assert box.image.read_text() == "NEW IMAGE"
    assert (box.image.parent / "initrd.img-6.8.0-aurora.grove-aurora-old").read_text() == "OLD IMAGE"
    assert box.key.exists() and box.linger.exists()
    # the order: built and checked to one side, then replaced, then enrolled, tested, linger last
    t = box.tools()
    assert t == ["update-initramfs", "lsinitramfs", "cp", "cp", "mv", "aurora-sep-cryptenroll", "cryptsetup", "loginctl"]
    assert "unlock: on (aurora" in (boot.main(["unlock", "status"]) or capsys.readouterr().out)
    # grove never handles the passphrase: the enrol tool is given a device and nothing else
    assert [l for l in box.calls("tools.log") if l.startswith("aurora-sep-cryptenroll")] == ["aurora-sep-cryptenroll /dev/sda2"]


def test_on_tpm2(box):
    set_root(box, "/dev/mapper/cryptroot", LUKS, "cryptroot UUID=abc none luks,tpm2-device=auto\n")
    (box.bin / "aurora-sep-cryptenroll").unlink()
    assert boot.main(["unlock", "on", "--yes"]) == 0
    assert "systemd-cryptenroll --tpm2-device=auto /dev/sda2" in box.calls("tools.log")


def test_linger_already_on_is_left_alone(box):
    box.linger.touch()
    assert boot.main(["unlock", "on", "--yes"]) == 0
    assert "loginctl" not in box.tools()
    assert boot.main(["unlock", "off"]) == 0
    assert box.linger.exists()  # not ours to turn off


FAILS = ["update-initramfs", "lsinitramfs", "cp.1", "cp.2", "mv", "aurora-sep-cryptenroll", "cryptsetup", "loginctl"]


@pytest.mark.parametrize("fail", FAILS)
def test_every_failure_goes_back_to_password_only(box, capsys, fail):
    (box.fake / f"fail.{fail}").write_text("")
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert "password only" in capsys.readouterr().err
    password_only(box)


def test_an_image_without_the_hook_is_not_used(box, capsys):
    box.touch("initramfs.list", "init\nusr/lib/other\n")
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert "cp" not in box.tools() and "mv" not in box.tools()  # the old image was never touched
    password_only(box)


def test_a_key_that_does_not_open_it_is_removed(box):
    box.touch("key_wont_open")
    assert boot.main(["unlock", "on", "--yes"]) == 1
    password_only(box)


def test_off_removes_everything_it_set(box):
    assert boot.main(["unlock", "on", "--yes"]) == 0
    assert boot.main(["unlock", "off"]) == 0
    password_only(box)
    assert boot.main(["unlock", "off"]) == 0  # nothing to do is not an error


def test_a_rollback_that_fails_says_it_is_not_back(box, capsys):
    (box.fake / "fail.cryptsetup").write_text("")  # the test fails ...
    (box.fake / "fail.mv.2").write_text("")  # ... and so does putting the old image back
    assert boot.main(["unlock", "on", "--yes"]) == 1
    err = capsys.readouterr().err
    assert "NOT back to password only" in err
    assert unlock.state_file().exists()  # `off` can try again
    (box.fake / "fail.mv.2").unlink()
    assert boot.main(["unlock", "off"]) == 0
    password_only(box)


def test_preflight_names_the_command(box):
    set_root(box, "/dev/mapper/cryptroot", LUKS, "cryptroot UUID=abc none luks\n")
    (box.rootfs / "usr/share/initramfs-tools/hooks/aurora-sep").unlink()
    assert "grove boot unlock" in preflight.check_root_encryption()["detail"]


def test_tpm2_on_a_data_volume_does_not_let_on_go_ahead(box, capsys):
    set_root(box, "/dev/mapper/cryptroot", LUKS, "cryptroot UUID=abc none luks\ncryptdata UUID=def none luks,tpm2-device=auto\n")
    (box.rootfs / "usr/share/initramfs-tools/hooks/aurora-sep").unlink()
    (box.bin / "aurora-sep-cryptenroll").unlink()
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert box.sudos() == []
