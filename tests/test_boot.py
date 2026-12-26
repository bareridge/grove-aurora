from __future__ import annotations

import json
import os
import stat
import sys

import pytest

from grove_aurora import boot

RUN = ["run", "--no-network-check", "--timeout", "60"]


def arm(*args):
    return boot.main(["arm", *args])


def armed(lab) -> dict:
    return json.loads((lab.state / "boot.json").read_text(encoding="utf-8"))


def reboot(monkeypatch, new="boot-2"):
    monkeypatch.setenv("GROVE_AURORA_BOOT_ID", new)


# --- arm -----------------------------------------------------------------------------------

def test_arm_defaults_to_the_worktree_it_runs_in(lab, capsys):
    git_dir = lab.wt / ".git"
    (git_dir / "grove-agent").write_text("opencode\n", encoding="utf-8")
    assert arm("--prompt", "  check dmesg  ") == 0
    s = armed(lab)
    assert (s["repo"], s["folder"], s["branch"]) == ("proj", "GH-1-Thing", "GH-1-Thing")
    assert (s["agent"], s["prompt"], s["boot_id"]) == ("opencode", "check dmesg", "boot-1")
    assert "Armed proj/GH-1-Thing" in capsys.readouterr().out
    if os.name == "posix":
        assert stat.S_IMODE((lab.state / "boot.json").stat().st_mode) == 0o600


def test_arm_names_a_worktree_and_reads_the_prompt_from_a_file(lab, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # not inside the dev folder
    f = tmp_path / "p.txt"
    f.write_text("resume the kernel test\n", encoding="utf-8")
    assert arm("--repo", "proj", "--folder", "GH-1-Thing", "--prompt-file", str(f), "--agent", "claude") == 0
    s = armed(lab)
    assert (s["prompt"], s["agent"]) == ("resume the kernel test", "claude")


def test_arm_without_a_prompt_has_a_default(lab):
    arm()
    assert armed(lab)["prompt"] == boot.DEFAULT_PROMPT


def test_arm_prompt_file_from_stdin(lab, monkeypatch):
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO("from stdin\n"))
    arm("--prompt-file", "-")
    assert armed(lab)["prompt"] == "from stdin"


@pytest.mark.parametrize("args, message", [
    (["--prompt", "a", "--prompt-file", "x"], "not both"),
    (["--prompt", "  "], "empty"),
    (["--prompt-file", "/no/such/file"], "no such file"),
    (["--repo", "proj"], "together"),
    (["--repo", "proj", "--folder", "Nope"], "no worktree"),
    (["--repo", "..", "--folder", "x"], "not a repo"),
])
def test_arm_refuses_and_arms_nothing(lab, capsys, args, message):
    assert arm(*args) == 1
    assert message in capsys.readouterr().err.lower()
    assert not (lab.state / "boot.json").exists()


def test_arm_in_the_base_clone_is_refused(lab, monkeypatch, capsys):
    monkeypatch.chdir(lab.dev / "proj" / "main")
    assert arm() == 1 and "not inside a worktree" in capsys.readouterr().err


def test_arm_again_replaces_and_clears_the_last_run(lab):
    arm("--prompt", "one")
    (lab.state / "boot.fired.json").write_text("{}", encoding="utf-8")
    arm("--prompt", "two")
    assert armed(lab)["prompt"] == "two" and not (lab.state / "boot.fired.json").exists()


def test_arm_warns_when_the_hook_is_missing(lab, capsys):
    arm()
    assert "hook is not installed" in capsys.readouterr().err


def test_boot_id_is_found_without_the_override(monkeypatch):
    monkeypatch.delenv("GROVE_AURORA_BOOT_ID", raising=False)
    if not (os.path.exists("/proc/sys/kernel/random/boot_id") or sys.platform == "darwin"):
        pytest.skip("no boot ID on this system")
    assert boot.boot_id() and boot.boot_id() == boot.boot_id()


# --- run: the one-shot guards --------------------------------------------------------------

def test_run_does_nothing_when_not_armed(lab, clock, monkeypatch):
    reboot(monkeypatch)
    assert boot.main(RUN) == 0
    assert lab.calls("herdr.log") == [] and lab.calls("grove.log") == []


