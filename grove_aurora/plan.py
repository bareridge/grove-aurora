"""grove boot plan: a multi-boot plan-and-acknowledge runner.

An agent works through a plan of test boots one at a time. `plan run` takes the next step:
preflight, a person's `grove approve` on their phone, the dead-man's switch, then `grove boot arm`
with a prompt naming the step. It never reboots: the agent does, once acknowledged. After each boot
the resume step (`grove boot run`) records the outcome against the step; a hung boot, a crash loop
or a failed check stops the plan until a person resets it."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from grove_aurora import boot, deadman, preflight

PLAN_FILE = "boot-plan.json"
DEFAULT_MINUTES = 10
DEFAULT_APPROVE_TIMEOUT = "10m"
APPROVED, DENIED, EXPIRED = 0, 20, 21  # grove approve's exit codes

PENDING, ARMED, BOOTED, PASS, FAIL, HUNG, LOOP, RESUME_FAILED = (
    "pending", "armed", "booted", "pass", "fail", "hung", "crash-loop", "resume-failed")
STOPPING = (FAIL, HUNG, LOOP, RESUME_FAILED)


# --- the plan file and its results ---------------------------------------------------------

def _worktree(repo: str | None, folder: str | None) -> tuple[str, str, Path]:
    if (repo is None) != (folder is None):
        raise boot.BootError("give --repo and --folder together, or neither (the worktree you are in).")
    repo, folder = (repo, folder) if repo else boot.current_worktree()
    if not (boot.SAFE.match(repo) and boot.SAFE.match(folder)):
        raise boot.BootError(f"{repo}/{folder} is not a repo and worktree folder name.")
    path = boot.dev_root() / repo / folder
    if not path.is_dir():
        raise boot.BootError(f"no worktree {path}.")
    return repo, folder, path


def results_file(repo: str, folder: str) -> Path:
    return boot.home() / "plans" / f"{repo}__{folder}.json"


def _text(step: dict, key: str) -> str:
    v = step.get(key, "")
    return v.strip() if isinstance(v, str) else ""


def load_plan(path: Path) -> list[dict]:
    """The plan's steps, in order, validated. Raises BootError saying what is wrong."""
    f = path / PLAN_FILE
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise boot.BootError(f"no plan: {f} does not exist.") from None
    except (OSError, ValueError) as e:
        raise boot.BootError(f"{f} is not readable JSON: {e}") from None
    steps = data.get("boots") if isinstance(data, dict) else None
    if not isinstance(steps, list) or not steps:
        raise boot.BootError(f'{f} needs a non-empty "boots" list.')
    seen, out = set(), []
    for i, s in enumerate(steps, 1):
        if not isinstance(s, dict):
            raise boot.BootError(f"{f}: boot {i} is not an object.")
        sid = s.get("id")
        if not (isinstance(sid, str) and boot.SAFE.match(sid)):
            raise boot.BootError(f'{f}: boot {i} needs an "id" (letters, digits, . _ -).')
        if sid in seen:
            raise boot.BootError(f'{f}: id "{sid}" is used twice.')
        seen.add(sid)
        for key in ("boot", "check", "pass"):
            if not _text(s, key):
                raise boot.BootError(f'{f}: boot "{sid}" needs "{key}" (what is booted / what is checked after / its pass criteria).')
        m = s.get("deadman_minutes")
        if m is not None and not (isinstance(m, int) and not isinstance(m, bool) and m > 0):
            raise boot.BootError(f'{f}: boot "{sid}": "deadman_minutes" must be a positive integer.')
        out.append(s)
    return out


def load_results(repo: str, folder: str) -> dict:
    data = boot._read_json(results_file(repo, folder)) or {}
    steps = data.get("steps")
    return {"steps": {k: v for k, v in steps.items() if isinstance(v, dict)} if isinstance(steps, dict) else {}}


def save_results(repo: str, folder: str, res: dict) -> None:
    boot._write_json(results_file(repo, folder), res)


def step_state(res: dict, sid: str) -> str:
    return res["steps"].get(sid, {}).get("state", PENDING)


