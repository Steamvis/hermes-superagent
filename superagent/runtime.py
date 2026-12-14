from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .brief import Brief, BriefSettings, build_brief
from .config import DB_FILENAME, WORKDIRS_DIRNAME, Config, command_for, load_config
from .connectors import Connector, build_connector
from .connectors.agents import AgentsConnector
from .domain import Ticket, Trigger
from .ledger import Ledger
from .polling import SourceWarning, poll_sources
from .quota import Held, QuotaGate
from .relaunch import relaunch_sessions
from .router import Assessor, Outcome, Router, Sender, chat_safe, task_label
from .store import Store, split_message
from .triage import triage_new
from .watchdog import CheckResult, DriftJudge, check_once
from .worker import SubprocessBackend

logger = logging.getLogger(__name__)

_SEND_TIMEOUT_SECONDS = 60
TICK_LOCK_FILENAME = "tick.lock"
LOCK_RECORD_BYTES = 300
IGNORED_TRIGGER_RETENTION_SECONDS = 7 * 24 * 3600.0
POLL_BUDGET_SHARE = 0.5
SOURCE_TICKET = "sources"
JUDGE_ALERT_KEY = "watchdog: drift judge"


@dataclass(frozen=True)
class Runtime:
    home: Path
    config: Config
    router: Router
    ledger: Ledger
    connectors: Mapping[str, Connector]
    command: str = "superagent"

    @property
    def store(self) -> Store:
        return self.router.store


@dataclass(frozen=True)
class TickResult:
    new_tickets: tuple[Ticket, ...] = ()
    checks: tuple[CheckResult, ...] = ()
    delivered: tuple[tuple[str, str, str], ...] = ()
    errors: tuple[str, ...] = ()
    skipped: bool = False
    warnings: tuple[str, ...] = ()


def open_runtime(home: Path, cli: str = "superagent") -> Runtime:
    config = load_config(home)
    db_path = home / DB_FILENAME
    command = command_for(cli, home)
    backend = SubprocessBackend(
        config.worker_argv, home / WORKDIRS_DIRNAME, on_behalf_of=config.on_behalf_of, env_names=config.worker_env
    )
    connectors = {spec.name: _with_command(build_connector(spec), command) for spec in config.connectors}
    ledger = Ledger(db_path)
    router = Router(Store(db_path), config.rules, backend, config.max_running, _quota_gate(config, ledger))
    return Runtime(home, config, router, ledger, connectors, command)


def _quota_gate(config: Config, ledger: Ledger) -> QuotaGate | None:
    spec = next((spec for spec in config.connectors if spec.name == config.quota_source), None)
    return QuotaGate(ledger, spec, config.quota_floor) if spec is not None and config.quota_floor else None


def _with_command(connector: Connector, command: str) -> Connector:
    return replace(connector, command=command) if isinstance(connector, AgentsConnector) else connector


class CommandFailed(RuntimeError):
    pass


def _run_quietly(argv: Sequence[str]) -> None:
    name = Path(argv[0]).name
    try:
        done = subprocess.run(argv, timeout=_SEND_TIMEOUT_SECONDS, capture_output=True, check=False)
    except subprocess.TimeoutExpired:
        raise CommandFailed(f"{name} timed out after {_SEND_TIMEOUT_SECONDS}s") from None
    if done.returncode:
        said = " ".join((done.stderr or done.stdout).decode("utf-8", "replace").split())
        raise CommandFailed(f"{name} exited {done.returncode}: {said[-300:] or 'no output'}")


def argv_sender(argv: tuple[str, ...]) -> Sender | None:
    if not argv:
        return None

    def send(channel: str, text: str) -> None:
        _run_quietly([part.replace("{channel}", channel).replace("{text}", text) for part in argv])

    return send


