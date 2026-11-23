"""A fresh checkout must import the proven path.

The proven path is run_generation -> EpicOrchestrator -> TaskExecutor -> ClaudeCodeTool. Only what
git tracks reaches a fresh checkout, so the test copies the tracked Python files into an empty folder
and imports the path there in a separate interpreter. An ignore rule that swallows package files
(for example ``__init__.py``) shows up here, not in the working tree of the developer.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parents[2]

IMPORTS = (
    "import sys, os\n"
    "root = os.getcwd()\n"
    "sys.path[:0] = [root, os.path.join(root, 'mcp_plugins', 'servers', 'grpc_host')]\n"
    "import run_generation\n"
    "import epic_orchestrator, task_executor, app_check\n"
    "from src.tools.claude_code_tool import ClaudeCodeTool\n"
    "print('ok')\n"
)


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ENGINE, capture_output=True, text=True, encoding="utf-8")


def _tracked_python_files() -> list[str]:
    result = _git("ls-files", "--cached", "-z", "--", "*.py")
    if result.returncode != 0:
        pytest.skip("not a git checkout")
    return [name for name in result.stdout.split("\0") if name]


def test_package_files_are_not_ignored() -> None:
    if shutil.which("git") is None:
        pytest.skip("git missing")
    for path in ("src/__init__.py", "mcp_plugins/servers/grpc_host/__init__.py", "src/tools/__init__.py"):
        result = _git("check-ignore", "--no-index", "-q", path)
        assert result.returncode == 1, f"{path} would be ignored by .gitignore"
    # Root-level scratch scripts stay ignored, as the rule intends.
    assert _git("check-ignore", "--no-index", "-q", "_probe.py").returncode == 0


def test_fresh_checkout_imports_the_proven_path(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git missing")
    for name in _tracked_python_files():
        source = ENGINE / name
        if not source.is_file():
            continue
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)

    result = subprocess.run([sys.executable, "-c", IMPORTS], cwd=tmp_path, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=180)
    assert result.returncode == 0 and result.stdout.strip().endswith("ok"), result.stderr[-3000:]
