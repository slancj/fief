import stat
import sys
from pathlib import Path
from unittest import mock

import pytest

from fief import service as svc_mod


def test_cli_parses_service():
    from fief.cli import build_parser

    p = build_parser()
    assert p.parse_args(["service", "install"]).service_cmd == "install"
    args = p.parse_args(["service", "install", "--system", "--no-ssh"])
    assert args.system is True and args.no_ssh is True
    assert p.parse_args(["service", "uninstall"]).service_cmd == "uninstall"
    assert p.parse_args(["service", "uninstall", "--purge"]).purge is True
    assert p.parse_args(["service", "status"]).service_cmd == "status"
    args = p.parse_args(["service", "logs", "-f", "-n", "20"])
    assert args.follow is True and args.lines == "20"
    for argv in (
        ["service", "install"],
        ["service", "uninstall"],
        ["service", "status"],
        ["service", "logs"],
    ):
        assert callable(p.parse_args(argv).func), argv


def test_paths_under_config_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert svc_mod.unit_path() == tmp_path / "systemd" / "user" / "fief.service"
    assert svc_mod.env_path() == tmp_path / "fief" / "fief.env"


def test_build_unit_exec_and_restart():
    unit = svc_mod.build_unit(
        ["/venv/bin/python", "-m", "fief", "up", "--no-ssh"],
        Path("/home/u/.config/fief/fief.env"),
    )
    assert "ExecStart=/venv/bin/python -m fief up --no-ssh" in unit
    assert "EnvironmentFile=/home/u/.config/fief/fief.env" in unit
    assert "Restart=always" in unit
    assert "WantedBy=default.target" in unit
    assert "WorkingDirectory=%h" in unit


def test_build_exec_args_mirror_up_flags():
    assert svc_mod.build_exec_args() == ["up"]
    assert svc_mod.build_exec_args(no_ssh=True) == ["up", "--no-ssh"]
    assert svc_mod.build_exec_args(system=True) == ["up", "--system"]
    assert svc_mod.build_exec_args(socket="/tmp/x.sock") == [
        "up",
        "--socket",
        "/tmp/x.sock",
    ]


def test_env_content_sorted_and_quoted():
    content = svc_mod.build_env_content(
        {"HUB_URL": "https://a-b.hf.space", "CHISEL_AUTH": "user:p@ss word"}
    )
    lines = content.splitlines()
    assert lines[0].startswith("# generated")
    assert lines[1].startswith("CHISEL_AUTH=")
    assert lines[2].startswith("HUB_URL=https://a-b.hf.space")
    assert '"user:p@ss word"' in lines[1]


def test_env_content_refuses_newlines():
    with pytest.raises(ValueError):
        svc_mod.build_env_content({"CHISEL_AUTH": "a\nb"})


def _completed(code=0, out="", err=""):
    return mock.Mock(returncode=code, stdout=out, stderr=err)


