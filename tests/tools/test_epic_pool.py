"""The epic pool of run_generation: order, counts, and stopping after a failed epic."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def run_generation():
    for extra in (str(ENGINE), str(ENGINE / "mcp_plugins" / "servers" / "grpc_host")):
        if extra not in sys.path:
            sys.path.insert(0, extra)
    spec = importlib.util.spec_from_file_location("run_generation_under_test", ENGINE / "run_generation.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@dataclass
class Result:
    completed_tasks: int
    failed_tasks: int
    success: bool = True


def _runner(outcomes):
    started = []

    async def run_one(epic_id):
        started.append(epic_id)
        outcome = outcomes[epic_id]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return run_one, started


EPICS = ["EPIC-001", "EPIC-002", "EPIC-003", "EPIC-004"]


def test_without_stop_every_epic_runs(run_generation) -> None:
    run_one, started = _runner({e: Result(2, 1 if e == "EPIC-001" else 0) for e in EPICS})
    pool = asyncio.run(run_generation.run_epic_pool(EPICS, run_one, 1, False))
    assert started == EPICS
    assert pool == {"completed": 8, "failed": 1, "stopped_after": None, "skipped": []}


def test_failed_first_epic_ends_the_chain(run_generation) -> None:
    after = []

    async def after_epic(worker_id, epic_id, result):
        after.append(epic_id)

    run_one, started = _runner({"EPIC-001": Result(1, 2), **{e: Result(3, 0) for e in EPICS[1:]}})
    pool = asyncio.run(run_generation.run_epic_pool(EPICS, run_one, 1, True, after_epic))
    # No later epic starts, so no further model call is spent.
    assert started == ["EPIC-001"]
    assert pool["stopped_after"] == "EPIC-001"
    assert pool["skipped"] == ["EPIC-002", "EPIC-003", "EPIC-004"]
    assert (pool["completed"], pool["failed"]) == (1, 2)
    assert after == ["EPIC-001"]  # the failed epic still reports its tasks


def test_exception_in_epic_also_ends_the_chain(run_generation) -> None:
    run_one, started = _runner({"EPIC-001": Result(3, 0), "EPIC-002": RuntimeError("openfang unreachable"),
                                "EPIC-003": Result(3, 0), "EPIC-004": Result(3, 0)})
    pool = asyncio.run(run_generation.run_epic_pool(EPICS, run_one, 1, True))
    assert started == ["EPIC-001", "EPIC-002"]
    assert pool["stopped_after"] == "EPIC-002" and pool["skipped"] == ["EPIC-003", "EPIC-004"]


def test_all_green_with_stop_runs_everything(run_generation) -> None:
    run_one, started = _runner({e: Result(3, 0) for e in EPICS})
    pool = asyncio.run(run_generation.run_epic_pool(EPICS, run_one, 1, True))
    assert started == EPICS and pool["skipped"] == [] and pool["stopped_after"] is None
