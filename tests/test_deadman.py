from __future__ import annotations

import json
import os
import stat
import subprocess
import sys

import pytest

from grove_aurora import boot, cli, deadman

RECORDER_SCRIPT = (
    "import json, os, sys; "
    "p = sys.argv[1]; "
    "rec = {'argv': sys.argv[2:], 'env': {k: v for k, v in os.environ.items() if k.startswith('GROVE_AURORA_DEADMAN_')}}; "
    "open(p, 'a', encoding='utf-8').write(json.dumps(rec) + '\\n')"
)


def write_config(lab, **cfg) -> None:
    (lab.state / "deadman.config.json").write_text(json.dumps(cfg), encoding="utf-8")


def recorder_cmd(lab, log_name: str, *extra: str) -> list[str]:
    return [sys.executable, "-c", RECORDER_SCRIPT, str(lab.fake / log_name), *extra]


def read_records(lab, log_name: str) -> list[dict]:
    p = lab.fake / log_name
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()]


def setup_verified(lab, monkeypatch, *, network_ok: bool = True, with_hooks: bool = False) -> None:
    cfg: dict = {"recovery_command": recorder_cmd(lab, "recover.log", "recover")}
    if with_hooks:
        cfg["arm_command"] = recorder_cmd(lab, "arm.log", "arm", "{minutes}")
        cfg["cancel_command"] = recorder_cmd(lab, "cancel.log", "cancel")
    write_config(lab, **cfg)
    monkeypatch.setattr(boot, "network_up", lambda: network_ok)
    assert boot.main(["deadman", "verify"]) == 0


def reboot(monkeypatch, new: str = "boot-2") -> None:
    monkeypatch.setenv("GROVE_AURORA_BOOT_ID", new)


# --- verified gate & config validation -----------------------------------------------------

def test_arm_refuses_without_config(lab, capsys):
    assert boot.main(["deadman", "arm", "--minutes", "5"]) == 1
    assert "not configured" in capsys.readouterr().err
    assert not (lab.state / "deadman.json").exists()


@pytest.mark.parametrize("bad_cfg", [
    {},
    {"recovery_command": []},
    {"recovery_command": "echo hi"},
    {"recovery_command": [123]},
    {"recovery_command": ["   "]},
])
def test_arm_refuses_invalid_recovery_command(lab, capsys, bad_cfg):
    write_config(lab, **bad_cfg)
    assert boot.main(["deadman", "arm", "--minutes", "5"]) == 1
    assert "recovery_command" in capsys.readouterr().err
    assert not (lab.state / "deadman.json").exists()


def test_arm_refuses_on_unverified_machine(lab, capsys):
    write_config(lab, recovery_command=recorder_cmd(lab, "recover.log"))
    assert boot.main(["deadman", "arm", "--minutes", "5"]) == 1
    assert "not been verified" in capsys.readouterr().err
    assert not (lab.state / "deadman.json").exists()


def test_verify_runs_recovery_command_and_enables_arm(lab, capsys):
    write_config(lab, recovery_command=recorder_cmd(lab, "recover.log"))
    assert boot.main(["deadman", "verify"]) == 0
    recs = read_records(lab, "recover.log")
    assert len(recs) == 1
    assert recs[0]["env"]["GROVE_AURORA_DEADMAN_VERIFY"] == "1"
    assert "verified" in capsys.readouterr().out
    assert boot.main(["deadman", "arm", "--minutes", "10"]) == 0
    assert (lab.state / "deadman.json").exists()


def test_verify_failure_leaves_machine_unverified(lab, capsys):
    write_config(lab, recovery_command=[sys.executable, "-c", "import sys; print('boom', file=sys.stderr); sys.exit(1)"])
    assert boot.main(["deadman", "verify"]) == 1
    assert "boom" in capsys.readouterr().err
    assert not (lab.state / "deadman.verified.json").exists()
    assert boot.main(["deadman", "arm", "--minutes", "5"]) == 1
    assert not (lab.state / "deadman.json").exists()


