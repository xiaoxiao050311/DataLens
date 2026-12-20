"""Ordinary platform-boundary regressions; no real models or business data."""
import sys

import pytest


PLATFORMS = ("linux", "darwin", "cygwin")


def forbidden(*args, **kwargs):
    raise AssertionError("a startup side effect ran before the platform check")


@pytest.mark.parametrize("platform_name", PLATFORMS)
def test_explicit_data_directory_cannot_bypass_platform_check(monkeypatch, tmp_path, platform_name):
    from datalens.data_paths import resolve_data_dir

    target = tmp_path / "must-not-be-created"
    monkeypatch.setenv("DATALENS_DATA_DIR", str(target))
    monkeypatch.setattr(sys, "platform", platform_name)
    with pytest.raises(RuntimeError, match="native Windows"):
        resolve_data_dir(prepare=True)
    assert not target.exists()


def test_cli_refuses_non_windows_before_validating_arguments(monkeypatch):
    from datalens.cli import main

    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(RuntimeError, match="native Windows"):
        main(["--help"])


def test_evaluation_cli_refuses_non_windows_before_resolving_output(monkeypatch, tmp_path):
    from datalens.evaluation.__main__ import main, resolve_report_directory

    explicit = tmp_path / "uncreated-reports"
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(RuntimeError, match="native Windows"):
        main(["--help"])
    with pytest.raises(RuntimeError, match="native Windows"):
        resolve_report_directory(explicit, prepare=True)
    assert not explicit.exists()


def test_web_factory_rejects_non_windows_with_explicit_paths(monkeypatch, tmp_path):
    monkeypatch.setenv("DATALENS_DATA_DIR", str(tmp_path / "module-default"))
    from datalens import web

    monkeypatch.setattr(web, "HistoryStore", forbidden)
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(RuntimeError, match="native Windows"):
        web.create_app(history_path=tmp_path / "unused/history.db", settings_path=tmp_path / "unused/settings.json")
    assert not (tmp_path / "unused").exists()


def test_stdio_refuses_non_windows_before_running_server(monkeypatch):
    from datalens import server

    monkeypatch.setattr(server.mcp, "run", forbidden)
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(RuntimeError, match="native Windows"):
        server.main()


@pytest.mark.parametrize(("configured", "wanted"), [(None, 8010), ("18571", 18571)])
def test_windows_launcher_routes_to_loopback_with_validated_port(monkeypatch, configured, wanted):
    import uvicorn
    from datalens.windows_launcher import main

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: calls.append((app, options)))
    if configured is None:
        monkeypatch.delenv("DATALENS_WEB_PORT", raising=False)
    else:
        monkeypatch.setenv("DATALENS_WEB_PORT", configured)
    assert main() == 0
    assert calls == [("datalens.web:app", {"host": "127.0.0.1", "port": wanted})]


@pytest.mark.parametrize("invalid", ["0", "65536", "abc", "1 2", "８０１０"])
def test_windows_launcher_rejects_bad_port_before_uvicorn(monkeypatch, invalid, capsys):
    import uvicorn
    from datalens.windows_launcher import main

    monkeypatch.setenv("DATALENS_WEB_PORT", invalid)
    monkeypatch.setattr(uvicorn, "run", forbidden)
    assert main() != 0
    assert "DATALENS_WEB_PORT" in capsys.readouterr().err
