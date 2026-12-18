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

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

from . import sharing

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
TimeoutStopSec=15s

[Install]
WantedBy=default.target
"""


_LINE_BREAKS = ("\n", "\r", "\0")


def folder_problem(workdir):
    """Why `workdir` cannot go in a unit file, or None.

    Unit files are read line by line even inside quotes, so a line break in a
    folder name would add directives of its own, and a trailing backslash
    would join WorkingDirectory= with the next line.
    """
    if any(char in workdir for char in _LINE_BREAKS):
        return "its name has a line break"
    if workdir.endswith("\\"):
        return "its name ends with a backslash"
    return None


def _quote(value):
    """A double-quoted argument for an Exec line: \\, " and % escaped."""
    if any(char in value for char in _LINE_BREAKS):
        raise ValueError(f"a line break cannot go in a unit file: {value!r}")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def _exec_path(path):
    return _quote(path) if re.search(r'[\s"\\%]', path) else path


def dropin_path(unit_dir, profile):
    return os.path.join(unit_dir, f"{unit_name(profile)}.d", DROPIN_NAME)


def dropin_text(profile, workdir, claude_bin, python, old_systemd=False, path=None):
    """The per-profile part: where to run, which claude, and the commands.

    `path` is the PATH sessions get. Without it they would get systemd's
    minimal one, and tools installed under the user's home would be missing.
    """
    problem = folder_problem(workdir)
    if problem:
        raise ValueError(f"{workdir!r} cannot be used: {problem}")
    helper = f"{_exec_path(python)} -P -m tui_claude.main"
    lines = [
        "# Written by tui-claude. Remove with: tui-claude rc off PROFILE",
        "[Service]",
        f"WorkingDirectory={workdir}",
        f"Environment={_quote(f'{CLAUDE_ENV}={claude_bin}')}",
    ]
    if path:
        lines.append(f"Environment={_quote(f'PATH={path}')}")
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


def dropin_workdir(unit_dir, profile):
    """The folder a marked profile's Remote Control runs in, or ""."""
    try:
        with open(dropin_path(unit_dir, profile), encoding="utf-8") as handle:
            match = re.search(r"^WorkingDirectory=(.*)$", handle.read(), re.M)
    except OSError:
        return ""
    return match.group(1) if match else ""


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


# --- checks ----------------------------------------------------------------------

REFUSAL = "Remote Control services need systemd (Linux) for now."


def refusal(platform=sys.platform, which=shutil.which, systemctl="systemctl"):
    """Why services cannot be managed here, or None."""
    if not platform.startswith("linux") or which(systemctl) is None:
        return REFUSAL
    return None


def is_trusted(profile_dir, workdir):
    """Whether Claude Code was told, in this profile, to trust `workdir`.

    A service has no terminal to answer the trust prompt, so an untrusted
    folder would fail on every start.
    """
    return _trusted_in(os.path.join(profile_dir, "claude.json"), workdir)


def _trusted_in(path, workdir):
    try:
        with open(path, encoding="utf-8") as handle:
            projects = json.load(handle).get("projects") or {}
    except (OSError, ValueError, AttributeError):
        return False
    return bool((projects.get(workdir) or {}).get("hasTrustDialogAccepted"))


def trusted_anywhere(profiles_dir, profile, workdir):
    """Trusted in `profile`, or, for a profile in the shared pool, in the pool
    or any other profile sharing it.

    Profiles in the pool share their config, but it only reaches the others on
    a switch or when a pinned terminal exits: a folder accepted a minute ago in
    the active profile would otherwise look untrusted everywhere else.
    """
    if is_trusted(os.path.join(profiles_dir, profile), workdir):
        return True
    if not sharing.is_shared(profiles_dir, profile):
        return False
    if _trusted_in(os.path.join(sharing.pool_dir(profiles_dir), "claude.shared.json"), workdir):
        return True
    for other in sorted(os.listdir(profiles_dir)):
        if (other != profile and not other.startswith("_")
                and os.path.isdir(os.path.join(profiles_dir, other))
                and sharing.is_shared(profiles_dir, other)
                and is_trusted(os.path.join(profiles_dir, other), workdir)):
            return True
    return False


def _accept(data, workdir):
    """Mark `workdir` trusted in a claude.json dict. Returns whether it changed."""
    projects = data.get("projects")
    if not isinstance(projects, dict):
        projects = data["projects"] = {}
    entry = projects.get(workdir)
    if not isinstance(entry, dict):
        entry = projects[workdir] = {}
    if entry.get("hasTrustDialogAccepted") is True:
        return False
    entry["hasTrustDialogAccepted"] = True
    return True


