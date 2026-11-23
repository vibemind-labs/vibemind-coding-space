"""OpenFang as the only model backend, and honest completion.

These tests talk to a real local HTTP server that speaks the two OpenFang
routes the engine uses. Provider keys are set to dummy values on purpose: the
tests prove they are ignored and that nothing falls back to a key-based backend.
"""

from __future__ import annotations

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest

from src.tools import claude_code_tool
from src.tools.claude_code_tool import ClaudeCodeTool, LLMQuotaExhausted
from src.tools.openfang_only import openfang_only

DUMMY = "dummy-not-a-real-key"
FILE_REPLY = "Here you go.\n```filepath: src/hello.ts\nexport const hello = 'hallo';\n```\n"


class _Daemon:
    """Minimal stand-in for the OpenFang daemon on a free local port."""

    def __init__(self) -> None:
        self.reply: Dict[str, Any] = {"response": FILE_REPLY}
        self.status = 200
        self.posts: List[Dict[str, Any]] = []
        self.agents: List[Dict[str, str]] = [{"id": "agent-1", "name": "brain-coder"}]
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, status: int, body: Any) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                self._send(200, daemon.agents) if self.path == "/api/agents" else self._send(404, {})

            def do_POST(self) -> None:  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
                daemon.posts.append({"path": self.path, "body": body})
                self._send(daemon.status, daemon.reply)

            def log_message(self, *args: Any) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def daemon(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Daemon]:
    server = _Daemon()
    monkeypatch.setenv("LLM_BACKEND", "openfang")
    monkeypatch.setenv("OPENFANG_URL", server.url)
    monkeypatch.setenv("VIBEMIND_CODING_AGENT", "brain-coder")
    monkeypatch.delenv("OPENFANG_MAX_CALLS", raising=False)
    # Present on purpose: none of these may be used.
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(name, DUMMY)
    monkeypatch.setattr(ClaudeCodeTool, "_openfang_calls", 0)
    yield server
    server.close()


def _tool(tmp_path: Path) -> ClaudeCodeTool:
    return ClaudeCodeTool(working_dir=str(tmp_path), load_context=False)


def _forbid_key_backends(monkeypatch: pytest.MonkeyPatch) -> None:
    async def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a key-based or CLI backend was reached in OpenFang-only mode")

    for name in ("_execute_via_router", "_execute_via_openrouter", "_execute_via_sdk"):
        monkeypatch.setattr(ClaudeCodeTool, name, forbidden)


def test_switch_reads_llm_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_BACKEND", " OpenFang ")
    assert openfang_only() is True
    monkeypatch.setenv("LLM_BACKEND", "kilo")
    assert openfang_only() is False
    monkeypatch.delenv("LLM_BACKEND")
    assert openfang_only() is False


def test_keys_in_environment_do_not_select_a_key_backend(daemon: _Daemon, tmp_path: Path) -> None:
    tool = _tool(tmp_path)

    assert tool.backend_type == "openfang"
    assert (tool._using_router, tool._using_openrouter, tool._using_sdk, tool._using_kilo) == (False,) * 4
    assert tool._sdk_backend is None
    assert tool.cli_pool is None
    assert isinstance(tool.cli, claude_code_tool._OpenFangCLI)


