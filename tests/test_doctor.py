"""`fief doctor` health states (mocked daemon, socket, and probes)."""

from fief import doctor
from fief.config import MeshConfig


def _cfg(run_dir, **overrides):
    base = {
        "authkey": "",
        "hostname": "fief-test",
        "proxy": "",
        "serve_ports": (),
        "advertise_exit": False,
        "routes": (),
        "accept_dns": False,
        "ssh": False,
        "extra_args": (),
        "version": "9.9.9-test",
        "proxy_port": "1055",
        "run_dir": run_dir,
        "system": False,
        "socket": None,
        "hostname_set": False,
        "accept_dns_set": False,
    }
    base.update(overrides)
    return MeshConfig(**base)


def _running_status():
    return {
        "BackendState": "Running",
        "TailscaleIPs": ["100.64.0.1"],
        "Self": {"HostName": "fief-test", "TailscaleIPs": ["100.64.0.1"]},
        "Peer": {
            "a": {
                "HostName": "fief-box-1",
                "TailscaleIPs": ["100.64.0.2"],
                "Online": True,
            },
            "b": {
                "HostName": "fief-old",
                "TailscaleIPs": ["100.64.0.3"],
                "Online": False,
                "LastSeen": "2026-01-01T00:00:00Z",
            },
        },
    }


def _wire(monkeypatch, tmp_path, *, listeners, status):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(doctor, "mesh_config_from_env", lambda: cfg)
    monkeypatch.setattr(
        doctor, "check_listener", lambda port, *a, **k: listeners.get(str(port), False)
    )
    monkeypatch.setattr(doctor, "_status_json", lambda cli, sock: status)
    monkeypatch.setattr(doctor, "ensure_mesh", lambda version: (tmp_path / "cli", None))
    # No system daemon on test machines: point the check at nothing.
    monkeypatch.setattr(doctor, "DEFAULT_SYSTEM_SOCKET", str(tmp_path / "nosock"))
    return cfg


def test_doctor_healthy(monkeypatch, tmp_path, capsys):
    (tmp_path / "meshd.sock").write_text("")
    _wire(
        monkeypatch,
        tmp_path,
        listeners={"1081": True, "1055": True},
        status=_running_status(),
    )
    assert doctor.run_doctor() == 0
    out = capsys.readouterr().out
    assert "1081: up" in out
    assert "fief-test 100.64.0.1: Running" in out
    assert "peer fief-box-1 100.64.0.2: online" in out
    assert "peer fief-old 100.64.0.3: offline, last seen 2026-01-01" in out


def test_doctor_daemon_down(monkeypatch, tmp_path, capsys):
    _wire(monkeypatch, tmp_path, listeners={"1081": True, "1055": False}, status={})
    assert doctor.run_doctor() == 1
    out = capsys.readouterr().out
    assert "fief up --no-ssh" in out


def test_doctor_egress_down_but_daemon_running(monkeypatch, tmp_path, capsys):
    (tmp_path / "meshd.sock").write_text("")
    _wire(
        monkeypatch,
        tmp_path,
        listeners={"1081": False, "1055": True},
        status=_running_status(),
    )
    assert doctor.run_doctor() == 1
    out = capsys.readouterr().out
    assert "1081: DOWN" in out
    assert "Running" in out


def test_doctor_needs_login(monkeypatch, tmp_path, capsys):
    (tmp_path / "meshd.sock").write_text("")
    _wire(
        monkeypatch,
        tmp_path,
        listeners={"1081": True, "1055": True},
        status={"BackendState": "NeedsLogin"},
    )
    assert doctor.run_doctor() == 1
    out = capsys.readouterr().out
    assert "NeedsLogin" in out


def test_doctor_notes_idle_system_daemon(monkeypatch, tmp_path, capsys):
    (tmp_path / "meshd.sock").write_text("")
    _wire(
        monkeypatch,
        tmp_path,
        listeners={"1081": True, "1055": True},
        status=_running_status(),
    )
    (tmp_path / "sys.sock").write_text("")
    monkeypatch.setattr(doctor, "DEFAULT_SYSTEM_SOCKET", str(tmp_path / "sys.sock"))
    assert doctor.run_doctor() == 0
    assert "fief mesh ssh" in capsys.readouterr().out