def tick(runtime: Runtime, judge: DriftJudge | None = None, assessor: Assessor | None = None) -> TickResult:
    lock_fd = os.open(runtime.home / TICK_LOCK_FILENAME, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            stuck = _stuck_holder(_lock_record(lock_fd), runtime.config.tick_deadline_seconds)
            if stuck:
                _alert_at_once(runtime, stuck)
            return TickResult(skipped=True, errors=tuple(stuck))
        previous = _lock_record(lock_fd)
        started = time.time()
        _write_lock_record(lock_fd, {"pid": os.getpid(), "started": started})
        unfinished = _unfinished(previous)
        if unfinished:
            _alert_at_once(runtime, unfinished)
        result = _run_phases(runtime, judge, assessor)
        _write_lock_record(lock_fd, {"pid": os.getpid(), "started": started, "finished": time.time()})
        return replace(result, errors=(*unfinished, *result.errors))
    finally:
        os.close(lock_fd)


def last_tick(home: Path) -> dict[str, object]:
    try:
        record = json.loads((home / TICK_LOCK_FILENAME).read_bytes().strip() or b"{}")
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _lock_record(lock_fd: int) -> dict[str, object]:
    try:
        record = json.loads(os.pread(lock_fd, LOCK_RECORD_BYTES, 0).strip() or b"{}")
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _write_lock_record(lock_fd: int, record: dict[str, object]) -> None:
    os.pwrite(lock_fd, json.dumps(record).encode().ljust(LOCK_RECORD_BYTES), 0)
    os.ftruncate(lock_fd, LOCK_RECORD_BYTES)


def _age_minutes(record: dict[str, object]) -> float | None:
    started = record.get("started")
    if not isinstance(started, (int, float)):
        return None
    return (time.time() - float(started)) / 60


def _stuck_holder(holder: dict[str, object], deadline: float) -> list[str]:
    age = _age_minutes(holder)
    if "finished" in holder or age is None or age * 60 <= deadline:
        return []
    return [f"tick: another tick (pid {holder.get('pid')}) has held the lock for {age:.0f} minutes"]


def _unfinished(previous: dict[str, object]) -> list[str]:
    age = _age_minutes(previous)
    if "finished" in previous or age is None:
        return []
    return [
        f"tick: the tick started {age:.0f} minutes ago (pid {previous.get('pid')}) never finished, "
        "so it was probably stopped at its deadline"
    ]


def _alert_key(error: str) -> str:
    return re.sub(r"[\w-]*\d[\w-]*", "#", error)[:200]


def _alert_at_once(runtime: Runtime, errors: list[str]) -> None:
    channel = runtime.config.alerts_channel
    try:
        queued = [runtime.store.raise_alert_now(_alert_key(error), chat_safe(error), channel) for error in errors]
        if any(queued):
            runtime.router.relay(argv_sender(runtime.config.send_argv), only_channel=channel)
    except Exception:
        logger.exception("could not raise an alert at once")


def _run_phases(runtime: Runtime, judge: DriftJudge | None, assessor: Assessor | None) -> TickResult:
    errors: list[str] = [f"config: {runtime.config.problem}"] if runtime.config.problem else []
    tickets: list[Ticket] = []
    requests: list[Trigger] = []
    checks: list[CheckResult] = []
    delivered: list[tuple[str, str, str]] = []
    warnings: list[SourceWarning] = []
    try:
        budget = runtime.config.tick_deadline_seconds * POLL_BUDGET_SHARE
        warnings = poll_sources(
            runtime.ledger,
            runtime.config.connectors,
            runtime.connectors,
            budget,
            lambda channel, text: runtime.store.queue_message(SOURCE_TICKET, channel, chat_safe(text)),
            command=runtime.command,
            on_request=None if runtime.config.problem else requests.append,
        )
    except Exception as error:
        logger.exception("polling failed")
        errors.append(f"poll: {error}")
    try:
        triage_new(
            runtime.ledger,
            runtime.config.triage,
            runtime.config.area_channels,
            lambda channel, text: runtime.store.queue_message(SOURCE_TICKET, channel, chat_safe(text)),
            command=runtime.command,
        )
    except Exception as error:
        logger.exception("triage failed")
        errors.append(f"triage: {error}")
    else:
        for request in requests:
            try:
                result = runtime.router.ingest(request, ledger_item=request.thread)
                if result.outcome is Outcome.DISPATCHED:
                    tickets.append(runtime.store.get_ticket(result.ticket_ids[0]))
            except Exception as error:
                logger.exception("dispatching %s failed", request.id)
                errors.append(f"dispatch {request.id}: {error}")
    try:
        relaunch_sessions(
            runtime.ledger,
            runtime.config.connectors,
            runtime.connectors,
            lambda channel, text: runtime.store.queue_message(SOURCE_TICKET, channel, chat_safe(text)),
        )
    except Exception as error:
        logger.exception("relaunching failed")
        errors.append(f"relaunch: {error}")
    try:
        send_brief_when_due(runtime)
    except Exception as error:
        logger.exception("the brief failed")
        errors.append(f"brief: {error}")
    if assessor is not None:
        try:
            tickets.extend(runtime.router.assess_candidates(assessor))
        except Exception as error:
            logger.exception("candidate assessment failed")
            errors.append(f"assess: {error}")
    try:
        checks = check_once(runtime.router, judge, runtime.config.watchdog)
    except Exception as error:
        logger.exception("watchdog check failed")
        errors.append(f"watchdog: {error}")
    try:
        if failure := runtime.store.last_judge_failure():
            warnings.append(SourceWarning(JUDGE_ALERT_KEY, f"watchdog: {failure}", immediate=False))
    except Exception as error:
        logger.exception("reading the drift judge's last result failed")
        errors.append(f"watchdog: {error}")
    try:
        delivered = runtime.router.relay(argv_sender(runtime.config.send_argv))
    except Exception as error:
        logger.exception("relay failed")
        errors.append(f"relay: {error}")
    if waiting := runtime.store.failed_send_count():
        errors.append(
            f"relay: {waiting} message(s) not delivered yet, retrying with backoff. "
            f"`{runtime.command} outbox` lists them"
        )
    try:
        runtime.store.prune_ignored_triggers(IGNORED_TRIGGER_RETENTION_SECONDS)
    except Exception as error:
        logger.exception("pruning failed")
        errors.append(f"prune: {error}")
    try:
        delivered += _raise_alerts(runtime, errors, warnings)
    except Exception as error:
        logger.exception("alerting failed")
        errors.append(f"alerts: {error}")
    if not errors and runtime.config.heartbeat_argv:
        try:
            _run_quietly(runtime.config.heartbeat_argv)
        except (CommandFailed, OSError) as error:
            errors.append(f"heartbeat: {error}")
    texts = tuple(warning.text for warning in warnings)
    return TickResult(tuple(tickets), tuple(checks), tuple(delivered), tuple(errors), warnings=texts)


def send_brief_when_due(runtime: Runtime, now: float | None = None) -> bool:
    if not runtime.config.brief_channel:
        return False
    moment = time.time() if now is None else now
    local = datetime.fromtimestamp(moment, ZoneInfo(runtime.config.brief_timezone))
    day = (local - timedelta(hours=runtime.config.brief_hour)).date().isoformat()
    if day in runtime.ledger.brief_days():
        return False
    return save_brief(runtime, day, moment)


def save_brief(runtime: Runtime, day: str, moment: float) -> bool:
    since = runtime.ledger.last_brief(moment) or moment - 86400
    live = {ticket.id for ticket in runtime.store.live_tickets()}
    brief = current_brief(runtime, since, moment, live)
    first, *rest = split_message(brief.text)
    parts = [first, *(part.replace(") ", f") [{day}] ", 1) for part in rest)]
    return runtime.ledger.save_brief(day, moment, runtime.config.brief_channel, parts, brief.shown)


def current_brief(runtime: Runtime, since: float, moment: float, live: Collection[str] = ()) -> Brief:
    settings = BriefSettings(runtime.config.stale_after_seconds, runtime.config.brief_timezone, runtime.command)
    held = _held_by_quota(runtime, moment)
    return build_brief(runtime.ledger, runtime.config.connectors, since, moment, settings, live, held)


def _held_by_quota(runtime: Runtime, moment: float) -> Held | None:
    gate = runtime.router.quota
    remaining = gate.holding(moment) if gate is not None else None
    if gate is None or remaining is None:
        return None
    tasks = tuple(task_label(ticket.id, ticket.goal) for ticket in runtime.store.queued_tickets(never_started=True))
    return Held(remaining, gate.floor, tasks)


def _raise_alerts(runtime: Runtime, errors: list[str], warnings: list[SourceWarning]) -> list[tuple[str, str, str]]:
    active = {_alert_key(error): chat_safe(error) for error in errors}
    active.update({warning.key: chat_safe(warning.text) for warning in warnings})
    channel = runtime.config.alerts_channel
    immediate = frozenset(warning.key for warning in warnings if warning.immediate)
    raised, resolved = runtime.store.sync_alerts(active, runtime.config.alert_after_seconds, channel, immediate)
    if not (raised or resolved):
        return []
    return runtime.router.relay(argv_sender(runtime.config.send_argv), only_channel=channel)
