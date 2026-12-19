from __future__ import annotations

import json
import stat
import sys

import pytest

from grove_aurora import boot, deadman, plan, preflight
from test_deadman import setup_verified, read_records

STEPS = [
    {"id": "s1", "title": "first", "boot": "kernel A", "check": "dmesg is clean", "pass": "no errors"},
    {"id": "s2", "boot": "kernel B", "check": "wifi up", "pass": "ping works", "deadman_minutes": 7},
]


@pytest.fixture
def pl(lab, monkeypatch):
    (lab.wt / plan.PLAN_FILE).write_text(json.dumps({"boots": STEPS}), encoding="utf-8")
    setup_verified(lab, monkeypatch, with_hooks=True)
    monkeypatch.setattr(preflight, "run_checks", lambda wt, quick=False: [preflight.check("x", preflight.PASS, "ok")])
    calls = []
    answer = {"v": (True, "")}
    monkeypatch.setattr(plan, "approve", lambda *a: (calls.append(a), answer["v"])[1])
    lab.calls_approve, lab.answer = calls, answer
    return lab


def run(*a):
    return boot.main(["plan", *a])


def status():
    d = plan.status_data("proj", "GH-1-Thing", boot.dev_root() / "proj" / "GH-1-Thing")
    return {r["id"]: r["state"] for r in d["steps"]}, d


def test_run_approves_then_arms_deadman_and_boot(pl, capsys):
    assert run("run") == 0
    armed = boot.load_armed()
    assert armed["plan_step"] == "s1" and "s1" in armed["prompt"] and "kernel A" in armed["prompt"]
    assert deadman.load_armed()["minutes"] == plan.DEFAULT_MINUTES
    assert len(pl.calls_approve) == 1 and pl.calls_approve[0][1:3] == (1, 2)
    assert status()[0] == {"s1": "armed", "s2": "pending"}
    assert read_records(pl, "arm.log")


def test_denied_approval_arms_nothing(pl, capsys):
    pl.answer["v"] = (False, "the owner denied it")
    assert run("run") == 1
    assert "not approved" in capsys.readouterr().err
    assert boot.load_armed() is None and deadman.load_armed() is None
    assert status()[0]["s1"] == "pending"


def test_preflight_failure_stops_before_asking(pl, monkeypatch, capsys):
    monkeypatch.setattr(preflight, "run_checks", lambda wt, quick=False: [preflight.check("x", preflight.FAIL, "bad")])
    assert run("run") == 1
    assert not pl.calls_approve and boot.load_armed() is None


def test_unverified_deadman_refuses_before_asking(lab, monkeypatch, capsys):
    (lab.wt / plan.PLAN_FILE).write_text(json.dumps({"boots": STEPS}), encoding="utf-8")
    monkeypatch.setattr(preflight, "run_checks", lambda wt, quick=False: [])
    asked = []
    monkeypatch.setattr(plan, "approve", lambda *a: asked.append(a) or (True, ""))
    assert run("run") == 1
    assert not asked and boot.load_armed() is None


def test_arm_failure_cancels_the_deadman(pl, monkeypatch):
    (pl.state / "boot.json").unlink(missing_ok=True)
    monkeypatch.setattr(boot, "cmd_arm", lambda a: (_ for _ in ()).throw(boot.BootError("nope")))
    assert run("run") == 1
    assert deadman.load_armed() is None


def test_resume_records_booted_then_check_passes_and_next_runs(pl, monkeypatch):
    assert run("run") == 0
    assert run("run") == 1  # s1 is armed: no second boot
    monkeypatch.setenv("GROVE_AURORA_BOOT_ID", "boot-2")
    pl.touch("server_up")
    assert boot.main(["run", "--timeout", "30", "--no-network-check"]) == 0
    assert status()[0]["s1"] == "booted"
    assert run("run") == 1  # check not recorded yet
    assert run("record", "s1", "pass", "--note", "clean") == 0
    assert status()[0]["s1"] == "pass"
    monkeypatch.setenv("GROVE_AURORA_BOOT_ID", "boot-2")
    assert run("run", "--minutes", "3") == 0
    assert status()[0]["s2"] == "armed"


