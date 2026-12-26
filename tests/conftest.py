"""Every test runs in a sandbox: its own HOME, XDG_CONFIG_HOME, dev folder and state folder,
a fake boot ID, and a PATH that finds only fakes (herdr, grove, systemctl) before anything real.
Nothing here reboots, installs a real unit, or arms a real hook."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

FAKE_HERDR = """#!{py}
import json, os, sys
d = os.environ["FAKE_DIR"]
def touch(n): open(os.path.join(d, n), "w").close()
def has(n): return os.path.exists(os.path.join(d, n))
with open(os.path.join(d, "herdr.log"), "a") as f: f.write(" ".join(sys.argv[1:]) + "\\n")
a = sys.argv[1:]
if a[:2] == ["status", "server"]:
    if has("server_up"):
        print("status: running"); sys.exit(0)
    if has("server_started") and not has("never_up"):
        touch("server_up")  # ready on the poll after it was started
    print("status: not running"); sys.exit(1)
if a[:1] == ["server"]:
    touch("server_started"); sys.exit(0)
def typed_ok():  # a snapshot grove open made is from its own boot: after a reboot the screen is new
    return has("snap_typed.json") and has("pane.txt") and (not has("auto_boot") or open(os.path.join(d, "auto_boot")).read() == os.environ.get("GROVE_AURORA_BOOT_ID", ""))
def pane_snap(status):
    pane = {{"pane_id": "wFH:p1", "workspace_id": "wFH", "agent": "claude", "agent_status": status}}
    ws = {{"workspace_id": "wFH", "label": "GH-1-Thing (proj)"}}
    return json.dumps({{"id": "x", "result": {{"snapshot": {{"workspaces": [ws], "panes": [pane]}}}}}})
if a[:2] == ["api", "snapshot"] and not has("snap.0.json") and not has("no_default_snap"):
    # a test that gave no snapshots: the armed agent is idle until grove open has typed its line, then working
    sys.stdout.write(open(os.path.join(d, "snap_typed.json")).read() if typed_ok() else pane_snap("idle")); sys.exit(0)
if a[:2] == ["api", "snapshot"] and has("snap.0.json"):
    # snap.<n>.json: the n-th call's snapshot (the last one stays once the calls pass it); "restored" appears with snap.<restored_at>
    n = int(open(os.path.join(d, "snap_n")).read()) if has("snap_n") else 0
    open(os.path.join(d, "snap_n"), "w").write(str(n + 1))
    k = n
    if has("snap_enter.json") and has("enter_pressed"): sys.stdout.write(open(os.path.join(d, "snap_enter.json")).read()); sys.exit(0)
    if has("snap_typed.0.json") and has("pane.txt"):  # a sequence once the line is typed, the last one stays
        t = int(open(os.path.join(d, "typed_n")).read()) if has("typed_n") else 0
        open(os.path.join(d, "typed_n"), "w").write(str(t + 1))
        while t and not has("snap_typed.%d.json" % t): t -= 1
        sys.stdout.write(open(os.path.join(d, "snap_typed.%d.json" % t)).read()); sys.exit(0)
    if typed_ok(): sys.stdout.write(open(os.path.join(d, "snap_typed.json")).read()); sys.exit(0)
    while k and not has("snap.%d.json" % k): k -= 1
    if has("restored_at") and n >= int(open(os.path.join(d, "restored_at")).read()): touch("restored")
    sys.stdout.write(open(os.path.join(d, "snap.%d.json" % k)).read()); sys.exit(0)
if a[:2] == ["pane", "send-keys"]:
    if has("lose_enters"):  # the agent is not taking keys yet: the first N presses are lost
        n = int(open(os.path.join(d, "lose_enters")).read() or 0)
        if n > 0: open(os.path.join(d, "lose_enters"), "w").write(str(n - 1)); sys.exit(0)
    touch("enter_pressed")
    if has("clear_on_enter"): open(os.path.join(d, "pane.txt"), "w").close()  # a fast turn: the line is gone from the screen
    sys.exit(0)