def _accept_in(path, workdir):
    data = sharing.load_json(path)
    if _accept(data, workdir):
        sharing.save_json(path, data)


def grant_trust(profiles_dir, profile, workdir):
    """Record in the profile that Claude Code may work in `workdir`, as its
    own trust question would. Only for a folder the user approved.

    Call it on a prepared profile (main.prepare_tmp): it adds one key and
    keeps everything else. For a profile in the shared pool the key goes
    into the pool too, under its lock, and into the baseline, so the next
    split sees no change to push: a stale copy of the folder's entry must
    not replace the pool's (allowed tools, MCP servers).
    """
    profile_dir = os.path.join(profiles_dir, profile)
    if sharing.is_shared(profiles_dir, profile):
        # Without a baseline the next split pushes claude.json whole, and a
        # claude.json holding little more than this key would wipe the pool's.
        # A profile in use is not rebuilt on prepare, so make sure here.
        if not os.path.exists(os.path.join(profile_dir, "claude.json")):
            sharing.rebuild_claude_json(profiles_dir, profile)
        elif not os.path.exists(os.path.join(profile_dir, "claude.baseline.json")):
            sharing.adopt_claude_json(profiles_dir, profile)
        shared =os.path.join(sharing.pool_dir(profiles_dir), "claude.shared.json")
        with sharing.pool_lock(profiles_dir):
            if os.path.exists(shared):
                _accept_in(shared, workdir)
        baseline = os.path.join(profile_dir, "claude.baseline.json")
        if os.path.exists(baseline):
            _accept_in(baseline, workdir)
    _accept_in(os.path.join(profile_dir, "claude.json"), workdir)


SESSIONS_SCOPE = "user:sessions:claude_code"


def login_problem(profile_dir, now=time.time):
    """Why this profile's login cannot run Remote Control, or None.

    Read from the profile's saved login only, without the network: Remote
    Control needs a claude.ai login (not an API key or a long-lived token)
    whose refresh token has not expired.
    """
    try:
        with open(os.path.join(profile_dir, ".credentials.json"), encoding="utf-8") as handle:
            oauth = json.load(handle).get("claudeAiOauth") or {}
    except (OSError, ValueError, AttributeError):
        oauth = {}
    if not oauth.get("refreshToken") and not oauth.get("scopes"):
        return "This profile is not logged in to claude.ai."
    if SESSIONS_SCOPE not in (oauth.get("scopes") or []):
        return "This profile's login cannot be used for Remote Control (log in again with claude.ai)."
    expires = oauth.get("refreshTokenExpiresAt")
    if isinstance(expires, (int, float)) and expires and expires / 1000 < now():
        return "This profile's login has expired."
    return None


def _out(run, argv):
    """What a command printed, or "" when it is missing or cannot run."""
    try:
        result = run(argv, capture_output=True, text=True, errors="replace", check=False)
    except OSError:
        return ""
    return result.stdout or ""


def systemd_version(run=subprocess.run, systemctl="systemctl"):
    match = re.match(r"systemd (\d+)", _out(run, [systemctl, "--version"]))
    return int(match.group(1)) if match else 0


def linger_enabled(run=subprocess.run):
    """Whether the user's services start at boot rather than at login."""
    user = os.environ.get("USER") or ""
    return "Linger=yes" in _out(run, ["loginctl", "show-user", user, "-p", "Linger"])


# --- systemctl -------------------------------------------------------------------

class ServiceError(Exception):
    """systemctl refused; the message is what it said."""


