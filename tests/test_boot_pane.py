"""grove boot arm --pane: a conversation that is in no worktree, resumed by herdr itself."""
from __future__ import annotations

import json

import pytest

from grove_aurora import boot

RUN = ["run", "--no-network-check", "--timeout", "120"]
IDLE_BOX = "\n────\n>\n────\n? for shortcuts\n"


def snap(*panes, label="Desk") -> str:
    return json.dumps({"result": {"snapshot": {"workspaces": [{"workspace_id": "w1", "label": label}], "panes": list(panes)}}})


def pane(status="idle", session="conv-1", pid="w1:p1", agent="agy") -> dict:
    p = {"pane_id": pid, "workspace_id": "w1", "agent": agent, "agent_status": status, "cwd": "/nowhere"}
    return {**p, "agent_session": {"value": session}} if session else p


@pytest.fixture
def desk(lab, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # in no worktree
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    lab.touch("server_up")
    lab.touch("snap.0.json", snap(pane()))
    return lab


def after_reboot(lab, monkeypatch, *snaps, typed=None):
    monkeypatch.setenv("GROVE_AURORA_BOOT_ID", "boot-2")
    for f in lab.fake.glob("snap*"):
        f.unlink()
    for i, s in enumerate(snaps):
        lab.touch(f"snap.{i}.json", s)
    if typed:
        lab.touch("snap_typed.json", typed)


def sent(lab) -> list:
    return [x for x in lab.calls("herdr.log") if x.startswith("agent prompt")]


def last(lab) -> dict:
    return json.loads((lab.state / "boot.fired.json").read_text(encoding="utf-8"))


def test_arm_records_the_conversation(desk, capsys):
    assert boot.main(["arm", "--pane", "--prompt", "go on"]) == 0
    s = json.loads((desk.state / "boot.json").read_text(encoding="utf-8"))
    assert (s["target"], s["session"], s["agent"], s["folder"], s["pane"]) == ("session", "conv-1", "agy", "Desk", "w1:p1")
    assert 'the agy session in "Desk"' in capsys.readouterr().out
    assert boot.main(["status"]) == 0
    assert 'armed: the agy session in "Desk", agent agy' in capsys.readouterr().out


@pytest.mark.parametrize("args, message", [
    (["--pane", "w9:p9"], "no pane w9:p9"),
    (["--pane", "--repo", "proj", "--folder", "GH-1-Thing"], "not both"),
    (["--pane", "--agent", "claude"], "not both"),
])
def test_arm_refuses(desk, capsys, args, message):
    assert boot.main(["arm", *args]) == 1
    assert message in capsys.readouterr().err and not (desk.state / "boot.json").exists()


def test_arm_refuses_a_pane_without_a_known_conversation(desk, capsys, monkeypatch):
    desk.touch("snap.0.json", snap(pane(session=None)))
    assert boot.main(["arm", "--pane"]) == 1 and "no agent session" in capsys.readouterr().err
    monkeypatch.delenv("HERDR_PANE_ID")
    assert boot.main(["arm", "--pane"]) == 1 and "not inside a herdr pane" in capsys.readouterr().err


def test_arming_another_says_what_it_replaces(desk, capsys):
    assert boot.main(["arm", "--repo", "proj", "--folder", "GH-1-Thing"]) == 0
    assert "replaces" not in capsys.readouterr().err
    assert boot.main(["arm", "--pane"]) == 0
    assert "proj/GH-1-Thing gets nothing" in capsys.readouterr().err


def test_run_waits_for_the_conversation_and_types_once(desk, clock, monkeypatch):
    boot.main(["arm", "--pane", "--prompt", "check the kernel"])
    # herdr is up, the pane is a bare shell for a long while, then the agent without its session, then the session
    bare = {"pane_id": "w1:p1", "workspace_id": "w1", "agent": None, "agent_status": "unknown"}
    after_reboot(desk, monkeypatch, *[snap(bare)] * 12, *[snap(pane(session=None))] * 3, snap(pane()), typed=snap(pane("working")))
    assert boot.main(RUN) == 0
    (line,) = sent(desk)
    assert line.startswith("agent prompt w1:p1 [resume-") and line.endswith("] check the kernel")
    assert desk.calls("grove.log") == []  # grove open knows worktrees only
    assert last(desk)["result"] == "delivered"
    assert boot.main(RUN) == 0 and len(sent(desk)) == 1


def test_another_conversation_in_the_pane_never_gets_it(desk, clock, monkeypatch):
    boot.main(["arm", "--pane", "--prompt", "x"])
    after_reboot(desk, monkeypatch, snap(pane(session="other"), pane(session="third", pid="w1:p2")))
    told = []
    monkeypatch.setattr(boot, "notify", lambda title, body: told.append(title))
    assert boot.main(RUN) == 1
    assert sent(desk) == [] and last(desk)["result"] == "failed" and "did not come back" in last(desk)["detail"]
    assert told == ["Boot resume failed"]


def test_the_conversation_is_found_in_another_pane(desk, clock, monkeypatch):
    boot.main(["arm", "--pane", "--prompt", "x"])
    after_reboot(desk, monkeypatch, snap(pane(session="other"), pane(pid="w1:p2")), typed=snap(pane(session="other"), pane("working", pid="w1:p2")))
    assert boot.main(RUN) == 0 and sent(desk)[0].startswith("agent prompt w1:p2 ")


def test_a_busy_agent_is_waited_for(desk, clock, monkeypatch):
    boot.main(["arm", "--pane", "--prompt", "x"])
    after_reboot(desk, monkeypatch, *[snap(pane("working"))] * 8, snap(pane()), typed=snap(pane("working")))
    assert boot.main(RUN) == 0 and len(sent(desk)) == 1


def test_a_blocked_agent_gets_nothing(desk, clock, monkeypatch):
    boot.main(["arm", "--pane", "--prompt", "x"])
    after_reboot(desk, monkeypatch, snap(pane("blocked")))
    assert boot.main(RUN) == 1 and sent(desk) == [] and "blocked: nothing was sent" in last(desk)["detail"]


def test_a_refused_prompt_is_tried_again(desk, clock, monkeypatch):
    boot.main(["arm", "--pane", "--prompt", "x"])
    desk.touch("prompt_fail")
    after_reboot(desk, monkeypatch, snap(pane()), typed=snap(pane("working")))
    assert boot.main(RUN) == 0 and len(sent(desk)) == 2


def test_a_turn_already_over_counts_as_delivered(desk, clock, monkeypatch):
    boot.main(["arm", "--pane", "--prompt", "x"])
    desk.touch("typed_as", "> {}\n  Done." + IDLE_BOX)
    after_reboot(desk, monkeypatch, snap(pane()))  # idle again on the first look
    assert boot.main(RUN) == 0 and "already over" in last(desk)["detail"]


def test_a_lost_enter_is_pressed_again(desk, clock, monkeypatch):
    boot.main(["arm", "--pane", "--prompt", "x"])
    desk.touch("typed_as", "Welcome\n> {}\n────")
    after_reboot(desk, monkeypatch, snap(pane()))
    desk.touch("snap_enter.json", snap(pane("working")))
    assert boot.main(RUN) == 0 and "pane send-keys w1:p1 Enter" in desk.calls("herdr.log")


@pytest.mark.parametrize("screen, agent, want", [
    ("> [tok] hi\n  ok\n────\n>\n────", "agy", False),
    ("> old\n  ok\n────\n> [tok] hi\n────", "agy", True),
    ("loading", "agy", None),
    ("a -> b [tok]", "agy", None),
    ("❯ [tok] hi\n● ok\n❯ ", "claude", False),
    ("> [tok] hi", "claude", None),
])
def test_input_box(screen, agent, want):
    assert boot.in_input_box(screen, "[tok]", agent) is want
