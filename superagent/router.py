from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from .domain import (
    HUMAN_FACING_REPORT_STATES,
    Admission,
    Assignment,
    Mandate,
    Report,
    ReportState,
    Strength,
    Ticket,
    TicketStatus,
    Trigger,
)
from .framing import frame_trigger, frame_untrusted
from .gate import RuleMode, Rules, SemanticRule, SourcePolicy, gate
from .ledger import assign_polled_item, available_for_dispatch
from .quota import QuotaGate
from .store import OutboxMessage, Store
from .worker import WorkerBackend, launch_worker

logger = logging.getLogger(__name__)

CHAT_WORD_LIMIT = 100
LABEL_WORDS = 6
MAX_ASSESS_BATCH = 20
ORDERED_RETRIES = 3
ASSESS_ATTEMPTS = 3
OFFER_VALID_SECONDS = 3600.0
_ATTACHMENT_TAG = re.compile(r"media:", re.IGNORECASE)
_DIRECTIVE_OPENING = re.compile(r"\[(?=\[)")
_MENTION = re.compile(r"@(?=everyone|here)|<(?=[@#])")
_TAG_OPENER = re.compile(r"<(?=[/!a-z])", re.IGNORECASE)
_LINK_SCHEME = re.compile(
    r"(?<![a-z0-9+.-])(?:[a-z0-9+.-]+:(?=[/\\])|(?:https?|mailto|tel|sms|javascript|data|vbscript):(?!\u200b))",
    re.IGNORECASE,
)
_LINK_HOST = re.compile(r"(?<![a-z0-9+.-])([a-z0-9+.-]+:\u200b[/\\]*)([^/\\?#\s<]*)", re.IGNORECASE)
_BARE_DOT = re.compile(r"(?<!\u200b)\.")


PROJECT_NAME_LIMIT = 60


class Outcome(StrEnum):
    DISPATCHED = "dispatched"
    PASSED_THROUGH = "passed_through"
    CANDIDATE = "candidate"
    IGNORED = "ignored"
    DUPLICATE = "duplicate"
    ADMITTED = "admitted"


@dataclass(frozen=True)
class Disposition:
    outcome: Outcome
    reason: str
    ticket_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Assessment:
    trigger_id: str
    rule: str
    goal: str


Sender = Callable[[str, str], None]


class Assessor(Protocol):
    def assess(self, batch: Sequence[Trigger], rules: Sequence[SemanticRule]) -> Sequence[Assessment]: ...


class TicketEndedError(ValueError):
    pass


class NotAdmittedError(PermissionError):
    pass


