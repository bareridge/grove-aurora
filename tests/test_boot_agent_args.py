"""grove boot arm --agent-args: the armed conversation restarted with extra arguments before its prompt."""
from __future__ import annotations

import io
import json
import sys

import pytest
from conftest import _exe

from grove_aurora import agentargs, boot

RUN = ["run", "--no-network-check", "--timeout", "600"]

# One pane: a shell, maybe an agent in it. state.json is what it holds; opts.json how it misbehaves.
PANE_HERDR = """#!{py}
import json, os, shlex, sys
d = os.environ["FAKE_DIR"]
def path(n): return os.path.join(d, n)
def load(n):
    try: return json.load(open(path(n)))
    except OSError: return {{}}
a = sys.argv[1:]
open(path("herdr.log"), "a").write(" ".join(a) + "\\n")
s, o = load("state.json"), load("opts.json")
def save(): json.dump(s, open(path("state.json"), "w"))
def put(pid, ppid, name, argv):
    p = os.path.join(os.environ["GROVE_AURORA_ROOTFS"], "proc", str(pid))
    os.makedirs(p, exist_ok=True)
    open(os.path.join(p, "stat"), "w").write("%d (%s) S %d 0 0" % (pid, name, ppid))
    open(os.path.join(p, "cmdline"), "w").write("".join(x + "\\0" for x in argv))
def wrapped(argv):
    # A sandbox, then a script named like the agent, then the agent. Both wrappers carry everything typed.
    inner = argv[:3] if o.get("wrapper_drops") else argv
    if o.get("inner_adds"): inner = inner + ["--model", "big"]
    chain = [(200, 100, "bwrap", ["bwrap", "--", "agy"] + argv[1:]), (201, 200, "agy", ["bash", "/usr/local/bin/agy"] + argv[1:]),
             (202, 201, "agy", inner), (203, 202, "agy", ["agy", "server"])]
    for c in chain: put(*c)
    put(300, 100, "agy", ["agy", "--conversation", "conv-1", "--model", "big"])  # a background job of the shell
    return [{{"name": n, "pid": i, "argv": v}} for i, _, n, v in chain[:o.get("in_front", 4)]]
if a[:2] == ["status", "server"]:
    print("status: running")
elif a[:2] == ["api", "snapshot"]:
    status = s.get("status", "idle")
    if s.get("busy", 0) > 0:
        s["busy"] -= 1; status = o.get("busy_as", "working"); save()
    pane = {{"pane_id": "w1:p1", "workspace_id": "w1", "cwd": "/nowhere"}}
    if s.get("argv"):
        pane.update(agent="agy", agent_status=status)
        if s.get("session"): pane["agent_session"] = {{"value": s["session"]}}
    print(json.dumps({{"result": {{"snapshot": {{"workspaces": [{{"workspace_id": "w1", "label": s.get("label", "Desk")}}], "panes": [pane]}}}}}}))
elif a[:2] == ["pane", "process-info"]:
    procs = [{{"name": "agy", "pid": 200, "argv": s["argv"]}}] if s.get("argv") else [{{"name": "bash", "pid": 100, "argv": ["bash"]}}]
    if s.get("argv") and o.get("wrapper"): procs = wrapped(s["argv"])
    print(json.dumps({{"result": {{"process_info": {{"shell_pid": 100, "foreground_process_group_id": 200 if s.get("argv") else 100, "foreground_processes": procs}}}}}}))
elif a[:2] == ["pane", "send-text"]:
    s["input"] = a[3]; save()
elif a[:2] == ["pane", "send-keys"]:
    if a[3] == "Enter" and s.get("input") == "/exit" and s.get("argv") and not o.get("never_quits"):
        s.update(argv=None, input="", screen="$ ")
    if a[3] == "ctrl+u": s["input"] = ""
    save()
elif a[:2] == ["pane", "run"]:
    argv = shlex.split(a[3])
    s.setdefault("ran", []).append(a[3])
    if o.get("rejects") in argv:
        s.update(screen="error: unknown option")
    else:
        if o.get("wrapper_drops") and not o.get("wrapper"): argv = argv[:3]
        session = "other" if o.get("opens_other") in argv else argv[2]
        s.update(argv=argv, session=None if o.get("reports_late") else session, status=o.get("status_after", "idle"), screen="welcome\\n>")
    save()
elif a[:2] == ["pane", "report-agent-session"]:
    s["session"] = a[a.index("--agent-session-id") + 1]; save()
elif a[:2] == ["pane", "read"]:
    print(s.get("screen", "") + ("\\n> " + s["input"] if s.get("input") else ""))
elif a[:2] == ["agent", "prompt"]:
    s.setdefault("prompts", []).append(a[3]); s.update(screen="> " + a[3], status="working"); save()
else:
    sys.exit(64)
"""


