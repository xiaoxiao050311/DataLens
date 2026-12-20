"""Real Uvicorn startup and restart in an isolated deployment."""
from contextlib import contextmanager
import fnmatch
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
import tomllib
import zipfile

import httpx


def _collect_static_rel_paths(repo_root: Path) -> list[str]:
    static_root = repo_root / "src" / "datalens" / "static"
    package_root = repo_root / "src" / "datalens"
    return sorted(
        path.relative_to(package_root).as_posix()
        for path in static_root.rglob("*")
        if path.is_file()
        and "__pycache__" not in path.parts
        and path.suffix != ".pyc"
    )


def _workbench_env(profile: Path, *, site_packages: Path | None = None) -> dict[str, str]:
    # Allow only OS startup variables: no data overrides, model credentials or
    # caller's Python search path may leak into this synthetic deployment.
    env = {
        key: os.environ[key]
        for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE", "PATH")
        if key in os.environ
    }
    for key, name in (
        ("HOME", "home"), ("USERPROFILE", "home"),
        ("LOCALAPPDATA", "localappdata"), ("APPDATA", "appdata"),
        ("XDG_DATA_HOME", "xdg"), ("TEMP", "tmp"),
        ("TMP", "tmp"), ("TMPDIR", "tmp"),
    ):
        directory = profile / name
        directory.mkdir(parents=True, exist_ok=True)
        env[key] = str(directory)
    env.update(PYTHON_DOTENV_DISABLED="1", PYTHONNOUSERSITE="1",
               PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
    if site_packages is not None:
        env["PYTHONPATH"] = str(site_packages)
    return env


@contextmanager
def running_workbench(project, log_path, *, profile, site_packages=None):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    env = _workbench_env(profile, site_packages=site_packages)
    command = [
        sys.executable, "-m", "uvicorn", "datalens.web:app",
    ]
    if site_packages is None:
        command.extend(["--app-dir", str(project / "src")])
    command.extend(["--host", "127.0.0.1", "--port", str(port)])
    with log_path.open("wb") as log:
        process = subprocess.Popen(
            command, cwd=project, env=env, stdout=log, stderr=subprocess.STDOUT
        )
        try:
            with httpx.Client(
                base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False
            ) as client:
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline and process.poll() is None:
                    try:
                        if client.get("/").status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.2)
                else:
                    raise AssertionError(
                        "Workbench did not start: "
                        + log_path.read_text(encoding="utf-8", errors="replace")
                    )
                yield client
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)


