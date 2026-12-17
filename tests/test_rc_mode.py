"""Remote Control services: unit files, systemctl calls and failure tracking.

Nothing here runs the real systemctl: every call goes through a fake `run`.
"""

import configparser
import json
import os
import subprocess

import pytest

from tui_claude import rc_mode


# --- names ---------------------------------------------------------------------

def test_escape_keeps_safe_names():
    assert rc_mode.escape_instance("work") == "work"
    assert rc_mode.escape_instance("a_b:c.d") == "a_b:c.d"


def test_escape_hyphen_and_space():
    assert rc_mode.escape_instance("client-x") == "client\\x2dx"
    assert rc_mode.escape_instance("a b") == "a\\x20b"


def test_escape_leading_dot_and_non_ascii():
    assert rc_mode.escape_instance(".hidden") == "\\x2ehidden"
    assert rc_mode.escape_instance("é") == "\\xc3\\xa9"


def test_unit_name():
    assert rc_mode.unit_name("client-x") == "tui-claude-rc@client\\x2dx.service"


# --- unit files ----------------------------------------------------------------

def parse(text):
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    parser.read_string(text)
    return parser


def test_template_has_restart_policy():
    unit = parse(rc_mode.template_text())

    assert unit["Unit"]["StartLimitIntervalSec"] == "0"
    assert unit["Service"]["Restart"] == "on-failure"
    assert unit["Service"]["RestartSec"] == "30s"
    assert unit["Service"]["RestartSteps"] == "6"
    assert unit["Service"]["RestartMaxDelaySec"] == "1h"
    assert unit["Install"]["WantedBy"] == "default.target"


def test_dropin_quotes_profile_and_sets_workdir():
    text = rc_mode.dropin_text("my work", "/home/u/code", "/opt/claude", "/usr/bin/python3")
    service = parse(text)["Service"]

    assert service["WorkingDirectory"] == "/home/u/code"
    assert service["Environment"] == '"TUI_CLAUDE_RC_CLAUDE=/opt/claude"'
    assert service["ExecStart"] == '/usr/bin/python3 -P -m tui_claude.main _rc-run "my work"'
    assert service["ExecStopPost"] == '/usr/bin/python3 -P -m tui_claude.main _rc-exit "my work"'
    assert "RestartSec" not in service


def test_dropin_old_systemd_uses_fixed_delay():
    service = parse(rc_mode.dropin_text("work", "/w", "/c", "/p", old_systemd=True))["Service"]

    assert service["RestartSec"] == "10min"


def test_dropin_passes_the_sandbox_on(monkeypatch):
    monkeypatch.setenv("TUI_CLAUDE_TEST_DIR", "/tmp/sandbox")
    text = rc_mode.dropin_text("work", "/w", "/c", "/p")

    assert 'Environment="TUI_CLAUDE_TEST_DIR=/tmp/sandbox"' in text


def test_marked_profiles_reads_dropins(tmp_path):
    unit_dir = str(tmp_path)
    for name in ("work", "client-x"):
        path = rc_mode.dropin_path(unit_dir, name)
        os.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(rc_mode.dropin_text(name, "/w", "/c", "/p"))

    assert rc_mode.marked_profiles(unit_dir) == ["client-x", "work"]


def test_marked_profiles_without_unit_dir(tmp_path):
    assert rc_mode.marked_profiles(str(tmp_path / "missing")) == []