def test_run_does_nothing_in_the_boot_it_was_armed_in(lab, clock):
    arm("--prompt", "go")
    assert boot.main(RUN) == 0 and boot.main(RUN) == 0
    assert lab.calls("herdr.log") == [] and lab.calls("grove.log") == []
    assert armed(lab)["prompt"] == "go"  # still armed, for the real reboot


@pytest.mark.parametrize("content", ["not json", "[]", '{"repo": "proj"}', '{"repo": "p", "folder": "f", "prompt": "", "boot_id": "x"}'])
def test_run_ignores_state_it_did_not_write(lab, clock, monkeypatch, content):
    (lab.state / "boot.json").write_text(content, encoding="utf-8")
    reboot(monkeypatch)
    assert boot.main(RUN) == 0
    assert lab.calls("herdr.log") == [] and lab.calls("grove.log") == []


def test_run_after_a_reboot_restores_and_delivers_once(lab, clock, monkeypatch):
    (lab.wt / ".git" / "grove-agent").write_text("claude\n", encoding="utf-8")
    arm("--prompt", "verify the module loads")
    reboot(monkeypatch)
    assert boot.main(RUN) == 0
    # herdr was down: started, then waited for
    assert lab.calls("herdr.log")[:1] == ["status server"] and "server" in lab.calls("herdr.log")
    (call,) = lab.calls("grove.log")
    assert call["argv"][:3] == ["open", "proj", "GH-1-Thing"]
    assert "--no-focus" in call["argv"] and call["argv"][call["argv"].index("--agent") + 1] == "claude"
    assert call["argv"][call["argv"].index("--prompt-file") + 1] == "-"
    assert lab.prompt() == "verify the module loads" and call["stdin"].endswith("] verify the module loads") and call["herdr_env"] == "1" and call["server_up"]
    # disarmed before it did anything
    assert call["armed_file_present"] is False and not (lab.state / "boot.json").exists()
    last = json.loads((lab.state / "boot.fired.json").read_text(encoding="utf-8"))
    assert last["result"] == "delivered" and "prompt" not in last
    # ... and a second run in the same boot does nothing
    assert boot.main(RUN) == 0
    assert len(lab.calls("grove.log")) == 1


def test_run_with_herdr_already_up_does_not_start_it(lab, clock, monkeypatch):
    lab.touch("server_up")
    arm()
    reboot(monkeypatch)
    assert boot.main(RUN) == 0
    assert "server" not in lab.calls("herdr.log")


def test_a_busy_agent_is_retried_until_it_is_idle(lab, clock, monkeypatch):
    lab.touch("server_up")
    lab.touch("fail_count", "2")
    arm("--prompt", "go")
    reboot(monkeypatch)
    assert boot.main(RUN) == 0
    assert len(lab.calls("grove.log")) == 3  # two refusals (nothing sent), then the delivery
    assert json.loads((lab.state / "boot.fired.json").read_text())["result"] == "delivered"


def test_run_that_cannot_deliver_gives_up_and_stays_disarmed(lab, clock, monkeypatch, capsys):
    lab.touch("server_up")
    lab.touch("fail_count", "999")
    arm()
    reboot(monkeypatch)
    assert boot.main(["run", "--no-network-check", "--timeout", "20"]) == 1
    assert not (lab.state / "boot.json").exists()  # never retried by a later run: no loop
    last = json.loads((lab.state / "boot.fired.json").read_text())
    assert last["result"] == "failed" and "nothing was sent" in last["detail"]
    n = len(lab.calls("grove.log"))
    assert boot.main(RUN) == 0 and len(lab.calls("grove.log")) == n
    boot.main(["status"])
    assert "last run: failed" in capsys.readouterr().out


def test_herdr_that_never_comes_up_fails_closed(lab, clock, monkeypatch):
    lab.touch("never_up")
    arm()
    reboot(monkeypatch)
    assert boot.main(["run", "--no-network-check", "--timeout", "30"]) == 1
    assert lab.calls("grove.log") == []
    assert lab.calls("herdr.log").count("server") == 1  # started once, not every poll
    assert json.loads((lab.state / "boot.fired.json").read_text())["detail"] == "herdr did not come up"
    assert not (lab.state / "boot.json").exists()