def test_verify_missing_executable_fails(lab, capsys):
    write_config(lab, recovery_command=["/no/such/recovery-binary"])
    assert boot.main(["deadman", "verify"]) == 1
    assert "could not run" in capsys.readouterr().err
    assert not (lab.state / "deadman.verified.json").exists()


def test_verify_record_checks_executable_exists_and_allows_arm(lab, capsys):
    write_config(lab, recovery_command=["/no/such/recovery-binary"])
    assert boot.main(["deadman", "verify", "--record"]) == 1
    assert "not found" in capsys.readouterr().err
    write_config(lab, recovery_command=recorder_cmd(lab, "recover.log"))
    assert boot.main(["deadman", "verify", "--record"]) == 0
    assert read_records(lab, "recover.log") == []  # --record does not execute the command
    v = json.loads((lab.state / "deadman.verified.json").read_text(encoding="utf-8"))
    assert v["method"] == "recorded"
    assert boot.main(["deadman", "arm", "--minutes", "5"]) == 0


def test_arm_refuses_if_recovery_command_changed_after_verify(lab, monkeypatch, capsys):
    setup_verified(lab, monkeypatch)
    write_config(lab, recovery_command=recorder_cmd(lab, "recover2.log", "other"))
    assert boot.main(["deadman", "arm", "--minutes", "5"]) == 1
    assert "changed since last verification" in capsys.readouterr().err
    assert not (lab.state / "deadman.json").exists()


def test_arm_refuses_if_machine_id_differs_from_verification(lab, monkeypatch, capsys):
    setup_verified(lab, monkeypatch)
    monkeypatch.setenv("GROVE_AURORA_MACHINE_ID", "other-machine")
    assert boot.main(["deadman", "arm", "--minutes", "5"]) == 1
    assert "different machine" in capsys.readouterr().err
    assert not (lab.state / "deadman.json").exists()


# --- arm / status / cancel -----------------------------------------------------------------

def test_arm_writes_state_with_mode_600_and_clears_stale_fired(lab, clock, monkeypatch, capsys):
    setup_verified(lab, monkeypatch)
    (lab.state / "deadman.fired.json").write_text("{}", encoding="utf-8")
    capsys.readouterr()
    assert boot.main(["deadman", "arm", "--minutes", "10"]) == 0
    state_path = lab.state / "deadman.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["minutes"] == 10
    assert state["boot_id"] == "boot-1"
    assert state["deadline_ts"] == state["armed_ts"] + 600
    assert not (lab.state / "deadman.fired.json").exists()
    if os.name == "posix":
        assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    assert "Deadman armed for 10m" in capsys.readouterr().out


@pytest.mark.parametrize("minutes", ["0", "-5"])
def test_arm_rejects_non_positive_minutes(lab, monkeypatch, capsys, minutes):
    setup_verified(lab, monkeypatch)
    assert boot.main(["deadman", "arm", "--minutes", minutes]) == 1
    assert "positive integer" in capsys.readouterr().err
    assert not (lab.state / "deadman.json").exists()


