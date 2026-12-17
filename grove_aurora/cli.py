"""The grove plugin protocol (contract 1): grove runs
`grove-aurora grove-plugin run <command> <args...>` for a subcommand this plugin
provides, and a client runs `info --json`, `status --json` and `action <id> --json`."""
from __future__ import annotations

import json
import sys

from grove_aurora import CONTRACT, PLUGIN_ID, __version__, boot


class Refused(Exception):
    """A request the plugin refuses, with a message for the person."""

    def __init__(self, message: str, code: int = 1, error: str = "refused"):
        super().__init__(message)
        self.message, self.code, self.error = message, code, error


def _json_error(error: str, message: str) -> None:
    print(json.dumps({"error": error, "message": message}))


def plugin_info() -> dict:
    return {"id": PLUGIN_ID, "name": "Aurora", "contract": CONTRACT, "version": __version__}


def plugin_status() -> dict:
    """Badges and the panel for `grove boot`: the armed worktree's row, one action to disarm."""
    state = boot.load_armed()
    rows: dict = {}
    items = []
    actions = []
    if state:
        key = f"{state['repo']}/{state['folder']}"
        rows[key] = {"badges": [{"text": "boot armed", "tone": "attention"}], "links": []}
        items.append({"title": f"Armed: {key}", "subtitle": "resumes after the next reboot", "url": "", "actions": ["disarm"]})
        actions.append({"id": "disarm", "label": "Disarm boot resume", "scope": "panel", "confirm": "Disarm? The agent will not resume after a reboot."})
    else:
        items.append({"title": "Not armed", "subtitle": "grove boot arm, before a reboot", "url": "", "actions": []})
    return {"rows": rows, "panel": {"title": "Boot resume", "items": items}, "actions": actions}


def plugin_action(action: str) -> dict:
    if action != "disarm":
        raise Refused(f"unknown action {action}", error="unknown_action")
    return {"ok": True, "message": "Disarmed." if boot.disarm() else "Nothing was armed.", "url": ""}


def run_plugin(argv: list[str]) -> int:
    """grove-plugin info|status|action ... (JSON, exit 0) and grove-plugin run <command> ..."""
    if not argv:
        print("usage: grove-aurora grove-plugin info|status|action|run ...", file=sys.stderr)
        return 64
    verb, rest = argv[0], argv[1:]
    if verb == "run":
        if not rest or rest[0] != "boot":
            print(f"grove-aurora: unknown command {rest[0] if rest else ''!r} (it provides: boot)", file=sys.stderr)
            return 64
        return boot.main(rest[1:])
    try:
        if verb == "info":
            out = plugin_info()
        elif verb == "status":
            out = plugin_status()
        elif verb == "action" and rest:
            out = plugin_action(rest[0])
        else:
            _json_error("usage", f"unknown plugin verb {verb!r}")
            return 64
    except Refused as e:
        _json_error(e.error, e.message)
        return e.code
    print(json.dumps(out))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "grove-plugin":
        return run_plugin(argv[1:])
    print("grove-aurora is a grove plugin: declare it in the pack's pack.json (README) and run `grove boot`.", file=sys.stderr)
    return 64


if __name__ == "__main__":
    raise SystemExit(main())
