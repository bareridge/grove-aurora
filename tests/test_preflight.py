from __future__ import annotations

import getpass
import json
import sys

import pytest

from grove_aurora import boot, preflight, track

SHOW = "RuntimeWatchdogUSec=30s\nRebootWatchdogUSec=10min\n"
SHOW_USEC = "RuntimeWatchdogUSec=30000000\nRebootWatchdogUSec=600000000\n"


@pytest.fixture
def ok(lab, tmp_path, monkeypatch):
    """Everything in place: hook installed, a watchdog, systemd's watchdogs on, network, herdr, space."""
    sysroot = tmp_path / "sys"
    (sysroot / "class" / "watchdog" / "watchdog0").mkdir(parents=True)
    monkeypatch.setattr(preflight.sys, "platform", "linux")  # the Linux checks, whatever runs the suite
    monkeypatch.setenv("GROVE_AURORA_SYS", str(sysroot))
    assert boot.main(["install"]) == 0
    lab.touch("systemctl_show", SHOW_USEC)
    lab.touch("server_up")
    monkeypatch.setattr(boot, "network_up", lambda: True)
    monkeypatch.setattr(preflight.shutil, "disk_usage", lambda p: type("U", (), {"free": 50 << 30})())
    lab.sysroot = sysroot
    lab.rootfs = tmp_path / "rootfs"
    set_root(lab, "/dev/sda2")
    (lab.rootfs / "var/lib/systemd/linger").mkdir(parents=True)
    (lab.rootfs / "var/lib/systemd/linger" / getpass.getuser()).touch()
    return lab


def set_root(lab, source, luks=None, crypttab=None, hook=False):
    """The root mount, with /sys/class/block/<dm>/dm/{name,uuid} for each device-mapper device in `luks` ({dm: (name, uuid, slaves)})."""
    (lab.rootfs / "proc").mkdir(parents=True, exist_ok=True)
    (lab.rootfs / "proc/mounts").write_text(f"{source} / ext4 rw 0 0\nproc /proc proc rw 0 0\n")
    for dm, (name, uuid, slaves) in (luks or {}).items():
        d = lab.sysroot / "class/block" / dm
        (d / "dm").mkdir(parents=True, exist_ok=True)
        (d / "dm/name").write_text(name + "\n")
        (d / "dm/uuid").write_text(uuid + "\n")
        (d / "slaves").mkdir(exist_ok=True)
        for s in slaves:
            (d / "slaves" / s).mkdir(exist_ok=True)
            (lab.sysroot / "class/block" / s).mkdir(exist_ok=True)
    (lab.rootfs / "etc").mkdir(exist_ok=True)
    if crypttab is not None:
        (lab.rootfs / "etc/crypttab").write_text(crypttab)
    if hook:
        (lab.rootfs / "usr/share/initramfs-tools/hooks").mkdir(parents=True, exist_ok=True)
        (lab.rootfs / "usr/share/initramfs-tools/hooks/aurora-sep").write_text("#!/bin/sh\n")


def by_name(capsys=None):
    return {c["name"]: c for c in preflight.run_checks(None)}