def test_failed_check_stops_the_plan(pl, monkeypatch, capsys):
    run("run")
    monkeypatch.setenv("GROVE_AURORA_BOOT_ID", "boot-2")
    pl.touch("server_up")
    boot.main(["run", "--timeout", "30", "--no-network-check"])
    assert run("record", "s1", "fail", "--note", "oops") == 0
    s, d = status()
    assert s["s1"] == "fail" and d["stopped"] and d["next"] is None
    capsys.readouterr()
    assert run("run") == 1 and "stopped" in capsys.readouterr().err
    assert run("reset", "--step", "s1") == 0
    assert status()[0]["s1"] == "pending"


def test_hung_boot_stops_the_plan(pl, monkeypatch):
    run("run")
    state = boot.load_armed()
    monkeypatch.setenv("GROVE_AURORA_BOOT_ID", "boot-2")
    pl.touch("server_up")
    monkeypatch.setattr(boot, "track_boot", lambda: {"hung": True, "loop": None, "new_loop": False})
    boot.main(["run", "--timeout", "30", "--no-network-check"])
    assert status()[0]["s1"] == "hung"
    assert state["plan_step"] == "s1"


def test_record_needs_a_booted_step(pl, capsys):
    assert run("record", "s1", "pass") == 1
    assert run("record", "nope", "pass") == 1


@pytest.mark.parametrize("body", ["not json", {"boots": []}, {"boots": [{"id": "a"}]},
                                  {"boots": [{**STEPS[0]}, {**STEPS[0]}]}, {"boots": [{**STEPS[0], "deadman_minutes": 0}]}])
def test_bad_plans_are_refused(pl, body, capsys):
    (pl.wt / plan.PLAN_FILE).write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    assert run("status") == 1


def test_status_json_and_text(pl, capsys):
    assert run("status", "--json") == 0
    d = json.loads(capsys.readouterr().out)
    assert d["next"] == "s1" and not d["stopped"]
    assert run("status") == 0 and "next: s1" in capsys.readouterr().out


def test_approve_maps_grove_approve_exit_codes(lab, monkeypatch):
    script = lab.bin / "approver"
    script.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(int(open('{lab.fake}/code').read()))\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("GROVE_AURORA_GROVE", str(script))
    for code, ok in ((0, True), (20, False), (21, False)):
        lab.touch("code", str(code))
        got, why = plan.approve(STEPS[0], 1, 2, "proj", "GH-1-Thing", 5, "1m")
        assert got is ok and (ok or why)


def test_resume_that_fails_early_marks_the_step_and_notifies(pl, clock, monkeypatch, capsys):
    run("run")
    notes = []
    monkeypatch.setattr(boot, "notify", lambda t, b: notes.append((t, b)))
    monkeypatch.setenv("GROVE_AURORA_BOOT_ID", "boot-2")
    pl.touch("never_up")  # herdr never comes up
    assert boot.main(["run", "--timeout", "5", "--no-network-check"]) == 1
    assert status()[0]["s1"] == "resume-failed"
    assert notes and "resume-failed" in notes[0][1]
    capsys.readouterr()
    assert run("run") == 1
    err = capsys.readouterr().err
    assert "stopped at" in err and "reboot, or" not in err


def test_armed_message_says_a_consumed_arm_already_rebooted(pl, capsys):
    run("run")
    capsys.readouterr()
    run("run")
    assert "arm is consumed" in capsys.readouterr().err


def test_write_failure_after_arming_leaves_nothing_armed(pl, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(plan, "set_state", boom)
    with pytest.raises(OSError):
        run("run")
    assert boot.load_armed() is None and deadman.load_armed() is None


def test_preflight_is_rechecked_after_approval(pl, monkeypatch, capsys):
    results = iter([[preflight.check("x", preflight.PASS, "ok")], [preflight.check("net", preflight.FAIL, "down")]])
    monkeypatch.setattr(preflight, "run_checks", lambda wt, quick=False: next(results))
    assert run("run") == 1
    assert len(pl.calls_approve) == 1
    assert "after approval" in capsys.readouterr().err
    assert boot.load_armed() is None and deadman.load_armed() is None
