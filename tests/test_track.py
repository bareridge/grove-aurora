"""The boot record: hung boots, crash loops, clear, and a normal run of boots that never trips it."""
from __future__ import annotations

import json

from grove_aurora import boot

RUN = ["run", "--no-network-check", "--timeout", "60"]


def reboot(monkeypatch, new):
    monkeypatch.setenv("GROVE_AURORA_BOOT_ID", new)


def hook(lab, monkeypatch, bid, clock=None):
    reboot(monkeypatch, bid)
    lab.touch("server_up")
    return boot.main(RUN)


def record(lab) -> dict:
    return json.loads((lab.state / "boots.json").read_text(encoding="utf-8"))


def ids(lab):
    return [b["boot_id"] for b in record(lab)["boots"]]


def test_each_hook_run_records_its_boot_once(lab, monkeypatch):
    hook(lab, monkeypatch, "boot-1")
    hook(lab, monkeypatch, "boot-1")  # the hook ran twice in one boot
    hook(lab, monkeypatch, "boot-2")
    b = record(lab)["boots"]
    assert [x["boot_id"] for x in b] == ["boot-1", "boot-2"]
    assert b[0]["kernel"] and b[0]["armed"] is False and b[0]["time"]


def test_the_record_is_bounded(lab, monkeypatch):
    monkeypatch.setattr("grove_aurora.track.MAX_BOOTS", 3)
    monkeypatch.setenv("GROVE_AURORA_LOOP_BOOTS", "99")
    for i in range(6):
        hook(lab, monkeypatch, f"b{i}")
    assert ids(lab) == ["b3", "b4", "b5"]


def test_a_delivered_resume_marks_the_boot_ok_and_records_it_was_armed(lab, clock, monkeypatch):
    boot.main(["arm", "--prompt", "go"])
    hook(lab, monkeypatch, "boot-2")
    e = record(lab)["boots"][-1]
    assert e["armed"] is True and e["ok"] is True and not e.get("hung_before")


def test_an_armed_boot_that_is_never_marked_stays_a_failed_boot(lab, clock, monkeypatch):
    boot.main(["arm", "--prompt", "go"])
    lab.touch("fail_msg", "bad agent")  # grove open fails: no good mark
    hook(lab, monkeypatch, "boot-2")
    assert record(lab)["boots"][-1]["ok"] is False


def test_grove_boot_ok_marks_the_current_boot(lab, monkeypatch, capsys):
    reboot(monkeypatch, "boot-9")
    assert boot.main(["ok"]) == 0
    assert record(lab)["boots"][-1]["ok"] is True


def test_a_hung_test_boot_is_said_first_in_the_resume_prompt(lab, clock, monkeypatch, capsys):
    boot.main(["arm", "--prompt", "continue the driver test"])
    lab.reboots(-1, -30)  # two boots after arm: the test boot, then the one that came back
    hook(lab, monkeypatch, "boot-3")
    sent = lab.calls("grove.log")[0]["stdin"]
    assert sent.startswith("NOTE: the test boot you armed never came up")
    assert sent.endswith("continue the driver test")
    assert any(b.get("hung") for b in record(lab)["boots"])
    boot.main(["status"])
    assert "hung boot" in capsys.readouterr().out


def test_one_boot_since_arm_is_a_normal_resume(lab, clock, monkeypatch):
    boot.main(["arm", "--prompt", "continue"])
    lab.reboots(-1)
    hook(lab, monkeypatch, "boot-2")
    assert lab.calls("grove.log")[0]["stdin"] == "continue"


def test_no_login_records_means_no_claim_of_a_hung_boot(lab, clock, monkeypatch):
    boot.main(["arm", "--prompt", "continue"])
    hook(lab, monkeypatch, "boot-2")  # the fake `last` prints nothing
    assert lab.calls("grove.log")[0]["stdin"] == "continue"


def loop(lab, clock, monkeypatch, n=3, gap=60):
    lab.touch("fail_msg", "bad")
    for i in range(n):
        boot.main(["arm", "--prompt", "x"])  # a test boot each time, and it never comes up
        reboot(monkeypatch, f"c{i}")
        boot.main(RUN)
        clock.advance(gap)