def test_install_writes_files_and_enables(tmp_path, monkeypatch):
    home = tmp_path / "cfg"
    monkeypatch.setattr(svc_mod, "is_linux", lambda: True)
    monkeypatch.setattr(svc_mod, "systemctl_bin", lambda: "/usr/bin/systemctl")
    monkeypatch.setattr(
        svc_mod,
        "snapshot_env",
        lambda: {
            "CHISEL_AUTH": "u:s",
            "FIEF_MESH_KEY": "tskey-auth-x",
            "HUB_URL": "https://x.hf.space",
        },
    )
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _completed(0, out="active\n" if "is-active" in cmd else "")

    monkeypatch.setattr(svc_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(svc_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    logs: list[str] = []
    rc = svc_mod.cmd_install(log=logs.append, home=home)
    assert rc == 0
    unit = home / "systemd" / "user" / "fief.service"
    env = home / "fief" / "fief.env"
    assert unit.exists() and env.exists()
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert "ExecStart=" in unit.read_text()
    assert "CHISEL_AUTH=" in env.read_text()
    flat = [" ".join(c) for c in calls]
    assert any("daemon-reload" in c for c in flat)
    assert any("enable --now" in c or "enable" in c for c in flat)


def test_install_requires_secrets_when_isolated(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(svc_mod, "is_linux", lambda: True)
    monkeypatch.setattr(svc_mod, "systemctl_bin", lambda: "/usr/bin/systemctl")
    monkeypatch.setattr(svc_mod, "snapshot_env", dict)
    assert svc_mod.cmd_install(home=tmp_path, log=lambda m: None) == 2
    assert not (tmp_path / "systemd" / "user" / "fief.service").exists()


def test_install_system_mode_needs_no_secrets(tmp_path, monkeypatch):
    monkeypatch.setattr(svc_mod, "is_linux", lambda: True)
    monkeypatch.setattr(svc_mod, "systemctl_bin", lambda: "/usr/bin/systemctl")
    monkeypatch.setattr(svc_mod, "snapshot_env", dict)
    monkeypatch.setattr(svc_mod.subprocess, "run", lambda *a, **k: _completed(0))
    monkeypatch.setattr(svc_mod.shutil, "which", lambda name: None)
    assert svc_mod.cmd_install(system=True, home=tmp_path, log=lambda m: None) == 0
    unit = tmp_path / "systemd" / "user" / "fief.service"
    assert "--system" in unit.read_text()


def test_install_refuses_nonlinux(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(svc_mod, "is_linux", lambda: False)
    assert svc_mod.cmd_install(home=tmp_path) == 2
    assert "Linux-only" in capsys.readouterr().out


def test_install_refuses_without_systemctl(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(svc_mod, "is_linux", lambda: True)
    monkeypatch.setattr(svc_mod, "systemctl_bin", lambda: None)
    assert svc_mod.cmd_install(home=tmp_path) == 2
    assert "systemctl not found" in capsys.readouterr().out


def test_status_missing_unit(tmp_path, capsys):
    assert svc_mod.cmd_status(home=tmp_path) == 1
    assert "not installed" in capsys.readouterr().out


def test_status_active_and_down(tmp_path, monkeypatch, capsys):
    unit = tmp_path / "systemd" / "user" / "fief.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("x")
    monkeypatch.setattr(svc_mod, "systemctl_bin", lambda: "/usr/bin/systemctl")
    monkeypatch.setattr(svc_mod, "is_linux", lambda: True)
    monkeypatch.setattr(
        svc_mod.subprocess,
        "run",
        lambda cmd, **k: _completed(
            0, out="active\n" if "is-active" in cmd else "enabled\n"
        ),
    )
    assert svc_mod.cmd_status(home=tmp_path) == 0
    assert "active: active" in capsys.readouterr().out
    monkeypatch.setattr(
        svc_mod.subprocess,
        "run",
        lambda cmd, **k: _completed(3, out="inactive\n"),
    )
    assert svc_mod.cmd_status(home=tmp_path) == 1


def test_uninstall_removes_unit_keeps_env(tmp_path, monkeypatch):
    unit = tmp_path / "systemd" / "user" / "fief.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("x")
    env = tmp_path / "fief" / "fief.env"
    env.parent.mkdir(parents=True)
    env.write_text("CHISEL_AUTH=u:s\n")
    monkeypatch.setattr(svc_mod.subprocess, "run", lambda *a, **k: _completed(0))
    assert svc_mod.cmd_uninstall(home=tmp_path, log=lambda m: None) == 0
    assert not unit.exists() and env.exists()
    unit.write_text("x")
    assert svc_mod.cmd_uninstall(purge=True, home=tmp_path, log=lambda m: None) == 0
    assert not unit.exists() and not env.exists()


def test_logs_builds_journalctl_cmd(monkeypatch):
    monkeypatch.setattr(svc_mod, "is_linux", lambda: True)
    monkeypatch.setattr(svc_mod.shutil, "which", lambda name: "/usr/bin/journalctl")
    seen: list[list[str]] = []
    monkeypatch.setattr(
        svc_mod.subprocess,
        "run",
        lambda cmd, **k: seen.append(list(cmd)) or _completed(0),
    )
    assert svc_mod.cmd_logs() == 0
    assert seen[0][:4] == ["/usr/bin/journalctl", "--user", "-u", "fief.service"]
    assert svc_mod.cmd_logs(follow=True, lines="20") == 0
    assert "-f" in seen[1] and "20" in seen[1]


def test_resolve_exec_uses_current_interpreter():
    assert svc_mod.resolve_exec() == [sys.executable, "-m", "fief"]
