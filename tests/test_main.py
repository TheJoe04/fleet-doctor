import subprocess
import sys

import pytest

from fleet_doctor import __main__ as cli


@pytest.fixture
def launched(monkeypatch):
    apps = []
    monkeypatch.setattr(cli, "create_app", lambda monitor: monitor)
    monkeypatch.setattr(cli.uvicorn, "run", lambda monitor, **_: apps.append(monitor))
    return apps


def run_cli(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["fleet_doctor", *args])
    cli.main()


@pytest.mark.parametrize(("extra", "timeout"), [((), 10.0), (("--timeout", "3"), 3.0)])
def test_adb_mode_starts_the_server_before_probing(monkeypatch, launched, extra, timeout):
    calls = []
    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **_: calls.append(argv))
    run_cli(monkeypatch, "--mode", "adb", "--adb", sys.executable, "--device", "usb-1", *extra)
    assert [argv[1:] for argv in calls] == [["start-server"]]
    assert launched[0].settings.timeout == timeout


def test_simulation_never_touches_adb(monkeypatch, launched):
    monkeypatch.setattr(cli.subprocess, "run", lambda *_, **__: pytest.fail("ADB was launched"))
    run_cli(monkeypatch)
    assert launched[0].settings.timeout == 2.0


def test_adb_server_failure_stops_startup(monkeypatch, launched, capsys):
    def fail(argv, **_):
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(cli.subprocess, "run", fail)
    with pytest.raises(SystemExit):
        run_cli(monkeypatch, "--mode", "adb", "--adb", sys.executable, "--device", "usb-1")
    assert "Could not start the ADB server" in capsys.readouterr().err
    assert not launched
