"""Le notifiche di Basware: che cosa vogliono dire e di quale documento parlano.

Fonte, letta il 2026-12-26: https://web.archive.org/web/20250117085442/https://network-developer.basware.com/api/
(«Notification details», «Notifications»).
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ...enums import NotificationType
from .._hub_inbound import moment
from ..base import (
    STATUS_ACCEPTED,
    STATUS_DELIVERED,
    STATUS_NOT_DELIVERED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
)

__all__ = ["ANSWERS", "INVOICES", "KINDS", "WORDS", "Word", "both", "in_order", "is_outcome", "latest", "said",
           "written_at"]

#: ``documentType`` → ``resourceType``. La documentazione scrive sempre «CreditNode».
KINDS = {"Invoice": "Invoice", "CreditNote": "CreditNode"}
INVOICES = frozenset({*KINDS, *KINDS.values()})


@dataclass(frozen=True)
class Word:
    """Che cosa dice un ``actionCode`` a chi ha mandato il documento."""

    status: str
    kind: NotificationType
    positive: bool = True
    #: Fra le notifiche di un documento vale la più pesante, poi la più recente: la risposta del cliente (2), la
    #: fine della consegna (1), ciò che è in corso (0).
    weight: int = 0


WORDS = {
    "ReceivedForProcessing": Word(STATUS_SUBMITTED, NotificationType.RECEIPT),
    "DeliveryDelayed": Word(STATUS_PENDING, NotificationType.RECEIPT),
    "Delivered": Word(STATUS_DELIVERED, NotificationType.DELIVERED, weight=1),
    "Undelivered": Word(STATUS_NOT_DELIVERED, NotificationType.NOT_DELIVERED, weight=1),
    "InvalidContent": Word(STATUS_REJECTED, NotificationType.REJECTED, weight=1),
    "DocumentRejected": Word(STATUS_REJECTED, NotificationType.OUTCOME, positive=False, weight=2),
    **dict.fromkeys(("DocumentAccepted", "ReadyForPayment", "TransferredToPayment", "PaymentInitiated", "Paid"),
                    Word(STATUS_ACCEPTED, NotificationType.OUTCOME, weight=2)),
}
#: ``actionCode`` di una risposta → ``responseCode`` e ``description``, con le parole della documentazione.
ANSWERS = {
    "DocumentAccepted": ("BusinessAccept", "The recipient has accepted the business document"),
    "DocumentRejected": ("BusinessReject", "The recipient has rejected the business document"),
}


def is_outcome(notice: Mapping[str, Any], bum_id: str = "") -> bool:
    """La notifica è l'esito di una fattura inviata; di quella, se ``bum_id`` c'è."""
    return (notice.get("actionCode") in WORDS and notice.get("resourceType") in INVOICES
            and bool(notice.get("resourceId")) and bum_id in ("", notice["resourceId"]))


def written_at(notice: Mapping[str, Any]) -> datetime | None:
    """Quando è stata scritta: millisecondi dal 1970, come testo."""
    return moment(notice.get("notificationCreated"))


def _order(notice: Mapping[str, Any]) -> datetime:
    return written_at(notice) or datetime.min.replace(tzinfo=UTC)


def in_order(notices: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Dalla più vecchia."""
    return sorted(notices, key=_order)


def latest(notices: Iterable[dict[str, Any]], bum_id: str) -> dict[str, Any] | None:
    """La notifica che dice a che punto è un documento inviato. Di due dello stesso istante vale l'ultima della
    coda."""
    return max(reversed([one for one in notices if is_outcome(one, bum_id)]), default=None,
               key=lambda one: (WORDS[one["actionCode"]].weight, _order(one)))


def said(notice: Mapping[str, Any]) -> str:
    return ": ".join(dict.fromkeys(str(notice[name]).strip() for name in ("description", "detailedDescription")
                                   if notice.get(name)))


def both(notice: Mapping[str, Any]) -> str:
    """I due identificativi di una notifica: del documento di cui parla, e suo."""
    return f"{notice.get('resourceId') or ''}/{notice.get('acknowledgementId') or ''}"