if a[:2] == ["pane", "read"]:
    if has("pane_read_fail"): print("pane not found", file=sys.stderr); sys.exit(1)
    if has("read_fails_once_typed") and has("pane.txt") and not has("pane_read_fails_after_typed"): print("pane not found", file=sys.stderr); sys.exit(1)
    for flag in ("pane_read_fails", "pane_read_fails_after_typed"):  # the first N reads fail (the latter: counted from the typing)
        if has(flag) and (flag == "pane_read_fails" or has("pane.txt")):
            n = int(open(os.path.join(d, flag)).read() or 0)
            if n > 0: open(os.path.join(d, flag), "w").write(str(n - 1)); print("pane not found", file=sys.stderr); sys.exit(1)
    if has("pane.txt"): sys.stdout.write(open(os.path.join(d, "pane.txt")).read())
    sys.exit(0)
if a[:2] == ["agent", "prompt"]:  # herdr types the line and presses Enter
    if has("prompt_fail"): os.remove(os.path.join(d, "prompt_fail")); print("agent is not ready", file=sys.stderr); sys.exit(1)
    open(os.path.join(d, "pane.txt"), "a").write((open(os.path.join(d, "typed_as")).read() if has("typed_as") else "{{}}").format(a[3]) + "\\n")
    sys.exit(0)
sys.exit(64)
"""

FAKE_GROVE = """#!{py}
import json, os, sys
d = os.environ["FAKE_DIR"]
def has(n): return os.path.exists(os.path.join(d, n))
rec = {{"argv": sys.argv[1:], "herdr_env": os.environ.get("HERDR_ENV"), "stdin": sys.stdin.read(),
       "armed_file_present": os.path.exists(os.environ["GROVE_AURORA_HOME"] + "/boot.json"),
       "server_up": has("server_up")}}
if sys.argv[1:2] == ["notify"]:
    open(os.path.join(d, "notify.log"), "a").write(" ".join(sys.argv[2:]) + "\\n"); sys.exit(0)
with open(os.path.join(d, "grove.log"), "a") as f: f.write(json.dumps(rec) + "\\n")
if has("seq"):  # one line per call: "ok", or an error message ("|typed": the prompt reached the pane before it failed)
    lines = open(os.path.join(d, "seq")).read().splitlines()
    if lines:
        first = lines.pop(0)
        open(os.path.join(d, "seq"), "w").write("\\n".join(lines))
        if first != "ok":
            msg, _, how = first.partition("|")
            if how == "typed": open(os.path.join(d, "pane.txt"), "a").write(rec["stdin"] + "\\n")
            if how == "touched": open(os.path.join(d, "pane.txt"), "a").close()  # the screen exists but does not show the line
            print(msg, file=sys.stderr); sys.exit(1)
if has("restored_needed") and not has("restored"):
    print("grove.HerdrError: pane wFH:p1 not found", file=sys.stderr); sys.exit(1)
if not rec["server_up"]:
    print("herdr is not running", file=sys.stderr); sys.exit(1)
if has("fail_msg"):
    print(open(os.path.join(d, "fail_msg")).read(), file=sys.stderr); sys.exit(1)
p = os.path.join(d, "fail_count")
if has("fail_count"):
    n = int(open(p).read() or 0)
    if n > 0:
        open(p, "w").write(str(n - 1)); print("the agent is working: nothing was sent", file=sys.stderr); sys.exit(1)
if not has("no_type"):  # the line is on the agent's screen and the agent is working on it
    open(os.path.join(d, "pane.txt"), "a").write(rec["stdin"] + "\\n")
    if not has("snap_typed.json") or has("auto_boot"):
        open(os.path.join(d, "auto_boot"), "w").write(os.environ.get("GROVE_AURORA_BOOT_ID", ""))
        pane = {{"pane_id": "wFH:p1", "workspace_id": "wFH", "agent": "claude", "agent_status": "working"}}
        ws = {{"workspace_id": "wFH", "label": "GH-1-Thing (proj)"}}
        open(os.path.join(d, "snap_typed.json"), "w").write(json.dumps({{"id": "x", "result": {{"snapshot": {{"workspaces": [ws], "panes": [pane]}}}}}}))
print("Sent the prompt to the claude in the workspace.")
"""

FAKE_SYSTEMCTL = """#!{py}
import os, sys
d = os.environ["FAKE_DIR"]
with open(os.path.join(d, "systemctl.log"), "a") as f: f.write(" ".join(sys.argv[1:]) + "\\n")
a = sys.argv[1:]
if a[:1] == ["show"] and os.path.exists(os.path.join(d, "systemctl_show")):
    print(open(os.path.join(d, "systemctl_show")).read(), end="")