def test_the_network_is_waited_for(lab, clock, monkeypatch):
    lab.touch("server_up")
    ups = iter([False, False, True])
    monkeypatch.setattr(boot, "network_up", lambda: next(ups))
    arm()
    reboot(monkeypatch)
    assert boot.main(["run", "--timeout", "60"]) == 0
    assert len(lab.calls("grove.log")) == 1


def test_no_network_in_time_fails_closed(lab, clock, monkeypatch):
    monkeypatch.setattr(boot, "network_up", lambda: False)
    arm()
    reboot(monkeypatch)
    assert boot.main(["run", "--timeout", "30"]) == 1
    assert lab.calls("herdr.log") == [] and lab.calls("grove.log") == []
    assert not (lab.state / "boot.json").exists()


def test_an_unexpected_error_is_recorded_after_disarming(lab, clock, monkeypatch):
    arm()
    reboot(monkeypatch)
    monkeypatch.setattr(boot, "herdr_up", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        boot.main(RUN)
    assert not (lab.state / "boot.json").exists()
    assert "boom" in json.loads((lab.state / "boot.fired.json").read_text())["detail"]


def test_two_hooks_racing_fire_once(lab, monkeypatch):
    arm("--prompt", "go")
    reboot(monkeypatch)
    first, second = boot.consume(), boot.consume()
    assert (first is None) != (second is None)


def test_a_boot_id_that_cannot_be_told_arms_nothing(lab, monkeypatch, capsys):
    def nope():
        raise boot.BootError("cannot tell this boot's ID")

    monkeypatch.setattr(boot, "boot_id", nope)
    assert arm() == 1 and not (lab.state / "boot.json").exists()


# --- status / disarm -----------------------------------------------------------------------

def test_status_and_disarm(lab, capsys, monkeypatch):
    assert boot.main(["status"]) == 0 and "not armed" in capsys.readouterr().out
    arm("--prompt", "go")
    capsys.readouterr()
    boot.main(["status", "--json"])
    d = json.loads(capsys.readouterr().out)
    assert d["armed"] and d["repo"] == "proj" and d["rebooted"] is False and d["hook"]["installed"] is False
    reboot(monkeypatch)
    boot.main(["status"])
    assert "has rebooted" in capsys.readouterr().out
    assert boot.main(["disarm"]) == 0 and not (lab.state / "boot.json").exists()
    boot.main(["disarm"])
    assert "Not armed" in capsys.readouterr().out


# --- delivery: only retried while the prompt was certainly not sent -------------------------

def test_an_error_that_will_not_change_fails_at_once(lab, clock, monkeypatch):
    lab.touch("server_up")
    lab.touch("fail_msg", "grove: No worktree 'Nope' in proj.")
    arm()
    reboot(monkeypatch)
    assert boot.main(RUN) == 1
    assert len(lab.calls("grove.log")) == 1  # not retried for the whole timeout
    assert "No worktree" in json.loads((lab.state / "boot.fired.json").read_text())["detail"]


def test_a_grove_open_that_may_have_sent_is_not_retried(lab, clock, monkeypatch):
    import subprocess

    lab.touch("server_up")
    calls = []
    real = subprocess.run

    def hang(*a, **k):
        calls.append(a)
        raise subprocess.TimeoutExpired(a[0], 1)

    arm()
    reboot(monkeypatch)
    monkeypatch.setattr(boot.subprocess, "run", lambda *a, **k: hang(*a, **k) if a[0][0].endswith("grove") else real(*a, **k))
    assert boot.main(RUN) == 1
    assert len(calls) == 1
    assert "may have been sent" in json.loads((lab.state / "boot.fired.json").read_text())["detail"]


@pytest.mark.skipif(os.name != "posix", reason="signals")
def test_a_sigterm_leaves_a_result(lab, clock, monkeypatch):
    import signal

    arm()
    reboot(monkeypatch)
    monkeypatch.setattr(boot, "herdr_up", lambda: os.kill(os.getpid(), signal.SIGTERM))
    with pytest.raises(SystemExit) as e:
        boot.main(RUN)
    assert e.value.code == 128 + signal.SIGTERM
    last = json.loads((lab.state / "boot.fired.json").read_text())
    assert last["result"] == "failed" and "stopped (signal 15)" in last["detail"]
    assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL  # the handler is put back


# --- GH-17: herdr answers before it has restored its panes -----------------------------------

LABEL = "GH-1-Thing (proj)"


def snap(lab, n, *, workspace=True, status="idle", agent=True, extra=0):
    """The n-th herdr api snapshot: other workspaces (extra changes it), and the worktree's if workspace."""
    wss = [{"workspace_id": "w1", "label": "Launcher"}] + [{"workspace_id": f"x{i}", "label": f"Other{i}"} for i in range(extra)]
    panes = [{"pane_id": "w1:p1", "workspace_id": "w1"}]
    if workspace:
        wss.append({"workspace_id": "wFH", "label": LABEL})
        pane = {"pane_id": "wFH:p1", "workspace_id": "wFH", "agent_status": status}
        if agent:
            pane["agent"] = "claude"
        panes.append(pane)
    lab.touch(f"snap.{n}.json", json.dumps({"id": "x", "result": {"snapshot": {"workspaces": wss, "panes": panes}}}))


def fired(lab) -> dict:
    return json.loads((lab.state / "boot.fired.json").read_text(encoding="utf-8"))


def go(lab, monkeypatch, *args):
    lab.touch("server_up")
    arm(*args)
    reboot(monkeypatch)
    return boot.main(RUN)


def test_the_resume_waits_until_herdr_has_restored_the_pane(lab, clock, monkeypatch):
    # herdr answers at once, but the worktree's pane is "unknown" for the first calls: grove open would fail on it
    snap(lab, 0, status="unknown")
    snap(lab, 1, status="unknown", extra=1)
    snap(lab, 2, status="idle", extra=1)
    lab.touch("restored_at", "2")
    lab.touch("restored_needed")
    assert go(lab, monkeypatch, "--prompt", "go") == 0
    assert len(lab.calls("grove.log")) == 1  # one grove open, after the restore: it never saw a missing pane
    assert fired(lab)["result"] == "delivered"


def test_a_pane_restored_late_is_retried_when_nothing_was_typed(lab, clock, monkeypatch):
    # the snapshot said idle, but grove open still hit a pane that was not there: nothing on its screen, so once more
    snap(lab, 0)
    lab.touch("seq", "grove.HerdrError: pane wFH:p1 not found\nok\n")
    assert go(lab, monkeypatch, "--prompt", "go") == 0
    assert len(lab.calls("grove.log")) == 2
    assert fired(lab)["result"] == "delivered" and not lab.calls("notify.log")


def test_a_pane_that_is_never_restored_fails_once_and_tells_the_owner(lab, clock, monkeypatch):
    snap(lab, 0, status="unknown")  # the agent is there but never gets a state
    lab.touch("seq", "grove.HerdrError: pane wFH:p1 not found\n" * 20)
    assert go(lab, monkeypatch, "--prompt", "go") == 1
    assert len(lab.calls("grove.log")) == 1  # nothing says it was not typed: not tried again
    last = fired(lab)
    assert last["result"] == "failed" and "pane wFH:p1 not found" in last["detail"]
    import time as real

    for _ in range(50):
        if lab.calls("notify.log"):
            break
        real.sleep(0.1)
    assert "Boot resume failed" in lab.calls("notify.log")[0] and "proj/GH-1-Thing" in lab.calls("notify.log")[0]


def shown(lab, status, session="s-1"):
    """What herdr's snapshot says once the line is typed: the armed agent in this state."""
    return json.dumps({"result": {"snapshot": {"workspaces": [{"workspace_id": "wFH", "label": LABEL}], "panes": [
        {"pane_id": "wFH:p1", "workspace_id": "wFH", "agent": "claude", "agent_status": status, "agent_session": {"value": session}}]}}})


def typed_then_error(lab, status="working"):
    """grove open typed the line, then failed ("pane ... not found" is also what pressing Enter says)."""
    snap(lab, 0)
    lab.touch("snap_typed.json", shown(lab, status))
    lab.touch("seq", "grove.HerdrError: pane wFH:p1 not found|typed\nok\n")


def no_ok_mark(lab):
    """A failed firing: the boot is not marked as having come up, and no dead-man is cancelled."""
    rec = json.loads((lab.state / "boots.json").read_text(encoding="utf-8")) if (lab.state / "boots.json").exists() else {"boots": []}
    return not any(b.get("ok_ts") for b in rec.get("boots", []) if b.get("boot_id") == "boot-2")


def test_a_line_typed_and_submitted_is_delivered_once(lab, clock, monkeypatch):
    typed_then_error(lab, "working")
    assert go(lab, monkeypatch, "--prompt", "do the thing") == 0
    assert len(lab.calls("grove.log")) == 1 and fired(lab)["result"] == "delivered"
    assert not [c for c in lab.calls("herdr.log") if c.startswith("pane send-keys")]


def test_a_line_typed_but_not_submitted_gets_enter(lab, clock, monkeypatch):
    typed_then_error(lab, "idle")
    lab.touch("snap_enter.json", shown(lab, "working"))
    assert go(lab, monkeypatch, "--prompt", "do the thing") == 0
    assert [c for c in lab.calls("herdr.log") if c.startswith("pane send-keys")] == ["pane send-keys wFH:p1 Enter"]
    assert len(lab.calls("grove.log")) == 1 and fired(lab)["result"] == "delivered"


def test_a_line_that_stays_unsubmitted_fails_tells_the_owner_and_cancels_nothing(lab, clock, monkeypatch):
    import time as real
    from grove_aurora import deadman

    cancelled = []
    monkeypatch.setattr(deadman, "cancel_on_resume", lambda: cancelled.append(1))
    typed_then_error(lab, "idle")  # Enter does not help: no snap_enter.json
    assert go(lab, monkeypatch, "--prompt", "do the thing") == 1
    assert len(lab.calls("grove.log")) == 1 and fired(lab)["result"] == "failed" and not cancelled and no_ok_mark(lab)
    for _ in range(50):
        if lab.calls("notify.log"):
            break
        real.sleep(0.1)
    assert "may not have been given" in lab.calls("notify.log")[0]


def test_a_line_that_is_not_on_an_idle_agents_screen_is_retried(lab, clock, monkeypatch):
    # nothing was typed; and an earlier boot's line, still on the screen, is not mistaken for this one's
    snap(lab, 0)
    lab.touch("pane.txt", "[resume-aaaaaa] The machine rebooted ... Read /x and carry out what it says\n")
    lab.touch("seq", "grove.HerdrError: pane wFH:p1 not found\nok\n")
    assert go(lab, monkeypatch, "--prompt", "go") == 0
    assert len(lab.calls("grove.log")) == 2 and fired(lab)["result"] == "delivered"


def test_an_unclear_failure_stays_a_failure_when_the_screen_cannot_be_read(lab, clock, monkeypatch):
    typed_then_error(lab, "working")
    lab.touch("read_fails_once_typed")  # readable until grove open has typed, never again
    assert go(lab, monkeypatch, "--prompt", "do the thing") == 1
    assert len(lab.calls("grove.log")) == 1 and fired(lab)["result"] == "failed" and no_ok_mark(lab)


def test_an_unclear_failure_stays_a_failure_when_herdr_cannot_say(lab, clock, monkeypatch):
    lab.touch("seq", "grove.HerdrError: pane wFH:p1 not found|typed\nok\n")  # no snapshot at all
    assert go(lab, monkeypatch, "--prompt", "do the thing") == 1
    assert len(lab.calls("grove.log")) == 1


def test_a_start_that_timed_out_but_started_the_agent_is_found(lab, clock, monkeypatch):
    snap(lab, 0, workspace=False)
    lab.touch("snap_typed.json", shown(lab, "working"))
    lab.touch("seq", "herdr: timed out waiting for agent startup; herdr would not open a workspace|typed\nok\n")
    assert go(lab, monkeypatch, "--prompt", "go on") == 0
    assert len(lab.calls("grove.log")) == 1 and fired(lab)["result"] == "delivered"


def test_what_is_typed_is_one_line_with_a_token_and_the_agent_gets_the_exact_prompt(lab, clock, monkeypatch):
    snap(lab, 0, workspace=False)
    prompt = "line one\nline two\n\nline three"
    assert go(lab, monkeypatch, "--prompt", prompt) == 0
    (call,) = lab.calls("grove.log")
    path = lab.state / "boot-prompt.txt"
    assert call["stdin"].count("\n") <= 1 and str(path) in call["stdin"] and call["stdin"].startswith("[resume-") and "line two" not in call["stdin"]
    assert path.read_text(encoding="utf-8") == prompt and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert (lab.state / "boot.fired.json").exists()


def test_a_short_one_line_prompt_is_typed_in_full_so_no_file_read_is_needed(lab, clock, monkeypatch):
    assert go(lab, monkeypatch, "--prompt", "reply with OK") == 0
    assert lab.calls("grove.log")[0]["stdin"].endswith("] reply with OK") and str(lab.state) not in lab.calls("grove.log")[0]["stdin"]
    assert lab.prompt() == "reply with OK"


def test_success_says_what_was_seen(lab, clock, monkeypatch):
    typed_then_error(lab, "working")
    assert go(lab, monkeypatch, "--prompt", "x") == 0
    assert "the token is on the agent's screen and the agent is working" in fired(lab)["detail"]


def test_working_before_the_send_is_not_proof(lab, clock, monkeypatch):
    # the agent was busy with something else: token on screen and "working" is just the line waiting behind it
    snap(lab, 0, status="working")
    lab.touch("snap_typed.json", shown(lab, "working"))
    lab.touch("seq", "grove.HerdrError: pane wFH:p1 not found|typed\nok\n")
    assert go(lab, monkeypatch, "--prompt", "x") == 1
    assert len(lab.calls("grove.log")) == 1 and no_ok_mark(lab)


def test_a_busy_agent_that_goes_idle_with_the_line_in_its_input_gets_one_enter(lab, clock, monkeypatch):
    snap(lab, 0, status="working")
    lab.touch("snap_typed.0.json", shown(lab, "working"))
    lab.touch("snap_typed.1.json", shown(lab, "idle"))
    lab.touch("snap_enter.json", shown(lab, "working"))
    lab.touch("seq", "grove.HerdrError: pane wFH:p1 not found|typed\nok\n")
    assert go(lab, monkeypatch, "--prompt", "x") == 0
    assert len([c for c in lab.calls("herdr.log") if c.startswith("pane send-keys")]) == 1 and len(lab.calls("grove.log")) == 1


def test_a_fast_start_is_waited_for_before_any_enter(lab, clock, monkeypatch):
    snap(lab, 0)
    lab.touch("snap_typed.0.json", shown(lab, "idle"))  # not yet working on the first look
    lab.touch("snap_typed.1.json", shown(lab, "working"))
    lab.touch("seq", "grove.HerdrError: pane wFH:p1 not found|typed\nok\n")
    assert go(lab, monkeypatch, "--prompt", "x") == 0
    assert not [c for c in lab.calls("herdr.log") if c.startswith("pane send-keys")]


def test_a_busy_agent_whose_screen_never_shows_the_token_is_unknown_not_retried(lab, clock, monkeypatch):
    snap(lab, 0, status="working")  # wait_restored: two looks, the screen must read the same twice
    snap(lab, 2, status="working")  # before the send
    snap(lab, 3, status="idle")     # afterwards: idle, no token: it may still have been typed behind the busy turn
    lab.touch("seq", "grove.HerdrError: pane wFH:p1 not found\nok\n")
    assert go(lab, monkeypatch, "--prompt", "x") == 1
    assert len(lab.calls("grove.log")) == 1 and fired(lab)["result"] == "failed" and no_ok_mark(lab)


def test_enter_followed_by_a_fast_turn_is_never_retried(lab, clock, monkeypatch):
    typed_then_error(lab, "idle")  # token on an idle agent: Enter is pressed ...
    lab.touch("snap_enter.json", shown(lab, "idle"))  # ... and the turn is over before the next look
    lab.touch("clear_on_enter")  # the token has scrolled off the screen
    assert go(lab, monkeypatch, "--prompt", "x") == 1
    assert len(lab.calls("grove.log")) == 1 and fired(lab)["result"] == "failed" and no_ok_mark(lab)
    assert [c for c in lab.calls("herdr.log") if c.startswith("pane send-keys")] == ["pane send-keys wFH:p1 Enter"]


def test_every_firing_has_its_own_token(lab, clock, monkeypatch):
    assert go(lab, monkeypatch, "--prompt", "one") == 0
    arm("--prompt", "two")
    reboot(monkeypatch, "boot-3")
    assert boot.main(RUN) == 0
    a, b = (c["stdin"].split("]")[0] for c in lab.calls("grove.log"))
    assert a != b and lab.prompt() == "two"


def test_the_pane_of_the_armed_conversation_is_the_one_used():
    snap = {"workspaces": [{"workspace_id": "w", "label": LABEL}], "panes": [
        {"pane_id": "w:p1", "workspace_id": "w", "agent": "claude", "agent_status": "idle", "agent_session": {"value": "other"}},
        {"pane_id": "w:p2", "workspace_id": "w", "agent": "claude", "agent_status": "working", "agent_session": {"value": "mine"}}]}
    state = {"repo": "proj", "folder": "GH-1-Thing", "agent": "claude"}
    assert boot.pick_pane(snap, {**state, "session": "mine"})["pane_id"] == "w:p2"
    assert boot.pick_pane(snap, state)["pane_id"] == "w:p1"  # no session recorded: grove's choice, the one that least needs you


def test_herdr_is_started_outside_the_boot_units_cgroup(lab, clock, monkeypatch):
    from conftest import _exe

    _exe(lab.bin / "systemd-run", '#!{py}\nimport os, sys\nd = os.environ["FAKE_DIR"]\nopen(os.path.join(d, "systemd-run.log"), "a").write(" ".join(sys.argv[1:]) + "\\n")\nopen(os.path.join(d, "server_started"), "w").close()\n')
    arm("--prompt", "go")
    reboot(monkeypatch)
    assert boot.main(RUN) == 0
    (line,) = lab.calls("systemd-run.log")
    assert "--user" in line and "--unit=grove-herdr-server" in line and line.endswith("herdr server")
    assert "server" not in lab.calls("herdr.log")  # not started as a child of this run


def test_herdr_is_started_as_a_child_when_systemd_run_is_not_there(lab, clock, monkeypatch):
    arm("--prompt", "go")
    reboot(monkeypatch)
    assert boot.main(RUN) == 0
    assert "server" in lab.calls("herdr.log")


# --- GH-19: grove open exits 0 but Enter was lost ---------------------------------------------

def enters(lab):
    return [c for c in lab.calls("herdr.log") if c.startswith("pane send-keys")]


def test_an_exit_0_with_the_line_unsubmitted_in_an_idle_agent_gets_enter_again_until_it_takes(lab, clock, monkeypatch):
    snap(lab, 0)
    lab.touch("snap_typed.json", shown(lab, "idle"))  # grove open typed the line; the agent has not started on it
    lab.touch("snap_enter.json", shown(lab, "working"))
    lab.touch("lose_enters", "1")  # the first Enter is lost: the agent had only just come back
    assert go(lab, monkeypatch, "--prompt", "go") == 0
    assert len(enters(lab)) == 2 and len(lab.calls("grove.log")) == 1  # one line typed, never twice
    assert fired(lab)["result"] == "delivered" and "the agent is working" in fired(lab)["detail"]


def test_an_exit_0_whose_line_is_never_submitted_fails_tells_the_owner_and_cancels_nothing(lab, clock, monkeypatch):
    import time as real
    from grove_aurora import deadman

    cancelled = []
    monkeypatch.setattr(deadman, "cancel_on_resume", lambda: cancelled.append(1))
    snap(lab, 0)
    lab.touch("snap_typed.json", shown(lab, "idle"))
    lab.touch("lose_enters", "99")
    assert go(lab, monkeypatch, "--prompt", "go") == 1
    assert len(lab.calls("grove.log")) == 1 and len(enters(lab)) == 3
    assert fired(lab)["result"] == "failed" and not cancelled and no_ok_mark(lab)
    for _ in range(50):
        if lab.calls("notify.log"):
            break
        real.sleep(0.1)
    assert "may not have been given" in lab.calls("notify.log")[0]


def test_an_exit_0_with_no_sign_of_the_line_fails(lab, clock, monkeypatch):
    snap(lab, 0)
    lab.touch("no_type")  # grove open says it sent, the screen never shows it
    assert go(lab, monkeypatch, "--prompt", "go") == 1
    assert len(lab.calls("grove.log")) == 1 and fired(lab)["result"] == "failed" and no_ok_mark(lab)
    assert not enters(lab)


def test_a_busy_agent_that_grove_open_waited_for_is_delivered_on_exit_0(lab, clock, monkeypatch):
    snap(lab, 0, status="working")  # busy when the resume began; grove open waits for idle, then types and exits 0
    lab.touch("fail_count", "1")
    lab.touch("snap_typed.json", shown(lab, "working"))
    assert go(lab, monkeypatch, "--prompt", "go") == 0
    assert fired(lab)["result"] == "delivered" and not enters(lab)


def test_a_blocked_agent_that_was_idle_before_took_the_line(lab, clock, monkeypatch):
    snap(lab, 0)
    lab.touch("snap_typed.json", shown(lab, "blocked"))
    assert go(lab, monkeypatch, "--prompt", "go") == 0
    assert "blocked" in fired(lab)["detail"] and not enters(lab)


def screen(token_in_box: bool) -> str:
    return "❯ [resume-X] go\n\n● done\n\n❯ \n" if not token_in_box else "● earlier\n\n❯ [resume-X] go\n\n⏵⏵ auto mode\n"


def test_a_fast_turn_already_over_is_told_from_an_unsent_line_by_the_input_box(lab, clock, monkeypatch):
    snap(lab, 0)
    lab.touch("snap_typed.json", shown(lab, "done"))
    # the screen shows the token in the scrollback, a fresh empty prompt after it
    monkeypatch.setattr(boot, "screen_read", lambda pid, tok, agent=None: (1, False))
    assert go(lab, monkeypatch, "--prompt", "go") == 0
    assert fired(lab)["result"] == "delivered" and "scrollback" in fired(lab)["detail"] and not enters(lab)


def test_the_token_in_the_input_box_is_told_from_one_in_the_scrollback(monkeypatch):
    import subprocess as sp

    class R:
        returncode = 0
        def __init__(self, out): self.stdout = out

    for box, want in ((True, (1, True)), (False, (1, False))):
        monkeypatch.setattr(sp, "run", lambda *a, _o=screen(box), **k: R(_o.replace("X", "abc123")))
        assert boot.screen_read("p", "[resume-abc123]") == want
    monkeypatch.setattr(sp, "run", lambda *a, **k: R("[resume-abc123] no marker here"))
    assert boot.screen_read("p", "[resume-abc123]") == (1, None)


# --- GH-21: the snapshot lists the agent before its pane can be read ---------------------------

def test_the_resume_waits_until_the_agents_pane_reads(lab, clock, monkeypatch):
    snap(lab, 0)  # listed and idle from the start ...
    lab.touch("pane_read_fails", "3")  # ... but the first 3 reads say "not found"
    assert go(lab, monkeypatch, "--prompt", "go") == 0
    reads = [c for c in lab.calls("herdr.log") if c.startswith("pane read")]
    assert len(reads) >= 5 and len(lab.calls("grove.log")) == 1  # 3 failed, then two equal reads; grove open ran once after
    assert fired(lab)["result"] == "delivered"


def test_a_screen_that_reads_only_late_after_an_unclear_error_is_polled_not_failed(lab, clock, monkeypatch):
    typed_then_error(lab, "working")
    lab.touch("pane_read_fails_after_typed", "2")  # once the line was typed, 2 reads fail, then the screen reads
    assert go(lab, monkeypatch, "--prompt", "go") == 0
    assert len(lab.calls("grove.log")) == 1 and fired(lab)["result"] == "delivered"


def test_a_turn_seen_only_while_the_screen_is_unreadable_is_not_forgotten(lab, clock, monkeypatch):
    snap(lab, 0)  # idle before the send; grove open fails without typing anything the screen shows
    lab.touch("snap_typed.0.json", shown(lab, "working"))  # the first look: a turn is running, the read fails
    lab.touch("snap_typed.1.json", shown(lab, "idle"))     # then it is over and the screen shows no token
    lab.touch("pane_read_fails_after_typed", "1")
    lab.touch("seq", "grove.HerdrError: pane wFH:p1 not found|touched\nok\n")
    assert go(lab, monkeypatch, "--prompt", "go") == 1
    assert len(lab.calls("grove.log")) == 1 and fired(lab)["result"] == "failed" and no_ok_mark(lab)
