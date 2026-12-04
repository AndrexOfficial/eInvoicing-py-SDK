import pytest

from einvoice import InvoiceState, Lifecycle, Notification, NotificationType
from einvoice.errors import IllegalTransition


def test_initial_state_and_audit():
    lc = Lifecycle()
    assert lc.state == InvoiceState.DRAFT
    assert len(lc.events) == 1


def test_valid_path():
    lc = Lifecycle()
    lc.transition(InvoiceState.VALIDATED)
    lc.transition(InvoiceState.QUEUED)
    lc.transition(InvoiceState.SENT)
    assert lc.state == InvoiceState.SENT
    assert [e.state for e in lc.events][-1] == InvoiceState.SENT


def test_illegal_transition_raises():
    lc = Lifecycle()
    with pytest.raises(IllegalTransition):
        lc.transition(InvoiceState.SENT)  # DRAFT → SENT not allowed


def test_apply_notification_delivers():
    lc = Lifecycle()
    lc.transition(InvoiceState.VALIDATED)
    lc.transition(InvoiceState.QUEUED)
    lc.transition(InvoiceState.SENT)
    lc.apply(Notification(type=NotificationType.DELIVERED, sdi_id="SDI123"))
    assert lc.state == InvoiceState.DELIVERED
    trail = lc.audit_trail()
    assert trail[-1]["state"] == "delivered"


def test_outcome_negative_rejects():
    lc = Lifecycle()
    for s in (InvoiceState.VALIDATED, InvoiceState.QUEUED, InvoiceState.SENT, InvoiceState.DELIVERED):
        lc.transition(s)
    lc.apply(Notification(type=NotificationType.CUSTOMER_OUTCOME, positive=False))
    assert lc.state == InvoiceState.REJECTED


# ── 0.11.0: la rete si ripete, arriva tardi e fuori ordine ─────────────────


def _sent() -> Lifecycle:
    return Lifecycle(InvoiceState.SENT)


def test_a_repeated_receipt_is_recorded_and_changes_nothing():
    from datetime import UTC, datetime

    lc = _sent()
    when = datetime(2026, 12, 1, 10, 5, tzinfo=UTC)
    lc.apply(Notification(type=NotificationType.DELIVERED, at=when))
    lc.apply(Notification(type=NotificationType.DELIVERED, at=when))
    lc.apply(Notification(type=NotificationType.DELIVERED, at=when))

    assert lc.state == InvoiceState.DELIVERED
    ignored = [e for e in lc.audit_trail() if e.get("ignored")]
    # Read three times, it is still one fact.
    assert len(ignored) == 1 and ignored[0]["state"] == "delivered"


def test_a_notification_never_takes_a_document_backwards():
    """A generic acknowledgement after the delivery, a delivery receipt after a
    rejection: each used to raise IllegalTransition and stop reconciliation on
    exactly the documents with a complicated history."""
    lc = _sent()
    lc.apply(Notification(type=NotificationType.DELIVERED))
    lc.apply(Notification(type=NotificationType.RECEIPT, message="presa in carico"))
    assert lc.state == InvoiceState.DELIVERED

    rejected = _sent()
    rejected.apply(Notification(type=NotificationType.REJECTED, message="[00404] Fattura duplicata"))
    rejected.apply(Notification(type=NotificationType.DELIVERED))
    assert rejected.state == InvoiceState.REJECTED
    assert rejected.audit_trail()[-1]["ignored"] is True


def test_a_refusal_can_follow_a_failed_delivery():
    """The delivery receipt in between may never have reached us."""
    lc = _sent()
    lc.apply(Notification(type=NotificationType.NOT_DELIVERED))
    lc.apply(Notification(type=NotificationType.OUTCOME, positive=False, message="rifiutata"))
    assert lc.state == InvoiceState.REJECTED


def test_transition_itself_stays_strict():
    """What WE ask for must be legal: only the network gets the benefit of the doubt."""
    lc = _sent()
    lc.apply(Notification(type=NotificationType.DELIVERED))
    with pytest.raises(IllegalTransition):
        lc.transition(InvoiceState.SENT)


def test_an_ordinary_trail_does_not_grow_a_new_key():
    lc = _sent()
    lc.apply(Notification(type=NotificationType.DELIVERED))
    assert all("ignored" not in e for e in lc.audit_trail())