def test_a_crash_loop_is_recorded_notified_and_refuses_arm(lab, clock, monkeypatch, capsys):
    (lab.bin / "grove").write_text((lab.bin / "grove").read_text().replace(
        "rec = {", "if sys.argv[1:2] == ['notify']:\n    open(os.path.join(d, 'notify.log'), 'a').write(' '.join(sys.argv[2:]) + '\\n'); sys.exit(0)\nrec = {", 1))
    loop(lab, clock, monkeypatch)
    assert record(lab)["crash_loop"]["boots"] == 3
    import time
    for _ in range(50):
        if lab.calls("notify.log"):
            break
        time.sleep(0.1)
    loops = [n for n in lab.calls("notify.log") if "crash loop" in n.lower()]  # (a failed resume now tells the owner too, GH-17)
    assert len(loops) == 1
    capsys.readouterr()
    assert boot.main(["arm", "--prompt", "x"]) == 1
    assert "crash loop" in capsys.readouterr().err
    assert not (lab.state / "boot.json").exists()
    boot.main(["status"])
    assert "crash loop" in capsys.readouterr().out
    # later boots do not notify again
    reboot(monkeypatch, "c9")
    boot.main(RUN)
    assert len([n for n in lab.calls("notify.log") if "crash loop" in n.lower()]) == 1


def test_clear_lets_arm_work_and_old_boots_do_not_retrip_it(lab, clock, monkeypatch):
    loop(lab, clock, monkeypatch)
    assert boot.main(["clear"]) == 0
    assert record(lab)["crash_loop"] is None
    clock.advance(1)
    assert boot.main(["arm", "--prompt", "x"]) == 0
    reboot(monkeypatch, "after")
    lab.touch("server_up")
    (lab.fake / "fail_msg").unlink()
    boot.main(RUN)
    assert record(lab)["crash_loop"] is None


def test_clear_with_nothing_recorded(lab, capsys):
    assert boot.main(["clear"]) == 0
    assert "No crash loop" in capsys.readouterr().out


def test_a_normal_run_of_boots_never_trips_it(lab, clock, monkeypatch):
    for i in range(10):
        hook(lab, monkeypatch, f"n{i}")
        clock.advance(3600)  # an hour apart, and none marked ok
    assert record(lab)["crash_loop"] is None


def test_boots_in_a_row_that_come_up_are_not_a_loop(lab, clock, monkeypatch):
    boot.main(["arm", "--prompt", "a"])
    for i in range(5):
        hook(lab, monkeypatch, f"g{i}")
        boot.main(["arm", "--prompt", "a"])
        clock.advance(30)
    assert record(lab)["crash_loop"] is None


def test_the_limits_can_be_overridden(lab, clock, monkeypatch):
    monkeypatch.setenv("GROVE_AURORA_LOOP_BOOTS", "2")
    loop(lab, clock, monkeypatch, n=2)
    assert record(lab)["crash_loop"]["boots"] == 2


def test_history_text_and_json(lab, monkeypatch, capsys):
    hook(lab, monkeypatch, "boot-1")
    capsys.readouterr()
    assert boot.main(["history", "--json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["boots"][0]["boot_id"] == "boot-1" and d["crash_loop"] is None
    assert boot.main(["history"]) == 0
    assert "boot-1" in capsys.readouterr().out


def test_status_json_has_the_new_fields(lab, capsys):
    boot.main(["status", "--json"])
    d = json.loads(capsys.readouterr().out)
    assert d["hung_boot"] is False and d["crash_loop"] is None


def test_a_record_that_cannot_be_written_never_stops_a_resume(lab, clock, monkeypatch):
    boot.main(["arm", "--prompt", "go"])
    (lab.state / "boots.json").mkdir()  # a directory where the file should be
    hook(lab, monkeypatch, "boot-2")
    assert lab.calls("grove.log")[0]["stdin"] == "go"


def test_unarmed_boots_inside_the_window_are_not_a_loop(lab, clock, monkeypatch):
    for i in range(3):  # a person rebooting for an update
        hook(lab, monkeypatch, f"u{i}")
        clock.advance(60)
    assert record(lab)["crash_loop"] is None
    assert boot.main(["arm", "--prompt", "x"]) == 0


def test_an_unarmed_boot_breaks_a_run_of_failures(lab, clock, monkeypatch):
    lab.touch("fail_msg", "bad")
    for i in range(2):
        boot.main(["arm", "--prompt", "x"])
        reboot(monkeypatch, f"f{i}")
        lab.touch("server_up")
        boot.main(RUN)
        clock.advance(60)
    hook(lab, monkeypatch, "person")  # nothing armed: it came up
    clock.advance(60)
    boot.main(["arm", "--prompt", "x"])
    reboot(monkeypatch, "f9")
    boot.main(RUN)
    assert record(lab)["crash_loop"] is None


def test_a_loop_of_boots_that_never_reached_the_hook_is_caught_on_the_first_boot_back(lab, clock, monkeypatch):
    boot.main(["arm", "--prompt", "continue"])
    lab.reboots(-1, -30, -60, -90, -120)  # four boots never reached the hook, then this one
    hook(lab, monkeypatch, "boot-back")
    b = record(lab)["boots"]
    assert sum(1 for x in b if x.get("hung")) == 3  # capped at the loop limit
    assert record(lab)["crash_loop"]["boots"] == 3
    assert boot.main(["arm", "--prompt", "x"]) == 1