class Router:
    def __init__(
        self,
        store: Store,
        rules: Rules,
        backend: WorkerBackend,
        max_running: int = 0,
        quota: QuotaGate | None = None,
    ) -> None:
        self.store = store
        self.rules = rules
        self.backend = backend
        self.max_running = max_running
        self.quota = quota

    def ingest(self, trigger: Trigger, *, auto_dispatch: bool = True, ledger_item: str = "") -> Disposition:
        with self.store.transaction() as connection:
            if ledger_item and not available_for_dispatch(connection, ledger_item):
                return Disposition(Outcome.IGNORED, "ledger item is not available for dispatch")
            result = self._record_ingest(trigger, auto_dispatch)
            if ledger_item and result.outcome is Outcome.DISPATCHED:
                assign_polled_item(connection, ledger_item, result.ticket_ids[0])
                self.store.enqueue_new_ticket(result.ticket_ids[0])
        if result.outcome is Outcome.DISPATCHED:
            self.start_worker(self.store.get_ticket(result.ticket_ids[0]))
        elif result.outcome is Outcome.PASSED_THROUGH and self.is_allowed(trigger):
            for ticket_id in result.ticket_ids:
                self._resume_if_waiting(self.store.get_ticket(ticket_id))
        return result

    def _record_ingest(self, trigger: Trigger, auto_dispatch: bool) -> Disposition:
        decision = gate(trigger, self.rules)
        if not self.store.record_trigger(trigger, decision.admission, decision.reason, self.rules.version):
            return Disposition(Outcome.DUPLICATE, "trigger already recorded")
        subscribers = [
            ticket_id
            for ticket_id in self.store.subscribers(trigger.thread)
            if self.store.get_ticket(ticket_id).mandate.source == trigger.source
        ]
        if subscribers and self._may_reach_workers(trigger):
            return self._pass_through(trigger, subscribers)
        if decision.admission is Admission.IGNORE:
            return Disposition(Outcome.IGNORED, decision.reason)
        if decision.admission is Admission.CANDIDATE:
            return Disposition(Outcome.CANDIDATE, decision.reason)
        if not auto_dispatch:
            return Disposition(Outcome.ADMITTED, decision.reason)
        self.store.mark_assessed(trigger.id, "dispatched")
        ticket, created = self._create_ticket(trigger, trigger.text, Strength.EXPLICIT)
        if not created:
            return Disposition(Outcome.DUPLICATE, "ticket already recorded", (ticket.id,))
        return Disposition(Outcome.DISPATCHED, decision.reason, (ticket.id,))

    def dispatch(self, trigger_id: str, goal: str, project: str = "") -> Ticket:
        with self.store.transaction():
            trigger = self._admitted_trigger(trigger_id)
            if not self.store.claim_offered_trigger(trigger_id, "dispatched", OFFER_VALID_SECONDS):
                existing = self.store.ticket_for_trigger(trigger_id)
                if existing is not None and self.store.assessment_of(trigger_id) == "dispatched":
                    return existing
                raise NotAdmittedError(f"trigger {trigger_id} was already used or is not an offered request")
            ticket, created = self._create_ticket(trigger, goal, Strength.EXPLICIT, project_name(project))
        if created:
            self.start_worker(ticket)
        return ticket

    def forward(self, trigger_id: str, ticket_id: str) -> Ticket:
        trigger, ticket = self._claim_for_ticket(trigger_id, ticket_id, f"forwarded to {ticket_id}")
        self.store.add_input(ticket_id, f"{trigger.source}:{trigger.actor}", frame_trigger(trigger), trusted=True)
        self._resume_if_waiting(ticket)
        return self.store.get_ticket(ticket_id)

    def answer(self, ticket_id: str, text: str, by: str) -> Ticket:
        ticket = self.store.get_ticket(ticket_id)
        if ticket.status is TicketStatus.ENDED:
            raise ValueError(f"ticket {ticket_id} has ended, dispatch a new one")
        self.store.add_input(ticket_id, by, frame_untrusted(f"panel answer from {by}", text), trusted=True)
        self._resume_if_waiting(ticket)
        return self.store.get_ticket(ticket_id)

    def cancel_from(self, trigger_id: str, ticket_id: str) -> Ticket:
        trigger, _ = self._claim_for_ticket(trigger_id, ticket_id, f"cancelled {ticket_id}")
        return self.cancel(ticket_id, trigger.actor or trigger.source)

    def cancel(self, ticket_id: str, by: str) -> Ticket:
        ticket = self.store.get_ticket(ticket_id)
        if ticket.status is TicketStatus.ENDED:
            raise TicketEndedError(f"ticket {ticket_id} has already ended")
        self.store.end_ticket(ticket_id)
        label = task_label(ticket.id, ticket.goal)
        self.store.queue_message(ticket.id, ticket.channel, chat_safe(shorten(f"Cancelled {label} by {by}")))
        for assignment in self.store.running_assignments():
            if assignment.ticket_id == ticket_id and self.store.end_assignment(assignment.id):
                self.backend.stop(assignment)
        return self.store.get_ticket(ticket_id)

    def _claim_for_ticket(self, trigger_id: str, ticket_id: str, assessment: str) -> tuple[Trigger, Ticket]:
        trigger = self._admitted_trigger(trigger_id)
        ticket = self.store.get_ticket(ticket_id)
        if ticket.status is TicketStatus.ENDED:
            raise ValueError(f"ticket {ticket_id} has ended, dispatch a new one")
        same_person = (
            bool(trigger.actor) and trigger.source == ticket.mandate.source and trigger.actor == ticket.mandate.actor
        )
        if trigger.channel != ticket.channel and not same_person:
            raise NotAdmittedError(f"trigger {trigger_id} comes from another conversation and another person")
        if not self.store.claim_offered_trigger(trigger_id, assessment, OFFER_VALID_SECONDS):
            raise NotAdmittedError(f"trigger {trigger_id} was already used or is not an offered request")
        return trigger, ticket

    def assess_candidates(self, assessor: Assessor) -> list[Ticket]:
        batch = self.store.pending_candidates(MAX_ASSESS_BATCH)
        active_rules = list(self.rules.semantic)
        if not batch:
            return []
        try:
            decided = assessor.assess(batch, active_rules)
        except Exception:
            self.store.record_assessment_failure([trigger.id for trigger in batch], ASSESS_ATTEMPTS)
            raise
        assessments = {item.trigger_id: item for item in decided}
        modes = {rule.name: rule.mode for rule in active_rules}
        tickets: list[Ticket] = []
        for trigger in batch:
            assessment = assessments.get(trigger.id)
            if assessment is None:
                self.store.mark_assessed(trigger.id, "quiet")
                continue
            if modes.get(assessment.rule) is not RuleMode.ACT:
                self.store.mark_assessed(trigger.id, f"recorded by {assessment.rule}: {assessment.goal}")
                continue
            with self.store.transaction():
                self.store.mark_assessed(trigger.id, f"accepted by {assessment.rule}")
                ticket, created = self._create_ticket(trigger, assessment.goal, Strength.INFERRED)
            if created:
                self.start_worker(ticket)
            tickets.append(ticket)
        return tickets

    def relay(self, send: Sender | None = None, only_channel: str = "") -> list[tuple[str, str, str]]:
        self.store.move_to_outbox(_render_report, _render_escalation)
        delivered: list[tuple[str, str, str]] = []
        held: set[str] = set()
        backing_off: dict[str, list[OutboxMessage]] = {}
        for message in self.store.pending_outbox():
            if message.channel in held or (only_channel and message.channel != only_channel):
                continue
            if not message.due:
                if message.attempts < ORDERED_RETRIES:
                    held.add(message.channel)
                else:
                    backing_off.setdefault(message.channel, []).append(message)
                continue
            for earlier in backing_off.pop(message.channel, []):
                self._deliver(earlier, send, delivered)
            if not self._deliver(message, send, delivered) and message.attempts + 1 < ORDERED_RETRIES:
                held.add(message.channel)
        return delivered

    def _deliver(self, message: OutboxMessage, send: Sender | None, delivered: list[tuple[str, str, str]]) -> bool:
        if not self.store.is_pending(message.seq):
            return True
        if send is not None:
            try:
                send(message.channel, message.text)
            except Exception as error:
                self.store.record_send_failure(message.seq, str(error))
                logger.warning("send to %s failed, retrying later: %s", message.channel, error)
                return False
        self.store.mark_sent(message.seq)
        delivered.append((message.ticket_id, message.channel, message.text))
        return True

    def status(self) -> list[dict[str, str]]:
        lines = []
        for ticket in self.store.live_tickets():
            reports = self.store.ticket_reports(ticket.id)
            lines.append(
                {
                    "ticket": ticket.id,
                    "goal": shorten(ticket.goal),
                    "status": ticket.status.value,
                    "state": self._state(ticket, reports),
                    "question": reports[-1].question if reports and ticket.status is TicketStatus.WAITING else "",
                }
            )
        return lines

    def _state(self, ticket: Ticket, reports: list[Report]) -> str:
        if self.store.is_queued(ticket.id):
            return "queued"
        return reports[-1].state.value if reports else "starting"

    def is_allowed(self, trigger: Trigger) -> bool:
        rules = self.rules.sources.get(trigger.source)
        return rules is not None and trigger.actor in rules.allow

    def start_worker(self, ticket: Ticket, *, restart: bool = False, from_queue: bool = False) -> Assignment | None:
        created = self.store.create_assignment(
            ticket.id,
            self.max_running,
            self._queued_text(ticket),
            restart=restart,
            held_text=self._held_text(ticket),
            from_queue=from_queue,
        )
        if created is None:
            return None
        return self._launch(ticket, *created)

    def start_queued(self) -> list[Assignment]:
        started = []
        holding = self.quota is not None and self.quota.holding() is not None
        for ticket in self.store.queued_tickets():
            assignment = self.start_worker(ticket, from_queue=True)
            if assignment is None and holding:
                continue
            if assignment is None:
                break
            started.append(assignment)
        return started

    def _queued_text(self, ticket: Ticket) -> str:
        running = f"{self.max_running} worker is" if self.max_running == 1 else f"{self.max_running} workers are"
        label = task_label(ticket.id, ticket.goal)
        return chat_safe(shorten(f"Queued {label}: {running} already running, it starts when one finishes"))

    def _held_text(self, ticket: Ticket) -> str:
        quota = self.quota
        remaining = quota.holding() if quota is not None else None
        if quota is None or remaining is None:
            return ""
        label = task_label(ticket.id, ticket.goal)
        under = f"the Claude quota is at {remaining:.0f}%, under the {quota.floor:g}% floor"
        return chat_safe(shorten(f"Queued {label}: {under}, it starts when it's back above"))

    def _launch(self, ticket: Ticket, assignment: Assignment, token: str) -> Assignment:
        pending = self.store.pending_inputs(ticket.id)
        reports = self.store.ticket_reports(ticket.id)
        parts = [text for _, _, text, _ in pending]
        if reports:
            last = reports[-1]
            history = f"{last.summary}\nIt asked: {last.question}" if last.question else last.summary
            parts.insert(0, frame_untrusted("what the last worker reported", history, keep_tail=True))
        launch_worker(
            self.backend,
            ticket,
            assignment,
            token,
            "\n".join(parts),
            register_pid=lambda pid: self.store.set_assignment_pid(assignment.id, pid),
        )
        self.store.mark_inputs_delivered([seq for seq, _, _, _ in pending])
        return self.store.get_assignment(assignment.id)

    def _admitted_trigger(self, trigger_id: str) -> Trigger:
        trigger = self.store.get_trigger(trigger_id)
        if trigger is None:
            raise NotAdmittedError(f"unknown trigger: {trigger_id}")
        if self.store.admission_of(trigger_id) is not Admission.ACT:
            raise NotAdmittedError(f"trigger {trigger_id} was not admitted by the gate")
        if gate(trigger, self.rules).admission is not Admission.ACT:
            raise NotAdmittedError(f"trigger {trigger_id} is no longer allowed by the current rules")
        return trigger

    def _create_ticket(self, trigger: Trigger, goal: str, strength: Strength, project: str = "") -> tuple[Ticket, bool]:
        mandate = Mandate(self.rules.version, goal, strength, trigger.actor, trigger.source, trigger.id)
        source = self.rules.sources.get(trigger.source)
        channel = source.notify if source is not None and source.notify else trigger.channel
        return self.store.create_ticket(goal, mandate, channel, trigger.thread, project)

    def _pass_through(self, trigger: Trigger, subscribers: list[str]) -> Disposition:
        framed = frame_trigger(trigger)
        trusted = self.is_allowed(trigger)
        for ticket_id in subscribers:
            self.store.add_input(ticket_id, f"{trigger.source}:{trigger.actor}", framed, trusted=trusted)
        self.store.mark_assessed(trigger.id, "passed through")
        return Disposition(Outcome.PASSED_THROUGH, "thread has a live subscriber", tuple(subscribers))

    def _resume_if_waiting(self, ticket: Ticket) -> None:
        resumed = self.store.resume_waiting_ticket(
            ticket.id, self.max_running, self._queued_text(ticket), held_text=self._held_text(ticket)
        )
        if resumed is not None:
            self._launch(ticket, *resumed)

    def _may_reach_workers(self, trigger: Trigger) -> bool:
        rules = self.rules.sources.get(trigger.source)
        if rules is None or rules.policy is SourcePolicy.IGNORE or trigger.is_bot:
            return False
        return self.is_allowed(trigger) or rules.pass_strangers