def next_step(steps: list[dict], res: dict) -> tuple[dict | None, str]:
    """(the step to run, why not). The first step not passed, if it is untouched; otherwise None and the reason."""
    for s in steps:
        st = step_state(res, s["id"])
        if st == PASS:
            continue
        if st == PENDING:
            return s, ""
        note = res["steps"][s["id"]].get("detail", "")
        if st == ARMED:
            return None, (f'boot "{s["id"]}" is armed and has not rebooted yet: reboot, or `grove boot disarm` and `grove boot plan reset --step {s["id"]}`. '
                         "(Once the machine has rebooted the arm is consumed: the step is then booted, or stopped, never armed.)")
        if st == BOOTED:
            return None, f'boot "{s["id"]}" came up but its check is not recorded: run it, then `grove boot plan record {s["id"]} pass|fail`.'
        return None, (f'the plan is stopped at "{s["id"]}" ({st}{": " + note if note else ""}). A person looks, then '
                      f"`grove boot plan reset --step {s['id']}` to retry it or `grove boot plan reset` to start over.")
    return None, "every boot in the plan has passed."


def _stamp() -> str:
    return boot.time.strftime("%Y-%m-%dT%H:%M:%S%z")


def effective_results(repo: str, folder: str) -> dict:
    """The results, read for a decision: a step recorded `armed` in a boot that is over is not armed. The
    boot ID it was armed in is not this boot's, and nothing is waiting to fire it (the arm is consumed), so
    the resume ran and could not record its outcome: it reads `resume-failed`. Not written back."""
    res = load_results(repo, folder)
    now, waiting = boot.boot_id(), boot.load_armed()
    for sid, e in res["steps"].items():
        if e.get("state") != ARMED or not e.get("arm_boot_id") or e["arm_boot_id"] == now:
            continue
        if waiting and waiting.get("plan_step") == sid and waiting.get("repo") == repo and waiting.get("folder") == folder:
            continue  # rebooted, and the resume has not fired yet
        e["state"] = RESUME_FAILED
        e["detail"] = "the machine rebooted but the resume recorded no outcome (it could not write one)"
    return res


def set_state(repo: str, folder: str, sid: str, state: str, detail: str = "", **extra) -> None:
    res = load_results(repo, folder)
    entry = res["steps"].setdefault(sid, {})
    entry.pop("arm_boot_id", None)
    entry.update({"state": state, "detail": detail, "at": _stamp(), **extra})
    entry.setdefault("history", []).append({"state": state, "detail": detail, "at": entry["at"]})
    save_results(repo, folder, res)


# --- run -----------------------------------------------------------------------------------

def step_prompt(step: dict, n: int, total: int, repo: str, folder: str) -> str:
    return (
        f"The machine rebooted for boot {n} of {total} in the boot plan ({PLAN_FILE}): \"{step['id']}\""
        + (f" ({step['title']})" if _text(step, "title") else "") + ".\n"
        f"Booted: {step['boot']}\nCheck now: {step['check']}\nPass criteria: {step['pass']}\n\n"
        "First check what this boot actually is (uname -r, the boot log): the test boot may not have run. "
        f"Then run the check and record the result with `grove boot plan record {step['id']} pass|fail --note <what you saw>`. "
        "Do not reboot again until the next boot is acknowledged by `grove boot plan run`."
    )


def approve(step: dict, n: int, total: int, repo: str, folder: str, minutes: int, timeout: str) -> tuple[bool, str]:
    """grove approve on the owner's phone, naming the boot that comes next. (approved, why not)."""
    title = f"Boot {n}/{total}: {step['id']}" + (f" ({step['title']})" if _text(step, "title") else "")
    detail = (f"{repo}/{folder}\nBoots: {step['boot']}\nChecks after: {step['check']}\nPass: {step['pass']}\n"
              f"The dead-man's switch fires in {minutes}m if it does not come back.")
    cmd = [boot.grove_cmd(), "approve", title, "--detail", detail, "--reason", "the agent is about to reboot this machine", "--timeout", timeout]
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    except OSError as e:
        return False, f"grove approve could not run: {e}"
    if r.returncode == APPROVED:
        return True, ""
    return False, {DENIED: "the owner denied it", EXPIRED: "the approval expired with no answer"}.get(
        r.returncode, (r.stderr.strip().splitlines() or [f"grove approve exit {r.returncode}"])[-1])