class Pane:
    def __init__(self, lab):
        self.lab = lab

    def set(self, **kw):
        state = {"argv": ["agy", "--conversation", "conv-1"], "session": "conv-1", "status": "idle", "screen": "welcome\n>"}
        self.lab.touch("state.json", json.dumps({**state, **kw}))

    def opts(self, **kw):
        self.lab.touch("opts.json", json.dumps(kw))

    @property
    def state(self) -> dict:
        return json.loads((self.lab.fake / "state.json").read_text())

    def reboot(self, monkeypatch, **kw):
        monkeypatch.setenv("GROVE_AURORA_BOOT_ID", "boot-2")
        self.set(**kw)

    def last(self) -> dict:
        return json.loads((self.lab.state / "boot.fired.json").read_text())


@pytest.fixture
def pane(lab, clock, tmp_path, monkeypatch):
    _exe(lab.bin / "herdr", PANE_HERDR)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    p = Pane(lab)
    p.set()
    p.opts()
    p.told = []
    monkeypatch.setattr(boot, "notify", lambda title, body: p.told.append((title, body)))
    return p


def allow(pane, agent="agy"):
    boot._write_json(agentargs.allowed_file(), {"machine": "lab-machine-1", "agents": [agent]})


def arm(args="--model big", *more):
    return boot.main(["arm", "--pane", "--prompt", "go on", f"--agent-args={args}", *more])


def test_arm_records_and_status_shows_them(pane, capsys):
    assert arm("--model 'a b'") == 0
    assert json.loads((pane.lab.state / "boot.json").read_text())["agent_args"] == ["--model", "a b"]
    capsys.readouterr()
    assert boot.main(["status"]) == 0
    assert "agent arguments: --model 'a b'" in capsys.readouterr().out
    assert boot.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["agent_args"] == ["--model", "a b"]


@pytest.mark.parametrize("text, message", [
    ("", "empty"),
    ("--model 'x", "No closing quotation"),
    ("--model a\nb", "control characters"),
    ("--model a\x1bb", "control characters"),
    ("do this --model x", "options only"),
    ("--model x -- y", "options only"),
    ("--conversation=other", "another conversation"),
    ("-c", "another conversation"),
    ("--hub", "leave the terminal UI"),
])
def test_arm_refuses(pane, capsys, text, message):
    allow(pane)
    assert arm(text) == 1
    assert message in capsys.readouterr().err and not (pane.lab.state / "boot.json").exists()


@pytest.mark.parametrize("text", ["--dangerously-skip-permissions", "--mode auto", "--settings x", "--model x stray"])
def test_flags_that_may_turn_prompts_off_wait_for_a_person(pane, capsys, text):
    assert arm(text) == 1
    assert "grove boot allow-args agy" in capsys.readouterr().err and not (pane.lab.state / "boot.json").exists()
    allow(pane, "claude")  # another agent's allowance does not count
    assert arm(text) == 1
    allow(pane)
    assert arm(text) == 0


def test_an_allowance_from_another_machine_does_not_count(pane, monkeypatch):
    allow(pane)
    monkeypatch.setenv("GROVE_AURORA_MACHINE_ID", "another")
    assert arm("--dangerously-skip-permissions") == 1


