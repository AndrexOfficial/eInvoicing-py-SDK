"""Unified invoice lifecycle — a single channel-agnostic state machine plus an
append-only audit trail and normalized notifications (esiti).

The platform owns one :class:`Lifecycle` per document. Transitions are
validated, every change is recorded as a :class:`LifecycleEvent`, and incoming
provider/SDI/PEPPOL notifications are normalized to :class:`Notification` and
applied uniformly — so audit, reconciliation and reporting don't care which
channel the document went through.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime

from .enums import InvoiceState, NotificationType
from .errors import IllegalTransition, ValidationError

# Allowed transitions. Kept deliberately permissive on the "outcome" edges
# (SENT can go to any SDI outcome) and strict on the build-up edges.
_ALLOWED: dict[InvoiceState, set[InvoiceState]] = {
    InvoiceState.DRAFT: {InvoiceState.VALIDATED, InvoiceState.CANCELLED, InvoiceState.FAILED},
    InvoiceState.VALIDATED: {InvoiceState.SIGNED, InvoiceState.QUEUED, InvoiceState.FAILED, InvoiceState.CANCELLED},
    InvoiceState.SIGNED: {InvoiceState.QUEUED, InvoiceState.FAILED},
    InvoiceState.QUEUED: {InvoiceState.SENT, InvoiceState.FAILED},
    InvoiceState.SENT: {
        InvoiceState.DELIVERED, InvoiceState.ACCEPTED, InvoiceState.REJECTED,
        InvoiceState.NOT_DELIVERED, InvoiceState.FAILED,
    },
    InvoiceState.DELIVERED: {InvoiceState.ACCEPTED, InvoiceState.REJECTED, InvoiceState.ARCHIVED},
    # REJECTED: a customer refusal can follow a delivery whose own receipt never
    # reached us — the outcome edges are permissive on purpose.
    InvoiceState.NOT_DELIVERED: {
        InvoiceState.DELIVERED, InvoiceState.ACCEPTED, InvoiceState.REJECTED, InvoiceState.ARCHIVED,
    },
    InvoiceState.ACCEPTED: {InvoiceState.ARCHIVED},
    InvoiceState.REJECTED: {InvoiceState.DRAFT, InvoiceState.ARCHIVED},
    InvoiceState.FAILED: {InvoiceState.QUEUED, InvoiceState.DRAFT, InvoiceState.CANCELLED},
    InvoiceState.ARCHIVED: set(),
    InvoiceState.CANCELLED: set(),
}

# Which state a normalized notification drives the document to.
_NOTIF_STATE: dict[NotificationType, InvoiceState] = {
    NotificationType.DELIVERED: InvoiceState.DELIVERED,
    NotificationType.REJECTED: InvoiceState.REJECTED,
    NotificationType.NOT_DELIVERED: InvoiceState.NOT_DELIVERED,
    NotificationType.DEADLINE_PASSED: InvoiceState.ACCEPTED,
    NotificationType.RECEIPT: InvoiceState.SENT,
}

#: Dove porta uno stato letto dal fornitore (``TransportStatus.status``). ``None``:
#: il documento è partito e non c'è altro da sapere.
_STATUS_STATE: dict[str, InvoiceState | None] = {
    "exported": None, "submitted": None, "pending": None, "unknown": None,
    "delivered": InvoiceState.DELIVERED,
    "accepted": InvoiceState.ACCEPTED,
    "rejected": InvoiceState.REJECTED,
    "not_delivered": InvoiceState.NOT_DELIVERED,
    "error": InvoiceState.FAILED,
}


@dataclass
class Notification:
    """A normalized delivery outcome from any channel."""

    type: NotificationType
    positive: bool = True             # for OUTCOME / CUSTOMER_OUTCOME (esito)
    sdi_id: str | None = None
    message: str | None = None
    at: datetime | None = None
    raw: dict = field(default_factory=dict)
    #: Di quale fattura parla: il valore che ``transmit`` ha restituito in
    #: ``SubmissionResult.provider_id``. ``None`` = la notifica non lo porta.
    provider_id: str | None = None

    def target_state(self) -> InvoiceState:
        if self.type in (NotificationType.OUTCOME, NotificationType.CUSTOMER_OUTCOME):
            return InvoiceState.ACCEPTED if self.positive else InvoiceState.REJECTED
        return _NOTIF_STATE.get(self.type, InvoiceState.SENT)


@dataclass
class LifecycleEvent:
    """Un passaggio nella vita di una fattura: lo stato, quando, chi l'ha causato."""

    state: InvoiceState
    at: datetime
    detail: str | None = None
    actor: str | None = None
    #: A notification that arrived and did NOT move the document (a duplicate, a
    #: late one, one that would have taken it backwards). It is kept in the
    #: trail because it happened; ``state`` is the state the document stayed in.
    ignored: bool = False

    def to_dict(self) -> dict:
        d = asdict(self)
        d["state"] = self.state.value
        d["at"] = self.at.isoformat()
        if not self.ignored:
            # The key only appears when it says something: trails written
            # before it existed keep reading the same.
            del d["ignored"]
        return d


