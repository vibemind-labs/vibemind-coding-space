"""Does the generated app start and answer? And install its packages, guarded.

Used by the TaskExecutor for two task types:

- ``verify_run``: start the app with the task's command (e.g. ``npm start``) on a
  free port (``PORT``), call the checks named in ``success_criteria`` (lines like
  ``GET /health -> 200``; default ``GET /health -> 200``), then stop the whole
  process tree. Passes when every check answers with the expected status.
- ``install_deps``: ``npm install`` for the generated project, only when its
  ``package.json`` names packages, only when ``ENGINE_NPM_INSTALL=1`` and only
  with enough free commit memory. Lifecycle scripts of packages never run
  (``--ignore-scripts``), and packages come from the official registry only.

Nothing here calls a model.
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

DEFAULT_CHECK = ("GET", "/health", 200)
CHECK_LINE = re.compile(r"\b(GET|HEAD|POST|PUT|PATCH|DELETE)\s+(/\S*)\s*->\s*(\d{3})\b")
NPM_REGISTRY = "https://registry.npmjs.org/"
OUTPUT_TAIL = 3000


@dataclass
class CheckOutcome:
    ok: bool
    report: str
    details: List[str] = field(default_factory=list)


def parse_checks(success_criteria: Optional[str]) -> List[Tuple[str, str, int]]:
    """``GET /health -> 200`` lines from the task's success criteria; the default when there are none."""
    found = [(m, p, int(s)) for m, p, s in CHECK_LINE.findall(success_criteria or "")]
    return found or [DEFAULT_CHECK]


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _tail(path: Path, limit: int = OUTPUT_TAIL) -> str:
    try:
        text = path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return ""
    return text[-limit:]


def _stop_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def _call(port: int, method: str, path: str, timeout: float = 3.0) -> Tuple[Optional[int], str]:
    data = b"{}" if method in ("POST", "PUT", "PATCH") else None
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(500).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(500).decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, ValueError):
        return None, ""


def run_check(command: str, cwd: Path, checks: List[Tuple[str, str, int]],
              start_timeout_s: float = 30.0, env: Optional[Dict[str, str]] = None) -> CheckOutcome:
    """Start ``command`` in ``cwd`` with ``PORT`` set, run the checks, stop the process tree."""
    port = free_port()
    run_env = dict(os.environ if env is None else env)
    run_env["PORT"] = str(port)
    log = Path(tempfile.mkstemp(prefix="app_check_", suffix=".log")[1])
    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    details: List[str] = []
    with open(log, "wb") as out:
        proc = subprocess.Popen(command, shell=True, cwd=str(cwd), env=run_env,  # noqa: S602 - command from the task file
                                stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **kwargs)
        try:
            # Wait until the first check gets any HTTP answer, the process ends, or time runs out.
            deadline = time.time() + start_timeout_s
            first_method, first_path, _ = checks[0]
            answered = False
            while time.time() < deadline:
                if proc.poll() is not None:
                    break
                status, _ = _call(port, first_method, first_path, timeout=1.0)
                if status is not None:
                    answered = True
                    break
                time.sleep(0.3)
            if not answered:
                if proc.poll() is not None:
                    details.append(f"The app ended with exit code {proc.returncode} before it answered on port {port}.")
                else:
                    details.append(f"The app did not answer on port {port} within {start_timeout_s:.0f} s.")
            else:
                for method, path, expected in checks:
                    status, body = _call(port, method, path)
                    passed = status == expected
                    details.append(f"{method} {path} -> {status if status is not None else 'no answer'} "
                                   f"(expected {expected}){'' if passed else ' FAILED'}"
                                   + (f" | body: {body[:200]}" if not passed and body else ""))
        finally:
            _stop_tree(proc)
    output = _tail(log)
    try:
        log.unlink()
    except OSError:
        pass
    ok = bool(details) and all("FAILED" not in d for d in details) and not any(
        d.startswith("The app") for d in details)
    report = "\n".join([f"Command: {command} (PORT={port})", *details])
    if not ok and output.strip():
        report += "\n\nOutput of the app:\n" + output
    return CheckOutcome(ok=ok, report=report, details=details)


