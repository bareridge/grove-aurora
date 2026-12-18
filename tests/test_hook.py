from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from grove_aurora import boot, hook


def test_install_systemd_writes_a_user_unit_and_enables_it(lab):
    assert boot.main(["install", "--method", "systemd"]) == 0
    unit = lab.config / "systemd" / "user" / "grove-aurora-boot.service"
    text = unit.read_text(encoding="utf-8")
    assert "WantedBy=default.target" in text
    # the plugin is the unit's main process (not grove with the plugin as a child), told to run `boot run`
    assert f"ExecStart={sys.executable} -m grove_aurora grove-plugin run boot run\n" in text
    assert f'Environment="GROVE_AURORA_GROVE={lab.bin / "grove"}"' in text
    assert "Type=oneshot" in text and f'Environment="PATH={lab.bin}' in text
    # user level only, enabled but not started, no sudo anywhere
    assert lab.calls("systemctl.log") == ["--user daemon-reload", "--user enable grove-aurora-boot.service"]
    assert hook.status() == {"installed": True, "method": "systemd", "path": str(unit)}
    assert boot.status_data()["hook"]["installed"]


def test_install_autostart(lab):
    assert boot.main(["install", "--method", "autostart"]) == 0
    entry = lab.config / "autostart" / "grove-aurora-boot.desktop"
    assert f"Exec={lab.bin / 'grove'} boot run" in entry.read_text(encoding="utf-8")
    assert lab.calls("systemctl.log") == []
    assert hook.status()["method"] == "autostart"


def test_auto_picks_autostart_without_systemctl(lab):
    (lab.bin / "systemctl").unlink()
    boot.main(["install"])
    assert hook.status()["method"] == "autostart"


def test_auto_picks_systemd_with_systemctl(lab):
    boot.main(["install"])
    assert hook.status()["method"] == "systemd"


def test_install_needs_grove(lab, capsys):
    (lab.bin / "grove").unlink()
    assert boot.main(["install"]) == 1 and "grove is not on PATH" in capsys.readouterr().err
    assert not hook.status()["installed"]


def test_install_reports_a_systemctl_failure(lab, capsys):
    (lab.bin / "systemctl").write_text("#!/bin/sh\necho 'no user bus' >&2\nexit 1\n", encoding="utf-8")
    assert boot.main(["install", "--method", "systemd"]) == 1
    assert "no user bus" in capsys.readouterr().err


def test_uninstall_removes_what_install_made(lab, capsys):
    boot.main(["install", "--method", "systemd"])
    boot.main(["install", "--method", "autostart"])
    assert boot.main(["uninstall"]) == 0
    assert not hook.status()["installed"]
    assert lab.calls("systemctl.log")[-2:] == ["--user disable grove-aurora-boot.service", "--user daemon-reload"]
    capsys.readouterr()
    boot.main(["uninstall"])
    assert "No hook was installed" in capsys.readouterr().out


def test_paths_with_spaces_and_specials_are_quoted():
    unit = hook.render_unit("/opt/my tools/grove", "/a b:/c%d", ["/opt/my tools/grove-aurora"])
    assert 'ExecStart="/opt/my tools/grove-aurora" grove-plugin run boot run' in unit and 'Environment="PATH=/a b:/c%%d"' in unit
    assert 'Exec="/opt/my tools/grove" boot run' in hook.render_desktop("/opt/my tools/grove")
    assert "Exec=\"/opt/\\$x/grove\" boot run" in hook.render_desktop("/opt/$x/grove")


def test_the_sandbox_never_reaches_a_real_systemctl(lab):
    assert Path(shutil.which("systemctl")).parent == lab.bin


def test_the_unit_leaves_herdr_and_the_agent_running_when_it_exits(lab):
    """KillMode=control-group (the default) would kill herdr and the restored workspace the moment
    `grove boot run` exits; only the main process is the unit's to stop."""
    boot.main(["install", "--method", "systemd"])
    service = (lab.config / "systemd" / "user" / "grove-aurora-boot.service").read_text(encoding="utf-8")
    assert "[Service]\nType=oneshot\n" in service
    assert "\nKillMode=process\n" in service and "KillMode=control-group" not in service


def test_the_unit_runs_grove_aurora_when_it_is_on_path(lab):
    exe = lab.bin / "grove-aurora"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    boot.main(["install", "--method", "systemd"])
    service = (lab.config / "systemd" / "user" / "grove-aurora-boot.service").read_text(encoding="utf-8")
    assert f"ExecStart={exe} grove-plugin run boot run\n" in service