class Lifecycle:
    """State machine + append-only audit trail for one document."""

    def __init__(self, state: InvoiceState = InvoiceState.DRAFT):
        self.state = state
        self.events: list[LifecycleEvent] = [
            LifecycleEvent(state, datetime.now(UTC), "created")
        ]

    def can(self, to: InvoiceState) -> bool:
        return to in _ALLOWED.get(self.state, set())

    def transition(
        self, to: InvoiceState, detail: str | None = None, *,
        actor: str | None = None, at: datetime | None = None,
    ) -> Lifecycle:
        if to == self.state:
            return self
        if not self.can(to):
            raise IllegalTransition(
                f"Transizione non consentita: {self.state.value} → {to.value}"
            )
        self.state = to
        self.events.append(LifecycleEvent(to, at or datetime.now(UTC), detail, actor))
        return self

    def apply(self, notification: Notification, *, actor: str | None = None) -> Lifecycle:
        """Advance from an incoming notification — or record that it did not.

        :meth:`transition` is strict because it is what *we* ask for: an illegal
        one is a bug in the caller. A notification is what the *network* says,
        and the network repeats itself, delivers late and out of order: the
        attestation that follows a failed delivery, a delivery receipt arriving
        after the customer's outcome, the same receipt downloaded twice. None of
        that is an error, and raising on it stopped reconciliation on the very
        documents that needed it — the ones with a complicated history.

        So a notification that cannot move the document forward is recorded in
        the trail as ``ignored`` and the state stays where it is. Nothing is
        lost, and nothing goes backwards.
        """
        target = notification.target_state()
        detail = notification.message or notification.type.value
        if target != self.state and self.can(target):
            return self.transition(target, detail=detail, actor=actor, at=notification.at)
        note = f"{notification.type.value}: {detail}" if notification.message else notification.type.value
        # The same receipt read twice (a host that polls) is one fact, not two:
        # with a timestamp to recognise it by, it is recorded once.
        seen = notification.at is not None and any(
            e.ignored and e.detail == note and e.at == notification.at for e in self.events)
        if not seen:
            self.events.append(LifecycleEvent(
                self.state, notification.at or datetime.now(UTC), note, actor, ignored=True))
        return self

    def apply_status(self, status: str, detail: str | None = None, *,
                     actor: str | None = None) -> Lifecycle:
        """Avanza con lo stato letto dal fornitore, per chi non riceve notifiche.

        ``status`` è quello di ``SubmissionResult`` e di ``TransportStatus``::

            answer = await transport.fetch_status(provider_id)
            lifecycle.apply_status(answer.status, answer.message)

        Una risposta che non dice niente di nuovo, o che porterebbe indietro, non
        sposta il documento e non lascia righe nel percorso: un lavoro periodico
        riceve la stessa risposta molte volte.

        :raises ValidationError: una parola che non è fra gli stati del pacchetto.
        """
        if status not in _STATUS_STATE:
            raise ValidationError(f"Stato di un invio non riconosciuto: {status!r}. Gli stati sono "
                                  f"{', '.join(_STATUS_STATE)}")
        target = _STATUS_STATE[status]
        if target is not None and self.can(target):
            self.transition(target, detail or status, actor=actor)
        return self

    @property
    def is_terminal(self) -> bool:
        return not _ALLOWED.get(self.state, set())

    def audit_trail(self) -> list[dict]:
        return [e.to_dict() for e in self.events]
