"""Real Uvicorn startup and restart in an isolated deployment."""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time

import httpx


@contextmanager
def running_workbench(project, log_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    env = dict(os.environ)
    for key in list(env):
        if key.upper().startswith(("ANTHROPIC_", "OPENAI_", "LLM_")):
            env.pop(key)
    env.pop("PYTHONPATH", None)
    env["PYTHONUTF8"] = "1"
    command = [
        sys.executable, "-m", "uvicorn", "sql_agent.web:app",
        "--app-dir", str(project / "src"), "--host", "127.0.0.1",
        "--port", str(port),
    ]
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
    project = tmp_path / "SQL Analyst 中文路径"
    source = Path(__file__).resolve().parents[1] / "src" / "sql_agent"
    shutil.copytree(source, project / "src" / "sql_agent",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    assert not (project / "data").exists()

    with running_workbench(project, tmp_path / "startup.log") as client:
        for page in ("/", "/sources", "/evaluation", "/settings", "/static/app.js"):
            assert client.get(page).status_code == 200, page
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
    with running_workbench(project, tmp_path / "restart.log") as client:
        response = client.get("/api/sources")
        assert response.status_code == 200
        assert [item["id"] for item in response.json()] == [source_id]
        exported = client.get(f"/api/sources/{source_id}/export/db")
        assert exported.status_code == 200
        assert exported.content.startswith(b"SQLite format 3\x00")
