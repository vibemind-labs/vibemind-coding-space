"""From packages to a running app on the OpenFang path: start check, packages, repair.

No model is called: a stand-in daemon on a free local port answers like OpenFang.
The start check runs real ``node`` processes (no npm, nothing installed).
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from mcp_plugins.servers.grpc_host import app_check
from mcp_plugins.servers.grpc_host.epic_task_generator import Task
from mcp_plugins.servers.grpc_host.task_executor import TaskExecutor
from src.tools.claude_code_tool import ClaudeCodeTool
from tests.tools.test_openfang_backend import _Daemon, daemon  # noqa: F401 - fixture

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

SERVER = """
const http = require('http');
const port = Number(process.env.PORT);
http.createServer((req, res) => {
  if (req.url === '/health') { res.writeHead(200, {'Content-Type': 'application/json'}); res.end('{"status":"ok"}'); return; }
  res.writeHead(404); res.end('nope');
}).listen(port, '127.0.0.1');
"""


def test_checks_come_from_the_success_criteria() -> None:
    assert app_check.parse_checks(None) == [("GET", "/health", 200)]
    assert app_check.parse_checks("Starts.\nGET /health -> 200\nPOST /items -> 201") == [
        ("GET", "/health", 200), ("POST", "/items", 201)]


@needs_node
def test_run_check_passes_when_the_app_answers(tmp_path: Path) -> None:
    (tmp_path / "server.js").write_text(SERVER, encoding="utf-8")
    outcome = app_check.run_check("node server.js", tmp_path, [("GET", "/health", 200)], start_timeout_s=15)
    assert outcome.ok, outcome.report
    assert outcome.details == [outcome.details[0]] and "-> 200" in outcome.details[0]


@needs_node
def test_run_check_names_the_wrong_status_and_the_crash(tmp_path: Path) -> None:
    (tmp_path / "server.js").write_text(SERVER, encoding="utf-8")
    wrong = app_check.run_check("node server.js", tmp_path, [("GET", "/health", 200), ("GET", "/items", 200)],
                                start_timeout_s=15)
    assert not wrong.ok and "GET /items -> 404 (expected 200) FAILED" in wrong.report

    (tmp_path / "crash.js").write_text("throw new Error('kaputt beim Start');", encoding="utf-8")
    crash = app_check.run_check("node crash.js", tmp_path, [("GET", "/health", 200)], start_timeout_s=15)
    assert not crash.ok
    assert "ended with exit code" in crash.report and "kaputt beim Start" in crash.report


@needs_node
def test_run_check_stops_the_app(tmp_path: Path) -> None:
    (tmp_path / "server.js").write_text(SERVER, encoding="utf-8")
    outcome = app_check.run_check("node server.js", tmp_path, [("GET", "/health", 200)], start_timeout_s=15)
    port = int(outcome.report.split("PORT=")[1].split(")")[0])
    status, _ = app_check._call(port, "GET", "/health", timeout=1.0)
    assert status is None  # nothing answers any more


def test_install_without_packages_runs_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*a: Any, **k: Any) -> None:
        raise AssertionError("npm was started")

    monkeypatch.setattr(app_check.subprocess, "run", forbidden)
    (tmp_path / "package.json").write_text('{"name": "x", "scripts": {"start": "node src/server.js"}}', encoding="utf-8")
    assert app_check.install_deps(tmp_path, env={}).ok
    assert app_check.install_deps(tmp_path / "missing", env={}).ok


def test_install_with_packages_needs_permission_and_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*a: Any, **k: Any) -> None:
        raise AssertionError("npm was started")

    monkeypatch.setattr(app_check.subprocess, "run", forbidden)
    (tmp_path / "package.json").write_text('{"dependencies": {"express": "4.19.2"}}', encoding="utf-8")
    off = app_check.install_deps(tmp_path, env={})
    assert not off.ok and "ENGINE_NPM_INSTALL=1" in off.report and "express" in off.report

    monkeypatch.setattr(app_check, "free_commit_gb", lambda: 3.0)
    low = app_check.install_deps(tmp_path, env={"ENGINE_NPM_INSTALL": "1", "ENGINE_MIN_FREE_COMMIT_GB": "8"})
    assert not low.ok and "3.0 GB free" in low.report


def test_install_command_is_official_registry_without_scripts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}

    class Done:
        returncode, stdout, stderr = 0, b"added 1 package", b""

    def fake_run(command: str, **kwargs: Any) -> Done:
        seen["command"] = command
        return Done()

    monkeypatch.setattr(app_check.subprocess, "run", fake_run)
    monkeypatch.setattr(app_check, "free_commit_gb", lambda: 20.0)
    (tmp_path / "package.json").write_text('{"dependencies": {"express": "4.19.2"}}', encoding="utf-8")
    assert app_check.install_deps(tmp_path, env={"ENGINE_NPM_INSTALL": "1"}).ok
    assert "--ignore-scripts" in seen["command"] and "--registry=https://registry.npmjs.org/" in seen["command"]


async def test_root_files_like_package_json_are_written(daemon: _Daemon, tmp_path: Path) -> None:  # noqa: F811
    daemon.reply = {"response": "```filepath: package.json\n{\"name\": \"x\"}\n```\n"
                                "```filepath: src/server.js\nmodule.exports = 1;\n```\n"
                                "```filepath: not a file name\nx\n```\n"}
    result = await ClaudeCodeTool(working_dir=str(tmp_path), load_context=False).execute(prompt="x")
    assert sorted(f.path for f in result.files) == ["package.json", "src/server.js"]
    assert (tmp_path / "package.json").is_file()


def _executor(tmp_path: Path) -> TaskExecutor:
    out = tmp_path / "out"
    out.mkdir(parents=True, exist_ok=True)
    tool = ClaudeCodeTool(working_dir=str(out), load_context=False)
    return TaskExecutor(project_path=str(tmp_path), output_dir=str(out), claude_tool=tool)


CHECK = "node -e \"process.exit(require('fs').existsSync('ok.txt') ? 0 : 1)\""


@needs_node
async def test_failed_check_goes_back_to_the_model_and_runs_again(daemon: _Daemon, tmp_path: Path) -> None:  # noqa: F811
    daemon.reply = {"response": "```filepath: ok.txt\nda\n```\n"}
    task = Task(id="EPIC-001-VERIFY-unit", epic_id="EPIC-001", type="verify_unit", title="Pruefen",
                description="Die Datei ok.txt muss existieren.", command=CHECK, max_retries=2)

    result = await _executor(tmp_path).execute_task(task)

    assert result.success, result.error
    assert len(daemon.posts) == 1
    sent = daemon.posts[0]["body"]["message"]
    assert "# Repair: Pruefen" in sent and "Die Datei ok.txt muss existieren." in sent
    assert task.retry_count == 1 and "ok.txt" in task.output_files


@needs_node
async def test_no_repair_means_no_blind_retry(daemon: _Daemon, tmp_path: Path) -> None:  # noqa: F811
    daemon.reply = {"response": "Ich kann das nicht."}
    task = Task(id="EPIC-001-VERIFY-unit", epic_id="EPIC-001", type="verify_unit", title="Pruefen",
                description="", command=CHECK, max_retries=3)

    result = await _executor(tmp_path).execute_task(task)

    assert not result.success
    assert len(daemon.posts) == 1  # one repair request, no further attempts
    assert task.retry_count == 0


async def test_outside_commands_are_not_run_in_openfang_mode(daemon: _Daemon, tmp_path: Path) -> None:  # noqa: F811
    for command in ("npm install --legacy-peer-deps", "npx tsc --noEmit", "docker compose up -d"):
        task = Task(id="EPIC-001-SETUP-deps", epic_id="EPIC-001", type="setup_deps", title="Pakete",
                    description="", command=command, auto_retry=False)
        result = await _executor(tmp_path).execute_task(task)
        assert not result.success and "Not run in OpenFang-only mode" in (result.error or "")
    assert daemon.posts == []


async def test_failed_command_reports_exit_code_and_output_even_without_stderr(tmp_path: Path) -> None:
    # node --test writes its failures to stdout; the error must still say what failed.
    import sys
    executor = _executor(tmp_path)
    command = f'"{sys.executable}" -c "print(\'not ok 1 - erledigen setzt erledigt\'); raise SystemExit(1)"'
    task = Task(id="T-1", epic_id="E-1", type="verify_unit", title="t", description="d", command=command,
                auto_retry=False)
    result = await executor._execute_bash(task)
    assert result.success is False
    assert "exit 1" in result.error and "not ok 1 - erledigen setzt erledigt" in result.error