def test_fresh_deployment_and_restart(tmp_path):
    project = tmp_path / "DataLens 中文路径"
    repo_root = Path(__file__).resolve().parents[1]
    source = repo_root / "src" / "datalens"
    shutil.copytree(source, project / "src" / "datalens",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copy2(repo_root / "pyproject.toml", project / "pyproject.toml")
    profile = tmp_path / "user"
    assert not (project / "data").exists()

    with running_workbench(project, tmp_path / "startup.log", profile=profile) as client:
        static_urls = tuple(f"/{rel}" for rel in _collect_static_rel_paths(repo_root))
        assets = ("/", "/sources", "/evaluation", "/settings") + static_urls
        for page in assets:
            res = client.get(page)
            assert res.status_code == 200, page
            if page.endswith(".js"):
                assert "javascript" in res.headers.get("content-type", ""), (page, res.headers)
        assert client.get("/api/sources").json() == []
        assert client.get("/api/history").json() == []
        assert client.get("/api/evaluation/datasets").json()["items"] == []
        assert client.get("/api/model-catalog").status_code == 200

        response = client.post(
            "/api/sources/import",
            params={"filename": "指标.csv"},
            content=b"value\n1\n2\n",
            headers={"Content-Type": "application/octet-stream"},
        )
        assert response.status_code == 201, response.text
        source_id = response.json()["id"]

    assert (project / "data" / "query_history.db").is_file()
    with running_workbench(project, tmp_path / "restart.log", profile=profile) as client:
        response = client.get("/api/sources")
        assert response.status_code == 200
        assert [item["id"] for item in response.json()] == [source_id]
        exported = client.get(f"/api/sources/{source_id}/export/db")
        assert exported.status_code == 200
        assert exported.content.startswith(b"SQLite format 3\x00")
    assert not list(profile.rglob("query_history.db"))


def _matches_package_data_pattern(rel_posix_path: str, pattern: str) -> bool:
    return (
        rel_posix_path.count("/") == pattern.count("/")
        and fnmatch.fnmatchcase(rel_posix_path, pattern)
    )


def test_pyproject_package_data_covers_static_assets():
    repo_root = Path(__file__).resolve().parents[1]
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    patterns = pyproject["tool"]["setuptools"]["package-data"]["datalens"]

    static_root = repo_root / "src" / "datalens" / "static"
    package_root = repo_root / "src" / "datalens"
    actual_rel_paths = _collect_static_rel_paths(repo_root)
    assert actual_rel_paths
    for rel_path in actual_rel_paths:
        assert any(
            _matches_package_data_pattern(rel_path, pattern) for pattern in patterns
        ), f"pyproject.toml package-data 漏掉静态文件: {rel_path}"

    for html_name in ("index.html", "sources.html", "evaluation.html", "settings.html"):
        html_text = (static_root / html_name).read_text(encoding="utf-8")
        referenced = sorted(set(re.findall(r'["\'](/static/[^"\'?#]+)', html_text)))
        assert referenced, f"{html_name} 未引用任何静态资源"
        for asset_url in referenced:
            rel_path = asset_url.lstrip("/")
            assert (package_root / rel_path).is_file(), f"{html_name} 引用缺失文件: {asset_url}"
            assert any(
                _matches_package_data_pattern(rel_path, pattern) for pattern in patterns
            ), f"{html_name} 引用未被 package-data 覆盖: {asset_url}"


def test_wheel_artifact_serves_all_static_assets(tmp_path, monkeypatch):
    repo_root = Path(__file__).resolve().parents[1]
    wheel_src = tmp_path / "wheel_src"
    wheel_src.mkdir()
    shutil.copy2(repo_root / "pyproject.toml", wheel_src / "pyproject.toml")
    if (repo_root / "README.md").is_file():
        shutil.copy2(repo_root / "README.md", wheel_src / "README.md")
    shutil.copytree(
        repo_root / "src" / "datalens",
        wheel_src / "src" / "datalens",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )

    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()

    build_proc = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--no-deps", str(wheel_src), "-w", str(wheelhouse)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        timeout=180,
    )
    assert build_proc.returncode == 0, (
        f"Wheel 构建失败:\n{build_proc.stdout}\n{build_proc.stderr}"
    )

    wheels = list(wheelhouse.glob("datalens_agent-*.whl"))
    assert len(wheels) == 1, f"未生成预期 Wheel: {list(wheelhouse.iterdir())}"

    expected_rel_paths = _collect_static_rel_paths(repo_root)
    assert expected_rel_paths

    site_packages = tmp_path / "site_packages"
    site_packages.mkdir()
    with zipfile.ZipFile(wheels[0]) as zf:
        names = set(zf.namelist())
        assert {"datalens/cli.py", "datalens/web.py", "datalens/server.py",
                "datalens/evaluation/__main__.py"} <= names
        assert not any(name.startswith("sql_agent/") for name in names)
        from configparser import ConfigParser

        entry_points = [name for name in names if name.endswith(".dist-info/entry_points.txt")]
        assert len(entry_points) == 1
        config = ConfigParser(interpolation=None)
        config.read_string(zf.read(entry_points[0]).decode("utf-8"))
        assert dict(config["console_scripts"]) == {"datalens": "datalens.cli:main"}
        for rel_path in expected_rel_paths:
            member = f"datalens/{rel_path}"
            assert member in names, f"Wheel 缺失静态资源: {member}"
        zf.extractall(site_packages)

    wheel_run = tmp_path / "wheel_run"
    wheel_run.mkdir()
    profile = tmp_path / "user"
    parent_override = tmp_path / "parent-override"
    parent_override.mkdir()
    monkeypatch.setenv("DATALENS_DATA_DIR", str(parent_override))
    env = _workbench_env(profile, site_packages=site_packages)
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import pathlib, datalens; "
                f"target = pathlib.Path({str(site_packages)!r}).resolve(); "
                "actual = pathlib.Path(datalens.__file__).resolve(); "
                "assert actual.is_relative_to(target), actual"
            ),
        ],
        cwd=wheel_run,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    assert probe.returncode == 0

    static_urls = tuple(f"/{rel_path}" for rel_path in expected_rel_paths)
    with running_workbench(wheel_run, tmp_path / "wheel_startup.log",
                           profile=profile, site_packages=site_packages) as client:
        for asset_url in ("/", "/sources", "/evaluation", "/settings") + static_urls:
            res = client.get(asset_url)
            assert res.status_code == 200, f"Wheel 启动后请求失败: {asset_url}"
            if asset_url.endswith(".js"):
                assert "javascript" in res.headers.get("content-type", ""), (asset_url, res.headers)
    if sys.platform == "win32":
        user_data = profile / "localappdata" / "DataLens" / "data"
    elif sys.platform == "darwin":
        user_data = profile / "home" / "Library" / "Application Support" / "DataLens" / "data"
    else:
        user_data = profile / "xdg" / "DataLens" / "data"
    assert (user_data / "query_history.db").is_file()
    assert not list(parent_override.iterdir())
    assert not (site_packages.parent / "data").exists()  # Old package-relative root.
    assert not (site_packages / "data").exists()
    assert not (wheel_run / "data").exists()


def test_runtime_module_references_resolve():
    root = Path(__file__).resolve().parents[1] / "src" / "datalens" / "static"
    # Absolute static paths and relative ES module specifiers must resolve
    # even when no HTML entry references the module directly.
    absolute = re.compile(r"""['"](/static/[^'"?#\s]+\.(?:js|css|svg|png|ico|html))(?=[?#'"])""")
    relative = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(?\s*)['"](\.{1,2}/[^'"?#\s]+\.js)(?=[?#'"])""")
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix not in (".html", ".js", ".css"):
            continue
        text = path.read_text(encoding="utf-8")
        for ref in absolute.findall(text):
            assert (root / ref.removeprefix("/static/")).is_file(), (path, ref)
        for ref in relative.findall(text):
            assert (path.parent / ref).resolve().is_file(), (path, ref)
