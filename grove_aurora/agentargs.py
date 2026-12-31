"""grove boot arm --agent-args: bring the armed conversation back with extra arguments.

herdr resumes a conversation with its own fixed command, so options the session was first started with are
lost. `run` therefore ends that agent once it is back and idle, and types its own resume command plus the
arguments in the same pane's shell (which is where people's wrapper functions are). A restarted agent that
exits, opens another conversation or sits idle without being ready is replaced by the plain resume command.
One left working or asking something (a startup question) is never ended: it stays as it is, the prompt may
not be delivered, and the owner is told."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import unicodedata
from pathlib import Path

from grove_aurora import boot, deadman
from grove_aurora.preflight import root_fs

# Per agent: how herdr itself resumes a session, its herdr report source, its process names, flags that
# would open another conversation or leave the terminal UI (never accepted), and flags known to leave
# permission prompts as they are (with whether each takes a value). Any other flag needs `allow-args`.
AGENTS = {
    "claude": {"resume": ["claude", "--resume"], "source": "herdr:claude", "processes": {"claude"},
               "never": {"-r", "--resume", "-c", "--continue", "--session-id", "--fork-session", "--from-pr", "--teleport", "-p", "--print",
                         "--bg", "--background", "--cloud", "--desktop", "--tmux"},
               "harmless": {"--model": True, "--effort": True}},
    "codex": {"resume": ["codex", "resume"], "source": "herdr:codex", "processes": {"codex", "codex.exe"},
              "never": {"--last", "--all"},
              "harmless": {"--model": True, "-m": True}},
    "agy": {"resume": ["agy", "--conversation"], "source": "herdr:antigravity_cli", "processes": {"agy"},
            "never": {"--conversation", "--resume", "-r", "-c", "--continue", "-p", "--print", "--prompt", "-i", "--prompt-interactive", "--hub"},
            "harmless": {"--model": True, "--effort": True}},
    "opencode": {"resume": ["opencode", "--session"], "source": "herdr:opencode", "processes": {"opencode", "opencode.exe"},
                 "never": {"-s", "--session", "-c", "--continue", "--fork", "--prompt"},
                 "harmless": {"--model": True, "-m": True}},
}
# The flags grove itself starts each agent with for the permission mode it recorded (grove-mode in the
# worktree's git folder). "ask" is each agent's default and needs none.
MODE_FLAGS = {
    "claude": {"edits": ["--permission-mode", "acceptEdits"], "auto": ["--permission-mode", "auto"], "full": ["--permission-mode", "bypassPermissions"]},
    "codex": {"edits": ["-s", "workspace-write", "-a", "on-request"], "auto": ["--approve-for-me"], "full": ["--dangerously-bypass-approvals-and-sandbox"]},
    "agy": {"edits": ["--mode", "accept-edits"], "auto": ["--mode", "auto"], "full": ["--dangerously-skip-permissions"]},
}
# codex refuses two of these together, so a given one replaces the recorded mode's flags altogether.
CODEX_PERMISSION = {"-s", "--sandbox", "-a", "--ask-for-approval", "--approve-for-me", "--dangerously-bypass-approvals-and-sandbox"}
MAX_ARGS, MAX_BYTES = 32, 4096

IDLE_WAIT = 120  # for the conversation to be back and idle before it is ended
EXIT_WAIT = 30  # for /exit to give the pane back to its shell
START_WAIT = 90  # for a resumed agent to be back and idle
# The time `run` has is shared so that a failed restart still leaves enough for the plain resume and the prompt.
FIRST_WAIT = 45  # the least the restart with the arguments is given
PLAIN_WAIT = 60  # for the plain resume after it
PROMPT_WAIT = 45  # for delivering the prompt
RESERVE = EXIT_WAIT + PLAIN_WAIT + PROMPT_WAIT  # kept back from the first attempt (which may need ending)
NEEDED = EXIT_WAIT + FIRST_WAIT + RESERVE  # with less time than this left, nothing is restarted


# --- what arm accepts ------------------------------------------------------------------------

def _printable(text: str) -> bool:
    return not any(unicodedata.category(c).startswith("C") or unicodedata.category(c) in ("Zl", "Zp") for c in text)


def parse(text: str) -> list[str]:
    """--agent-args as a list, split the way a shell would."""
    if not _printable(text):
        raise boot.BootError("--agent-args: control characters are refused.")
    try:
        args = shlex.split(text)
    except ValueError as e:
        raise boot.BootError(f"--agent-args: {e}.") from None
    if not args:
        raise boot.BootError("--agent-args is empty.")
    return args


def check(args: list, agent: str) -> None:
    """Refuse what is never typed, whoever has allowed what."""
    if agent not in AGENTS:
        raise boot.BootError(f"--agent-args: grove boot can restart {', '.join(AGENTS)}, not {agent or 'an unknown agent'}.")
    if not (isinstance(args, list) and args and all(isinstance(a, str) and _printable(a) for a in args)):
        raise boot.BootError("--agent-args: control characters are refused.")
    if len(args) > MAX_ARGS or sum(len(a.encode()) for a in args) > MAX_BYTES:
        raise boot.BootError(f"--agent-args: at most {MAX_ARGS} arguments and {MAX_BYTES} bytes.")
    if not args[0].startswith("-") or "--" in args:
        raise boot.BootError("--agent-args takes options only: a bare word would be read by the agent as a prompt or a command.")
    bad = [a for a in args if a.split("=", 1)[0] in AGENTS[agent]["never"]]
    if bad:
        raise boot.BootError(f"--agent-args: {bad[0]} would open another conversation or leave the terminal UI.")


def needing_allowance(args: list[str], agent: str) -> list[str]:
    """The arguments not known to leave permission prompts as they are."""
    harmless = AGENTS[agent]["harmless"]
    out, i = [], 0
    while i < len(args):
        name, eq, _ = args[i].partition("=")
        if name not in harmless:
            out.append(args[i])
        elif harmless[name] and not eq:
            if i + 1 < len(args) and not args[i + 1].startswith("-"):
                i += 1
        i += 1
    return out


# --- a person's allowance --------------------------------------------------------------------

def allowed_file() -> Path:
    return boot.home() / "allowed-args.json"


def allowed_agents() -> list[str]:
    data = boot._read_json(allowed_file()) or {}
    agents = data.get("agents")
    if data.get("machine") != deadman.machine_id() or not isinstance(agents, list):
        return []
    return [a for a in agents if a in AGENTS]


def require_allowance(args: list[str], agent: str) -> None:
    extra = needing_allowance(args, agent)
    if extra and agent not in allowed_agents():
        raise boot.BootError(f"{extra[0]} may turn permission prompts off, which is a person's decision. Once that person has decided, "
                             f"they run `grove boot allow-args {agent}` in a terminal on this machine (once; `--off` takes it back).")


def cmd_allow(args) -> int:
    agents = allowed_agents()
    if args.agent is None:
        print(f"Allowed to be brought back with any arguments: {', '.join(agents) or 'no agent'}.")
        return 0
    if args.agent not in AGENTS:
        raise boot.BootError(f"one of {', '.join(AGENTS)}, not {args.agent}.")
    if args.off:
        agents = [a for a in agents if a != args.agent]
    else:
        if not sys.stdin.isatty():
            raise boot.BootError("this is a person's decision: run it in a terminal of your own.")
        print(f"`grove boot arm --agent-args` will then accept any option for {args.agent} on this machine, including ones that\n"
              "turn its permission prompts off: an agent that arms a reboot could bring itself back asking nothing.")
        print("Type yes to allow it: ", end="", flush=True)
        if sys.stdin.readline().strip().lower() != "yes":
            raise boot.BootError("not allowed: nothing changed.")
        agents = sorted({*agents, args.agent})
    boot._write_json(allowed_file(), {"machine": deadman.machine_id(), "agents": agents})
    print(f"{args.agent}: {'allowed' if args.agent in agents else 'not allowed'}.")
    return 0


def arm_target(target: dict, args: list[str], asked: str | None = None) -> dict:
    """target with the conversation a restart needs, or a refusal. asked: an explicit --agent, which the
    conversation must be of."""
    if target.get("target") != "session":
        snap = boot.herdr_snapshot()
        if snap is None:
            raise boot.BootError("--agent-args: herdr does not answer, so the conversation to bring back is not known.")
        here = os.environ.get("HERDR_PANE_ID")
        agents = [p for p in boot.target_agents(snap, target)[1] if not asked or p.get("agent") == asked]
        if asked and not agents:
            raise boot.BootError(f"--agent-args: there is no {asked} conversation in that worktree's workspace (--agent {asked}).")
        pane = next((p for p in agents if here and p.get("pane_id") == here), None) or boot.pick_pane(snap, {**target, "session": ""})
        session = str(((pane or {}).get("agent_session") or {}).get("value") or "")
        if not session:
            raise boot.BootError("--agent-args: herdr knows no conversation in that worktree's workspace, so there is none to bring back.")
        target = {**target, "session": session, "agent": pane["agent"]}
    check(args, target["agent"])
    require_allowance(args, target["agent"])
    if target["session"].startswith("-") or not _printable(target["session"]):
        raise boot.BootError("--agent-args: the conversation's ID cannot be typed safely.")
    return {**target, "agent_args": args}


# --- the pane --------------------------------------------------------------------------------

def _herdr(*args: str) -> str | None:
    try:
        r = subprocess.run(["herdr", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def process_info(pane_id: str) -> dict | None:
    out = _herdr("pane", "process-info", "--pane", pane_id)
    try:
        info = json.loads(out or "")["result"]["process_info"]
    except (ValueError, KeyError, TypeError):
        return None
    return info if isinstance(info, dict) else None


def process_table() -> dict[int, dict]:
    """{pid: {pid, ppid, name, argv}} from /proc; empty where there is none (macOS)."""
    table: dict[int, dict] = {}
    try:
        entries = list((root_fs() / "proc").iterdir())
    except OSError:
        return table
    for d in entries:
        if not d.name.isdigit():
            continue
        try:
            stat = (d / "stat").read_text(encoding="utf-8", errors="replace")
            raw = (d / "cmdline").read_bytes()
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue  # it ended while being read
        argv = [a.decode("utf-8", "replace") for a in raw.split(b"\0")[:-1]]
        table[int(d.name)] = {"pid": int(d.name), "ppid": ppid, "name": stat.split("(", 1)[-1].rsplit(")", 1)[0], "argv": argv}
    return table


def _is_agent(p: dict, names: set) -> bool:
    argv = p.get("argv") or []
    if p.get("name") in names or any(Path(a).name in names for a in argv[:1]):
        return True
    return len(argv) > 1 and Path(argv[0]).name in ("node", "bun") and Path(argv[1]).name in names


def names_session(argv: list[str], session: str) -> bool:
    return any(a == session or a.partition("=")[2] == session for a in argv)


def agent_processes(info: dict, agent: str, session: str) -> list[dict]:
    """The agent itself among the pane's foreground processes and everything they started: a wrapper (a shell
    function, a sandbox, a script, even one named like the agent) comes before it, and may hold arguments the
    agent never gets. So of the processes that look like the agent, those naming the conversation are taken
    (not its own helpers), and of those the ones with no other below them."""
    table = process_table()
    front = {p.get("pid"): p for p in info.get("foreground_processes") or []}
    # Never from the shell itself: its background jobs are not what runs in the pane now.
    tree = {pid for pid in front if pid != info.get("shell_pid")}
    grew = True
    while grew:
        more = {pid for pid, p in table.items() if p["ppid"] in tree and pid not in tree}
        grew = bool(more)
        tree |= more
    procs = {pid: table[pid] for pid in tree if pid in table}
    procs.update(front)
    found = [p for p in procs.values() if _is_agent(p, AGENTS[agent]["processes"])]
    found = [p for p in found if names_session(p.get("argv") or [], session)] or found
    above: set = set()
    for p in found:
        pid = table.get(p.get("pid"), {}).get("ppid")
        while pid in table and pid not in above:
            above.add(pid)
            pid = table[pid]["ppid"]
    return [p for p in found if p.get("pid") not in above]


def shows_args(procs: list[dict], args: list[str]) -> bool:
    return any(has_args(p.get("argv") or [], args) for p in procs)


def at_shell(info: dict) -> bool:
    return bool(info.get("shell_pid")) and info.get("foreground_process_group_id") == info.get("shell_pid")


def groups(args: list[str]) -> list[list[str]]:
    """Each flag with the values that follow it."""
    out: list[list[str]] = []
    for a in args:
        if a.startswith("-") or not out:
            out.append([a])
        else:
            out[-1].append(a)
    return out


def has_args(argv: list[str], args: list[str]) -> bool:
    return all(any(argv[i:i + len(g)] == g for i in range(len(argv))) for g in groups(args))


def pane_by(snap: dict | None, key: str, value: str) -> dict | None:
    for p in (snap or {}).get("panes", []):
        got = (p.get("agent_session") or {}).get("value") if key == "session" else p.get(key)
        if got == value and (key != "session" or p.get("agent")):
            return p
    return None


def wait_idle(state: dict, deadline: float) -> tuple[dict | None, str]:
    """(the armed conversation's pane once it is idle on two looks, '') or (None, why not)."""
    stop = min(deadline, boot.time.monotonic() + IDLE_WAIT)
    idle, missing, why = 0, 0, "the conversation is not back"
    while True:
        snap = boot.herdr_snapshot()
        pane = pane_by(snap, "session", state["session"])
        if pane is None:
            idle = 0
            why = "the armed conversation is not in herdr"
            others = boot.target_agents(snap, state)[1] if snap and state.get("target") != "session" else []
            missing += 1 if snap else 0
            if state.get("target") != "session" and missing >= 5:
                return None, "the pane holds another conversation" if others else why
        elif pane.get("agent") != state["agent"]:
            return None, "the pane holds another agent"
        elif pane.get("agent_status") in ("idle", "done"):
            idle += 1
            if idle >= 2:
                return pane, ""
        else:
            idle, why = 0, f"its agent is {pane.get('agent_status') or 'unknown'}"
        if boot.time.monotonic() >= stop:
            return None, why
        boot.time.sleep(boot.POLL)


def end_agent(pane_id: str, agent: str, session: str, deadline: float) -> str:
    """/exit, until the pane is back at its shell. '' when it is; else why not, with what was typed removed."""
    pane = pane_by(boot.herdr_snapshot(), "pane_id", pane_id)
    if not pane or pane.get("agent_status") not in ("idle", "done"):
        return "its agent is no longer idle"
    if _herdr("pane", "send-text", pane_id, "/exit") is None or not boot.press_enter(pane_id):
        return "herdr could not type into the pane"
    stop = min(deadline, boot.time.monotonic() + EXIT_WAIT)
    gone, polls, presses = 0, 0, 0
    while boot.time.monotonic() < stop:
        boot.time.sleep(boot.POLL)
        polls += 1
        info = process_info(pane_id)
        if info and at_shell(info) and not agent_processes(info, agent, session):
            gone += 1
            if gone >= 2:
                return ""
            continue
        gone = 0
        # A lost Enter (GH-19), or a command menu that takes a second one: only while /exit is still in the input.
        if polls % 2 == 0 and presses < 3 and boot.in_input_box(boot.pane_text(pane_id) or "", "/exit", agent):
            boot.press_enter(pane_id)
            presses += 1
    _herdr("pane", "send-keys", pane_id, "Escape")  # a question /exit may have raised
    _herdr("pane", "send-keys", pane_id, "ctrl+u")
    return "it did not quit on /exit"


def start_agent(pane_id: str, state: dict, argv: list[str], deadline: float) -> str:
    """Type argv into the pane's shell and wait for the same conversation to be back and idle.
    'ok', 'exited' (back at the shell), 'other' (another conversation), or 'stuck' (running, never idle)."""
    agent, session = state["agent"], state["session"]
    if _herdr("pane", "run", pane_id, shlex.join(argv)) is None:
        return "exited"
    stop = min(deadline, boot.time.monotonic() + START_WAIT)
    seen, gone, ready, last = False, 0, 0, None
    while True:
        boot.time.sleep(boot.POLL)
        info = process_info(pane_id)
        procs = agent_processes(info, agent, session) if info else []
        if procs:
            seen, gone = True, 0
            pane = pane_by(boot.herdr_snapshot(), "pane_id", pane_id) or {}
            reported = (pane.get("agent_session") or {}).get("value")
            if reported and reported != session:
                return "other"
            text = boot.pane_text(pane_id)
            if pane.get("agent_status") in ("idle", "done") and text is not None and (reported or any(names_session(p.get("argv") or [], session) for p in procs)):
                if not reported:
                    # Some agents report their session only with their first turn: the process's own command line
                    # says which it is, and herdr is told, so the prompt is delivered to this conversation.
                    _herdr("pane", "report-agent-session", pane_id, "--source", AGENTS[agent]["source"], "--agent", agent,
                           "--seq", str(int(boot.time.time() * 1e9)), "--agent-session-id", session)
                ready = ready + 1 if text == last else 0
                last = text
                if ready >= 1 and reported:
                    return "ok"
            else:
                ready, last = 0, None
        elif info and at_shell(info):
            gone += 1
            if gone >= (3 if seen else 10):
                return "exited"
        if boot.time.monotonic() >= stop:
            return "stuck" if procs else "exited"


FAILED = {"exited": "it exited", "other": "it came up in another conversation", "stuck": "it did not come back idle"}


def apply(state: dict, deadline: float) -> tuple[str, bool]:
    """Restart the armed conversation with state['agent_args']. Returns (what happened, whether the
    arguments are NOT in effect). Never raises for anything herdr does: the prompt comes next."""
    args, agent = state.get("agent_args"), state.get("agent", "")
    try:
        check(args, agent)
        require_allowance(args, agent)
        if not state.get("session"):
            return "agent arguments not applied: no conversation was recorded at arm", True
        if deadline - boot.time.monotonic() < NEEDED:
            return "agent arguments not applied: too little time was left to restart the agent", True
        pane, why = wait_idle(state, deadline - NEEDED)
        if pane is None:
            return f"agent arguments not applied: {why}", True
        pane_id = pane["pane_id"]
        info = process_info(pane_id)
        procs = agent_processes(info, agent, state["session"]) if info else []
        if not procs:
            return "agent arguments not applied: the agent's process cannot be read", True
        if shows_args(procs, args):
            return "the agent already had the arguments", False
        if not info.get("shell_pid") or any(p.get("pid") == info.get("shell_pid") for p in procs):
            return "agent arguments not applied: the pane has no shell of its own to start the agent from", True
        why = end_agent(pane_id, agent, state["session"], deadline)
        if why:
            return f"agent arguments not applied: {why}", True
    except boot.BootError as e:
        return f"agent arguments not applied: {e}", True
    except Exception as e:  # nothing was ended yet: deliver to the agent as it is
        return f"agent arguments not applied: {type(e).__name__}: {e}", True
    return _restart(state, pane_id, deadline)


def _restart(state: dict, pane_id: str, deadline: float) -> tuple[str, bool]:
    """The agent has been ended: it comes back with the arguments, or else without them."""
    agent, args = state["agent"], state["agent_args"]
    resume = [*AGENTS[agent]["resume"], state["session"]]
    boot.log(f"restarting the {agent} with: {shlex.join(args)}")
    try:
        outcome = start_agent(pane_id, state, [*resume, *mode_args(state), *args], deadline - RESERVE)
        if outcome == "ok":
            info = process_info(pane_id)
            if info and shows_args(agent_processes(info, agent, state["session"]), args):
                return "the agent was restarted with the arguments", False
            return "the agent was restarted, but its process does not show the arguments (a wrapper may drop them)", True
        why = FAILED[outcome]
    except Exception as e:
        why = f"{type(e).__name__}: {e}"
    info = process_info(pane_id)
    if not (info and at_shell(info)):
        # Something still runs there. End it only if it is idle; never one that is working or asking something.
        stuck = end_agent(pane_id, agent, state["session"], deadline - PLAIN_WAIT - PROMPT_WAIT)
        if stuck:
            return f"agent arguments not applied ({why}), and the pane was left as it is: {stuck}", True
    boot.log(f"the restart with the arguments failed ({why}): resuming without them")
    again = start_agent(pane_id, state, resume, deadline - PROMPT_WAIT)
    if again == "ok":
        return f"came back WITHOUT the agent arguments: with them {why}", True
    return f"agent arguments failed ({why}), and without them {FAILED[again]}", True


def mode_args(state: dict) -> list[str]:
    """For a worktree: the flags of the permission mode grove recorded there, which herdr's resume loses, so a
    restart keeps it. Only where a person has allowed it, and never a flag the given arguments already set."""
    if state.get("target") == "session" or state["agent"] not in allowed_agents():
        return []
    path = boot.dev_root() / state["repo"] / state["folder"]
    gitdir = boot._git(path, "rev-parse", "--absolute-git-dir")
    try:
        mode = (Path(gitdir) / "grove-mode").read_text(encoding="utf-8").strip() if gitdir else ""
    except OSError:
        return []
    given = {a.split("=", 1)[0] for a in state["agent_args"]}
    flags = MODE_FLAGS.get(state["agent"], {}).get(mode, [])
    if state["agent"] == "codex" and given & CODEX_PERMISSION:
        return []
    return [a for g in groups(flags) if g[0] not in given for a in g]
