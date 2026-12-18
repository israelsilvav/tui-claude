"""Remote Control services as seen from main.py, against a sandbox.

systemctl, loginctl, journalctl and notify-send are never run for real: every
call goes through a fake `run`.
"""

import importlib
import json
import os
import signal
import subprocess
import sys

import pytest

from tui_claude import rc_mode, sharing, tmp_mode

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"),
                                reason="Remote Control services are Linux only")


@pytest.fixture(autouse=True)
def keep_signal_dispositions():
    signals = [getattr(signal, n) for n in ("SIGPIPE", "SIGXFSZ") if hasattr(signal, n)]
    saved = {s: signal.getsignal(s) for s in signals}
    yield
    for s, handler in saved.items():
        signal.signal(s, handler)


@pytest.fixture
def tui(tmp_path, monkeypatch):
    monkeypatch.setenv("TUI_CLAUDE_TEST_DIR", str(tmp_path))
    from tui_claude import main as main_module
    importlib.reload(main_module)
    main_module.refresh_profiles()
    yield main_module
    monkeypatch.delenv("TUI_CLAUDE_TEST_DIR", raising=False)
    importlib.reload(main_module)


class FakeRun:
    def __init__(self, outputs=None):
        self.calls = []
        self.outputs = outputs or {}

    def __call__(self, argv, **kwargs):
        argv = argv if isinstance(argv, list) else [argv]
        self.calls.append(list(argv))
        line = " ".join(argv)
        stdout = ""
        for prefix, out in self.outputs.items():
            if line.startswith(prefix):
                stdout = out
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    def ran(self, *words):
        return [c for c in self.calls if c[:len(words)] == list(words)]


