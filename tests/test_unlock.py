"""grove boot unlock, sandboxed: a fake sudo that runs fake tools, a fake root folder for /boot, /etc, /proc, /sys.
The fake tools accept only the options the real ones have (aurora-sep-cryptenroll's are from its docs) and exit 64
on anything else. No test touches a real disk, boot image, keyslot, linger setting or sudo."""
from __future__ import annotations

import getpass
import stat
import sys

import pytest

from grove_aurora import boot, unlock
from test_preflight import LUKS, ok, set_root  # noqa: F401  (the `ok` fixture: a healthy machine)

# One fake for every tool. It logs the call and fails when `fail.<tool>` (every call), `fail.<tool>.<n>` (the nth) or
# `fail.<tool>.<first argument>` exists in FAKE_DIR ("enrol" stands for the enrol call, whose first argument is the device).
# Keys are files `key.<token type>` in FAKE_DIR; the LUKS header the fake shows is made of them.
TOOL = """#!{py}
import hashlib, json, os, shutil, sys
d, root = os.environ["FAKE_DIR"], os.environ["GROVE_AURORA_ROOTFS"]
tool, a = os.path.basename(sys.argv[0]), sys.argv[1:]
def has(n): return os.path.exists(os.path.join(d, n))
def under(p): return os.path.realpath(p).startswith((os.path.realpath(root), os.path.realpath(os.environ["GROVE_AURORA_HOME"])))
def usage(): print(tool, "has no such option:", a, file=sys.stderr); sys.exit(64)
def key(t): return os.path.join(d, "key." + t)
log = open(os.path.join(d, "tools.log")).read().splitlines() if has("tools.log") else []
n = 1 + sum(1 for l in log if l.split()[0] == tool)
with open(os.path.join(d, "tools.log"), "a") as f: f.write(" ".join([tool] + a) + "\\n")
first = "enrol" if a and a[0].startswith("/dev/") else (a[0] if a else "")
if has("fail." + tool) or has("fail.%s.%d" % (tool, n)) or has("fail.%s.%s" % (tool, first)):
    if has("partial." + tool + "." + first) and tool == "aurora-sep-cryptenroll": open(key("aurora-sep"), "w").close()  # the keyslot went in before the failure
    print(tool, "failed", file=sys.stderr); sys.exit(1)
if tool == "cp" and has("partial.cp") and len(a) >= 2:  # a full /boot: part of the file is written, then it fails
    open(a[-1], "w").write("PART"); print("cp: no space left on device", file=sys.stderr); sys.exit(1)
if tool in ("mv", "cp", "rm"):
    paths = [x for x in a if not x.startswith("-")]
    if not all(under(x) for x in paths): print("OUTSIDE THE SANDBOX", a, file=sys.stderr); sys.exit(99)
    if tool == "mv" and len(a) == 2: os.replace(*a)
    elif tool == "cp" and a[:1] == ["-p"] and len(a) == 3 or tool == "cp" and len(a) == 2: shutil.copy(a[-2], a[-1])
    elif tool == "rm" and a[:1] == ["-f"] and len(a) == 2: os.path.exists(a[1]) and os.remove(a[1])
    else: usage()
elif tool == "sha256sum":
    if len(a) != 1: usage()
    print(hashlib.sha256(open(a[0], "rb").read()).hexdigest(), a[0])
elif tool == "mkinitcpio":
    if not (len(a) == 4 and a[0] == "-k" and a[2] == "-g"): usage()  # the real one has -P and -p too, never used here
    open(a[3], "w").write("NEW IMAGE")
elif tool == "lsinitcpio":
    if len(a) != 1: usage()
    print(open(os.path.join(d, "initramfs.list")).read() if has("initramfs.list") else "init\\nusr/lib/initcpio/install/aurora-sep\\ntpm2")
elif tool == "aurora-sep-cryptenroll":
    # DEV | --status DEV | --test DEV | --remove DEV | --wipe-slot=sep DEV (enrols a NEW key and removes older ones: not an `off`)
    if len(a) == 1 and a[0].startswith("/dev/") or a[:1] == ["--wipe-slot=sep"] and len(a) == 2: open(key("aurora-sep"), "w").close()
    elif a[:1] == ["--remove"] and len(a) == 2: os.path.exists(key("aurora-sep")) and os.remove(key("aurora-sep"))
    elif a[:1] == ["--test"] and len(a) == 2:
        if not os.path.exists(key("aurora-sep")) or has("key_wont_open"): print("no key opens it", file=sys.stderr); sys.exit(2)
    elif a[:1] == ["--status"] and len(a) == 2: sys.exit(0 if os.path.exists(key("aurora-sep")) else 1)
    else: usage()
elif tool == "systemd-cryptenroll":
    if a[:1] == ["--tpm2-device=auto"] and len(a) == 2: open(key("systemd-tpm2"), "w").close()
    elif a[:1] == ["--wipe-slot=tpm2"] and len(a) == 2: os.path.exists(key("systemd-tpm2")) and os.remove(key("systemd-tpm2"))
    else: usage()
elif tool == "cryptsetup":
    if a[:2] == ["luksDump", "--dump-json-metadata"] and len(a) == 3:
        types = [t for t in ("aurora-sep", "systemd-tpm2") if os.path.exists(key(t))]
        print(json.dumps({{"keyslots": {{}}, "tokens": {{str(i): {{"type": t, "keyslots": []}} for i, t in enumerate(types)}}}}))
    elif a[:3] == ["open", "--test-passphrase", "--token-only"] and len(a) == 4:
        if not os.path.exists(key("systemd-tpm2")) or has("key_wont_open"): print("no key opens it", file=sys.stderr); sys.exit(2)
    else: usage()
elif tool == "loginctl":
    p = os.path.join(root, "var/lib/systemd/linger", os.environ["USER_FOR_FAKE"])
    if a[:1] == ["enable-linger"] and len(a) == 2: open(p, "w").close()
    elif a[:1] == ["disable-linger"] and len(a) == 2: os.path.exists(p) and os.remove(p)
    else: usage()
else: usage()
"""
SUDO = """#!{py}
import os, sys
with open(os.path.join(os.environ["FAKE_DIR"], "sudo.log"), "a") as f: f.write(" ".join(sys.argv[1:]) + "\\n")
os.execvp(sys.argv[1], sys.argv[1:])
"""
MKINITCPIO_CONF = "MODULES=()\nHOOKS=(base systemd autodetect aurora-sep sd-encrypt block filesystems fsck)\n"
PRESET = "PRESETS=('default')\ndefault_image=\"/boot/initramfs-linux.img\"\n"


