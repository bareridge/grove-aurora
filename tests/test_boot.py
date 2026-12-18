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
    assert call["stdin"] == "verify the module loads" and call["herdr_env"] == "1" and call["server_up"]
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