def _write_if_changed(path, text):
    """Write `text` unless it is already there. Returns "new", "changed" or None."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with open(path, encoding="utf-8") as handle:
            if handle.read() == text:
                return None
        outcome = "changed"
    except OSError:
        outcome = "new"
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return outcome


def enable(unit_dir, profile, workdir, claude_bin, python,
           run=subprocess.run, systemctl="systemctl", path=None):
    """Write the unit files and start the service now and at every login.

    A service already running with other settings (a new folder, say) is
    restarted: `enable --now` leaves a running unit alone.
    """
    old = systemd_version(run, systemctl) < 254
    _write_if_changed(os.path.join(unit_dir, TEMPLATE_NAME), template_text())
    dropin = _write_if_changed(
        dropin_path(unit_dir, profile),
        dropin_text(profile, workdir, claude_bin, python, old_systemd=old, path=path))
    run([systemctl, "--user", "daemon-reload"], check=False)
    result = run([systemctl, "--user", "enable", "--now", unit_name(profile)],
                 check=False, capture_output=True, text=True)
    if result.returncode != 0:
        if dropin == "new":
            # Not started, so not marked either: undo what this call added.
            run([systemctl, "--user", "disable", "--now", unit_name(profile)],
                check=False, capture_output=True)
            _forget(unit_dir, profile, run, systemctl)
        raise ServiceError((result.stderr or "").strip()
                           or f"systemctl exited with {result.returncode}")
    if dropin == "changed":
        # --no-block: stopping the old Remote Control can take a while, and
        # systemd finishes the restart on its own.
        run([systemctl, "--user", "restart", "--no-block", unit_name(profile)], check=False)


def _forget(unit_dir, profile, run, systemctl):
    path = dropin_path(unit_dir, profile)
    with contextlib.suppress(FileNotFoundError):
        os.remove(path)
    with contextlib.suppress(OSError):
        os.rmdir(os.path.dirname(path))
    run([systemctl, "--user", "daemon-reload"], check=False)


def disable(unit_dir, profile, run=subprocess.run, systemctl="systemctl"):
    """Stop the service and forget it. The shared template stays.

    When systemctl refuses, the drop-in stays: the service may still be
    running, and without it `rc status` and `rc off` would lose track of it.
    """
    result = run([systemctl, "--user", "disable", "--now", unit_name(profile)],
                 check=False, capture_output=True, text=True)
    if result.returncode != 0:
        raise ServiceError((result.stderr or "").strip()
                           or f"systemctl exited with {result.returncode}")
    _forget(unit_dir, profile, run, systemctl)


def logs(profile, lines=50, run=subprocess.run):
    return _out(run, ["journalctl", "--user", "-u", unit_name(profile),
                      "-n", str(lines), "-o", "cat", "--no-pager"])


# What systemd itself writes about the unit, as opposed to what claude printed.
_MANAGER_LINE = re.compile(r"(tui-claude-rc@\S*\.service: |(Started|Stopped|Starting|Stopping) )")


def status(profiles_dir, profile, run=subprocess.run, systemctl="systemctl"):
    """{"state": running|waiting|failing|stopped, "failures": n, "last_error": str}.

    "running" means the process is up; Remote Control may still be
    reconnecting inside it. "failing" is three failed starts in a row.
    """
    props = dict(line.split("=", 1) for line in _out(
        run, [systemctl, "--user", "show", unit_name(profile),
              "-p", "ActiveState", "-p", "SubState"]).splitlines() if "=" in line)
    active, sub = props.get("ActiveState", ""), props.get("SubState", "")
    count = failures(profiles_dir, profile)
    last_error = ""
    if active == "active" and sub == "running":
        state = "running"
    elif count >= FAILING_AFTER:
        state = "failing"
        lines = [l for l in logs(profile, 20, run).splitlines()
                 if l.strip() and not _MANAGER_LINE.match(l)]
        last_error = lines[-1] if lines else ""
    elif active == "activating" or sub == "auto-restart":
        state = "waiting"
    else:
        state = "stopped"
    return {"state": state, "failures": count, "last_error": last_error}


# --- failures in a row -------------------------------------------------------------

STATE_DIR_NAME = "_rc"   # "_" keeps it out of the profile list
FAILING_AFTER = 3
HEALTHY_AFTER = 600      # seconds up that end a sequence of failures


def _state_path(profiles_dir, profile):
    return os.path.join(profiles_dir, STATE_DIR_NAME, f"{profile}.json")


def _load(profiles_dir, profile):
    try:
        with open(_state_path(profiles_dir, profile), encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def _save(profiles_dir, profile, data):
    path = _state_path(profiles_dir, profile)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)


def failures(profiles_dir, profile):
    return int(_load(profiles_dir, profile).get("failures", 0))


def record_start(profiles_dir, profile, now=time.time):
    data = _load(profiles_dir, profile)
    data["started"] = now()
    _save(profiles_dir, profile, data)


def record_exit(profiles_dir, profile, result, now=time.time):
    """Count a stop. True when this one should notify: the third failure in a
    row, once per sequence."""
    data = _load(profiles_dir, profile)
    started = data.get("started")
    healthy = started is not None and now() - started >= HEALTHY_AFTER
    if result == "success" or healthy:
        data.update(failures=0, notified=False)
    if result != "success":
        data["failures"] = int(data.get("failures", 0)) + 1
    data.pop("started", None)
    notify = data.get("failures", 0) >= FAILING_AFTER and not data.get("notified")
    if notify:
        data["notified"] = True
    _save(profiles_dir, profile, data)
    return notify