def mark(tui, name):
    """Mark `name` as kept connected, without running anything."""
    path = rc_mode.dropin_path(tui.UNIT_DIR, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(rc_mode.dropin_text(name, "/w", "/c", "/p"))


# --- the service's own commands ----------------------------------------------------

def test_unit_dir_lives_in_the_sandbox(tui, tmp_path):
    assert tui.UNIT_DIR == os.path.join(str(tmp_path), "systemd-user")


def test_rc_run_prepares_pins_and_execs_claude(tui, monkeypatch, tmp_path):
    tui.add_profile("work")
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text("")
    claude.chmod(0o755)
    monkeypatch.setenv(rc_mode.CLAUDE_ENV, str(claude))
    seen = {}

    def fake_execve(path, argv, env):
        seen.update(path=path, argv=argv, env=env)

    assert tui.rc_run("work", execve=fake_execve) == 0

    assert seen["path"] == str(claude)
    assert seen["argv"] == [str(claude), "remote-control", "--name", "work"]
    assert seen["env"]["CLAUDE_CONFIG_DIR"] == os.path.join(tui.PROFILES_DIR, "work")
    assert seen["env"][tmp_mode.PROFILE_ENV] == "work"
    assert tmp_mode.live_pin_kinds(tui.PROFILES_DIR) == {"work": {"rc": 1}}
    assert os.path.islink(os.path.join(tui.PROFILES_DIR, "work", ".claude.json"))


def test_rc_run_unknown_profile_fails(tui, capsys):
    assert tui.rc_run("ghost", execve=lambda *a: None) == 1
    assert "does not exist" in capsys.readouterr().err


def test_rc_exit_returns_config_to_pool(tui, monkeypatch):
    tui.add_profile("work", share=True)
    calls = []
    monkeypatch.setattr(sharing, "split_claude_json",
                        lambda profiles, name, **kw: calls.append(name))

    assert tui.rc_exit("work", result="success", run=FakeRun(), which=lambda _: None) == 0

    assert calls == ["work"]


def test_rc_exit_cleans_its_dead_pin(tui):
    tui.add_profile("work")
    proc = subprocess.Popen(["true"])
    proc.wait()
    tmp_mode.register_pin(tui.PROFILES_DIR, "work", proc.pid, kind="rc")

    tui.rc_exit("work", result="exit-code", run=FakeRun(), which=lambda _: None)

    assert tmp_mode.live_pins(tui.PROFILES_DIR) == {}
    assert os.listdir(tmp_mode.pins_dir(tui.PROFILES_DIR)) == []


def test_rc_exit_notifies_on_third_failure(tui):
    tui.add_profile("work")
    run = FakeRun()
    for _ in range(4):
        tui.rc_exit("work", result="exit-code", run=run, which=lambda _: "/usr/bin/notify-send")

    sent = run.ran("notify-send")
    assert len(sent) == 1
    assert "work" in " ".join(sent[0])
    assert "tui-claude rc status" in " ".join(sent[0])


def test_rc_exit_without_notify_send_is_quiet(tui):
    tui.add_profile("work")
    run = FakeRun()
    for _ in range(3):
        assert tui.rc_exit("work", result="exit-code", run=run, which=lambda _: None) == 0

    assert run.calls == []


def test_main_dispatches_the_service_commands(tui, monkeypatch):
    seen = []
    monkeypatch.setattr(tui, "rc_run", lambda name: seen.append(("run", name)) or 0)
    monkeypatch.setattr(tui, "rc_exit", lambda name: seen.append(("exit", name)) or 0)

    assert tui.main(["_rc-run", "work"]) == 0
    assert tui.main(["_rc-exit", "work"]) == 0
    assert seen == [("run", "work"), ("exit", "work")]


# --- protection --------------------------------------------------------------------

def test_marked_profile_cannot_be_renamed_removed_or_reshared(tui):
    tui.add_profile("work")
    tui.add_profile("personal")
    mark(tui, "work")
    tui.refresh_profiles()

    assert tui.rename_profile("work", "job") is False
    assert "Press [O] to turn it off first" in tui.state["message"]
    tui.state["message"] = ""
    assert tui.delete_profile("work") is False
    assert "Press [O]" in tui.state["message"]
    assert tui.enable_sharing_flow("work", ask=lambda _: "y", say=lambda *a: None) is False
    tui.refresh_profiles()
    assert "work" in tui.state["profiles"]


def test_refusal_names_what_pins(tui):
    tui.add_profile("work")
    tmp_mode.register_pin(tui.PROFILES_DIR, "work", os.getpid(), kind="proxy")
    tui.refresh_profiles()

    assert tui.refuse_pinned("work") is True
    assert "proxy" in tui.state["message"]


def test_refusal_for_a_terminal_is_unchanged(tui):
    tui.add_profile("work")
    tmp_mode.register_pin(tui.PROFILES_DIR, "work", os.getpid())
    tui.refresh_profiles()

    assert tui.refuse_pinned("work") is True
    assert "is in use by 1 terminal(s) (tmp)" in tui.state["message"]
    assert "Type 'exit'" in tui.state["message"]


# --- tui-claude rc ---------------------------------------------------------------------

SYSTEMD = {"systemctl --version": "systemd 255 (255.4)\n", "loginctl": "Linger=yes\n"}


def found(name):
    return f"/usr/bin/{name}"


def trust(tui, name, folder):
    path = os.path.join(tui.PROFILES_DIR, name, "claude.json")
    data = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    data.setdefault("projects", {})[folder] = {"hasTrustDialogAccepted": True}
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    login(tui, name)   # a trusted folder is only half of a profile ready to go


FUTURE = 4102444800000   # 2100-01-01, in ms like Claude Code writes it


def login(tui, name, scopes=("user:inference", "user:sessions:claude_code"),
          refresh_expires=FUTURE):
    oauth = {"scopes": list(scopes), "expiresAt": FUTURE,
             "refreshTokenExpiresAt": refresh_expires}
    with open(os.path.join(tui.PROFILES_DIR, name, ".credentials.json"), "w",
              encoding="utf-8") as handle:
        json.dump({"claudeAiOauth": oauth}, handle)


def rc(tui, *args, run=None, which=found, ask=None):
    return tui.run_rc(list(args), run=run or FakeRun(SYSTEMD), which=which, ask=ask)


def test_rc_on_with_dir(tui, tmp_path, capsys):
    tui.add_profile("work")
    folder = str(tmp_path / "code")
    os.mkdir(folder)
    trust(tui, "work", folder)
    run = FakeRun(SYSTEMD)

    assert rc(tui, "on", "work", "--dir", folder, run=run) == 0

    assert run.ran("systemctl", "--user", "enable", "--now", "tui-claude-rc@work.service")
    with open(rc_mode.dropin_path(tui.UNIT_DIR, "work"), encoding="utf-8") as handle:
        text = handle.read()
    assert f"WorkingDirectory={folder}" in text
    assert "TUI_CLAUDE_RC_CLAUDE=/usr/bin/claude" in text
    out = capsys.readouterr().out
    assert "Remote Control for 'work' is on" in out
    assert "enable-linger" not in out


def test_rc_on_warns_without_linger(tui, tmp_path, capsys):
    tui.add_profile("work")
    trust(tui, "work", str(tmp_path))

    rc(tui, "on", "work", "--dir", str(tmp_path),
       run=FakeRun({"systemctl --version": "systemd 255\n", "loginctl": "Linger=no\n"}))

    assert "loginctl enable-linger" in capsys.readouterr().out


def test_rc_on_refuses_untrusted_dir(tui, tmp_path, capsys):
    tui.add_profile("work")
    run = FakeRun(SYSTEMD)

    assert rc(tui, "on", "work", "--dir", str(tmp_path), run=run) == 1

    err = capsys.readouterr().err
    assert "trust" in err and str(tmp_path) in err and "claude" in err
    assert rc_mode.marked_profiles(tui.UNIT_DIR) == []
    assert run.ran("systemctl", "--user", "enable") == []


def test_rc_on_refuses_missing_dir(tui, tmp_path, capsys):
    tui.add_profile("work")

    assert rc(tui, "on", "work", "--dir", str(tmp_path / "nope")) == 1
    assert "does not exist" in capsys.readouterr().err


def test_rc_on_unknown_profile(tui, capsys):
    assert rc(tui, "on", "ghost", "--dir", "/") == 1
    assert "does not exist" in capsys.readouterr().err


def test_rc_on_without_claude_in_path(tui, tmp_path, capsys):
    tui.add_profile("work")
    trust(tui, "work", str(tmp_path))

    assert rc(tui, "on", "work", "--dir", str(tmp_path),
              which=lambda n: None if n == "claude" else found(n)) == 1
    assert "claude" in capsys.readouterr().err


def test_rc_refused_without_systemd(tui, capsys):
    assert rc(tui, "status", which=lambda _: None) == 1
    assert "systemd" in capsys.readouterr().err


def test_rc_off(tui, capsys):
    tui.add_profile("work")
    mark(tui, "work")
    run = FakeRun(SYSTEMD)

    assert rc(tui, "off", "work", run=run) == 0

    assert rc_mode.marked_profiles(tui.UNIT_DIR) == []
    assert run.ran("systemctl", "--user", "disable", "--now", "tui-claude-rc@work.service")
    assert "is off" in capsys.readouterr().out


def test_rc_off_when_not_on(tui, capsys):
    tui.add_profile("work")

    assert rc(tui, "off", "work") == 0
    assert "is not on" in capsys.readouterr().out


def test_rc_status_lists_marked_profiles(tui, capsys):
    tui.add_profile("work")
    tui.add_profile("personal")
    mark(tui, "work")
    outputs = dict(SYSTEMD)
    outputs["systemctl --user show"] = "ActiveState=active\nSubState=running\n"

    assert rc(tui, "status", run=FakeRun(outputs)) == 0

    out = capsys.readouterr().out
    assert "work" in out and "running" in out and "/w" in out
    assert "personal" not in out


def test_rc_status_with_nothing_on(tui, capsys):
    assert rc(tui, "status") == 0
    assert "tui-claude rc on" in capsys.readouterr().out


def test_rc_logs_calls_journalctl_with_escaped_unit(tui, capsys):
    tui.add_profile("client-x")
    mark(tui, "client-x")
    run = FakeRun({"journalctl": "hello\n"})

    assert rc(tui, "logs", "client-x", "--lines", "7", run=run) == 0

    call = run.ran("journalctl")[0]
    assert "tui-claude-rc@client\\x2dx.service" in call and "7" in call
    assert capsys.readouterr().out == "hello\n"


def test_rc_help(tui, capsys):
    assert rc(tui, "--help") == 0
    out = capsys.readouterr().out
    for word in ("on", "off", "status", "logs", "--dir"):
        assert word in out


def test_usage_mentions_rc(tui):
    assert "tui-claude rc" in tui.USAGE


# --- the screen ------------------------------------------------------------------------

def render(tui):
    return "".join(text for _, text in tui.get_screen_text())


def with_states(tui, monkeypatch, states):
    """Marked profiles report `states` ({name: state}) on refresh."""
    for name in states:
        mark(tui, name)
    monkeypatch.setattr(rc_mode, "status", lambda profiles, name, **kw: {
        "state": states[name], "failures": 0, "last_error": ""})
    monkeypatch.setattr(rc_mode, "refusal", lambda **kw: None)
    tui.refresh_profiles()


def table_rows(screen):
    return [line for line in screen.splitlines() if line.startswith(" │")]


def test_status_cell_shows_rc_marks(tui, monkeypatch):
    for name in ("work", "personal", "client-x"):
        tui.add_profile(name)
    with_states(tui, monkeypatch, {"work": "running", "personal": "waiting",
                                   "client-x": "failing"})
    rows = {r.split("│")[1].strip(): r.split("│")[2] for r in table_rows(render(tui))}

    assert rows["work"].strip().endswith("▲")
    assert rows["personal"].strip().endswith("↻")
    assert rows["client-x"].strip().endswith("✕")
    assert rows["default"].strip() in ("● ACTIVE", "inactive")


def test_widest_status_still_fits(tui, monkeypatch):
    tui.add_profile("work")
    for _ in range(9):
        tmp_mode.register_pin(tui.PROFILES_DIR, "work", os.getpid())
    with_states(tui, monkeypatch, {"work": "running"})
    screen = render(tui)
    table = [line for line in screen.splitlines()
             if (line.startswith(" │") or "┬" in line or "┴" in line)
             and "PROFILE MANAGER" not in line]   # not the title box
    widths = {len(line) for line in table}

    assert len(widths) == 1, "every row lines up with the borders"


def test_banner_lists_rc_profiles(tui, monkeypatch):
    tui.add_profile("work")
    tui.add_profile("personal")
    with_states(tui, monkeypatch, {"work": "running", "personal": "failing"})

    assert "Remote Control: ✕ personal  ▲ work" in render(tui), "same order as the table"


def test_no_banner_without_rc(tui):
    assert "Remote Control:" not in render(tui)


def test_footer_has_always_on_key(tui):
    screen = render(tui)
    assert "[O]" in screen and "Always On" in screen


def test_toggle_flow_on_defaults_to_the_current_folder(tui, monkeypatch, tmp_path):
    tui.add_profile("work")
    monkeypatch.setattr(rc_mode, "refusal", lambda **kw: None)
    monkeypatch.chdir(tmp_path)
    seen = {}
    monkeypatch.setattr(tui, "rc_turn_on",
                        lambda name, folder, **kw: seen.update(name=name, folder=folder) or True)

    assert tui.rc_toggle_flow("work", ask=lambda _: "", say=lambda *a: None) is True
    assert seen == {"name": "work", "folder": str(tmp_path)}


def test_rc_on_defaults_to_the_current_folder(tui, monkeypatch, tmp_path):
    tui.add_profile("work")
    folder = tmp_path / "project"
    folder.mkdir()
    trust(tui, "work", str(folder))
    monkeypatch.chdir(folder)

    assert rc(tui, "on", "work") == 0

    with open(rc_mode.dropin_path(tui.UNIT_DIR, "work"), encoding="utf-8") as handle:
        assert f"WorkingDirectory={folder}" in handle.read()


def test_rc_on_refuses_the_home_folder(tui, monkeypatch, tmp_path, capsys):
    """Claude Code never saves trust for the home folder, so Remote Control
    exits there at once with "Workspace not trusted" when it has no terminal."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    tui.add_profile("work")
    trust(tui, "work", str(home))

    assert rc(tui, "on", "work", "--dir", str(home)) == 1

    err = capsys.readouterr().err
    assert "home folder" in err and "--dir" in err
    assert rc_mode.marked_profiles(tui.UNIT_DIR) == []


def test_toggle_flow_on_takes_a_folder(tui, monkeypatch):
    tui.add_profile("work")
    monkeypatch.setattr(rc_mode, "refusal", lambda **kw: None)
    seen = {}
    monkeypatch.setattr(tui, "rc_turn_on",
                        lambda name, folder, **kw: seen.update(folder=folder) or True)

    tui.rc_toggle_flow("work", ask=lambda _: "/srv/code", say=lambda *a: None)
    assert seen["folder"] == "/srv/code"


def test_toggle_flow_off_confirms(tui, monkeypatch):
    tui.add_profile("work")
    monkeypatch.setattr(rc_mode, "refusal", lambda **kw: None)
    mark(tui, "work")
    calls = []
    monkeypatch.setattr(tui, "rc_turn_off", lambda name, **kw: calls.append(name) or True)

    assert tui.rc_toggle_flow("work", ask=lambda _: "n", say=lambda *a: None) is False
    assert tui.rc_toggle_flow("work", ask=lambda _: "y", say=lambda *a: None) is True
    assert calls == ["work"]


def test_toggle_flow_refused_without_systemd(tui, monkeypatch):
    tui.add_profile("work")
    monkeypatch.setattr(rc_mode, "refusal", lambda **kw: rc_mode.REFUSAL)

    assert tui.rc_toggle_flow("work", ask=lambda _: "", say=lambda *a: None) is False
    assert "systemd" in tui.state["message"]


def test_rc_on_says_so_when_systemctl_fails(tui, tmp_path, capsys):
    tui.add_profile("work")
    trust(tui, "work", str(tmp_path))

    class Failing(FakeRun):
        def __call__(self, argv, **kwargs):
            result = super().__call__(argv, **kwargs)
            if "enable" in argv:
                result.returncode = 1
                result.stderr = "Failed to connect to bus"
            return result

    assert rc(tui, "on", "work", "--dir", str(tmp_path), run=Failing(SYSTEMD)) == 1
    out = capsys.readouterr()
    assert "is on" not in out.out
    assert "Failed to connect to bus" in out.err
    assert rc_mode.marked_profiles(tui.UNIT_DIR) == [], "not marked when it did not start"


def test_rc_on_records_the_current_path(tui, tmp_path, monkeypatch):
    tui.add_profile("work")
    trust(tui, "work", str(tmp_path))
    monkeypatch.setenv("PATH", "/opt/tools/bin:/usr/bin")

    rc(tui, "on", "work", "--dir", str(tmp_path))

    with open(rc_mode.dropin_path(tui.UNIT_DIR, "work"), encoding="utf-8") as handle:
        assert 'Environment="PATH=/opt/tools/bin:/usr/bin"' in handle.read()


# --- one command, no detours --------------------------------------------------------------

def trusted_in(tui, name, folder):
    with open(os.path.join(tui.PROFILES_DIR, name, "claude.json"), encoding="utf-8") as handle:
        projects = json.load(handle).get("projects", {})
    return bool(projects.get(folder, {}).get("hasTrustDialogAccepted"))


def test_trust_given_in_another_shared_profile_counts(tui, tmp_path):
    tui.add_profile("work", share=True)
    tui.add_profile("personal", share=True)
    trust(tui, "personal", str(tmp_path))
    login(tui, "work")

    assert rc(tui, "on", "work", "--dir", str(tmp_path)) == 0
    assert trusted_in(tui, "work", str(tmp_path)), "written where the service reads it"


def test_trust_in_another_profile_does_not_reach_an_isolated_one(tui, tmp_path, capsys):
    tui.add_profile("work")
    tui.add_profile("personal", share=True)
    trust(tui, "personal", str(tmp_path))
    login(tui, "work")

    assert rc(tui, "on", "work", "--dir", str(tmp_path)) == 1
    assert "trust" in capsys.readouterr().err


def test_rc_on_asks_to_trust_and_records_it(tui, tmp_path):
    tui.add_profile("work")
    login(tui, "work")
    questions = []

    def ask(prompt):
        questions.append(prompt)
        return "y"

    assert rc(tui, "on", "work", "--dir", str(tmp_path), ask=ask) == 0

    assert any(str(tmp_path) in q and "[y/N]" in q for q in questions)
    assert trusted_in(tui, "work", str(tmp_path))
    assert rc_mode.marked_profiles(tui.UNIT_DIR) == ["work"]


def test_declining_trust_changes_nothing(tui, tmp_path):
    tui.add_profile("work")
    login(tui, "work")

    assert rc(tui, "on", "work", "--dir", str(tmp_path), ask=lambda _: "") == 1

    assert not trusted_in(tui, "work", str(tmp_path)) if os.path.exists(
        os.path.join(tui.PROFILES_DIR, "work", "claude.json")) else True
    assert rc_mode.marked_profiles(tui.UNIT_DIR) == []


def test_trust_flag_grants_without_asking(tui, tmp_path):
    tui.add_profile("work")
    login(tui, "work")

    assert rc(tui, "on", "work", "--dir", str(tmp_path), "--trust") == 0
    assert trusted_in(tui, "work", str(tmp_path))


def test_without_a_terminal_the_refusal_names_the_flag(tui, tmp_path, capsys):
    tui.add_profile("work")
    login(tui, "work")

    assert rc(tui, "on", "work", "--dir", str(tmp_path)) == 1
    assert "--trust" in capsys.readouterr().err


def test_several_profiles_in_one_command(tui, tmp_path):
    for name in ("work", "personal"):
        tui.add_profile(name, share=True)
        login(tui, name)
    answers = []

    def ask(prompt):
        answers.append(prompt)
        return "y"

    assert rc(tui, "on", "work", "personal", "--dir", str(tmp_path), ask=ask) == 0

    assert rc_mode.marked_profiles(tui.UNIT_DIR) == ["personal", "work"]
    assert len(answers) == 1, "one trust question for one folder"


def test_rc_off_several_profiles(tui):
    for name in ("work", "personal"):
        tui.add_profile(name)
        mark(tui, name)

    assert rc(tui, "off", "work", "personal") == 0
    assert rc_mode.marked_profiles(tui.UNIT_DIR) == []


# --- the login ---------------------------------------------------------------------------

def test_login_problem_without_credentials(tui):
    tui.add_profile("work")
    assert "not logged in" in rc_mode.login_problem(os.path.join(tui.PROFILES_DIR, "work"))


def test_login_problem_without_the_sessions_scope(tui):
    tui.add_profile("work")
    login(tui, "work", scopes=("user:inference",))
    assert "Remote Control" in rc_mode.login_problem(os.path.join(tui.PROFILES_DIR, "work"))


def test_login_problem_when_the_refresh_token_expired(tui):
    tui.add_profile("work")
    login(tui, "work", refresh_expires=1000)
    assert "expired" in rc_mode.login_problem(os.path.join(tui.PROFILES_DIR, "work"))


def test_no_login_problem_when_ready(tui):
    tui.add_profile("work")
    login(tui, "work")
    assert rc_mode.login_problem(os.path.join(tui.PROFILES_DIR, "work")) is None


def test_rc_on_offers_to_log_in_and_runs_the_login_command(tui, tmp_path):
    tui.add_profile("work")
    trust(tui, "work", str(tmp_path))
    os.remove(os.path.join(tui.PROFILES_DIR, "work", ".credentials.json"))

    class LoggingIn(FakeRun):
        def __call__(self, argv, **kwargs):
            if kwargs.get("shell"):
                self.login_env = kwargs.get("env", {})
                login(tui, "work")
            return super().__call__(argv, **kwargs)

    run = LoggingIn(SYSTEMD)
    assert rc(tui, "on", "work", "--dir", str(tmp_path), run=run, ask=lambda _: "y") == 0

    assert run.login_env["CLAUDE_CONFIG_DIR"] == os.path.join(tui.PROFILES_DIR, "work")
    assert rc_mode.marked_profiles(tui.UNIT_DIR) == ["work"]


def test_rc_on_without_login_and_no_terminal_says_how(tui, tmp_path, capsys):
    tui.add_profile("work")
    trust(tui, "work", str(tmp_path))
    os.remove(os.path.join(tui.PROFILES_DIR, "work", ".credentials.json"))

    assert rc(tui, "on", "work", "--dir", str(tmp_path)) == 1
    err = capsys.readouterr().err
    assert "not logged in" in err and "[L]" in err
    assert rc_mode.marked_profiles(tui.UNIT_DIR) == []


# --- the service keeps the trust it was given ---------------------------------------------

def test_rc_run_restores_the_trust_of_its_folder(tui, tmp_path, monkeypatch):
    tui.add_profile("work", share=True)
    monkeypatch.chdir(tmp_path)

    tui.rc_run("work", execve=lambda *a: None)

    assert trusted_in(tui, "work", str(tmp_path))


# --- fast paths: no pool scan, no repair ---------------------------------------------------

def forbid_full_refresh(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("walked the pool")
    monkeypatch.setattr(sharing, "pool_summary", boom)
    monkeypatch.setattr(sharing, "repair_sharing", boom)


def test_rc_run_skips_the_full_refresh(tui, tmp_path, monkeypatch):
    tui.add_profile("work")
    monkeypatch.chdir(tmp_path)
    forbid_full_refresh(monkeypatch)

    assert tui.rc_run("work", execve=lambda *a: None) == 0
    assert tmp_mode.live_pin_kinds(tui.PROFILES_DIR) == {"work": {"rc": 1}}


def test_rc_on_skips_the_full_refresh(tui, tmp_path, monkeypatch):
    tui.add_profile("work")
    trust(tui, "work", str(tmp_path))
    forbid_full_refresh(monkeypatch)

    assert rc(tui, "on", "work", "--dir", str(tmp_path)) == 0


def test_rc_off_skips_the_full_refresh(tui, monkeypatch):
    tui.add_profile("work")
    mark(tui, "work")
    forbid_full_refresh(monkeypatch)

    assert rc(tui, "off", "work") == 0


# --- review of PR #9: trust is recorded without losing the pool's config -------------------

def read_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def write_json(path, data):
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)


def pool_config(tui):
    return os.path.join(sharing.pool_dir(tui.PROFILES_DIR), "claude.shared.json")


def test_rc_on_keeps_the_pools_settings_for_the_folder(tui, tmp_path):
    """A stale copy of the profile must not replace what the pool knows about
    the folder (allowed tools, MCP servers) with a bare trust entry."""
    folder = str(tmp_path / "project")
    os.mkdir(folder)
    tui.add_profile("work", share=True)
    login(tui, "work")
    other = {"allowedTools": ["Read"]}
    stale = {"projects": {"/other": other}}
    work = os.path.join(tui.PROFILES_DIR, "work")
    write_json(os.path.join(work, "claude.json"), stale)
    write_json(os.path.join(work, "claude.baseline.json"), stale)
    write_json(pool_config(tui), {"projects": {
        "/other": other, folder: {"allowedTools": ["Bash"], "mcpServers": {"x": {}}}}})

    assert rc(tui, "on", "work", "--dir", folder, "--trust") == 0
    sharing.split_claude_json(tui.PROFILES_DIR, "work")   # what the service does on exit

    projects = read_json(pool_config(tui))["projects"]
    assert projects[folder] == {"allowedTools": ["Bash"], "mcpServers": {"x": {}},
                                "hasTrustDialogAccepted": True}
    assert projects["/other"] == other


def test_rc_on_without_a_baseline_keeps_the_pools_other_projects(tui, tmp_path):
    folder = str(tmp_path / "project")
    os.mkdir(folder)
    tui.add_profile("work", share=True)
    login(tui, "work")
    work = os.path.join(tui.PROFILES_DIR, "work")
    for name in ("claude.json", "claude.baseline.json"):
        if os.path.exists(os.path.join(work, name)):
            os.remove(os.path.join(work, name))
    write_json(pool_config(tui), {"projects": {"/other": {"allowedTools": ["Read"]}}})

    assert rc(tui, "on", "work", "--dir", folder, "--trust") == 0
    sharing.split_claude_json(tui.PROFILES_DIR, "work")

    projects = read_json(pool_config(tui))["projects"]
    assert "/other" in projects
    assert projects[folder]["hasTrustDialogAccepted"] is True


def test_rc_on_keeps_a_real_claude_json_the_profile_has(tui, tmp_path):
    """Claude Code may have written <profile>/.claude.json before tmp mode
    linked it: that file holds the login and must not be archived."""
    folder = str(tmp_path / "project")
    os.mkdir(folder)
    tui.add_profile("work")
    login(tui, "work")
    work = os.path.join(tui.PROFILES_DIR, "work")
    if os.path.lexists(os.path.join(work, ".claude.json")):
        os.remove(os.path.join(work, ".claude.json"))
    if os.path.exists(os.path.join(work, "claude.json")):
        os.remove(os.path.join(work, "claude.json"))
    write_json(os.path.join(work, ".claude.json"), {"oauthAccount": {"emailAddress": "a@b"}})

    assert rc(tui, "on", "work", "--dir", folder, "--trust") == 0
    tui.prepare_tmp("work")   # what the service does on start

    data = read_json(os.path.join(work, "claude.json"))
    assert data["oauthAccount"] == {"emailAddress": "a@b"}
    assert data["projects"][folder]["hasTrustDialogAccepted"] is True


# --- review of PR #9: folder names that would break the unit file --------------------------

@pytest.mark.parametrize("name", ["a\nExecStartPre=true", "a\rb", "ends\\"])
def test_rc_on_refuses_a_folder_that_breaks_the_unit_file(tui, tmp_path, capsys, name):
    folder = tmp_path / name
    folder.mkdir()
    tui.add_profile("work")
    trust(tui, "work", str(folder))

    assert rc(tui, "on", "work", "--dir", str(folder)) == 1

    assert "cannot be used" in capsys.readouterr().err
    assert rc_mode.marked_profiles(tui.UNIT_DIR) == []


# --- review of PR #9: claude survives its own updates --------------------------------------

def test_rc_on_records_the_claude_link_not_the_version_it_points_to(tui, tmp_path):
    version = tmp_path / "versions" / "2.1.0"
    version.parent.mkdir()
    version.write_text("")
    link = tmp_path / "bin" / "claude"
    link.parent.mkdir()
    link.symlink_to(version)
    tui.add_profile("work")
    trust(tui, "work", str(tmp_path))

    assert rc(tui, "on", "work", "--dir", str(tmp_path), which=lambda _: str(link)) == 0

    with open(rc_mode.dropin_path(tui.UNIT_DIR, "work"), encoding="utf-8") as handle:
        assert f'{rc_mode.CLAUDE_ENV}={link}"' in handle.read()


def test_rc_run_falls_back_to_path_when_the_recorded_claude_is_gone(tui, monkeypatch):
    tui.add_profile("work")
    monkeypatch.setenv(rc_mode.CLAUDE_ENV, "/nonexistent/versions/2.1.0")
    monkeypatch.setattr(tui.shutil, "which", lambda name: "/usr/local/bin/claude")
    seen = {}

    tui.rc_run("work", execve=lambda path, argv, env: seen.update(path=path))

    assert seen["path"] == "/usr/local/bin/claude"


# --- review of PR #9: rc off only says "off" when it is ------------------------------------

def test_rc_off_says_so_when_systemctl_fails(tui, capsys):
    tui.add_profile("work")
    mark(tui, "work")

    class Failing(FakeRun):
        def __call__(self, argv, **kwargs):
            result = super().__call__(argv, **kwargs)
            if "disable" in argv:
                result.returncode = 1
                result.stderr = "Failed to connect to bus"
            return result

    assert rc(tui, "off", "work", run=Failing(SYSTEMD)) == 1

    out = capsys.readouterr()
    assert "is off" not in out.out
    assert "Failed to connect to bus" in out.err
    assert rc_mode.marked_profiles(tui.UNIT_DIR) == ["work"], "still listed, so it can be retried"