if a[:2] == ["--user", "is-enabled"] and os.path.exists(os.path.join(d, "not_enabled")):
    print("disabled"); sys.exit(1)
"""


FAKE_LAST = """#!{py}
import os, sys
p = os.path.join(os.environ["FAKE_DIR"], "last.txt")
if os.path.exists(p): sys.stdout.write(open(p).read())
"""


class Lab:
    def __init__(self, root: Path):
        self.root = root
        self.dev = root / "dev"
        self.fake = root / "fake"
        self.bin = root / "bin"
        self.state = root / "state"
        self.config = root / "config"
        self.wt = self.dev / "proj" / "GH-1-Thing"

    def calls(self, name: str) -> list:
        f = self.fake / name
        if not f.exists():
            return []
        lines = f.read_text(encoding="utf-8").splitlines()
        return [json.loads(x) for x in lines] if name == "grove.log" else lines

    def reboots(self, *ago: float) -> None:
        """What `last -x -F reboot` shows: one reboot line per boot, each this many seconds ago."""
        now = time.time()
        fmt = "%a %b %d %H:%M:%S %Y"
        lines = [f"reboot   system boot  6.8.0-aurora {time.strftime(fmt, time.localtime(now - a))}   still running" for a in ago]
        self.touch("last.txt", "\n".join(lines) + "\n\nwtmp begins\n")

    def prompt(self) -> str:
        """The prompt the agent was told to read: the private file holding the exact text of the last firing."""
        return (self.state / "boot-prompt.txt").read_text(encoding="utf-8")

    def touch(self, name: str, text: str = "") -> None:
        (self.fake / name).write_text(text, encoding="utf-8")


def _exe(path: Path, body: str) -> None:
    path.write_text(body.format(py=sys.executable), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.fixture
def lab(tmp_path, monkeypatch) -> Lab:
    lab = Lab(tmp_path)
    for d in (lab.fake, lab.bin, lab.state, lab.config):
        d.mkdir()
    lab.wt.mkdir(parents=True)
    (lab.dev / "proj" / "main").mkdir()
    subprocess.run(["git", "-C", str(lab.wt), "init", "-q", "-b", "GH-1-Thing"], check=True, capture_output=True)
    _exe(lab.bin / "herdr", FAKE_HERDR)
    _exe(lab.bin / "grove", FAKE_GROVE)
    _exe(lab.bin / "systemctl", FAKE_SYSTEMCTL)
    _exe(lab.bin / "last", FAKE_LAST)
    # PATH is the fakes and git alone (a symlink in a folder of its own): no /usr/bin, so a fake
    # taken away is absent, never replaced by the real systemctl, herdr or grove.
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "git").symlink_to(shutil.which("git"))
    monkeypatch.setenv("PATH", f"{lab.bin}{os.pathsep}{tools}")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(lab.config))
    monkeypatch.setenv("GROVE_AURORA_HOME", str(lab.state))
    monkeypatch.setenv("GROVE_AURORA_BOOT_ID", "boot-1")
    monkeypatch.setenv("GROVE_AURORA_MACHINE_ID", "lab-machine-1")
    monkeypatch.delenv("GROVE_AURORA_GROVE", raising=False)
    monkeypatch.setenv("GROVE_AURORA_ROOTFS", str(tmp_path / "rootfs"))  # stands in for / (mounts, crypttab, linger): the host's are never read
    monkeypatch.setenv("GROVE_DEV", str(lab.dev))
    monkeypatch.setenv("FAKE_DIR", str(lab.fake))
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    monkeypatch.chdir(lab.wt)
    # The fakes, never the real ones: a real systemctl, herdr or grove here would be a bug in the sandbox.
    for name in ("systemctl", "herdr", "grove"):
        assert Path(shutil.which(name)).parent == lab.bin
    return lab


class FakeClock:
    """time for boot.py: sleeping advances the clock, so a timeout takes no real time."""

    def __init__(self):
        self.now = 1000.0

    strftime = staticmethod(time.strftime)

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now + 1_700_000_000  # wall time, moved only by sleep() and advance()

    def sleep(self, s: float) -> None:
        self.now += s

    advance = sleep



@pytest.fixture
def clock(monkeypatch) -> FakeClock:
    from grove_aurora import boot

    c = FakeClock()
    monkeypatch.setattr(boot, "time", c)
    return c