class Tty(io.StringIO):
    def isatty(self):
        return True


def test_allow_args_is_typed_by_a_person(pane, capsys, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO("yes\n"))
    assert boot.main(["allow-args", "agy"]) == 1 and agentargs.allowed_agents() == []
    monkeypatch.setattr(sys, "stdin", Tty("no\n"))
    assert boot.main(["allow-args", "agy"]) == 1 and agentargs.allowed_agents() == []
    monkeypatch.setattr(sys, "stdin", Tty("yes\n"))
    assert boot.main(["allow-args", "agy"]) == 0 and agentargs.allowed_agents() == ["agy"]
    assert boot.main(["allow-args", "agy", "--off"]) == 0 and agentargs.allowed_agents() == []


def test_the_agent_is_restarted_with_the_arguments_then_prompted(pane, monkeypatch):
    allow(pane)
    arm("--dangerously-skip-permissions --add-dir 'my dir;rm -rf x'")
    pane.reboot(monkeypatch)
    assert boot.main(RUN) == 0
    s = pane.state
    assert s["ran"] == ["agy --conversation conv-1 --dangerously-skip-permissions --add-dir 'my dir;rm -rf x'"]
    (line,) = s["prompts"]
    assert line.endswith("] go on")
    log = pane.lab.calls("herdr.log")
    assert log.index("pane send-text w1:p1 /exit") < next(i for i, x in enumerate(log) if x.startswith("agent prompt"))
    last = pane.last()
    assert last["result"] == "delivered" and "restarted with the arguments" in last["detail"] and "agent_args" not in last
    assert pane.told == []


def test_arguments_already_there(pane, monkeypatch):
    arm()
    pane.reboot(monkeypatch, argv=["agy", "--conversation", "conv-1", "--model", "big"])
    assert boot.main(RUN) == 0
    assert "ran" not in pane.state and "already had" in pane.last()["detail"] and len(pane.state["prompts"]) == 1


def test_a_busy_agent_is_ended_only_once_idle(pane, monkeypatch):
    arm()
    pane.reboot(monkeypatch, busy=8)
    assert boot.main(RUN) == 0 and pane.state["ran"]
    log = pane.lab.calls("herdr.log")
    assert log[:log.index("pane send-text w1:p1 /exit")].count("api snapshot") > 8


@pytest.mark.parametrize("status", ["working", "blocked"])
def test_an_agent_that_stays_busy_is_left_alone(pane, monkeypatch, status):
    arm()
    pane.opts(busy_as=status)
    pane.reboot(monkeypatch, busy=60)  # past the restart's wait, not past delivery's
    assert boot.main(RUN) == 0
    s = pane.state
    assert "ran" not in s and "pane send-text w1:p1 /exit" not in pane.lab.calls("herdr.log")
    assert len(s["prompts"]) == 1 and f"its agent is {status}" in pane.last()["detail"]
    assert pane.told[0][0] == "Boot resume: agent arguments not applied"


def test_a_rejected_flag_never_costs_the_resume(pane, monkeypatch):
    allow(pane)
    arm("--no-such-flag")
    pane.opts(rejects="--no-such-flag")
    pane.reboot(monkeypatch)
    assert boot.main(RUN) == 0
    s = pane.state
    assert s["ran"] == ["agy --conversation conv-1 --no-such-flag", "agy --conversation conv-1"]
    assert len(s["prompts"]) == 1 and "WITHOUT the agent arguments: with them it exited" in pane.last()["detail"]
    assert "WITHOUT" in pane.told[0][1]


def test_another_conversation_after_the_restart_is_ended(pane, monkeypatch):
    allow(pane)
    arm("--new-project")
    pane.opts(opens_other="--new-project")
    pane.reboot(monkeypatch)
    assert boot.main(RUN) == 0
    assert pane.state["ran"][-1] == "agy --conversation conv-1" and pane.state["session"] == "conv-1"
    assert "another conversation" in pane.last()["detail"]


