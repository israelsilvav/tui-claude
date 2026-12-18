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


# --- systemctl -----------------------------------------------------------------

class FakeRun:
    """Records each command; answers from `outputs`, keyed by the first words
    that match (e.g. "systemctl --user show")."""

    def __init__(self, outputs=None):
        self.calls = []
        self.outputs = outputs or {}

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        line = " ".join(argv)
        stdout = ""
        for prefix, out in self.outputs.items():
            if line.startswith(prefix):
                stdout = out
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    def ran(self, *words):
        return [c for c in self.calls if c[:len(words)] == list(words)]


NEW = {"systemctl --version": "systemd 255 (255.4)\n+PAM\n"}


def enable(unit_dir, run, profile="work"):
    rc_mode.enable(unit_dir, profile, "/home/u", "/opt/claude", "/usr/bin/python3",
                   run=run)


def test_enable_writes_files_and_starts(tmp_path):
    run = FakeRun(NEW)
    enable(str(tmp_path), run)

    assert os.path.exists(tmp_path / rc_mode.TEMPLATE_NAME)
    assert os.path.exists(rc_mode.dropin_path(str(tmp_path), "work"))
    assert run.ran("systemctl", "--user", "daemon-reload")
    assert run.ran("systemctl", "--user", "enable", "--now", "tui-claude-rc@work.service")


def test_enable_on_old_systemd_writes_fixed_delay(tmp_path):
    run = FakeRun({"systemctl --version": "systemd 249 (249.11)\n"})
    enable(str(tmp_path), run)

    with open(rc_mode.dropin_path(str(tmp_path), "work"), encoding="utf-8") as handle:
        assert "RestartSec=10min" in handle.read()


def test_enable_twice_is_idempotent(tmp_path):
    run = FakeRun(NEW)
    enable(str(tmp_path), run)
    enable(str(tmp_path), run)

    assert rc_mode.marked_profiles(str(tmp_path)) == ["work"]


def test_disable_unmarks_and_stops(tmp_path):
    run = FakeRun(NEW)
    enable(str(tmp_path), run)

    rc_mode.disable(str(tmp_path), "work", run=run)

    assert rc_mode.marked_profiles(str(tmp_path)) == []
    assert run.ran("systemctl", "--user", "disable", "--now", "tui-claude-rc@work.service")
    assert os.path.exists(tmp_path / rc_mode.TEMPLATE_NAME), "the template stays"


def test_disable_when_not_enabled_is_quiet(tmp_path):
    rc_mode.disable(str(tmp_path), "work", run=FakeRun())

    assert rc_mode.marked_profiles(str(tmp_path)) == []


def show(active, sub):
    return {"systemctl --user show": f"ActiveState={active}\nSubState={sub}\n"}


def test_status_running(tmp_path):
    status = rc_mode.status(str(tmp_path), "work", run=FakeRun(show("active", "running")))

    assert status["state"] == "running"


def test_status_waiting(tmp_path):
    status = rc_mode.status(str(tmp_path), "work",
                            run=FakeRun(show("activating", "auto-restart")))

    assert status["state"] == "waiting"


def test_status_stopped(tmp_path):
    status = rc_mode.status(str(tmp_path), "work", run=FakeRun(show("inactive", "dead")))

    assert status["state"] == "stopped"


def test_status_failing_shows_last_error(tmp_path):
    profiles = str(tmp_path)
    for _ in range(3):
        rc_mode.record_start(profiles, "work", now=lambda: 1000.0)
        rc_mode.record_exit(profiles, "work", "exit-code", now=lambda: 1001.0)
    outputs = show("activating", "auto-restart")
    outputs["journalctl"] = "starting\nError: You must be logged in to use Remote Control.\n\n"

    status = rc_mode.status(profiles, "work", run=FakeRun(outputs))

    assert status["state"] == "failing"
    assert status["failures"] == 3
    assert status["last_error"] == "Error: You must be logged in to use Remote Control."


def test_running_again_is_not_failing(tmp_path):
    profiles = str(tmp_path)
    for _ in range(3):
        rc_mode.record_exit(profiles, "work", "exit-code")

    status = rc_mode.status(profiles, "work", run=FakeRun(show("active", "running")))

    assert status["state"] == "running"


