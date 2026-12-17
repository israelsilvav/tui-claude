"""Remote Control services as seen from main.py, against a sandbox.

systemctl, loginctl, journalctl and notify-send are never run for real: every
call goes through a fake `run`.
"""

import importlib
import json
import os
import signal
import subprocess

import pytest

from tui_claude import rc_mode, sharing, tmp_mode

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Remote Control services are Linux only")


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


def test_rc_run_prepares_pins_and_execs_claude(tui, monkeypatch):
    tui.add_profile("work")
    monkeypatch.setenv(rc_mode.CLAUDE_ENV, "/opt/claude")
    seen = {}

    def fake_execve(path, argv, env):
        seen.update(path=path, argv=argv, env=env)

    assert tui.rc_run("work", execve=fake_execve) == 0

    assert seen["path"] == "/opt/claude"
    assert seen["argv"] == ["/opt/claude", "remote-control", "--name", "work"]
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