def test_a_session_reported_late_is_told_to_herdr(pane, monkeypatch):
    arm()
    pane.opts(reports_late=True)
    pane.reboot(monkeypatch)
    assert boot.main(RUN) == 0 and len(pane.state["prompts"]) == 1
    assert any(x.startswith("pane report-agent-session w1:p1 --source herdr:antigravity_cli --agent agy") for x in pane.lab.calls("herdr.log"))


def test_a_wrapper_that_drops_them_is_said(pane, monkeypatch):
    arm()
    pane.opts(wrapper_drops=True)
    pane.reboot(monkeypatch)
    assert boot.main(RUN) == 0 and "does not show the arguments" in pane.last()["detail"] and pane.told


def test_an_agent_that_will_not_quit_keeps_running_and_is_prompted(pane, monkeypatch):
    arm()
    pane.opts(never_quits=True)
    pane.reboot(monkeypatch)
    assert boot.main(RUN) == 0
    s = pane.state
    assert "ran" not in s and s["input"] == "" and len(s["prompts"]) == 1 and "did not quit" in pane.last()["detail"]


def test_an_allowance_taken_back_after_arm(pane, monkeypatch):
    allow(pane)
    arm("--dangerously-skip-permissions")
    agentargs.allowed_file().unlink()
    pane.reboot(monkeypatch)
    assert boot.main(RUN) == 0 and "ran" not in pane.state and len(pane.state["prompts"]) == 1


def test_a_state_file_without_the_field(pane, monkeypatch, capsys):
    assert boot.main(["arm", "--pane", "--prompt", "go on"]) == 0
    assert "agent_args" not in json.loads((pane.lab.state / "boot.json").read_text())
    pane.reboot(monkeypatch)
    assert boot.main(["status"]) == 0 and "agent arguments" not in capsys.readouterr().out
    assert boot.main(RUN) == 0 and "ran" not in pane.state and ";" not in pane.last()["detail"]


def worktree(pane, monkeypatch, mode=""):
    pane.set(label="GH-1-Thing (proj)")
    if mode:
        (pane.lab.wt / ".git" / "grove-mode").write_text(mode + "\n")
    monkeypatch.delenv("HERDR_PANE_ID")


def arm_worktree(args):
    return boot.main(["arm", "--repo", "proj", "--folder", "GH-1-Thing", "--prompt", "go on", f"--agent-args={args}"])


def test_a_worktree_takes_its_own_conversation(pane, monkeypatch):
    worktree(pane, monkeypatch)
    assert arm_worktree("--model big") == 0
    s = json.loads((pane.lab.state / "boot.json").read_text())
    assert (s["session"], s["agent"]) == ("conv-1", "agy")


def test_a_worktree_with_no_conversation_is_refused(pane, monkeypatch, capsys):
    worktree(pane, monkeypatch)
    pane.set(label="GH-1-Thing (proj)", session=None)
    assert arm_worktree("--model big") == 1 and "no conversation" in capsys.readouterr().err


@pytest.mark.parametrize("given, typed", [
    ("--model big", "--dangerously-skip-permissions --model big"),
    ("--dangerously-skip-permissions", "--dangerously-skip-permissions"),
])
def test_the_recorded_mode_is_kept_and_not_doubled(pane, monkeypatch, given, typed):
    allow(pane)
    worktree(pane, monkeypatch, mode="full")
    assert arm_worktree(given) == 0
    pane.reboot(monkeypatch, label="GH-1-Thing (proj)")
    boot.main(RUN)
    assert pane.state["ran"] == [f"agy --conversation conv-1 {typed}"]


def test_the_recorded_mode_needs_the_allowance(pane, monkeypatch):
    worktree(pane, monkeypatch, mode="full")
    assert arm_worktree("--model big") == 0
    pane.reboot(monkeypatch, label="GH-1-Thing (proj)")
    boot.main(RUN)
    assert pane.state["ran"] == ["agy --conversation conv-1 --model big"]