# --- failures in a row -----------------------------------------------------------

def test_three_failures_notify_once(tmp_path):
    profiles = str(tmp_path)
    results = []
    for _ in range(4):
        rc_mode.record_start(profiles, "work", now=lambda: 1000.0)
        results.append(rc_mode.record_exit(profiles, "work", "exit-code", now=lambda: 1005.0))

    assert results == [False, False, True, False]


def test_success_resets_failures(tmp_path):
    profiles = str(tmp_path)
    rc_mode.record_exit(profiles, "work", "exit-code")
    rc_mode.record_exit(profiles, "work", "success")

    assert rc_mode.failures(profiles, "work") == 0


def test_long_run_resets_failures(tmp_path):
    profiles = str(tmp_path)
    rc_mode.record_exit(profiles, "work", "exit-code")
    rc_mode.record_exit(profiles, "work", "exit-code")
    rc_mode.record_start(profiles, "work", now=lambda: 1000.0)

    assert rc_mode.record_exit(profiles, "work", "exit-code", now=lambda: 1601.0) is False
    assert rc_mode.failures(profiles, "work") == 1, "a fresh sequence starts"


def test_failure_state_lives_outside_the_profile_list(tmp_path):
    rc_mode.record_exit(str(tmp_path), "work", "exit-code")

    assert os.listdir(tmp_path) == ["_rc"]


# --- checks ----------------------------------------------------------------------

def test_refusal_off_linux():
    assert "systemd" in rc_mode.refusal(platform="darwin", which=lambda _: "/bin/x")


def test_refusal_without_systemctl():
    assert "systemd" in rc_mode.refusal(platform="linux", which=lambda _: None)


def test_no_refusal_on_linux_with_systemctl():
    assert rc_mode.refusal(platform="linux", which=lambda _: "/usr/bin/systemctl") is None


def test_is_trusted(tmp_path):
    with open(tmp_path / "claude.json", "w", encoding="utf-8") as handle:
        json.dump({"projects": {"/home/u": {"hasTrustDialogAccepted": True},
                                "/tmp": {"hasTrustDialogAccepted": False}}}, handle)

    assert rc_mode.is_trusted(str(tmp_path), "/home/u") is True
    assert rc_mode.is_trusted(str(tmp_path), "/tmp") is False
    assert rc_mode.is_trusted(str(tmp_path), "/elsewhere") is False


def test_is_trusted_without_claude_json(tmp_path):
    assert rc_mode.is_trusted(str(tmp_path), "/home/u") is False


def test_linger(monkeypatch):
    monkeypatch.setenv("USER", "someone")
    run = FakeRun({"loginctl show-user someone": "Linger=yes\n"})

    assert rc_mode.linger_enabled(run=run) is True
    assert rc_mode.linger_enabled(run=FakeRun({"loginctl": "Linger=no\n"})) is False


def test_logs_uses_the_escaped_unit():
    run = FakeRun({"journalctl": "line\n"})

    assert rc_mode.logs("client-x", lines=5, run=run) == "line\n"
    assert run.calls[0][:4] == ["journalctl", "--user", "-u", "tui-claude-rc@client\\x2dx.service"]
    assert "5" in run.calls[0]


# --- fixes from the branch review ------------------------------------------------------

def test_last_error_skips_systemd_manager_lines(tmp_path):
    profiles = str(tmp_path)
    for _ in range(3):
        rc_mode.record_exit(profiles, "work", "exit-code")
    outputs = show("activating", "auto-restart")
    outputs["journalctl"] = (
        "Error: You must be logged in to use Remote Control.\n"
        "tui-claude-rc@work.service: Main process exited, code=exited, status=1/FAILURE\n"
        "tui-claude-rc@work.service: Failed with result 'exit-code'.\n"
        "tui-claude-rc@work.service: Scheduled restart job, restart counter is at 4.\n"
        "Stopped tui-claude-rc@work.service - Claude Code Remote Control.\n"
        "Started tui-claude-rc@work.service - Claude Code Remote Control.\n")

    status = rc_mode.status(profiles, "work", run=FakeRun(outputs))

    assert status["last_error"] == "Error: You must be logged in to use Remote Control."


