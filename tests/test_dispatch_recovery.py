"""Kill a real tick at dispatch boundaries, then reopen its SQLite database."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from superagent.domain import RepairAction, ReportState, TicketStatus
from superagent.ledger import ItemState
from superagent.runtime import open_runtime, tick
from superagent.store import Store

from .test_todoist import dispatch_home, ready, snapshot

ROOT = Path(__file__).resolve().parents[1]
# A separate process records each actual launch, even if its parent never saved the PID.
WORKER = """
import os, sys, time
from pathlib import Path

home = Path(sys.argv[1])
assert "Write a test" in Path(sys.argv[2]).read_text()
(home / ("started-" + str(os.getpid()))).write_text(sys.argv[3])
deadline = time.monotonic() + 15
while not (home / "release").exists() and time.monotonic() < deadline:
    time.sleep(0.02)
"""


def configure(home: Path, monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    data = home / "tasks.json"
    monkeypatch.setenv("FAKE_TD_FIXTURE", str(data))
    snapshot(data, *(ready(name) for name in names))
    config = dispatch_home(home) / "superagent.toml"
    argv = [sys.executable, "-c", WORKER, str(home), "{brief}", "{ticket}"]
    config.write_text(
        config.read_text().split("argv =")[0]
        + f"argv = {json.dumps(argv)}\nmax_running = 1\n[watchdog]\norphan_after_seconds = 0\n"
    )


def crash_at(home: Path, point: str) -> None:
    runtime = open_runtime(home)

    def crash(*args: object, **kwargs: object) -> None:
        os.kill(os.getpid(), signal.SIGKILL)

    if point == "pid_saved":
        save_pid = Store.set_assignment_pid

        def save_then_crash(store: Store, assignment_id: str, pid: int) -> None:
            save_pid(store, assignment_id, pid)
            crash()

        with patch.object(Store, "set_assignment_pid", save_then_crash):
            tick(runtime)
    else:
        with patch(point, crash):
            tick(runtime)
    raise AssertionError(f"never reached {point}")


def kill_tick(home: Path, point: str) -> None:
    killed = subprocess.run(
        [sys.executable, "-m", "tests.test_dispatch_recovery", str(home), point],
        cwd=ROOT,
        timeout=20,
        check=False,
    )
    assert killed.returncode == -signal.SIGKILL


def launches(home: Path) -> list[str]:
    return [path.read_text() for path in home.glob("started-*") if path.stat().st_size]


def wait_for_launch(home: Path, ticket_id: str) -> None:
    deadline = time.monotonic() + 5
    while ticket_id not in launches(home):
        assert time.monotonic() < deadline, "worker did not launch"
        time.sleep(0.02)


@pytest.mark.parametrize(
    ("point", "committed"),
    [
        ("superagent.store.Store.create_ticket", False),
        ("superagent.router.assign_polled_item", False),
        ("superagent.router.Router.start_worker", True),
        ("superagent.router.Router._launch", True),
        ("superagent.store.Store.set_assignment_pid", True),
        ("pid_saved", True),
        ("superagent.store.Store.mark_inputs_delivered", True),
    ],
)
def test_killed_tick_recovers_one_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str, committed: bool
) -> None:
    configure(tmp_path, monkeypatch, "go")
    try:
        kill_tick(tmp_path, point)
        runtime = open_runtime(tmp_path)
        before = runtime.ledger.get("inbox:go")
        assert before.state is (ItemState.ASSIGNED if committed else ItemState.NEW)
        assert bool(runtime.store.get_trigger("todoist:go:ready")) is committed
        assert len(runtime.store.list_tickets()) == int(committed)

        if point == "pid_saved":
            [child] = runtime.store.running_assignments()
            assert child.pid is not None
            deadline = time.monotonic() + 5
            while runtime.router.backend.is_alive(child):
                assert time.monotonic() < deadline, "unreleased process did not exit"
                time.sleep(0.02)

        result = tick(runtime)
        assert len(result.errors) == 1 and "never finished" in result.errors[0]
        [ticket] = runtime.store.list_tickets()
        assert runtime.ledger.get("inbox:go").ticket_id == ticket.id
        if committed:
            assert before.ticket_id == ticket.id
        wait_for_launch(tmp_path, ticket.id)
        replay = tick(open_runtime(tmp_path))
        assert not replay.errors and not replay.new_tickets
        assert runtime.store.subscribers("inbox:go") == [ticket.id]
        [worker] = runtime.store.running_assignments()
        assert worker.ticket_id == ticket.id
        assert (tmp_path / f"started-{worker.pid}").read_text() == ticket.id
        assert launches(tmp_path) == [ticket.id]
    finally:
        (tmp_path / "release").touch()


def test_committed_work_keeps_its_place_before_the_next_poll(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configure(tmp_path, monkeypatch, "first", "second")
    try:
        kill_tick(tmp_path, "superagent.router.Router.start_worker")
        runtime = open_runtime(tmp_path)
        [first] = runtime.store.list_tickets()
        assert first.channel == "first"
        assert runtime.store.queued_tickets() == [first]
        tick(runtime)
        assert not runtime.store.repair_count(first.id, RepairAction.RESTART)
        [second] = runtime.store.queued_tickets()
        assert second.channel == "second"
        wait_for_launch(tmp_path, first.id)
        [worker] = runtime.store.running_assignments()
        identity = tmp_path / "workers" / first.id / worker.id / ".superagent-identity.json"
        runtime.store.add_report(worker.id, json.loads(identity.read_text())["token"], ReportState.READY, "done")
        tick(open_runtime(tmp_path))
        wait_for_launch(tmp_path, second.id)
        assert runtime.store.get_ticket(first.id).status is TicketStatus.ENDED
        assert not runtime.store.queued_tickets()
        assert sorted(launches(tmp_path)) == sorted([first.id, second.id])
    finally:
        (tmp_path / "release").touch()


def test_committed_work_resumes_without_todoist_or_a_restart_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(tmp_path, monkeypatch, "go")
    with (tmp_path / "superagent.toml").open("a") as out:
        out.write("restart_budget = 0\n")
    try:
        kill_tick(tmp_path, "superagent.router.Router.start_worker")
        snapshot(tmp_path / "tasks.json", projects_fail=True)
        runtime = open_runtime(tmp_path)
        [ticket] = runtime.store.queued_tickets()
        tick(runtime)
        assert runtime.ledger.source("inbox").failures == 1
        wait_for_launch(tmp_path, ticket.id)
        assert not runtime.store.repair_count(ticket.id, RepairAction.RESTART)
        snapshot(tmp_path / "tasks.json", ready())
        assert not tick(open_runtime(tmp_path)).new_tickets
        assert launches(tmp_path) == [ticket.id]
    finally:
        (tmp_path / "release").touch()


def test_missing_worker_still_reports_an_immediate_launch_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(tmp_path, monkeypatch, "go")
    config = tmp_path / "superagent.toml"
    config.write_text(config.read_text().split("argv =")[0] + 'argv = ["./missing-worker", "{brief}"]\n')
    runtime = open_runtime(tmp_path)
    result = tick(runtime)
    assert any("missing-worker" in error for error in result.errors)
    [ticket] = runtime.store.list_tickets()
    assert runtime.ledger.get("inbox:go").ticket_id == ticket.id


if __name__ == "__main__":
    crash_at(Path(sys.argv[1]), sys.argv[2])