def test_all_pass(ok, capsys):
    assert boot.main(["preflight", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and {c["status"] for c in out["checks"]} == {"pass"}


def test_text_output(ok, capsys):
    assert boot.main(["preflight"]) == 0
    assert "all pass" in capsys.readouterr().out


def test_no_hook_fails(ok):
    boot.main(["uninstall"])
    assert by_name()["hook"]["status"] == "fail"


def test_hook_not_enabled_fails(ok):
    ok.touch("not_enabled")
    c = by_name()["hook"]
    assert c["status"] == "fail" and "not enabled" in c["detail"]


def test_no_watchdog_device_fails(ok):
    (ok.sysroot / "class" / "watchdog" / "watchdog0").rmdir()
    assert by_name()["watchdog-device"]["status"] == "fail"


def test_systemd_watchdog_off_warns(ok):
    ok.touch("systemctl_show", "RuntimeWatchdogUSec=0\nRebootWatchdogUSec=infinity\n")
    c = by_name()
    assert c["systemd-runtime-watchdog"]["status"] == c["systemd-reboot-watchdog"]["status"] == "warn"


def test_systemctl_without_answer_warns(ok):
    (ok.fake / "systemctl_show").unlink()
    ok.touch("systemctl_show", "")
    assert by_name()["systemd-runtime-watchdog"]["status"] == "warn"


def test_only_reads_systemd(ok):
    before = len(ok.calls("systemctl.log"))
    boot.main(["preflight"])
    calls = ok.calls("systemctl.log")[before:]
    assert calls
    assert all(c.startswith(("show", "--user is-enabled")) for c in calls)


def test_network_down_fails(ok, monkeypatch):
    monkeypatch.setattr(boot, "network_up", lambda: False)
    assert by_name()["network"]["status"] == "fail"


def test_herdr_not_running_warns(ok):
    (ok.fake / "server_up").unlink()
    assert by_name()["herdr"]["status"] == "warn"


@pytest.mark.parametrize("free,status", [(50 << 30, "pass"), (500 << 20, "warn"), (10 << 20, "fail")])
def test_space(ok, monkeypatch, free, status):
    monkeypatch.setattr(preflight.shutil, "disk_usage", lambda p: type("U", (), {"free": free})())
    assert by_name()["home-space"]["status"] == status


def test_no_crash_loop_recorded_passes(ok):
    assert by_name()["crash-loop"]["status"] == "pass"


def test_recorded_crash_loop_fails(ok, capsys):
    rec = track.empty()
    rec["crash_loop"] = {"boots": 3, "minutes": 15, "detected_at": "2026-12-18 08:00:00", "boot_id": "b3"}
    boot.save_record(rec)
    c = by_name()["crash-loop"]
    assert c["status"] == "fail" and "3 boots within 15 minutes" in c["detail"]
    assert boot.main(["preflight"]) == 1
    boot.main(["clear"])
    assert by_name()["crash-loop"]["status"] == "pass"


def write_extra(lab, checks):
    (lab.wt / preflight.EXTRA_FILE).write_text(json.dumps({"checks": checks}))


def test_extra_checks_from_the_repo(ok, capsys):
    py = "import sys; print('hello'); sys.exit(%d)"
    write_extra(ok, [{"name": "a", "command": [sys.executable, "-c", py % 0]},
                     {"name": "b", "command": [sys.executable, "-c", py % 2]},
                     {"name": "c", "command": [sys.executable, "-c", py % 1]},
                     {"name": "d", "command": ["no-such-command"]},
                     {"name": "e"}])
    c = {x["name"]: x["status"] for x in preflight.run_checks(ok.wt)}
    assert [c[f"extra-{n}"] for n in "abcd"] == ["pass", "warn", "fail", "fail"]
    assert c["extra-5"] == "fail"
    assert boot.main(["preflight"]) == 1  # the worktree is the cwd


def test_unreadable_extra_file_fails(ok):
    (ok.wt / preflight.EXTRA_FILE).write_text("{")
    assert by_name_wt(ok)[preflight.EXTRA_FILE]["status"] == "fail"


def by_name_wt(lab):
    return {c["name"]: c for c in preflight.run_checks(lab.wt)}


def test_arm_hints_when_preflight_would_fail(ok, capsys):
    (ok.sysroot / "class" / "watchdog" / "watchdog0").rmdir()
    assert boot.main(["arm"]) == 0
    assert "Preflight would fail (watchdog-device)" in capsys.readouterr().err
    assert (ok.state / "boot.json").exists()


def test_arm_preflight_refuses_on_fail(ok, capsys):
    (ok.sysroot / "class" / "watchdog" / "watchdog0").rmdir()
    assert boot.main(["arm", "--preflight"]) == 1
    assert "not armed" in capsys.readouterr().err
    assert not (ok.state / "boot.json").exists()


def test_arm_preflight_arms_when_green(ok):
    assert boot.main(["arm", "--preflight"]) == 0
    assert (ok.state / "boot.json").exists()


def test_arm_without_preflight_unchanged_when_green(ok, capsys):
    assert boot.main(["arm"]) == 0
    assert "Preflight" not in capsys.readouterr().err


def test_macos_skips_the_linux_only_checks(ok, monkeypatch, capsys):
    monkeypatch.setattr(preflight.sys, "platform", "darwin")
    # Nothing of Linux there: no /sys tree, no systemd watchdog answers.
    (ok.sysroot / "class" / "watchdog" / "watchdog0").rmdir()
    ok.touch("systemctl_show", "")
    before = len(ok.calls("systemctl.log"))
    c = by_name()
    assert c["watchdog-device"]["status"] == c["systemd-watchdog"]["status"] == "n/a"
    assert "systemd-runtime-watchdog" not in c
    assert not any(x.startswith("show") for x in ok.calls("systemctl.log")[before:])
    assert boot.main(["preflight"]) == 0
    out = capsys.readouterr().out
    assert "n/a" in out and "not applicable here" in out


LUKS = {"dm-0": ("cryptroot", "CRYPT-LUKS2-abc-cryptroot", ["sda2"])}


def test_plain_root_passes(ok):
    c = by_name()["root-encryption"]
    assert c["status"] == "pass" and "not encrypted" in c["detail"]


def test_encrypted_root_with_a_passphrase_warns(ok):
    set_root(ok, "/dev/mapper/cryptroot", LUKS, "cryptroot UUID=abc none luks\n")
    c = by_name()["root-encryption"]
    assert c["status"] == "warn" and "wait for a person" in c["detail"]
    assert boot.main(["preflight"]) == 0  # a warn, not a fail: nothing that worked before refuses


def test_lvm_on_luks_is_encrypted(ok):
    luks = {**LUKS, "dm-1": ("vg-root", "LVM-xyz", ["dm-0"])}
    set_root(ok, "/dev/mapper/vg-root", luks, "cryptroot UUID=abc none luks\n")
    assert by_name()["root-encryption"]["status"] == "warn"


def test_tpm2_in_crypttab_opens_by_itself(ok):
    set_root(ok, "/dev/mapper/cryptroot", LUKS, "cryptroot UUID=abc none luks,tpm2-device=auto\n")
    c = by_name()["root-encryption"]
    assert c["status"] == "pass" and "tpm2" in c["detail"]


def test_aurora_hook_opens_by_itself(ok):
    set_root(ok, "/dev/mapper/cryptroot", LUKS, "cryptroot UUID=abc none luks\n", hook=True)
    c = by_name()["root-encryption"]
    assert c["status"] == "pass" and "aurora-sep" in c["detail"]


def test_unreadable_mounts_warns(ok):
    (ok.rootfs / "proc/mounts").unlink()
    assert by_name()["root-encryption"]["status"] == "warn"


def test_no_linger_warns(ok):
    (ok.rootfs / "var/lib/systemd/linger" / getpass.getuser()).unlink()
    c = by_name()["linger"]
    assert c["status"] == "warn" and "login" in c["detail"]
    assert boot.main(["preflight"]) == 0


def test_linger_passes(ok):
    assert by_name()["linger"]["status"] == "pass"


def test_new_checks_run_nothing(ok, monkeypatch):
    def no(*a, **k):
        raise AssertionError(f"started a process: {a}")

    monkeypatch.setattr(preflight.subprocess, "run", no)
    set_root(ok, "/dev/mapper/cryptroot", LUKS, "cryptroot UUID=abc none luks\n")
    preflight.check_root_encryption(), preflight.check_linger()


def test_commented_tpm2_line_does_not_count(ok):
    set_root(ok, "/dev/mapper/cryptroot", LUKS, "#cryptroot UUID=abc none luks,tpm2-device=auto\ncryptroot UUID=abc none luks\n")
    assert by_name()["root-encryption"]["status"] == "warn"


def test_tpm2_data_volume_does_not_count(ok):
    set_root(ok, "/dev/mapper/cryptroot", LUKS, "cryptroot UUID=abc none luks\ncryptdata UUID=def none luks,tpm2-device=auto\n")
    assert by_name()["root-encryption"]["status"] == "warn"


def test_tpm2_on_the_roots_own_line_counts_under_lvm(ok):
    luks = {**LUKS, "dm-1": ("vg-root", "LVM-xyz", ["dm-0"])}
    set_root(ok, "/dev/mapper/vg-root", luks, "cryptdata UUID=def none luks\ncryptroot UUID=abc none luks,tpm2-device=auto\n")
    assert by_name()["root-encryption"]["status"] == "pass"


def test_unreadable_crypttab_says_so(ok):
    set_root(ok, "/dev/mapper/cryptroot", LUKS)
    (ok.rootfs / "etc/crypttab").unlink(missing_ok=True)
    c = by_name()["root-encryption"]
    assert c["status"] == "warn" and "could not be read" in c["detail"]


@pytest.mark.parametrize("source", ["/dev/root", "overlay", "/dev/mapper/not-listed"])
def test_an_unrecognised_root_is_unknown_not_unencrypted(ok, source):
    set_root(ok, source)
    c = by_name()["root-encryption"]
    assert c["status"] == "warn" and "unknown" in c["detail"]