def test_a_worktree_holding_another_conversation_is_not_restarted(pane, monkeypatch):
    worktree(pane, monkeypatch)
    arm_worktree("--model big")
    pane.reboot(monkeypatch, label="GH-1-Thing (proj)", session="conv-9")
    boot.main(RUN)
    assert "ran" not in pane.state and "pane send-text w1:p1 /exit" not in pane.lab.calls("herdr.log")
    assert pane.lab.calls("grove.log") and "another conversation" in pane.last()["detail"]


@pytest.mark.parametrize("flag", ["--bg", "--background", "--cloud", "--cloud=x", "--desktop", "--tmux"])
def test_claude_options_that_leave_the_terminal_are_refused_even_when_allowed(flag):
    with pytest.raises(boot.BootError, match="leave the terminal UI"):
        agentargs.check([flag], "claude")


@pytest.mark.parametrize("status", ["blocked", "working"])
def test_a_restarted_agent_that_asks_something_is_left_as_it_is(pane, monkeypatch, status):
    allow(pane)
    arm("--some-flag")
    pane.opts(status_after=status)
    pane.reboot(monkeypatch)
    assert boot.main(RUN) == 1
    s = pane.state
    assert s["ran"] == ["agy --conversation conv-1 --some-flag"] and "prompts" not in s
    assert pane.lab.calls("herdr.log").count("pane send-text w1:p1 /exit") == 1  # the restart's own, none after
    last = pane.last()
    assert last["result"] == "failed" and "left as it is" in last["detail"]
    assert pane.told[0][0] == "Boot resume failed" and "left as it is" in pane.told[0][1]


@pytest.mark.parametrize("timeout, restarted", [(200, False), (230, True)])
def test_time_is_kept_for_the_plain_resume_and_the_prompt(pane, monkeypatch, timeout, restarted):
    allow(pane)
    arm("--no-such-flag")
    pane.opts(rejects="--no-such-flag")
    pane.reboot(monkeypatch)
    assert boot.main(["run", "--no-network-check", "--timeout", str(timeout)]) == 0
    assert len(pane.state["prompts"]) == 1 and ("ran" in pane.state) is restarted
    assert ("WITHOUT" if restarted else "too little time") in pane.last()["detail"]


@pytest.mark.parametrize("in_front", [4, 1])  # the whole chain in the foreground group, or the sandbox alone
def test_the_arguments_are_looked_for_below_a_wrapper(pane, monkeypatch, in_front):
    arm()
    pane.opts(wrapper=True, in_front=in_front)
    pane.reboot(monkeypatch)
    assert boot.main(RUN) == 0 and "restarted with the arguments" in pane.last()["detail"] and pane.told == []


@pytest.mark.parametrize("in_front", [4, 1])
def test_a_wrappers_own_arguments_do_not_count(pane, monkeypatch, in_front):
    arm()
    pane.opts(wrapper=True, wrapper_drops=True, in_front=in_front)
    pane.reboot(monkeypatch)
    assert boot.main(RUN) == 0 and "does not show the arguments" in pane.last()["detail"] and pane.told


def test_arguments_already_there_below_a_wrapper(pane, monkeypatch):
    arm()
    pane.opts(wrapper=True, inner_adds=True, in_front=1)
    pane.reboot(monkeypatch)
    assert boot.main(RUN) == 0 and "ran" not in pane.state and "already had" in pane.last()["detail"]


def test_an_explicit_agent_that_does_not_match_is_refused(pane, monkeypatch, capsys):
    worktree(pane, monkeypatch)
    argv = ["arm", "--repo", "proj", "--folder", "GH-1-Thing", "--agent-args=--model big", "--agent"]
    assert boot.main([*argv, "claude"]) == 1
    assert "no claude conversation" in capsys.readouterr().err and not (pane.lab.state / "boot.json").exists()
    assert boot.main([*argv, "agy"]) == 0