def project_name(value: str) -> str:
    name = value.strip().rstrip("/").rsplit("/", 1)[-1].strip()
    return name if len(name) <= PROJECT_NAME_LIMIT and name.isprintable() else ""


def chat_safe(text: str) -> str:
    quiet = _MENTION.sub(lambda match: match.group(0)[0] + "\u200b" + match.group(0)[1:], plain_links(text))
    return _DIRECTIVE_OPENING.sub("[ ", _ATTACHMENT_TAG.sub("media ", quiet))


def plain_links(text: str) -> str:
    unlinked = _LINK_SCHEME.sub("\\g<0>\u200b", _TAG_OPENER.sub("<\u200b", text.replace("](", "] (")))
    return _LINK_HOST.sub(lambda match: match[1] + _BARE_DOT.sub("\u200b.", match[2]), unlinked)


def shorten(text: str, limit: int = CHAT_WORD_LIMIT) -> str:
    words = text.split()
    return text if len(words) <= limit else " ".join(words[:limit]) + " ..."


def task_label(ticket_id: str, goal: str) -> str:
    return f"[{shorten(goal, LABEL_WORDS)} · {ticket_id}]"


def _render_report(report: Report, goal: str) -> str | None:
    if report.state not in HUMAN_FACING_REPORT_STATES:
        return None
    text = report.question if report.question else report.summary
    prefix = "Done" if report.state is ReportState.READY else report.state.value.capitalize()
    return chat_safe(shorten(f"{prefix} {task_label(report.ticket_id, goal)}: {text}"))


def _render_escalation(reason: str, ticket_id: str, goal: str) -> str:
    return chat_safe(shorten(f"Needs you {task_label(ticket_id, goal)}: {reason}"))