async def test_execute_goes_to_the_agent_and_writes_the_file(
    daemon: _Daemon, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_key_backends(monkeypatch)
    result = await _tool(tmp_path).execute(prompt="Write hello.ts")

    assert result.success is True
    assert [f.path for f in result.files] == ["src/hello.ts"]
    assert (tmp_path / "src" / "hello.ts").read_text(encoding="utf-8").strip() == "export const hello = 'hallo';"
    assert [p["path"] for p in daemon.posts] == ["/api/agents/agent-1/message"]
    assert "Write hello.ts" in daemon.posts[0]["body"]["message"]
    assert DUMMY not in json.dumps(daemon.posts)


async def test_unreachable_daemon_fails_and_never_falls_back(
    daemon: _Daemon, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_key_backends(monkeypatch)
    daemon.close()
    tool = _tool(tmp_path)

    result = await tool.execute(prompt="Write hello.ts")

    assert result.success is False
    assert "openfang unreachable" in (result.error or "")
    assert tool.backend_type == "openfang"
    assert list(tmp_path.iterdir()) == []


async def test_missing_agent_http_error_and_empty_reply_fail(daemon: _Daemon, tmp_path: Path) -> None:
    daemon.reply = {"response": "   "}
    assert "empty reply" in ((await _tool(tmp_path).execute(prompt="x")).error or "")

    daemon.status, daemon.reply = 500, {"error": "boom"}
    assert "openfang HTTP 500" in ((await _tool(tmp_path).execute(prompt="x")).error or "")

    daemon.agents = [{"id": "other", "name": "someone-else"}]
    result = await _tool(tmp_path).execute(prompt="x")
    assert result.success is False and "not found" in (result.error or "")


async def test_budget_refusal_and_local_cap_stop_the_run(
    daemon: _Daemon, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENFANG_MAX_CALLS", "1")
    tool = _tool(tmp_path)
    assert (await tool.execute(prompt="first")).success is True
    with pytest.raises(LLMQuotaExhausted, match="local call cap"):
        await tool.execute(prompt="second")
    assert len(daemon.posts) == 1

    monkeypatch.delenv("OPENFANG_MAX_CALLS")
    daemon.status, daemon.reply = 429, {"error": "daily budget reached"}
    with pytest.raises(LLMQuotaExhausted):
        await tool.execute(prompt="third")


async def test_file_outside_the_working_dir_is_not_written(daemon: _Daemon, tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    daemon.reply = {"response": "```filepath: ../evil.ts\nexport const x = 1;\n```\n"}

    result = await ClaudeCodeTool(working_dir=str(work), load_context=False).execute(prompt="x")

    assert result.files == []
    assert not (tmp_path / "evil.ts").exists()


async def test_direct_cli_calls_reach_openfang_and_batch_is_refused(daemon: _Daemon, tmp_path: Path) -> None:
    tool = _tool(tmp_path)

    result = await tool.cli.execute("Write hello.ts", file_context="general")
    assert result.success is True and len(daemon.posts) == 1

    with pytest.raises(RuntimeError, match="LLM_BACKEND=openfang"):
        await tool.execute_batch([("a", "prompt", None, "general")])


async def test_context_loading_and_outside_services_are_off(daemon: _Daemon, tmp_path: Path) -> None:
    from src.tools.openfang_only import no_outside_services

    tool = ClaudeCodeTool(working_dir=str(tmp_path))  # default asks for context loading

    assert tool.load_context is False
    assert no_outside_services() is True
    # The vector-store context loader returns before touching a model or a store.
    assert await tool._load_fungus_context("anything") == ""


async def test_request_is_short_and_names_one_output_form(daemon: _Daemon, tmp_path: Path) -> None:
    tool = ClaudeCodeTool(working_dir=str(tmp_path))
    await tool.execute(prompt="Write hello.ts", agent_type="frontend", skill_name="code-generation")

    message = daemon.posts[0]["body"]["message"]
    assert "Write hello.ts" in message
    assert message.count("filepath:") == 1
    # Nothing that tells the agent to write files itself or to follow another format.
    for forbidden in ("Write tool", "CLAUDE.md", "language:path", "## Skill", "React", "NestJS", "Prisma"):
        assert forbidden not in message
    assert len(message) < 600


async def test_written_file_has_lf_line_ends_only(daemon: _Daemon, tmp_path: Path) -> None:
    daemon.reply = {"response": "```filepath: src/a.js\r\n'use strict';\r\n\r\nmodule.exports = 1;\r\n```\r\n"}

    result = await _tool(tmp_path).execute(prompt="x")

    assert [f.path for f in result.files] == ["src/a.js"]
    raw = (tmp_path / "src" / "a.js").read_bytes()
    assert b"\r" not in raw
    assert raw.rstrip(b"\n") == b"'use strict';\n\nmodule.exports = 1;"


def test_existing_files_block_shows_what_is_on_disk(tmp_path: Path) -> None:
    from mcp_plugins.servers.grpc_host.task_executor import TaskExecutor

    assert TaskExecutor._existing_files_block(tmp_path) == ""

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.js").write_bytes(b"const a = 1;\r\nmodule.exports = a;\r\n")
    (tmp_path / "src" / "big.js").write_bytes(b"x" * 500)
    for hidden in (".git/config", "node_modules/pkg/index.js", ".generation_status.json"):
        target = tmp_path / hidden
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("secret-looking content", encoding="utf-8")

    block = TaskExecutor._existing_files_block(tmp_path, budget=100)

    assert "- src/a.js" in block and "- src/big.js" in block
    assert "### src/a.js" in block and "const a = 1;\nmodule.exports = a;" in block
    assert "### src/big.js" not in block  # over the budget: path only
    assert "\r" not in block
    for left_out in (".git", "node_modules", ".generation_status", "secret-looking"):
        assert left_out not in block


def test_tight_budget_keeps_the_files_the_task_names_and_their_tests(tmp_path: Path) -> None:
    from mcp_plugins.servers.grpc_host.task_executor import TaskExecutor

    for rel, body in {
        "src/liste.js": "class Liste {}\nmodule.exports = { Liste };\n" + "// a\n" * 40,
        "test/liste.test.js": "const { Liste } = require('../src/liste.js');\n" + "// t\n" * 40,
        "src/other.js": "module.exports = 1;\n",
        "src/tiny.js": "1;\n",
    }.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body.encode("utf-8"))

    # 243 + 246 characters for the two relevant files; nothing else fits into 490.
    block = TaskExecutor._existing_files_block(tmp_path, budget=490, task_text="Extend src/liste.js with a method.")

    # Named file first, then the test that mentions it; the unrelated files only as paths.
    assert block.index("### src/liste.js") < block.index("### test/liste.test.js")
    assert "### src/other.js" not in block and "### src/tiny.js" not in block
    for rel in ("- src/liste.js", "- test/liste.test.js", "- src/other.js", "- src/tiny.js"):
        assert rel in block


def test_audit_log_records_short_lived_processes(tmp_path: Path) -> None:
    import sys as _sys

    log = tmp_path / "audit.log"
    script = (
        "import os, sys, subprocess\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})\n"
        "import run_generation\n"
        "subprocess.run([sys.executable, '-c', 'pass'], env={**os.environ, 'SOME_SECRET': 'do-not-log'})\n"
    )
    env = {**__import__("os").environ, "ENGINE_AUDIT_LOG": str(log)}
    done = subprocess.run([_sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=120)

    assert done.returncode == 0, done.stderr[-400:]
    lines = log.read_text(encoding="utf-8").splitlines()
    started = [line for line in lines if " process " in line]
    # Windows hands the audit hook one command-line string, POSIX a list.
    assert any("-c pass" in line or '"-c", "pass"' in line for line in started), started
    assert "do-not-log" not in log.read_text(encoding="utf-8")


async def test_one_call_per_task_and_written_files_land_on_the_task(daemon: _Daemon, tmp_path: Path) -> None:
    from types import SimpleNamespace

    from mcp_plugins.servers.grpc_host.task_executor import TaskExecutor

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "earlier.js").write_bytes(b"module.exports = 0;\n")
    executor = TaskExecutor.__new__(TaskExecutor)
    executor._claude_tool = _tool(tmp_path)
    executor.output_dir = tmp_path
    executor.two_stage = True
    task = SimpleNamespace(
        id="EPIC-001-CODE", type="api_service", title="Hello", description="Create src/hello.ts.",
        output_files=[], success_criteria="file exists",
    )

    result = await executor._execute_claude(task, None)

    assert result.success is True
    assert len(daemon.posts) == 1  # no planning call
    assert task.output_files == ["src/hello.ts"]
    message = daemon.posts[0]["body"]["message"]
    assert "# Task: Hello" in message and "### src/earlier.js" in message and "module.exports = 0;" in message


def test_task_prompt_is_the_task_and_nothing_else() -> None:
    import json as _json
    from types import SimpleNamespace

    from mcp_plugins.servers.grpc_host.task_executor import TaskExecutor

    task = SimpleNamespace(
        title="Funktion summe",
        description="Plain JavaScript. Create exactly one file: src/summe.js.",
        output_files=["src/summe.js"],
        success_criteria="src/summe.js exists",
    )
    prompt = TaskExecutor._openfang_task_prompt(task)

    assert prompt.splitlines()[0] == "# Task: Funktion summe"
    assert "Plain JavaScript" in prompt and "- src/summe.js" in prompt and "Done when: src/summe.js exists" in prompt
    for forbidden in ("Prisma", "valibot", "generated/", "Project Rules"):
        assert forbidden not in prompt

    # Length of the real probe request, for the record (no model involved).
    probe = Path(r"C:\Users\User\ClaudeWork\coding-arbeit\probe2\tasks\epic-001-tasks.json")
    if probe.is_file():
        for raw in _json.loads(probe.read_text(encoding="utf-8"))["tasks"]:
            raw.setdefault("output_files", [])
            text = TaskExecutor._openfang_task_prompt(SimpleNamespace(**raw))
            print(f"PROBE_REQUEST_CHARS {raw['id']} {len(text)}")
            assert len(text) < 1500


def test_recovery_planner_has_no_client_in_openfang_mode(daemon: _Daemon) -> None:
    from src.mcp.planner import MCPPlanner

    assert MCPPlanner(tool_registry=None, model="unused")._get_llm_client() is None


async def test_no_typescript_check_between_epics_in_openfang_mode(
    daemon: _Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_plugins.servers.grpc_host.epic_orchestrator import EpicOrchestrator

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("npx must not be started in OpenFang-only mode")

    monkeypatch.setattr(subprocess, "run", forbidden)
    check = await EpicOrchestrator._run_inter_epic_build_check(None, "EPIC-001", None)  # type: ignore[arg-type]

    assert check["checked"] is False and check["success"] is False


def test_missing_typescript_tool_is_not_a_passed_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_plugins.servers.grpc_host.epic_orchestrator import EpicOrchestrator

    def no_npx(*args: Any, **kwargs: Any) -> None:
        raise FileNotFoundError("npx")

    monkeypatch.setattr(subprocess, "run", no_npx)
    check = EpicOrchestrator._run_build_check(None, str(tmp_path))  # type: ignore[arg-type]

    assert check["success"] is False
    assert check["checked"] is False
    assert "not checked" in check["errors"]