def cmd_run(args) -> int:
    repo, folder, path = _worktree(args.repo, args.folder)
    steps = load_plan(path)
    res = effective_results(repo, folder)
    step, why = next_step(steps, res)
    if step is None:
        print(f"grove boot plan: {why}", file=sys.stderr)
        return 0 if why.startswith("every boot") else 1
    n = [s["id"] for s in steps].index(step["id"]) + 1
    minutes = args.minutes or step.get("deadman_minutes") or DEFAULT_MINUTES
    # 1. preflight, the full checks: any fail refuses.
    checks = preflight.run_checks(path)
    if preflight.failed(checks):
        print(preflight.render(checks), file=sys.stderr)
        raise boot.BootError(f'preflight failed ({len(preflight.failed(checks))}): boot "{step["id"]}" not started.')
    # 2. the dead-man must be usable before anyone is asked (it is armed once approved, so its window does not run down while waiting).
    ok, dwhy = deadman.verification_status(deadman.load_config())
    if not ok:
        raise boot.BootError(f"cannot start a boot without the dead-man's switch: {dwhy}.")
    if deadman.load_armed():
        raise boot.BootError("a dead-man's switch is already armed: `grove boot deadman cancel` first, or finish the boot it belongs to.")
    # 3. a person acknowledges this boot.
    yes, nope = approve(step, n, len(steps), repo, folder, minutes, args.approve_timeout)
    if not yes:
        boot.log(f'boot "{step["id"]}" not acknowledged: {nope}')
        raise boot.BootError(f'boot "{step["id"]}" not approved ({nope}): nothing armed.')
    # 4. the approval may have taken minutes: the preflight failures are checked again.
    again = preflight.failed(preflight.run_checks(path))
    if again:
        print(preflight.render(again), file=sys.stderr)
        raise boot.BootError(f'preflight failed after approval ({len(again)}): boot "{step["id"]}" not started, nothing armed.')
    # 5. dead-man, then boot arm; a failure of anything from here on leaves nothing armed.
    deadman.arm(minutes)
    try:
        boot.disarm()
        arm_args = argparse.Namespace(repo=repo, folder=folder, agent=args.agent, preflight=False,
                                      prompt=step_prompt(step, n, len(steps), repo, folder), prompt_file=None)
        boot.cmd_arm(arm_args)
        state = boot.load_armed()
        state["plan_step"], state["plan_boot"], state["plan_total"] = step["id"], n, len(steps)
        boot._write_json(boot.armed_file(), state)
        set_state(repo, folder, step["id"], ARMED, f"dead-man {minutes}m", arm_boot_id=boot.boot_id())
    except BaseException:
        boot.disarm()
        deadman.cancel(reason="plan: could not arm the resume", strict_cancel_cmd=False)
        raise
    print(f'Boot {n}/{len(steps)} "{step["id"]}" acknowledged and armed (dead-man {minutes}m). Reboot when ready; the plugin does not reboot.')
    return 0


# --- the resume step -----------------------------------------------------------------------

def on_resume(state: dict, found: dict, sent: bool) -> str | None:
    """Called by `grove boot run` after a firing that belonged to a plan step: records its outcome.
    Returns the state recorded, or None when the firing was not a plan's."""
    sid = state.get("plan_step")
    if not sid:
        return None
    repo, folder = state["repo"], state["folder"]
    if found.get("loop"):
        new, detail = LOOP, "a boot crash loop is recorded"
    elif found.get("hung"):
        new, detail = HUNG, "the test boot never came up; the machine came back another way"
    elif not sent:
        new, detail = RESUME_FAILED, "the machine came back but the agent was not given its prompt"
    else:
        new, detail = BOOTED, "came up; its check is not recorded yet"
    set_state(repo, folder, sid, new, detail)
    if new in STOPPING:
        boot.log(f'plan stopped at "{sid}": {new}')
        boot.notify("Boot plan stopped", f'{repo}/{folder}: boot "{sid}" {new}. {detail}.')
    return new