def test_changing_the_folder_restarts_a_running_service(tmp_path):
    run = FakeRun(NEW)
    enable(str(tmp_path), run)
    rc_mode.enable(str(tmp_path), "work", "/elsewhere", "/opt/claude", "/usr/bin/python3",
                   run=run)

    assert run.ran("systemctl", "--user", "restart", "--no-block", "tui-claude-rc@work.service")


def test_enabling_unchanged_does_not_restart(tmp_path):
    run = FakeRun(NEW)
    enable(str(tmp_path), run)
    enable(str(tmp_path), run)

    assert run.ran("systemctl", "--user", "restart") == []


def test_dropin_carries_the_users_path():
    text = rc_mode.dropin_text("work", "/w", "/c", "/p", path="/home/u/.local/bin:/usr/bin")

    assert 'Environment="PATH=/home/u/.local/bin:/usr/bin"' in text


def test_enable_reports_a_failed_systemctl(tmp_path):
    class Failing(FakeRun):
        def __call__(self, argv, **kwargs):
            result = super().__call__(argv, **kwargs)
            if "enable" in argv:
                result.returncode = 1
                result.stderr = "Failed to enable unit: Access denied"
            return result

    with pytest.raises(rc_mode.ServiceError, match="Access denied"):
        enable(str(tmp_path), Failing(NEW))


def test_restart_does_not_wait_for_the_old_process(tmp_path):
    run = FakeRun(NEW)
    enable(str(tmp_path), run)
    rc_mode.enable(str(tmp_path), "work", "/elsewhere", "/opt/claude", "/usr/bin/python3",
                   run=run)

    restart = run.ran("systemctl", "--user", "restart")[0]
    assert "--no-block" in restart, "rc on answers at once; systemd restarts it behind"


def test_template_caps_how_long_a_stop_waits():
    assert parse(rc_mode.template_text())["Service"]["TimeoutStopSec"] == "15s"


# --- review of PR #9 ---------------------------------------------------------------

@pytest.mark.parametrize("workdir", ["/a\nExecStartPre=/bin/true", "/a\rb", "/a\0b", "/ends\\"])
def test_dropin_refuses_a_folder_that_breaks_the_unit_file(workdir):
    with pytest.raises(ValueError):
        rc_mode.dropin_text("work", workdir, "/c", "/p")


def test_dropin_refuses_a_line_break_in_any_quoted_value():
    with pytest.raises(ValueError):
        rc_mode.dropin_text("work", "/w", "/c", "/p", path="/bin\nExecStartPre=/bin/true")


def test_disable_keeps_the_dropin_when_systemctl_fails(tmp_path):
    run = FakeRun(NEW)
    enable(str(tmp_path), run)

    class Failing(FakeRun):
        def __call__(self, argv, **kwargs):
            result = super().__call__(argv, **kwargs)
            if "disable" in argv:
                result.returncode = 1
                result.stderr = "Failed to connect to bus"
            return result

    with pytest.raises(rc_mode.ServiceError, match="Failed to connect to bus"):
        rc_mode.disable(str(tmp_path), "work", run=Failing(NEW))

    assert rc_mode.marked_profiles(str(tmp_path)) == ["work"]


def test_failed_enable_still_removes_its_new_dropin_when_disable_fails_too(tmp_path):
    class Failing(FakeRun):
        def __call__(self, argv, **kwargs):
            result = super().__call__(argv, **kwargs)
            if "enable" in argv or "disable" in argv:
                result.returncode = 1
                result.stderr = "Failed to connect to bus"
            return result

    with pytest.raises(rc_mode.ServiceError):
        enable(str(tmp_path), Failing(NEW))

    assert rc_mode.marked_profiles(str(tmp_path)) == []


def test_output_with_invalid_utf8_does_not_raise():
    import sys
    out = rc_mode._out(subprocess.run,
                       [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff ok')"])
    assert "ok" in out


def test_missing_command_reads_as_no_output():
    def missing(argv, **kwargs):
        raise FileNotFoundError(argv[0])

    assert rc_mode.linger_enabled(run=missing) is False
    assert rc_mode.logs("work", run=missing) == ""
