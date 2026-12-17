from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from grove_aurora import __version__, boot, cli


def plugin(*args, capsys):
    code = cli.main(["grove-plugin", *args])
    return code, capsys.readouterr()


def test_info(lab, capsys):
    code, out = plugin("info", "--json", capsys=capsys)
    assert code == 0 and json.loads(out.out) == {"id": "aurora", "name": "Aurora", "contract": 1, "version": __version__}


def test_status_while_not_armed_and_armed(lab, capsys):
    code, out = plugin("status", "--json", capsys=capsys)
    s = json.loads(out.out)
    assert code == 0 and s["rows"] == {} and s["actions"] == [] and s["panel"]["items"][0]["title"] == "Not armed"
    boot.main(["arm"])
    capsys.readouterr()
    s = json.loads(plugin("status", "--json", capsys=capsys)[1].out)
    assert s["rows"]["proj/GH-1-Thing"]["badges"][0]["text"] == "boot armed"
    assert [a["id"] for a in s["actions"]] == ["disarm"] and s["actions"][0]["scope"] == "panel"
    assert s["panel"]["items"][0]["actions"] == ["disarm"]


def test_the_disarm_action(lab, capsys):
    boot.main(["arm"])
    capsys.readouterr()
    code, out = plugin("action", "disarm", "--json", capsys=capsys)
    assert code == 0 and json.loads(out.out)["ok"] is True and not (lab.state / "boot.json").exists()


def test_an_unknown_action_is_an_error_document(lab, capsys):
    code, out = plugin("action", "reboot", "--json", capsys=capsys)
    assert code != 0 and json.loads(out.out)["error"] == "unknown_action"


def test_only_the_boot_command_is_provided(lab, capsys):
    code, out = plugin("run", "hello", capsys=capsys)
    assert code == 64 and "unknown command" in out.err
    assert cli.main([]) == 64


def test_run_boot_is_what_grove_calls(lab, capsys):
    code, out = plugin("run", "boot", "status", capsys=capsys)
    assert code == 0 and "not armed" in out.out


def test_as_a_program_the_way_grove_runs_it(lab):
    """python -m grove_aurora grove-plugin run boot ...: a fresh process, grove's environment."""
    env = {**os.environ, "GROVE_PLUGIN": "aurora", "PYTHONPATH": str(Path(__file__).parents[1])}
    r = subprocess.run([sys.executable, "-m", "grove_aurora", "grove-plugin", "run", "boot", "status", "--json"], capture_output=True, text=True, env=env, cwd=lab.wt)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["armed"] is False