# ── Packages ────────────────────────────────────────────────────────────────


def declared_packages(cwd: Path) -> Dict[str, str]:
    try:
        data = json.loads((Path(cwd) / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    found: Dict[str, str] = {}
    for key in ("dependencies", "devDependencies"):
        if isinstance(data.get(key), dict):
            found.update({str(k): str(v) for k, v in data[key].items()})
    return found


def free_commit_gb() -> Optional[float]:
    """Commit limit minus committed bytes, in GB (Windows). None where it cannot be measured."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class PerfInfo(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("CommitTotal", ctypes.c_size_t), ("CommitLimit", ctypes.c_size_t),
                    ("CommitPeak", ctypes.c_size_t), ("PhysicalTotal", ctypes.c_size_t),
                    ("PhysicalAvailable", ctypes.c_size_t), ("SystemCache", ctypes.c_size_t),
                    ("KernelTotal", ctypes.c_size_t), ("KernelPaged", ctypes.c_size_t),
                    ("KernelNonpaged", ctypes.c_size_t), ("PageSize", ctypes.c_size_t),
                    ("HandleCount", wintypes.DWORD), ("ProcessCount", wintypes.DWORD),
                    ("ThreadCount", wintypes.DWORD)]

    info = PerfInfo()
    info.cb = ctypes.sizeof(PerfInfo)
    if not ctypes.windll.psapi.GetPerformanceInfo(ctypes.byref(info), info.cb):
        return None
    return (info.CommitLimit - info.CommitTotal) * info.PageSize / 1024 ** 3


def install_deps(cwd: Path, env: Optional[Dict[str, str]] = None, timeout_s: float = 600.0) -> CheckOutcome:
    env = dict(os.environ if env is None else env)
    packages = declared_packages(cwd)
    if not packages:
        return CheckOutcome(ok=True, report="package.json names no packages: nothing to install.")
    names = ", ".join(sorted(packages))
    if env.get("ENGINE_NPM_INSTALL") != "1":
        return CheckOutcome(ok=False, report=(
            f"package.json names packages ({names}), but installing is off. "
            "Set ENGINE_NPM_INSTALL=1 to allow npm install from the official registry, "
            "or write the code with Node.js built-ins only."))
    need = float(env.get("ENGINE_MIN_FREE_COMMIT_GB", "8") or 8)
    free = free_commit_gb()
    if free is not None and free < need:
        return CheckOutcome(ok=False, report=(
            f"Not enough free memory for npm install: {free:.1f} GB free, {need:.1f} GB needed. Nothing was installed."))
    command = f"npm install --no-audit --no-fund --ignore-scripts --registry={NPM_REGISTRY}"
    try:
        done = subprocess.run(command, shell=True, cwd=str(cwd), env=env, capture_output=True,  # noqa: S602
                              timeout=timeout_s, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return CheckOutcome(ok=False, report=f"{command}\ntimed out after {timeout_s:.0f} s")
    out = (done.stdout + done.stderr).decode("utf-8", errors="replace")[-OUTPUT_TAIL:]
    return CheckOutcome(ok=done.returncode == 0, report=f"{command}\nexit code {done.returncode}\n{out}")


def repair_prompt(title: str, description: str, criteria: Optional[str], failure: str) -> str:
    """The request that sends a failed check back to the model."""
    parts = [
        f"# Repair: {title}",
        "",
        "A check of the generated project failed. Fix the project so that the check passes.",
        "",
        "## What failed",
        "```",
        failure.strip()[-OUTPUT_TAIL:],
        "```",
    ]
    if description.strip():
        parts += ["", "## What the check stands for", description.strip()]
    if criteria:
        parts += ["", f"Done when: {criteria}"]
    parts += [
        "",
        "## Rules",
        "- Prefer fixing the source code. Change a test only if it contradicts the acceptance criteria;",
        "  then say so in one sentence.",
        "- Return every file you change completely, in the file block form given above.",
        "- Do not return files you do not change.",
    ]
    return "\n".join(parts)
