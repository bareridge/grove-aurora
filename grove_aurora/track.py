"""The boot record: one entry per boot the login hook has seen, so a hung test boot or a
crash loop shows. Read-only towards the system: it never reboots, never uses sudo, never
touches the bootloader. It only records, and `grove boot arm` refuses while a loop is recorded."""
from __future__ import annotations

import os
import platform
import re
import subprocess
from datetime import datetime
from pathlib import Path

# Entries kept; the oldest go first.
MAX_BOOTS = 50
# A crash loop: this many boots in a row with no good mark, the first to the last within this many minutes.
DEFAULT_LOOP_BOOTS = 3
DEFAULT_LOOP_MINUTES = 15


def _int_env(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return v if v > 0 else default


def loop_limits() -> tuple[int, int]:
    """(boots, minutes) for a crash loop: GROVE_AURORA_LOOP_BOOTS / GROVE_AURORA_LOOP_MINUTES override the defaults."""
    return _int_env("GROVE_AURORA_LOOP_BOOTS", DEFAULT_LOOP_BOOTS), _int_env("GROVE_AURORA_LOOP_MINUTES", DEFAULT_LOOP_MINUTES)


def empty() -> dict:
    return {"boots": [], "crash_loop": None, "cleared_ts": 0}


def load(read_json, path: Path) -> dict:
    data = read_json(path) or {}
    rec = empty()
    if isinstance(data.get("boots"), list):
        rec["boots"] = [b for b in data["boots"] if isinstance(b, dict)]
    if isinstance(data.get("crash_loop"), dict):
        rec["crash_loop"] = data["crash_loop"]
    if isinstance(data.get("cleared_ts"), (int, float)):
        rec["cleared_ts"] = data["cleared_ts"]
    return rec


def kernel() -> str:
    return platform.release()


_LAST_TIME = re.compile(r"[A-Z][a-z]{2} [A-Z][a-z]{2}\s+\d{1,2} \d\d:\d\d:\d\d \d{4}")


def boots_since(ts: float) -> int:
    """How many boots the system's login records (`last -x -F reboot`, read-only) show since ts,
    this one included; 0 when it cannot be told (no `last`, another format, as on macOS)."""
    try:
        r = subprocess.run(["last", "-x", "-F", "reboot"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return 0
    n = 0
    for line in r.stdout.splitlines():
        if not line.startswith("reboot"):
            continue
        m = _LAST_TIME.search(line)
        if not m:
            continue
        try:
            when = datetime.strptime(m.group(0).replace("  ", " "), "%a %b %d %H:%M:%S %Y").timestamp()
        except ValueError:
            continue
        if when >= ts - 2:
            n += 1
    return n


def parse_stamp(text: str) -> float:
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except (TypeError, ValueError):
        return 0.0


def missed_test_boots(armed: dict | None, current_boot: str) -> int:
    """How many boots never reached the hook since `arm`, not counting this one: the machine is on a
    new boot, and the login records show more than one boot since `arm`, so the test boot (and any
    the machine went on to try) hung or crashed and it came back another way (a dead-man, a person).
    0 when nothing is armed or the records cannot say. Capped at the loop limit, which is all a loop needs."""
    if not armed or armed["boot_id"] == current_boot:
        return 0
    since = parse_stamp(armed.get("armed_at", ""))
    if since <= 0:
        return 0
    return min(max(boots_since(since) - 1, 0), loop_limits()[0])


def failed(boot: dict) -> bool:
    """A boot that counts towards a crash loop: a test boot that did not come up, or one that never
    reached the hook. A boot that reached the hook with nothing armed came up."""
    return bool(boot.get("hung") or (boot.get("armed") and not boot.get("ok")))


def find_loop(rec: dict) -> dict | None:
    """The crash loop in the record, if the last N boots since the last clear all failed (see failed())
    and the first to the last is within M minutes."""
    n, minutes = loop_limits()
    recent = [b for b in rec["boots"] if b.get("ts", 0) > rec["cleared_ts"]][-n:]
    if len(recent) < n or not all(failed(b) for b in recent):
        return None
    if recent[-1]["ts"] - recent[0]["ts"] > minutes * 60:
        return None
    return {"boots": n, "minutes": minutes, "detected_at": recent[-1].get("time", ""), "boot_id": recent[-1].get("boot_id", "")}
