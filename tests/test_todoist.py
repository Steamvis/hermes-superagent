from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from superagent.config import ConfigError, parse_config
from superagent.connectors import ConnectorConfigError, ConnectorSpec, build_connector, parse_specs
from superagent.ledger import ItemState, Ledger, Upstream
from superagent.polling import poll_sources
from superagent.runtime import open_runtime, tick
from superagent.starter import Choices, starter_config

from .conftest import FakeBackend

FAKE_TD = Path(__file__).with_name("fake_td.py")
FIXTURES = Path(__file__).with_name("fixtures")
TASKS = json.loads((FIXTURES / "td_task_list.json").read_text())["results"]
PROJECTS = json.loads((FIXTURES / "td_project_list.json").read_text())["results"]


@pytest.fixture
def fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "td.json"
    monkeypatch.setenv("FAKE_TD_FIXTURE", str(path))
    return path


def write(path: Path, **data: Any) -> None:
    path.write_text(json.dumps({"tasks": TASKS, "projects": PROJECTS, **data}), encoding="utf-8")


def todoist_spec(tmp_path: Path, **extra: object) -> ConnectorSpec:
    wrapper = tmp_path / "td"
    wrapper.write_text(f'#!/bin/sh\nexec {sys.executable} {FAKE_TD} "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    body = {"type": "todoist", "every": "0s", "td": str(wrapper), "env": ["FAKE_TD_FIXTURE"], **extra}
    return parse_specs({"todoist": body})[0]


def task(identifier: str, content: str, **extra: object) -> dict[str, object]:
    return {**TASKS[0], "id": identifier, "content": content, "due": None, "labels": [], **extra}


def test_every_open_task_in_every_project_becomes_an_item(tmp_path: Path, fixture: Path) -> None:
    write(fixture)
    poll = build_connector(todoist_spec(tmp_path)).poll("")
    assert poll.complete and poll.problems == ()
    first, second = poll.items
    assert (first.external_id, first.title, first.due, first.excerpt) == (
        "6Xm5HVVRcX00",
        "Renew the domain",
        "2026-11-12",
        "The registrar emails a reminder first",
    )
    assert first.meta == {
        "project": "Home",
        "project_id": "6Jf8VQXxpwv56VQ7",
        "labels": "admin",
        "priority": "p1",
        "added_at": "2026-11-01T09:00:00.000000Z",
        "added_by": "1001",
    }
    assert first.url == "https://app.todoist.com/app/task/renew-the-domain-6Xm5HVVRcX00"
    assert second.due == "2026-11-20" and second.meta["project"] == "Work"
    assert second.meta["assignee"] == "1002" and second.meta["priority"] == "p4"


def test_a_list_cut_before_its_last_page_marks_nothing_gone(tmp_path: Path, fixture: Path) -> None:
    write(fixture, next_cursor="abc")
    poll = build_connector(todoist_spec(tmp_path)).poll("")
    assert not poll.complete and "last page" in poll.problems[0] and len(poll.items) == 2


def test_one_bad_task_doesnt_hide_the_others(tmp_path: Path, fixture: Path) -> None:
    write(fixture, tasks=[*TASKS, {"id": "x9", "content": "  "}, {"content": "no id"}])
    poll = build_connector(todoist_spec(tmp_path)).poll("")
    assert not poll.complete and len(poll.problems) == 2 and len(poll.items) == 2


def test_a_failed_project_list_records_nothing_and_changes_nothing(tmp_path: Path, fixture: Path) -> None:
    spec = todoist_spec(tmp_path)
    write(fixture)
    ledger, connector = Ledger(tmp_path / "s.db"), build_connector(spec)
    poll_sources(ledger, [spec], {spec.name: connector}, 300)
    [first, _] = ledger.items()
    ledger.move(first.id, ItemState.IGNORED, "owner", "not now")
    write(fixture, projects_fail=True)
    poll_sources(ledger, [spec], {spec.name: connector}, 300)
    assert ledger.get(first.id).state is ItemState.IGNORED
    assert ledger.source("todoist").failures == 1 and "projects" in ledger.source("todoist").last_error


def test_ticking_off_a_recurring_task_never_reopens_or_closes_it(tmp_path: Path, fixture: Path) -> None:
    spec = todoist_spec(tmp_path)
    every_day = {"date": "2026-11-08", "string": "every day", "isRecurring": True, "datetime": None}
    vitamins = task("r1", "Take vitamins", due=every_day, updatedAt="2026-11-07T08:00:00Z")
    write(fixture, tasks=[vitamins])
    ledger, connector = Ledger(tmp_path / "s.db"), build_connector(spec)
    poll_sources(ledger, [spec], {spec.name: connector}, 300)
    [item] = ledger.items()
    assert (item.due, item.meta["recurring"]) == ("every day", "true")
    ledger.move(item.id, ItemState.IGNORED, "owner", "habit, not a task")
    next_day = {**vitamins, "due": {**every_day, "date": "2026-11-09"}, "updatedAt": "2026-11-08T08:00:00Z"}
    write(fixture, tasks=[next_day])
    poll_sources(ledger, [spec], {spec.name: connector}, 300)
    assert ledger.get(item.id).state is ItemState.IGNORED


def test_a_deleted_task_stays_open_until_someone_decides(tmp_path: Path, fixture: Path) -> None:
    write(fixture, views={"d1": {**TASKS[0], "id": "d1", "checked": False, "isDeleted": True}})
    connector = build_connector(todoist_spec(tmp_path))
    assert connector.confirm("d1") is Upstream.UNKNOWN
    assert connector.confirm("gone1") is Upstream.UNKNOWN


def test_a_deadline_is_kept_beside_a_due_date(tmp_path: Path, fixture: Path) -> None:
    both = task("dd1", "File taxes", due={"date": "2026-11-10", "isRecurring": False}, deadline={"date": "2026-11-15"})
    write(fixture, tasks=[both])
    [item] = build_connector(todoist_spec(tmp_path)).poll("").items
    assert (item.due, item.meta["deadline"]) == ("2026-11-10", "2026-11-15")


def test_a_task_closes_only_when_todoist_says_it_was_completed(tmp_path: Path, fixture: Path) -> None:
    spec = todoist_spec(tmp_path)
    staying = [*TASKS, *(task(f"f{n}", f"Filler {n}") for n in range(4))]
    tasks = [task("a1", "Pay rent"), task("a2", "Call the bank"), task("a3", "Order keys"), *staying]
    write(fixture, tasks=tasks)
    ledger, connector = Ledger(tmp_path / "s.db"), build_connector(spec)
    poll_sources(ledger, [spec], {spec.name: connector}, 300)
    views = {"a1": {**tasks[0], "checked": True}, "a2": {**tasks[1], "checked": False}}
    write(fixture, tasks=staying, views=views)
    poll_sources(ledger, [spec], {spec.name: connector}, 300)
    states = {item.external_id: (item.state, item.missing_since is not None) for item in ledger.items()}
    assert states["a1"] == (ItemState.DONE, True)
    assert states["a2"] == (ItemState.NEW, True)
    assert states["a3"] == (ItemState.NEW, True)
    assert connector.confirm("a3") is Upstream.UNKNOWN


def test_new_tasks_are_flagged_once_per_poll_after_the_first(tmp_path: Path, fixture: Path) -> None:
    spec = todoist_spec(tmp_path, announce_new=True, channel="discord:tasks")
    write(fixture)
    ledger, connector = Ledger(tmp_path / "s.db"), build_connector(spec)
    sent: list[tuple[str, str]] = []
    poll_sources(ledger, [spec], {spec.name: connector}, 300, lambda channel, text: sent.append((channel, text)))
    assert sent == []
    write(fixture, tasks=[*TASKS, task("b1", "Added by an agent"), task("b2", "Added on the phone")])
    poll_sources(ledger, [spec], {spec.name: connector}, 300, lambda channel, text: sent.append((channel, text)))
    [(channel, text)] = sent
    handles = {item.external_id: item.handle for item in ledger.items()}
    assert channel == "discord:tasks"
    assert text == (
        "New in todoist since the last poll:\n"
        f"- Added by an agent ({handles['b1']})\n"
        f"- Added on the phone ({handles['b2']})"
    )
    poll_sources(ledger, [spec], {spec.name: connector}, 300, lambda channel, text: sent.append((channel, text)))
    assert len(sent) == 1


def test_todoist_can_be_marked_as_the_owners_own_words() -> None:
    [spec] = parse_specs({"todoist": {"type": "todoist", "trusted": True}})
    assert spec.trusted
    with pytest.raises(ConnectorConfigError, match="announce_new"):
        parse_specs({"todoist": {"type": "todoist", "announce_new": "yes"}})


def test_a_task_first_seen_in_a_failing_poll_is_still_flagged_later(tmp_path: Path, fixture: Path) -> None:
    spec = todoist_spec(tmp_path, announce_new=True, channel="discord:tasks")
    write(fixture)
    ledger, connector = Ledger(tmp_path / "s.db"), build_connector(spec)
    sent: list[tuple[str, str]] = []
    poll_sources(ledger, [spec], {spec.name: connector}, 300, lambda channel, text: sent.append((channel, text)))
    write(fixture, tasks=[*TASKS, task("c1", "Added during a glitch"), {"content": "no id"}])
    poll_sources(ledger, [spec], {spec.name: connector}, 300, lambda channel, text: sent.append((channel, text)))
    assert len(sent) == 1 and "Added during a glitch" in sent[0][1]


def test_a_burst_of_new_tasks_is_cut_to_twenty_lines(tmp_path: Path, fixture: Path) -> None:
    spec = todoist_spec(tmp_path, announce_new=True, channel="discord:tasks")
    write(fixture)
    ledger, connector = Ledger(tmp_path / "s.db"), build_connector(spec)
    sent: list[tuple[str, str]] = []
    poll_sources(ledger, [spec], {spec.name: connector}, 300, lambda channel, text: sent.append((channel, text)))
    write(fixture, tasks=[*TASKS, *(task(f"n{number}", f"New {number}") for number in range(25))])
    poll_sources(ledger, [spec], {spec.name: connector}, 300, lambda channel, text: sent.append((channel, text)))
    [(_, text)] = sent
    assert text.count("\n- New ") == 20 and "and 5 more, see superagent ledger list --connector todoist" in text


def test_announce_new_needs_somewhere_to_post() -> None:
    with pytest.raises(ConnectorConfigError, match="needs a channel"):
        parse_specs({"todoist": {"type": "todoist", "announce_new": True}})


def test_setup_writes_a_todoist_block_that_parses() -> None:
    choices = Choices(hermes="/h/hermes", alerts="discord:1", todoist=True)
    [spec] = parse_config(starter_config(choices)).connectors
    assert (spec.type, spec.announce_new, spec.channel) == ("todoist", True, "discord:1")


def dispatch_home(home: Path) -> Path:
    wrapper = todoist_spec(home).settings["td"]
    config = f"""
[connectors.inbox]
type = "todoist"
td = "{wrapper}"
env = ["FAKE_TD_FIXTURE"]
every = "0s"
dispatch_project_id = "{PROJECTS[0]["id"]}"

[sources.inbox]
policy = "explicit_only"
allow = ["1001"]

[worker]
argv = ["hermes", "-p", "worker", "chat", "-Q", "--query-file", "{{brief}}"]
max_running = 1
"""
    (home / "superagent.toml").write_text(config, encoding="utf-8")
    return home


def ready(identifier: str = "go", **changes: object) -> dict[str, object]:
    return {**task(identifier, "Write a test", labels=["other", "agent-ready"]), **changes}


def snapshot(fixture: Path, *tasks: dict[str, object], **extra: object) -> None:
    project = {**PROJECTS[0], "isShared": False, "isDeleted": False, "isArchived": False}
    write(fixture, **{"projects": [project, PROJECTS[1]], "tasks": tasks, **extra})


def test_ready_label_routes_once_even_after_edits_and_reopening(
    tmp_path: Path, fixture: Path, backend: FakeBackend
) -> None:
    runtime = open_runtime(dispatch_home(tmp_path))
    runtime.router.backend = backend
    snapshot(fixture, ready(labels=[]))
    assert not tick(runtime).new_tickets
    description = "x" * 550 + " keep this final constraint"
    snapshot(fixture, ready(description=description))
    result = tick(runtime)
    assert not result.errors
    [ticket] = result.new_tickets
    assert ticket.goal == f"Write a test\n\n{description}"
    assert (ticket.mandate.source, ticket.mandate.actor) == ("inbox", "1001")
    assert ticket.channel == "go"
    item = runtime.ledger.get("inbox:go")
    assert (item.state, item.ticket_id) == (ItemState.ASSIGNED, ticket.id)
    assert runtime.store.subscribers("inbox:go") == [ticket.id]
    runtime = open_runtime(tmp_path)
    runtime.router.backend = backend
    snapshot(fixture, ready(content="A new title"))
    assert not tick(runtime).new_tickets
    runtime.router.cancel(ticket.id, "owner")
    for labels in ([], ["agent-ready"]):
        snapshot(fixture, ready(labels=labels))
        assert not tick(runtime).new_tickets
    assert len(backend.started) == len(runtime.store.list_tickets()) == 1


def test_only_explicit_owner_tasks_in_one_project_run(tmp_path: Path, fixture: Path, backend: FakeBackend) -> None:
    runtime = open_runtime(dispatch_home(tmp_path))
    runtime.router.backend = backend
    snapshot(
        fixture,
        ready("roadmap", projectId=PROJECTS[1]["id"]),
        ready("other", addedByUid="1002"),
        ready("unknown", addedByUid=None),
        ready("similar", labels=["agent-ready-later"]),
        ready("comma", labels=["misc,agent-ready"]),
        ready("text", content="@agent-ready", labels=[]),
        ready("deleted", isDeleted=True),
        ready("done", checked=True),
        ready("heading", isUncompletable=True),
        ready("recurring", due={"isRecurring": True}),
        ready("one"),
        ready("two"),
    )
    result = tick(runtime)
    assert not result.errors
    assert {t.channel for t in result.new_tickets} == {"one", "two"}
    assert len(runtime.ledger.items()) == 12
    assert len(backend.started) == len(runtime.store.queued_tickets()) == 1
    assert not tick(runtime).new_tickets


@pytest.mark.parametrize("project", [{}, {"isShared": True}, {"isShared": False, "workspaceId": "team"}])
def test_unverified_or_shared_dispatch_project_fails_closed(
    tmp_path: Path, fixture: Path, backend: FakeBackend, project: dict[str, object]
) -> None:
    runtime = open_runtime(dispatch_home(tmp_path))
    runtime.router.backend = backend
    snapshot(fixture, ready(), projects=[{**PROJECTS[0], **project}])
    tick(runtime)
    assert not backend.started
    assert runtime.ledger.source("inbox").failures == 1


def test_dispatch_requires_a_fresh_applied_snapshot(tmp_path: Path, fixture: Path, backend: FakeBackend) -> None:
    runtime = open_runtime(dispatch_home(tmp_path))
    runtime.router.backend = backend
    snapshot(fixture, *(task(f"f{i}", "Filler") for i in range(6)))
    tick(runtime)
    snapshot(fixture, ready(), next_cursor="more")
    assert not tick(runtime).new_tickets
    snapshot(fixture, ready())
    assert not tick(runtime).new_tickets
    assert runtime.ledger.source("inbox").held_count == 1
    snapshot(fixture, ready(), projects_fail=True)
    assert not tick(runtime).new_tickets
    runtime.ledger.accept_next_snapshot("inbox")
    snapshot(fixture, ready())
    assert len(tick(runtime).new_tickets) == len(backend.started) == 1


def test_poll_assignment_rolls_back_with_the_ticket(tmp_path: Path, fixture: Path, backend: FakeBackend) -> None:
    runtime = open_runtime(dispatch_home(tmp_path))
    runtime.router.backend = backend
    snapshot(fixture, ready())
    with sqlite3.connect(runtime.store.path) as db:
        db.execute(
            "CREATE TRIGGER interrupt BEFORE UPDATE OF state ON items WHEN NEW.state='assigned' "
            "BEGIN SELECT RAISE(ABORT, 'assignment failed'); END"
        )
    assert tick(runtime).errors
    assert not backend.started and not runtime.store.list_tickets()
    with sqlite3.connect(runtime.store.path) as db:
        db.execute("DROP TRIGGER interrupt")
    assert len(tick(runtime).new_tickets) == len(backend.started) == 1


def test_dispatch_is_opt_in_and_does_not_run_on_last_good_config(
    tmp_path: Path, fixture: Path, backend: FakeBackend
) -> None:
    config = dispatch_home(tmp_path) / "superagent.toml"
    original = config.read_text()
    snapshot(fixture, ready())
    config.write_text(original.replace("dispatch_project_id", "# dispatch_project_id"))
    runtime = open_runtime(tmp_path)
    runtime.router.backend = backend
    assert not tick(runtime).new_tickets
    config.write_text(original)
    open_runtime(tmp_path)
    config.write_text(original.replace("dispatch_project_id", "dispatch_project_typo"))
    runtime = open_runtime(tmp_path)
    runtime.router.backend = backend
    assert tick(runtime).errors
    assert not backend.started
    config.write_text(original)
    runtime = open_runtime(tmp_path)
    runtime.router.backend = backend
    assert len(tick(runtime).new_tickets) == 1


def test_dispatch_respects_ledger_decisions(tmp_path: Path, fixture: Path, backend: FakeBackend) -> None:
    config = dispatch_home(tmp_path) / "superagent.toml"
    with config.open("a") as out:
        out.write('\n[[triage]]\nmatch = { id = "skip" }\nignore = "owner only"\n')
    runtime = open_runtime(tmp_path)
    runtime.router.backend = backend
    snapshot(fixture, ready("skip"), ready("later"))
    runtime.ledger.record("inbox", build_connector(runtime.config.connectors[0]).poll("").items[1])
    runtime.ledger.snooze("inbox:later", time.time() + 3600, "owner")
    assert not tick(runtime).new_tickets
    assert runtime.ledger.get("inbox:skip").state is ItemState.IGNORED
    assert not backend.started


def test_dispatch_rejects_an_ambiguous_snapshot(tmp_path: Path, fixture: Path, backend: FakeBackend) -> None:
    runtime = open_runtime(dispatch_home(tmp_path))
    runtime.router.backend = backend
    snapshot(fixture, ready(), ready(labels=[]))
    assert not tick(runtime).new_tickets
    assert runtime.ledger.source("inbox").failures == 1


@pytest.mark.parametrize(
    ("key", "invalid"),
    [
        ("explicit_only", "candidate"),
        ('allow = ["1001"]', "allow = []"),
        ('allow = ["1001"]', 'allow = ["*"]'),
        ("[sources.inbox]", "[sources.other]"),
        (PROJECTS[0]["id"], "*"),
        ("every =", "track = false\nevery ="),
        ("every =", "owned = true\nevery ="),
    ],
)
def test_dispatch_needs_a_project_worker_and_explicit_creator_rules(tmp_path: Path, key: str, invalid: str) -> None:
    config = (dispatch_home(tmp_path) / "superagent.toml").read_text()
    with pytest.raises(ConfigError):
        parse_config(config.replace(key, invalid))


def test_dispatch_needs_a_worker(tmp_path: Path) -> None:
    config = (dispatch_home(tmp_path) / "superagent.toml").read_text()
    with pytest.raises(ConfigError, match="worker"):
        parse_config(config.split("[worker]")[0])
