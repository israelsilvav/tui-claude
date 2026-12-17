"""Keep a profile's Remote Control connected as a systemd user service.

`claude remote-control` lets claude.ai and the Claude app drive sessions on
this computer, but only while the command runs. `tui-claude rc on` hands it to
systemd: one instance of a template unit per profile, started at login (at
boot with lingering), restarted when it drops.

Nothing here depends on prompt_toolkit, and every systemctl call goes through
an injectable `run`, so the whole module is testable without systemd:

    unit files     a template, tui-claude-rc@.service, plus a drop-in per
                   profile with its folder and the commands to run
    systemctl      enable, disable, status, logs
    failures       a small state file per profile that counts failures in a
                   row, so a lost login notifies once instead of every retry
"""

import json
import os
import re

TEMPLATE_NAME = "tui-claude-rc@.service"
DROPIN_NAME = "tui-claude.conf"
CLAUDE_ENV = "TUI_CLAUDE_RC_CLAUDE"

_SAFE = re.compile(r"[A-Za-z0-9:_.]")


# --- names ---------------------------------------------------------------------

def escape_instance(profile):
    """The instance name `systemd-escape` would give `profile`."""
    out = []
    for index, char in enumerate(profile):
        if _SAFE.fullmatch(char) and not (index == 0 and char == "."):
            out.append(char)
        else:
            out.extend(f"\\x{byte:02x}" for byte in char.encode("utf-8"))
    return "".join(out)


def unit_name(profile):
    return f"tui-claude-rc@{escape_instance(profile)}.service"


# --- unit files ----------------------------------------------------------------

def template_text():
    return """\
# Written by tui-claude. One instance per profile: tui-claude rc on PROFILE
[Unit]
Description=Claude Code Remote Control (tui-claude profile %I)
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=0

[Service]
Type=exec
Restart=on-failure
RestartSec=30s
RestartSteps=6
RestartMaxDelaySec=1h
KillMode=mixed

[Install]
WantedBy=default.target
"""


def _quote(value):
    """A double-quoted argument for an Exec line: \\, " and % escaped."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def _exec_path(path):
    return _quote(path) if re.search(r'[\s"\\%]', path) else path


def dropin_path(unit_dir, profile):
    return os.path.join(unit_dir, f"{unit_name(profile)}.d", DROPIN_NAME)


def dropin_text(profile, workdir, claude_bin, python, old_systemd=False):
    """The per-profile part: where to run, which claude, and the commands."""
    helper = f"{_exec_path(python)} -P -m tui_claude.main"
    lines = [
        "# Written by tui-claude. Remove with: tui-claude rc off PROFILE",
        "[Service]",
        f"WorkingDirectory={workdir}",
        f"Environment={_quote(f'{CLAUDE_ENV}={claude_bin}')}",
    ]
    sandbox = os.environ.get("TUI_CLAUDE_TEST_DIR")
    if sandbox:
        lines.append(f"Environment={_quote(f'TUI_CLAUDE_TEST_DIR={sandbox}')}")
    lines += [
        f"ExecStart={helper} _rc-run {_quote(profile)}",
        f"ExecStopPost={helper} _rc-exit {_quote(profile)}",
    ]
    if old_systemd:
        # RestartSteps needs systemd 254; without it, 30s forever is the
        # retry storm this is meant to avoid.
        lines.append("RestartSec=10min")
    return "\n".join(lines) + "\n"


_EXEC_START = re.compile(r'^ExecStart=.* _rc-run "((?:[^"\\]|\\.)*)"$', re.M)


def _unquote(text):
    return re.sub(r"\\(.)", r"\1", text).replace("%%", "%")


def marked_profiles(unit_dir):
    """Profiles with a drop-in, read back from its ExecStart line."""
    if not os.path.isdir(unit_dir):
        return []
    found = []
    for entry in os.listdir(unit_dir):
        if not (entry.startswith("tui-claude-rc@") and entry.endswith(".service.d")):
            continue
        try:
            with open(os.path.join(unit_dir, entry, DROPIN_NAME), encoding="utf-8") as handle:
                match = _EXEC_START.search(handle.read())
        except OSError:
            continue
        if match:
            found.append(_unquote(match.group(1)))
    return sorted(found)
