"""`sursumai service`: the thing that keeps it running.

Nothing did. A reboot stopped SursumAI, a crash stopped it, and `sursumai
update` stops the three processes and ends by telling you to start them again
— so the API was down from the update until somebody noticed.

These tests read the generated launchd plist and systemd unit without
installing anything: whether a unit file is correct is decidable from its
text, and this suite runs on a machine that has neither manager.
"""

import importlib.util
import plistlib
import shlex
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def cli(monkeypatch):
    """The CLI script, imported as a module."""
    spec = importlib.util.spec_from_loader(
        "sursumai_cli",
        importlib.machinery.SourceFileLoader(
            "sursumai_cli", str(ROOT / "sursumai" / "bin" / "sursumai")),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---- the three units ----

def test_one_unit_per_process(cli):
    """A supervisor supervises one process. A single unit that starts three
    and exits survives a reboot but never notices a crash, which is half the
    reason to run a service at all."""
    assert set(cli._service_commands()) == {"web", "central", "agent"}


def test_the_service_starts_things_the_same_way_the_cli_does(cli):
    """A service file that drifts from how the CLI starts things works right
    up until it is the only thing starting them."""
    commands = cli._service_commands()
    assert commands["central"][1:3] == ["-m", "uvicorn"]
    assert "central.app:app" in commands["central"]
    assert "web/server.py" in commands["web"]
    for command in commands.values():
        # compared by path parts: on Windows str(Path) uses backslashes, and
        # the suite imports this CLI there even though it refuses to run there
        assert Path(command[0]).parts[-3:] == (".venv", "bin", "python"),             "must not use the system python"


# ---- launchd ----

def _plist_of(cli, name="central", env=None):
    command = cli._service_commands()[name]
    return plistlib.loads(cli._plist(name, command, env or {}).encode())


def test_the_plist_is_valid_and_restarts_on_crash(cli):
    data = _plist_of(cli)
    assert data["Label"] == "com.sursumai.central"
    assert data["RunAtLoad"] is True, "would not come back after a reboot"
    assert data["KeepAlive"] is True, "would not come back after a crash"
    assert data["WorkingDirectory"] == str(ROOT)


def test_the_plist_carries_the_configuration(cli):
    """The actual pain this fixes: SURSUMAI_BIND as an `export` in one shell
    is how an exposed install silently goes back to loopback after a reboot,
    and the API stops answering on the address people were given."""
    data = _plist_of(cli, env={"SURSUMAI_BIND": "0.0.0.0", "SURSUMAI_LOG": "debug"})
    assert data["EnvironmentVariables"]["SURSUMAI_BIND"] == "0.0.0.0"
    assert data["EnvironmentVariables"]["SURSUMAI_LOG"] == "debug"


def test_the_plist_escapes_xml(cli):
    """A path or value with an ampersand in it would produce a plist launchd
    refuses to parse, and the failure would arrive at the next reboot."""
    data = _plist_of(cli, env={"SURSUMAI_CORS_ORIGINS": "https://a.com,https://b.com?x=1&y=2"})
    assert data["EnvironmentVariables"]["SURSUMAI_CORS_ORIGINS"].endswith("x=1&y=2")


# ---- systemd ----

def test_the_unit_restarts_always(cli):
    unit = cli._unit("central", cli._service_commands()["central"], {})
    assert "Restart=always" in unit
    assert "WantedBy=default.target" in unit, "would not start at boot"
    assert f"WorkingDirectory={ROOT}" in unit


def test_the_unit_quotes_the_command(cli):
    """An install path with a space in it would otherwise be split into
    separate arguments by systemd."""
    # a POSIX path, because that is what a systemd unit holds; built from
    # ROOT it would carry backslashes on Windows, which shlex reads as escapes
    command = ["/home/someone/a dir/.venv/bin/python", "-m", "uvicorn"]
    unit = cli._unit("central", command, {})
    line = next(ln for ln in unit.splitlines() if ln.startswith("ExecStart="))
    assert shlex.split(line[len("ExecStart="):])[0] == "/home/someone/a dir/.venv/bin/python"


def test_the_unit_carries_the_configuration(cli):
    unit = cli._unit("web", cli._service_commands()["web"],
                     {"SURSUMAI_BIND": "0.0.0.0"})
    assert "Environment=SURSUMAI_BIND=0.0.0.0" in unit


def test_the_central_is_ordered_after_the_agent_but_does_not_require_it(cli):
    """Ordering only: all three retry, and a hard requirement would mean one
    failing unit keeps the others down."""
    unit = cli._unit("central", cli._service_commands()["central"], {})
    assert "After=sursumai-agent.service" in unit
    assert "Requires=" not in unit


# ---- what must never reach a unit file ----

def test_no_secret_is_written_into_a_unit(cli, monkeypatch):
    """AGENT_KEY lives in ~/.sursumai/agent.key at 0600 and is read from
    there. Baking it into a unit file would be a second copy of a secret, in
    a file whose whole purpose is to be read by a service manager."""
    monkeypatch.setenv("AGENT_KEY", "super-secret-value")
    monkeypatch.setenv("SURSUMAI_API_TOKEN", "another-secret")
    monkeypatch.setenv("SURSUMAI_SIGNING_KEY", "third-secret")
    monkeypatch.setenv("SURSUMAI_BIND", "0.0.0.0")
    env = cli._service_env()
    blob = cli._unit("central", ["python"], env) + cli._plist("central", ["python"], env)
    for secret in ("super-secret-value", "another-secret", "third-secret"):
        assert secret not in blob, "a secret was written into a service file"
    assert env["SURSUMAI_BIND"] == "0.0.0.0", "the configuration still has to be carried"


def test_only_sursumai_configuration_is_carried(cli, monkeypatch):
    """A unit that inherited the whole environment of whatever shell ran the
    install would behave differently from the same install done elsewhere."""
    monkeypatch.setenv("UNRELATED_THING", "value")
    monkeypatch.setenv("SURSUMAI_LOG", "debug")
    env = cli._service_env()
    assert "UNRELATED_THING" not in env
    assert env["SURSUMAI_LOG"] == "debug"


def test_windows_is_refused_with_a_sentence(cli, monkeypatch):
    """The three services are Linux processes; on Windows this has to be run
    from WSL, and saying so beats a traceback about launchctl."""
    monkeypatch.setattr(cli.sys, "platform", "win32")
    with pytest.raises(cli.CliError, match="WSL"):
        cli._service_install()


# ---- the other commands, once a service owns the processes ----
#
# Found on a real Mac right after `sursumai service install`: launchd's
# KeepAlive brings back whatever is killed, so `stop` (a pkill) stopped
# nothing, `restart` started copies next to the ones launchd revived, and
# `update` had launchd revive the OLD code while the installer was still
# copying the new one. These fakes record what would be sent to launchctl or
# systemctl; whether launchd itself behaves was checked on that Mac.

import subprocess  # noqa: E402


@pytest.fixture
def host(cli, monkeypatch, tmp_path):
    """A machine with no real processes: every outside effect is recorded."""
    calls = []
    # launchd, as seen on the Mac: a booted-out job takes a while to go
    # ("teardown" ticks of the clock). Its process is gone and its port free,
    # but until launchd is done it still answers `launchctl print` and
    # refuses a bootstrap — which is how central and agent stayed down.
    state = {"version": "1.0.30", "kickstart_rc": 0, "teardown": 0, "never_loads": set(),
             "loaded": {f"com.sursumai.{n}" for n in cli.PORT_INFO}, "dying": {}}

    def fake_run(cmd, check=False):
        calls.append(list(cmd))
        # a label (gui/501/com.sursumai.web) or a plist path, on any OS
        label = Path(cmd[-1]).name.removesuffix(".plist") if cmd[0] == "launchctl" else ""
        rc, err = 0, ""
        if cmd[:2] == ["launchctl", "bootout"]:
            if label in state["loaded"]:
                state["loaded"].discard(label)
                if state["teardown"]:
                    state["dying"][label] = state["teardown"]
        elif cmd[:2] == ["launchctl", "bootstrap"]:
            if label in state["dying"] or label in state["loaded"] or label in state["never_loads"]:
                rc, err = 5, "Bootstrap failed: 5: Input/output error"
            else:
                state["loaded"].add(label)
        elif cmd[:2] == ["launchctl", "print"]:
            rc = 0 if label in state["loaded"] or label in state["dying"] else 113
        elif cmd[:2] == ["launchctl", "kickstart"]:
            rc = state["kickstart_rc"]
        return subprocess.CompletedProcess(cmd, rc, "", err)

    def tick(seconds):
        for label in list(state["dying"]):
            state["dying"][label] -= 1
            if state["dying"][label] <= 0:
                del state["dying"][label]

    def down():
        return [n for n in cli.PORT_INFO if f"com.sursumai.{n}" not in state["loaded"]]

    def no_popen(*a, **kw):
        raise AssertionError("started its own copy of a process the service owns")

    monkeypatch.setattr(cli, "_run", fake_run)
    monkeypatch.setattr(cli, "_kill_processes", lambda: calls.append(["pkill"]))
    monkeypatch.setattr(cli.subprocess, "Popen", no_popen)
    monkeypatch.setattr(cli.time, "sleep", tick)
    monkeypatch.setattr(cli, "_down", down)
    monkeypatch.setattr(cli, "_local_version", lambda: state["version"])
    monkeypatch.setattr(cli, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(cli, "RUNNING_VERSION", tmp_path / "logs" / "running-version")
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "running-version").write_text("1.0.30")
    venv = tmp_path / "python"
    venv.write_text("")
    monkeypatch.setattr(cli, "_venv_python", lambda: venv)
    monkeypatch.setattr(cli.os, "getuid", lambda: 501, raising=False)
    monkeypatch.setattr(cli, "_launchd_dir", lambda: tmp_path / "LaunchAgents")
    monkeypatch.setattr(cli, "_systemd_dir", lambda: tmp_path / "systemd")

    def as_mac(installed=True):
        monkeypatch.setattr(cli.sys, "platform", "darwin")
        if installed:
            (tmp_path / "LaunchAgents").mkdir(exist_ok=True)
            for name in cli.PORT_INFO:
                (tmp_path / "LaunchAgents" / f"com.sursumai.{name}.plist").write_text("x")

    def as_linux(installed=True):
        monkeypatch.setattr(cli.sys, "platform", "linux")
        if installed:
            (tmp_path / "systemd").mkdir(exist_ok=True)
            for name in cli.PORT_INFO:
                (tmp_path / "systemd" / f"sursumai-{name}.service").write_text("x")

    host = type("Host", (), {})()
    host.calls, host.state, host.as_mac, host.as_linux = calls, state, as_mac, as_linux
    return host


def _sent(host, *prefix):
    return [c for c in host.calls if c[:len(prefix)] == list(prefix)]


def test_stop_under_launchd_unloads_instead_of_killing(cli, host):
    host.as_mac()
    cli.cmd_stop(None)
    assert ["pkill"] not in host.calls, "launchd would bring a killed process straight back"
    assert len(_sent(host, "launchctl", "bootout")) == 3


def test_stop_without_a_service_is_unchanged(cli, host):
    host.as_mac(installed=False)
    cli.cmd_stop(None)
    assert ["pkill"] in host.calls
    assert not _sent(host, "launchctl")


def test_restart_under_launchd_restarts_through_it(cli, host):
    host.as_mac()
    cli._start_processes(restart=True)
    kicks = _sent(host, "launchctl", "kickstart")
    assert len(kicks) == 3 and all("-k" in k for k in kicks)
    assert ["pkill"] not in host.calls


def test_restart_of_a_stopped_launchd_job_loads_it(cli, host):
    """After `sursumai stop` the job is unloaded; kickstart fails on it."""
    host.as_mac()
    host.state["kickstart_rc"] = 113
    cli._start_processes(restart=True)
    assert len(_sent(host, "launchctl", "bootstrap")) == 3


def test_stop_returns_only_once_the_jobs_are_gone(cli, host):
    """bootout returns while launchd is still tearing the job down; "stopped"
    has to mean the ports are free, or the next command starts into it."""
    host.as_mac()
    host.state["teardown"] = 6
    cli.cmd_stop(None)
    assert not host.state["dying"], "stop returned with the processes still going"
    assert cli._down() == list(cli.PORT_INFO)


def test_starting_right_after_a_stop_brings_all_three_back(cli, host):
    """The Mac: `sursumai stop; …; sursumai` left the central and the agent
    down. launchd refused to load them while the old ones were going away,
    and the refusal was ignored. Here the stop is the one an older CLI did
    (no waiting): the start alone has to cope."""
    host.as_mac()
    host.state["teardown"] = 6
    for name in cli.PORT_INFO:
        cli._run(["launchctl", "bootout", f"gui/501/com.sursumai.{name}"])
    cli._start_processes()
    assert host.state["loaded"] == {f"com.sursumai.{n}" for n in cli.PORT_INFO}


def test_restart_right_after_a_stop_brings_all_three_back(cli, host):
    """The same, through the path the Mac took: the code on disk was newer
    than the running one, so `sursumai` restarted instead of starting."""
    host.as_mac()
    host.state["teardown"] = 6
    host.state["kickstart_rc"] = 113          # booted-out jobs cannot be kickstarted
    for name in cli.PORT_INFO:
        cli._run(["launchctl", "bootout", f"gui/501/com.sursumai.{name}"])
    cli._start_processes(restart=True)
    assert host.state["loaded"] == {f"com.sursumai.{n}" for n in cli.PORT_INFO}


def test_a_job_launchd_never_takes_is_reported(cli, host, capsys):
    """Not 90 seconds of waiting for a port nobody is going to open, then
    "didn't come up": launchd's own reason."""
    host.as_mac()
    for name in cli.PORT_INFO:
        cli._run(["launchctl", "bootout", f"gui/501/com.sursumai.{name}"])
    host.state["never_loads"] = {"com.sursumai.central"}
    cli._service_ctl("start")
    out = capsys.readouterr()
    assert "com.sursumai.central" in out.out + out.err
    assert "Input/output error" in out.out + out.err


def test_reinstalling_over_a_running_service_waits_for_the_old_jobs(cli, host):
    """`service install` boots the old job out and loads the new one. While
    the old one is going, launchd still answers for it — loading then would
    look done and leave nothing loaded once the teardown finishes."""
    host.as_mac()
    host.state["teardown"] = 6
    cli._service_install()
    assert not host.state["dying"]
    assert host.state["loaded"] == {f"com.sursumai.{n}" for n in cli.PORT_INFO}


def test_restart_under_systemd(cli, host):
    host.as_linux()
    cli._start_processes(restart=True)
    assert _sent(host, "systemctl", "--user", "restart") == [[
        "systemctl", "--user", "restart",
        "sursumai-web.service", "sursumai-central.service", "sursumai-agent.service"]]


def test_start_under_a_service_never_spawns_copies(cli, host):
    """`sursumai` with nothing stale asks the manager to start; Popen in the
    fixture fails the test if a copy is started next to the service."""
    host.as_mac()
    cli._start_processes()
    assert len(_sent(host, "launchctl", "bootstrap")) == 3
    assert not _sent(host, "launchctl", "kickstart")


def test_a_code_update_under_the_service_restarts_it(cli, host):
    """New code on disk, old processes up: restarted through the manager, so
    the new version is what serves."""
    host.as_mac()
    host.state["version"] = "1.0.31"          # RUNNING_VERSION still says 1.0.30
    cli._start_processes()
    assert len(_sent(host, "launchctl", "kickstart")) == 3


def _update(cli, host, monkeypatch, installed_version, rc=0):
    seen = {}

    def installer(cmd, env=None, **kw):
        seen["env"] = env
        seen["calls_before"] = list(host.calls)
        host.state["version"] = installed_version
        return subprocess.CompletedProcess(cmd, rc)

    monkeypatch.setattr(cli.subprocess, "run", installer)
    cli.cmd_update(type("A", (), {"version": "v1.0.31", "yes": True})())
    return seen


def test_update_under_a_service_never_takes_it_down_first(cli, host, monkeypatch):
    host.as_mac()
    seen = _update(cli, host, monkeypatch, "1.0.31")
    assert seen["calls_before"] == [], "something was stopped before installing"
    assert seen["env"]["SURSUMAI_NO_START"] == "1", "the installer would start a second copy"
    assert len(_sent(host, "launchctl", "kickstart")) == 3, "the new code was never loaded"


def test_update_without_a_service_is_unchanged(cli, host, monkeypatch):
    host.as_mac(installed=False)
    seen = _update(cli, host, monkeypatch, "1.0.31")
    assert ["pkill"] in seen["calls_before"]
    assert "SURSUMAI_NO_START" not in seen["env"]


def test_update_believes_the_installed_version_not_the_exit_status(cli, host,
                                                                   monkeypatch, capsys):
    """The Mac case: installed fine, installer exited 1, and this said the
    update had failed and the old version was still there."""
    host.as_mac(installed=False)
    _update(cli, host, monkeypatch, "1.0.31", rc=1)
    out = capsys.readouterr().out
    assert "updated to 1.0.31" in out
    assert "exit 1" in out


def test_update_that_did_not_install_says_so(cli, host, monkeypatch):
    host.as_mac()
    with pytest.raises(cli.CliError, match="still on 1.0.30"):
        _update(cli, host, monkeypatch, "1.0.30", rc=1)
    assert not _sent(host, "launchctl", "kickstart"), "restarted for an install that failed"


def test_installing_the_service_frees_the_ports_first(cli, host, monkeypatch):
    """Processes started by `sursumai` hold the ports; the service's own copies
    would fail to bind and be restarted in a loop."""
    host.as_mac(installed=False)
    monkeypatch.setattr(cli, "_service_env", lambda: {})
    monkeypatch.setattr(cli, "_service_commands", lambda: {n: ["python"] for n in cli.PORT_INFO})
    cli._service_install()
    first_bootstrap = next(i for i, c in enumerate(host.calls) if c[:2] == ["launchctl", "bootstrap"])
    assert ["pkill"] in host.calls[:first_bootstrap]


def test_uninstalling_the_app_removes_the_service(cli, host, monkeypatch, tmp_path):
    """Left behind, the plists point at a deleted install and launchd retries
    them at every login."""
    host.as_mac()
    monkeypatch.setattr(cli, "_stop_models", lambda: None)
    monkeypatch.setattr(cli, "_uninstall_paths", lambda: [])
    cli.cmd_uninstall(type("A", (), {"yes": True})())
    assert not list((tmp_path / "LaunchAgents").glob("com.sursumai.*.plist"))