def _exe(path, body):
    path.write_text(body.format(py=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def hooks(box, line):
    (box.rootfs / "etc/mkinitcpio.conf").write_text(f"{line}\n")


@pytest.fixture
def box(ok, monkeypatch):  # noqa: F811
    """An encrypted root (LUKS on sda2) on an Arch-style machine: the aurora-sep hook installed and in HOOKS, a preset, the current image, linger off."""
    set_root(ok, "/dev/mapper/cryptroot", LUKS, "cryptroot UUID=abc none luks\n", hook=True)
    r = ok.rootfs
    _exe(ok.bin / "sudo", SUDO)
    for t in ("mv", "cp", "rm", "sha256sum", "mkinitcpio", "lsinitcpio", "aurora-sep-cryptenroll", "systemd-cryptenroll", "cryptsetup", "loginctl"):
        _exe(ok.bin / t, TOOL)
    monkeypatch.setenv("USER_FOR_FAKE", getpass.getuser())
    monkeypatch.setenv("GROVE_AURORA_KERNEL", "6.8.0-aurora")
    (r / "usr/lib/modules/6.8.0-aurora").mkdir(parents=True)
    (r / "usr/lib/modules/6.8.0-aurora/pkgbase").write_text("linux-aurora\n")
    (r / "etc/mkinitcpio.d").mkdir()
    (r / "etc/mkinitcpio.d/linux-aurora.preset").write_text(PRESET)
    (r / "etc/mkinitcpio.conf").write_text(MKINITCPIO_CONF)
    ok.image = r / "boot/initramfs-linux.img"
    ok.image.parent.mkdir(parents=True)
    ok.image.write_text("OLD IMAGE")
    ok.old = ok.image.with_name(ok.image.name + unlock.OLD_SUFFIX)
    ok.linger = r / "var/lib/systemd/linger" / getpass.getuser()
    ok.linger.unlink()
    ok.key = ok.fake / "key.aurora-sep"
    ok.tools = lambda: [l.split()[0] for l in ok.calls("tools.log")]
    ok.sudos = lambda: ok.calls("sudo.log")
    ok.fails = lambda *names: [(ok.fake / f"fail.{n}").write_text("") for n in names]
    return ok


def password_only(box, key="aurora-sep"):
    """The machine as it was: the old image, no key, no linger we set, nothing left over for `off`."""
    assert box.image.read_text() == "OLD IMAGE"
    assert not (box.fake / f"key.{key}").exists() and not box.linger.exists()
    assert not unlock.state_file().exists()
    assert not list(box.image.parent.glob("*grove*")) and not list(box.image.parent.glob("*.new"))


def test_status_is_read_only_and_off(box, capsys):
    assert boot.main(["unlock", "status"]) == 0
    out = capsys.readouterr().out
    assert "not turned on by grove" in out and "cryptsetup luksDump /dev/sda2" in out and "password only" not in out
    assert box.sudos() == []


def test_on_says_what_it_gives_up_and_needs_a_yes(box, capsys, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda *_: "no")
    assert boot.main(["unlock", "on"]) == 1
    out = capsys.readouterr().out
    assert "gets past the disk encryption" in out and "login screen" in out and "useless in another machine" in out
    assert box.sudos() == []
    password_only(box)


def test_ctrl_c_at_the_yes_changes_nothing(box, monkeypatch):
    def interrupt(*_):
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", interrupt)
    assert boot.main(["unlock", "on"]) == 1
    assert box.sudos() == []


@pytest.mark.parametrize("setup,why", [
    (lambda b: set_root(b, "/dev/sda2"), "not LUKS"),
    (lambda b: [(b.bin / t).unlink() for t in ("aurora-sep-cryptenroll", "systemd-cryptenroll")], "no enrol tool"),
])
def test_on_refuses_before_anything_when_it_cannot_help(box, capsys, setup, why):
    setup(box)
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert box.sudos() == [] and not unlock.state_file().exists()


def test_tpm2_needs_it_on_the_roots_own_crypttab_line(box, capsys):
    set_root(box, "/dev/mapper/cryptroot", LUKS, "cryptroot UUID=abc none luks\ncryptdata UUID=def none luks,tpm2-device=auto\n")
    (box.rootfs / "usr/share/initramfs-tools/hooks/aurora-sep").unlink()
    (box.bin / "aurora-sep-cryptenroll").unlink()
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert "crypttab" in capsys.readouterr().err and box.sudos() == []


def test_on_aurora(box, capsys):
    assert boot.main(["unlock", "on", "--yes"]) == 0
    assert box.image.read_text() == "NEW IMAGE" and box.old.read_text() == "OLD IMAGE"
    assert box.key.exists() and box.linger.exists()
    # the order: header read, built and checked to one side, then replaced, then enrolled, tested (the tool's own --test), linger last
    assert box.calls("tools.log") == [
        "cryptsetup luksDump --dump-json-metadata /dev/sda2",
        f"mkinitcpio -k 6.8.0-aurora -g {unlock.boot.home()}/" + box.calls("tools.log")[1].split("/")[-2] + "/initramfs-linux.img",
        box.calls("tools.log")[2],
        f"cp -p {box.image} {box.old}", f"cp {box.calls('tools.log')[4].split()[1]} {box.image}.new", f"mv {box.image}.new {box.image}",
        f"sha256sum {box.image}", "aurora-sep-cryptenroll /dev/sda2", "aurora-sep-cryptenroll --test /dev/sda2", "loginctl enable-linger " + getpass.getuser(),
    ]
    assert box.calls("tools.log")[2].startswith("lsinitcpio ")
    boot.main(["unlock", "status"])
    assert "unlock: on (aurora" in capsys.readouterr().out


def test_on_tpm2(box):
    set_root(box, "/dev/mapper/cryptroot", LUKS, "cryptroot UUID=abc none luks,tpm2-device=auto\n")
    (box.bin / "aurora-sep-cryptenroll").unlink()
    hooks(box, "HOOKS=(base systemd autodetect sd-encrypt block filesystems fsck)")
    assert boot.main(["unlock", "on", "--yes"]) == 0
    assert "systemd-cryptenroll --tpm2-device=auto /dev/sda2" in box.calls("tools.log")
    assert "cryptsetup open --test-passphrase --token-only /dev/sda2" in box.calls("tools.log")
    assert boot.main(["unlock", "off"]) == 0
    password_only(box, "systemd-tpm2")


def test_linger_already_on_is_left_alone(box):
    box.linger.touch()
    assert boot.main(["unlock", "on", "--yes"]) == 0
    assert "loginctl" not in box.tools()
    assert boot.main(["unlock", "off"]) == 0
    assert box.linger.exists()  # not ours to turn off


# --- the image: mkinitcpio only, and refused clearly where it is not that ---------------------

@pytest.mark.parametrize("break_it,says", [
    (lambda b: (b.bin / "mkinitcpio").unlink(), "mkinitcpio"),
    (lambda b: (b.rootfs / "usr/lib/modules/6.8.0-aurora/pkgbase").unlink(), "pkgbase"),
    (lambda b: (b.rootfs / "etc/mkinitcpio.d/linux-aurora.preset").write_text("default_uki=\"/efi/linux.efi\"\n"), "unified kernel image"),
    (lambda b: (b.rootfs / "etc/mkinitcpio.d/linux-aurora.preset").write_text("PRESETS=('default')\n"), "default_image"),
    (lambda b: hooks(b, "HOOKS=(base udev autodetect aurora-sep encrypt block filesystems)"), "systemd"),
    (lambda b: hooks(b, "HOOKS=(base systemd autodetect sd-encrypt block filesystems)"), "aurora-sep"),
    (lambda b: hooks(b, "HOOKS=(base systemd autodetect sd-encrypt aurora-sep block filesystems)"), "before sd-encrypt"),
    (lambda b: hooks(b, "HOOKS=(base systemd autodetect aurora-sep block filesystems)"), "sd-encrypt"),
])
def test_on_refuses_what_it_cannot_do_properly_and_says_why(box, capsys, break_it, says):
    break_it(box)
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert says in capsys.readouterr().err
    assert box.sudos() == [] and box.image.read_text() == "OLD IMAGE"


def test_hooks_are_never_edited(box):
    hooks(box, "HOOKS=(base systemd autodetect sd-encrypt block filesystems)")
    before = (box.rootfs / "etc/mkinitcpio.conf").read_text()
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert (box.rootfs / "etc/mkinitcpio.conf").read_text() == before


def test_hooks_plus_equals_appends_in_file_order(box):
    hooks(box, "HOOKS=(base systemd autodetect)")
    (box.rootfs / "etc/mkinitcpio.conf.d").mkdir()
    (box.rootfs / "etc/mkinitcpio.conf.d/aurora.conf").write_text("HOOKS+=(aurora-sep)\nHOOKS+=(sd-encrypt block)\n")
    assert unlock.mkinitcpio_hooks() == ["base", "systemd", "autodetect", "aurora-sep", "sd-encrypt", "block"]
    assert boot.main(["unlock", "on", "--yes"]) == 0
    # an append in the wrong order is still refused
    boot.main(["unlock", "off"])
    (box.rootfs / "etc/mkinitcpio.conf.d/aurora.conf").write_text("HOOKS+=(sd-encrypt aurora-sep)\n")
    assert boot.main(["unlock", "on", "--yes"]) == 1


def test_the_success_line_says_no_real_reboot_was_tried(box, capsys):
    assert boot.main(["unlock", "on", "--yes"]) == 0
    assert "real reboot has not been tried" in capsys.readouterr().out


def test_the_last_hooks_line_in_conf_d_wins(box):
    hooks(box, "HOOKS=(base udev)")
    (box.rootfs / "etc/mkinitcpio.conf.d").mkdir()
    (box.rootfs / "etc/mkinitcpio.conf.d/aurora.conf").write_text("HOOKS=(base systemd aurora-sep sd-encrypt)\n")
    assert boot.main(["unlock", "on", "--yes"]) == 0


# --- every failure point goes back to password only ----------------------------------------------

FAILS = ["mkinitcpio", "lsinitcpio", "cp.1", "cp.2", "mv.1", "sha256sum", "aurora-sep-cryptenroll.enrol", "aurora-sep-cryptenroll.--test", "loginctl.enable-linger"]


@pytest.mark.parametrize("fail", FAILS)
def test_every_failure_goes_back_to_password_only(box, capsys, fail):
    box.fails(fail)
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert "back to password only" in capsys.readouterr().err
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


# 1. the tool's real options: the rollback after an enrol removes the key with --remove, never --wipe
def test_the_key_is_removed_with_the_tools_own_remove(box):
    assert boot.main(["unlock", "on", "--yes"]) == 0
    assert boot.main(["unlock", "off"]) == 0
    calls = box.calls("tools.log")
    assert "aurora-sep-cryptenroll --remove /dev/sda2" in calls
    assert not any("--wipe" in c and c.startswith("aurora-sep") for c in calls)
    password_only(box)
    assert boot.main(["unlock", "off"]) == 0  # nothing to do is not an error


def test_the_fake_refuses_what_the_real_tool_does_not_have(box):
    import subprocess

    r = subprocess.run(["aurora-sep-cryptenroll", "--wipe", "/dev/sda2"], capture_output=True)
    assert r.returncode == 64


# 2. an enrol that fails after adding the keyslot: asked, not assumed
def test_a_failed_enrol_that_left_a_key_is_not_called_password_only(box, capsys):
    box.fails("aurora-sep-cryptenroll.enrol", "aurora-sep-cryptenroll.--remove")
    (box.fake / "partial.aurora-sep-cryptenroll.enrol").write_text("")
    assert boot.main(["unlock", "on", "--yes"]) == 1
    err = capsys.readouterr().err
    assert "NOT undone" in err and "key" in err
    assert box.key.exists() and unlock.state_file().exists()  # the record stays, so `off` can finish it
    (box.fake / "fail.aurora-sep-cryptenroll.--remove").unlink()
    assert boot.main(["unlock", "off"]) == 0
    password_only(box)


def test_a_failed_enrol_that_left_nothing_is_password_only(box, capsys):
    box.fails("aurora-sep-cryptenroll.enrol")
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert "back to password only" in capsys.readouterr().err
    password_only(box)


def test_when_it_cannot_tell_whether_a_key_is_left_it_does_not_say_password_only(box, capsys):
    box.fails("aurora-sep-cryptenroll.enrol")
    (box.fake / "fail.cryptsetup.luksDump.2").write_text("")  # the header read after the failed enrol
    (box.fake / "fail.cryptsetup.2").write_text("")
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert "NOT undone" in capsys.readouterr().err and unlock.state_file().exists()


# 3. a key that was there before is not ours
@pytest.mark.parametrize("backend", ["aurora", "tpm2"])
def test_an_existing_key_is_not_enrolled_again_and_off_leaves_it(box, capsys, backend):
    token = "aurora-sep"
    if backend == "tpm2":
        set_root(box, "/dev/mapper/cryptroot", LUKS, "cryptroot UUID=abc none luks,tpm2-device=auto\n")
        (box.bin / "aurora-sep-cryptenroll").unlink()
        hooks(box, "HOOKS=(base systemd sd-encrypt)")
        token = "systemd-tpm2"
    (box.fake / f"key.{token}").write_text("theirs")
    assert boot.main(["unlock", "on", "--yes"]) == 0
    assert not any(c.startswith(("aurora-sep-cryptenroll /dev", "systemd-cryptenroll")) for c in box.calls("tools.log"))
    capsys.readouterr()
    assert boot.main(["unlock", "off"]) == 0
    assert (box.fake / f"key.{token}").read_text() == "theirs"
    assert box.image.read_text() == "OLD IMAGE"
    out = capsys.readouterr().out
    assert f"a key ({backend}) that was there before still opens this disk" in out and "Password only" not in out


@pytest.mark.parametrize("fail", ["mv.1", "aurora-sep-cryptenroll.--test"])
def test_a_failed_on_with_their_key_does_not_claim_password_only(box, capsys, fail):
    box.fake.joinpath("key.aurora-sep").write_text("theirs")
    box.fails(fail)
    assert boot.main(["unlock", "on", "--yes"]) == 1
    err = capsys.readouterr().err
    assert "a key (aurora) that was there before still opens this disk" in err and "back to password only" not in err
    assert box.fake.joinpath("key.aurora-sep").read_text() == "theirs" and box.image.read_text() == "OLD IMAGE"


def test_off_with_no_record_claims_nothing(box, capsys):
    assert boot.main(["unlock", "off"]) == 0
    out = capsys.readouterr().out
    assert "grove has changed nothing" in out and "assword only" not in out


def test_an_unreadable_header_stops_before_anything_changes(box, capsys):
    box.fails("cryptsetup")
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert box.tools() == ["cryptsetup"]
    password_only(box)


# 5. a newer image than ours is left alone
def test_off_leaves_an_image_that_changed_since(box, capsys):
    assert boot.main(["unlock", "on", "--yes"]) == 0
    box.image.write_text("NEWER IMAGE FOR A NEWER KERNEL")  # a package update rebuilt it
    assert boot.main(["unlock", "off"]) == 0
    assert box.image.read_text() == "NEWER IMAGE FOR A NEWER KERNEL"
    assert "changed since" in capsys.readouterr().out
    assert not box.key.exists() and not unlock.state_file().exists()


def test_off_puts_the_old_image_back_when_it_is_still_ours(box):
    assert boot.main(["unlock", "on", "--yes"]) == 0
    assert boot.main(["unlock", "off"]) == 0
    assert box.image.read_text() == "OLD IMAGE"


# 7. Ctrl-C anywhere is a failure like any other: at every privileged call, before it runs and after it has finished
CALLS = 10  # luksDump, mkinitcpio, lsinitcpio, cp, cp, mv, sha256sum, enrol, test, enable-linger


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("k", range(1, CALLS + 1))
def test_ctrl_c_at_every_call_rolls_back(box, monkeypatch, capsys, k, when):
    real, n = unlock.subprocess.run, [0]

    def run(cmd, *a, **kw):
        n[0] += 1
        if n[0] != k:
            return real(cmd, *a, **kw)
        if when == "before":
            raise KeyboardInterrupt
        real(cmd, *a, **kw)
        raise KeyboardInterrupt

    monkeypatch.setattr(unlock.subprocess, "run", run)
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert "NOT undone" not in capsys.readouterr().err
    password_only(box)
    assert n[0] >= k  # the call that was interrupted was reached


def test_a_backup_copy_that_fails_half_way_leaves_nothing(box, capsys):
    box.touch("partial.cp")
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert "back to password only" in capsys.readouterr().err
    password_only(box)


def test_the_state_folder_need_not_exist(box, capsys):
    import shutil

    shutil.rmtree(boot.home())
    assert not boot.home().exists()
    assert boot.main(["unlock", "on", "--yes"]) == 0
    assert boot.main(["unlock", "off"]) == 0
    password_only(box)


@pytest.mark.parametrize("flags,setup,says", [
    ([], lambda b: b.linger.touch(), "was already on"),
    (["--no-linger"], lambda b: None, "not changed (off, or the login hook is not installed"),
    ([], lambda b: b.rootfs.joinpath("none").touch() or boot.main(["uninstall"]), "not changed (off, or the login hook is not installed"),
    ([], lambda b: None, "turned on"),
])
def test_the_success_line_tells_the_truth_about_linger(box, capsys, flags, setup, says):
    setup(box)
    capsys.readouterr()
    assert boot.main(["unlock", "on", "--yes", *flags]) == 0
    assert says in capsys.readouterr().out


def test_an_unreadable_record_is_reported_not_taken_for_none(box, capsys):
    boot.home().mkdir(parents=True, exist_ok=True)
    unlock.state_file().write_text("{ not json")
    assert boot.main(["unlock", "off"]) == 1
    assert "unlock.json" in capsys.readouterr().err
    assert boot.main(["unlock", "on", "--yes"]) == 1


def test_an_unreadable_boot_folder_is_said(box, monkeypatch, capsys):
    real = unlock.Path.is_file

    def is_file(self):
        if self.name == "initramfs-linux.img":
            raise PermissionError(13, "Permission denied")
        return real(self)

    monkeypatch.setattr(unlock.Path, "is_file", is_file)
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert "cannot read" in capsys.readouterr().err and box.sudos() == []


def test_a_rollback_that_fails_says_it_is_not_back(box, capsys):
    box.fails("aurora-sep-cryptenroll.--test", "mv.2")  # (mv.1 is the swap)  # the key test fails, and so does putting the old image back
    assert boot.main(["unlock", "on", "--yes"]) == 1
    assert "NOT undone" in capsys.readouterr().err
    assert unlock.state_file().exists()  # `off` can try again
    (box.fake / "fail.mv.2").unlink()
    (box.fake / "fail.aurora-sep-cryptenroll.--test").unlink()
    assert boot.main(["unlock", "off"]) == 0
    password_only(box)


def test_preflight_names_the_command(box):
    from grove_aurora import preflight

    set_root(box, "/dev/mapper/cryptroot", LUKS, "cryptroot UUID=abc none luks\n")
    (box.rootfs / "usr/share/initramfs-tools/hooks/aurora-sep").unlink()
    assert "grove boot unlock" in preflight.check_root_encryption()["detail"]