def test_status_text_and_json_are_read_only(lab, clock, monkeypatch, capsys):
    setup_verified(lab, monkeypatch)
    capsys.readouterr()
    assert boot.main(["deadman", "status", "--json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["armed"] is False and d["verified"] is True and d["network"]["status"] == "pass"

    assert boot.main(["deadman", "arm", "--minutes", "10"]) == 0
    capsys.readouterr()
    boot.main(["status"])
    assert "deadman: armed for 10m" in capsys.readouterr().out

    clock.advance(601)  # expired with no good mark
    assert boot.main(["deadman", "status", "--json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["armed"] is True and d["expired"] is True and d["would_fire"] is True and d["rebooted"] is False
    # status must never fire or clear state
    assert (lab.state / "deadman.json").exists()
    assert len(read_records(lab, "recover.log")) == 1  # only the initial verify call

    boot.main(["deadman", "status"])
    text = capsys.readouterr().out
    assert "armed: 10m" in text and "would fire on next check" in text


def test_cancel_removes_state_and_runs_cancel_command(lab, clock, monkeypatch, capsys):
    setup_verified(lab, monkeypatch, with_hooks=True)
    assert boot.main(["deadman", "arm", "--minutes", "15"]) == 0
    arm_recs = read_records(lab, "arm.log")
    assert len(arm_recs) == 1 and arm_recs[0]["argv"] == ["arm", "15"]
    assert arm_recs[0]["env"]["GROVE_AURORA_DEADMAN_MINUTES"] == "15"

    capsys.readouterr()
    assert boot.main(["deadman", "cancel"]) == 0
    assert "Deadman cancelled." in capsys.readouterr().out
    assert not (lab.state / "deadman.json").exists()
    cancel_recs = read_records(lab, "cancel.log")
    assert len(cancel_recs) == 1 and cancel_recs[0]["argv"] == ["cancel"]
    fired = json.loads((lab.state / "deadman.fired.json").read_text(encoding="utf-8"))
    assert fired["result"] == "cancelled"

    capsys.readouterr()
    assert boot.main(["deadman", "cancel"]) == 0
    assert "not armed" in capsys.readouterr().out


def test_arm_command_failure_fails_closed(lab, clock, monkeypatch, capsys):
    write_config(
        lab,
        recovery_command=recorder_cmd(lab, "recover.log"),
        arm_command=[sys.executable, "-c", "import sys; print('no timer', file=sys.stderr); sys.exit(1)"],
    )
    assert boot.main(["deadman", "verify"]) == 0
    assert boot.main(["deadman", "arm", "--minutes", "5"]) == 1
    assert "arm_command failed" in capsys.readouterr().err
    assert not (lab.state / "deadman.json").exists()


# --- fire conditions: timeout vs network failure -------------------------------------------

def test_before_deadline_does_not_fire(lab, clock, monkeypatch):
    setup_verified(lab, monkeypatch, network_ok=False)
    assert boot.main(["deadman", "arm", "--minutes", "5"]) == 0
    clock.advance(299)
    res = deadman.check_once()
    assert res["action"] == "waiting" and res["armed"] is True and res["network_ok"] is False
    assert (lab.state / "deadman.json").exists()
    assert len(read_records(lab, "recover.log")) == 1  # only verify


def test_timeout_fires_even_when_network_is_up(lab, clock, monkeypatch, capsys):
    setup_verified(lab, monkeypatch, network_ok=True)
    assert boot.main(["deadman", "arm", "--minutes", "5"]) == 0
    clock.advance(300)
    capsys.readouterr()
    assert boot.main(["deadman", "check", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["action"] == "fired" and res["reasons"] == ["timeout"]
    assert not (lab.state / "deadman.json").exists()
    recs = read_records(lab, "recover.log")
    assert len(recs) == 2  # verify + fire
    assert recs[1]["env"]["GROVE_AURORA_DEADMAN_REASON"] == "timeout"
    assert recs[1]["env"]["GROVE_AURORA_DEADMAN_MINUTES"] == "5"
    # Second check is a no-op (one-shot).
    assert deadman.check_once()["action"] == "none"
    assert len(read_records(lab, "recover.log")) == 2


def test_stale_good_mark_from_before_arm_does_not_suppress_timeout(lab, clock, monkeypatch):
    setup_verified(lab, monkeypatch, network_ok=True)
    boot.mark_ok()
    clock.advance(5)
    assert boot.main(["deadman", "arm", "--minutes", "5"]) == 0
    clock.advance(300)
    res = deadman.check_once()
    assert res["action"] == "fired" and res["reasons"] == ["timeout"]


def test_network_failure_fires_even_with_good_mark(lab, clock, monkeypatch):
    setup_verified(lab, monkeypatch, network_ok=True)
    assert boot.main(["deadman", "arm", "--minutes", "5"]) == 0
    reboot(monkeypatch, "boot-2")
    boot.mark_ok()
    monkeypatch.setattr(boot, "network_up", lambda: False)
    clock.advance(300)
    res = deadman.check_once()
    assert res["action"] == "fired" and res["reasons"] == ["network"]
    recs = read_records(lab, "recover.log")
    assert len(recs) == 2
    assert recs[1]["env"]["GROVE_AURORA_DEADMAN_REASON"] == "network"
    assert recs[1]["env"]["GROVE_AURORA_DEADMAN_BOOT_ID"] == "boot-2"


def test_timeout_and_network_failure_report_both_reasons(lab, clock, monkeypatch):
    setup_verified(lab, monkeypatch, network_ok=False)
    assert boot.main(["deadman", "arm", "--minutes", "5"]) == 0
    clock.advance(300)
    res = deadman.check_once()
    assert res["action"] == "fired" and res["reasons"] == ["timeout", "network"]
    recs = read_records(lab, "recover.log")
    assert recs[1]["env"]["GROVE_AURORA_DEADMAN_REASON"] == "timeout,network"


def test_good_mark_and_network_up_cancels_without_firing(lab, clock, monkeypatch):
    setup_verified(lab, monkeypatch, network_ok=True, with_hooks=True)
    assert boot.main(["deadman", "arm", "--minutes", "5"]) == 0
    reboot(monkeypatch, "boot-2")
    boot.mark_ok()
    res = deadman.check_once()
    assert res["action"] == "cancelled"
    assert not (lab.state / "deadman.json").exists()
    assert len(read_records(lab, "recover.log")) == 1  # only verify, never fired
    assert len(read_records(lab, "cancel.log")) == 1


def test_watch_fires_when_deadline_expires(lab, clock, monkeypatch, capsys):
    setup_verified(lab, monkeypatch, network_ok=True)
    assert boot.main(["deadman", "arm", "--minutes", "1"]) == 0
    capsys.readouterr()
    assert boot.main(["deadman", "watch", "--poll", "15"]) == 0
    assert "fired" in capsys.readouterr().out
    assert len(read_records(lab, "recover.log")) == 2


def test_watch_exits_early_when_healthy(lab, clock, monkeypatch):
    setup_verified(lab, monkeypatch, network_ok=True)
    assert boot.main(["deadman", "arm", "--minutes", "5"]) == 0
    reboot(monkeypatch, "boot-2")
    boot.mark_ok()
    res = deadman.watch(poll=10)
    assert res["action"] == "cancelled"
    assert len(read_records(lab, "recover.log")) == 1


@pytest.mark.parametrize("content", ["not json", "[]", '{"minutes": 5}', '{"minutes": -1, "armed_ts": 0, "deadline_ts": 10, "boot_id": "b", "armed_at": "x", "deadline_at": "y", "recovery_command": ["echo"]}'])
def test_malformed_state_never_fires(lab, clock, monkeypatch, content):
    (lab.state / "deadman.json").write_text(content, encoding="utf-8")
    assert deadman.load_armed() is None
    assert deadman.check_once()["action"] == "none"


def test_two_checks_fire_at_most_once(lab, clock, monkeypatch):
    setup_verified(lab, monkeypatch, network_ok=True)
    assert boot.main(["deadman", "arm", "--minutes", "1"]) == 0
    clock.advance(60)
    first, second = deadman.check_once(), deadman.check_once()
    assert first["action"] == "fired" and second["action"] == "none"
    assert len(read_records(lab, "recover.log")) == 2


# --- unprivileged command execution --------------------------------------------------------

@pytest.mark.parametrize("wrapper", ["sudo", "/usr/bin/sudo", "su", "doas", "pkexec"])
@pytest.mark.parametrize("field", ["recovery_command", "arm_command", "cancel_command"])
def test_rejects_privileged_wrappers(lab, monkeypatch, capsys, wrapper, field):
    cfg = {"recovery_command": recorder_cmd(lab, "recover.log")}
    cfg[field] = [wrapper, "reboot"]
    write_config(lab, **cfg)
    assert boot.main(["deadman", "verify"]) == 1
    assert "unprivileged" in capsys.readouterr().err
    assert not (lab.state / "deadman.verified.json").exists()


def test_executes_owner_command_directly_without_shell_or_reboot(lab, clock, monkeypatch):
    cmd = [sys.executable, "-c", "print('owner-recovery')"]
    write_config(lab, recovery_command=cmd)
    monkeypatch.setattr(boot, "network_up", lambda: True)
    seen = []
    real_run = subprocess.run

    def spy(argv, *args, **kwargs):
        seen.append((argv, kwargs.get("shell", False)))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(deadman.subprocess, "run", spy)
    assert boot.main(["deadman", "verify"]) == 0
    assert boot.main(["deadman", "arm", "--minutes", "1"]) == 0
    clock.advance(60)
    res = deadman.check_once()
    assert res["action"] == "fired"
    assert seen == [(cmd, False), (cmd, False)]
    for argv, shell in seen:
        assert shell is False
        assert argv[0] not in ("sudo", "su", "doas", "pkexec", "reboot", "shutdown", "systemctl")


# --- resume cancellation -------------------------------------------------------------------

def test_resume_cancels_deadman_when_preflight_network_passes(lab, clock, monkeypatch):
    setup_verified(lab, monkeypatch, network_ok=True, with_hooks=True)
    assert boot.main(["arm", "--prompt", "check kernel"]) == 0
    assert boot.main(["deadman", "arm", "--minutes", "10"]) == 0
    reboot(monkeypatch, "boot-2")
    lab.touch("server_up")
    assert boot.main(["run", "--timeout", "60"]) == 0
    assert not (lab.state / "deadman.json").exists()
    fired = json.loads((lab.state / "deadman.fired.json").read_text(encoding="utf-8"))
    assert fired["result"] == "cancelled"
    assert "resume" in fired["detail"]
    assert len(read_records(lab, "cancel.log")) == 1


def test_resume_keeps_deadman_armed_when_preflight_network_fails(lab, clock, monkeypatch):
    setup_verified(lab, monkeypatch, network_ok=True, with_hooks=True)
    assert boot.main(["arm", "--prompt", "check kernel"]) == 0
    assert boot.main(["deadman", "arm", "--minutes", "10"]) == 0
    reboot(monkeypatch, "boot-2")
    lab.touch("server_up")
    monkeypatch.setattr(boot, "network_up", lambda: False)
    assert boot.main(["run", "--no-network-check", "--timeout", "60"]) == 0
    assert (lab.state / "deadman.json").exists()
    assert read_records(lab, "cancel.log") == []


def test_resume_keeps_deadman_armed_when_delivery_fails(lab, clock, monkeypatch):
    setup_verified(lab, monkeypatch, network_ok=True, with_hooks=True)
    assert boot.main(["arm", "--prompt", "check kernel"]) == 0
    assert boot.main(["deadman", "arm", "--minutes", "10"]) == 0
    reboot(monkeypatch, "boot-2")
    lab.touch("server_up")
    lab.touch("fail_msg", "grove: No worktree")
    assert boot.main(["run", "--timeout", "60"]) == 1
    assert (lab.state / "deadman.json").exists()
    assert read_records(lab, "cancel.log") == []


def test_plugin_entry_point_runs_deadman_status(lab, capsys):
    code = cli.main(["grove-plugin", "run", "boot", "deadman", "status", "--json"])
    assert code == 0
    d = json.loads(capsys.readouterr().out)
    assert d["armed"] is False and "network" in d