def cmd_record(args) -> int:
    repo, folder, path = _worktree(args.repo, args.folder)
    steps = load_plan(path)
    if args.step not in [s["id"] for s in steps]:
        raise boot.BootError(f'no boot "{args.step}" in the plan.')
    res = effective_results(repo, folder)
    st = step_state(res, args.step)
    if st != BOOTED:
        raise boot.BootError(f'boot "{args.step}" is {st}: only a boot that came up ({BOOTED}) takes a check result.')
    set_state(repo, folder, args.step, PASS if args.result == "pass" else FAIL, args.note or "")
    if args.result == "fail":
        boot.notify("Boot plan stopped", f'{repo}/{folder}: the check after boot "{args.step}" failed. {args.note or ""}'.strip())
        print(f'Recorded: "{args.step}" failed. The plan is stopped until a person resets it.')
    else:
        print(f'Recorded: "{args.step}" passed.')
    return 0


def cmd_reset(args) -> int:
    repo, folder, path = _worktree(args.repo, args.folder)
    res = load_results(repo, folder)
    if args.step:
        if args.step not in res["steps"]:
            raise boot.BootError(f'boot "{args.step}" has no result.')
        res["steps"].pop(args.step)
    else:
        res = {"steps": {}}
    save_results(repo, folder, res)
    print(f'Reset {"boot " + args.step if args.step else "the whole plan"}.')
    return 0


# --- status --------------------------------------------------------------------------------

def status_data(repo: str, folder: str, path: Path) -> dict:
    steps = load_plan(path)
    res = effective_results(repo, folder)
    rows = [{"id": s["id"], "title": _text(s, "title"), "boot": s["boot"], "check": s["check"], "pass": s["pass"],
             "state": step_state(res, s["id"]), "detail": res["steps"].get(s["id"], {}).get("detail", ""),
             "at": res["steps"].get(s["id"], {}).get("at", "")} for s in steps]
    nxt, why = next_step(steps, res)
    return {"repo": repo, "folder": folder, "steps": rows, "next": nxt["id"] if nxt else None, "blocked": "" if nxt else why,
            "stopped": any(r["state"] in STOPPING for r in rows), "done": all(r["state"] == PASS for r in rows)}


def cmd_status(args) -> int:
    repo, folder, path = _worktree(args.repo, args.folder)
    d = status_data(repo, folder, path)
    if args.json:
        print(json.dumps(d))
        return 0
    for i, r in enumerate(d["steps"], 1):
        print(f"{i}. {r['id']:<14} {r['state']:<14}{r['title'] or r['boot']}" + (f"  [{r['detail']}]" if r["detail"] else ""))
    print("plan complete." if d["done"] else f"next: {d['next']}" if d["next"] else f"blocked: {d['blocked']}")
    return 0


def add_subcommands(parser: argparse.ArgumentParser) -> None:
    def where(p):
        p.add_argument("--repo", metavar="<repo>", help="the repo (with --folder); default: the worktree you are in")
        p.add_argument("--folder", metavar="<folder>", help="the worktree's folder (with --repo)")

    sub = parser.add_subparsers(dest="plan_cmd", required=True)
    r = sub.add_parser("run", help="take the next boot: preflight, a phone approval, dead-man, arm (never reboots)")
    r.add_argument("--minutes", type=int, metavar="<N>", help=f"dead-man window (default: the step's deadman_minutes, else {DEFAULT_MINUTES})")
    r.add_argument("--approve-timeout", default=DEFAULT_APPROVE_TIMEOUT, metavar="<time>", help="how long to wait for the owner (default 10m)")
    r.add_argument("--agent", metavar="<agent>", help="the agent kind; default: the one grove last started there")
    where(r)
    r.set_defaults(fn=cmd_run)
    s = sub.add_parser("status", help="the plan with each boot's result")
    s.add_argument("--json", action="store_true")
    where(s)
    s.set_defaults(fn=cmd_status)
    c = sub.add_parser("record", help="record the check after a boot that came up")
    c.add_argument("step", metavar="<id>")
    c.add_argument("result", choices=["pass", "fail"])
    c.add_argument("--note", metavar="<text>", help="what was seen")
    where(c)
    c.set_defaults(fn=cmd_record)
    z = sub.add_parser("reset", help="clear a boot's result (--step) or all of them: a person's call after a stop")
    z.add_argument("--step", metavar="<id>")
    where(z)
    z.set_defaults(fn=cmd_reset)
