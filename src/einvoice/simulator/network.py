"""La rete fiscale dietro il fornitore simulato.

Il fornitore riceve il file e lo passa alla rete. Cosa ne sia della fattura lo
decide :class:`~einvoice.mock.MockEnvironment`: le regole del paese, i codici di
scarto, i passi e i tempi sono quelli dell'ambiente di mock. Qui si aggiunge ciò
che un fornitore tiene per conto suo: con quale identificativo conosce il
documento e quante volte ne ha già raccontato lo stato.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from ..enums import NotificationType
from ..errors import EInvoiceError, ProviderConfigError
from ..formats.base import RenderedDocument
from ..mock.environment import MockEnvironment, MockSubmission
from ..mock.model import MockEvent
from ..mock.sdi import unwrap_p7m
from ..mock.token import MockToken, base36, network_id
from ..parsing import parse_invoice
from ..transport.base import STATUS_PENDING
from .ids import IdSource
from .scenarios import Plan

__all__ = ["SimulatedNetwork", "SimulatedDocument", "standard_of"]

#: Il nome della radice → il formato del pacchetto.
_ROOTS = {
    "FatturaElettronica": "fatturapa", "FatturaElettronicaSemplificata": "fatturapa",
    "Invoice": "ubl", "CreditNote": "ubl", "CrossIndustryInvoice": "cii",
    "Facturae": "facturae", "Faktura": "ksef", "RegFactuSistemaFacturacion": "verifactu",
}
_ROOT = re.compile(rb"<(?:[A-Za-z_][\w.\-]*:)?([A-Za-z_][\w.\-]*)[\s>/]")
#: Quanti documenti restano in memoria: un processo che gira per mesi non cresce.
_REMEMBER = 1000
#: Gli scenari del mock che si fermano prima dell'emissione.
_NOT_ISSUED = frozenset({"rejected", "unknown_recipient", "error"})


def standard_of(content: bytes, default: str = "") -> str:
    """Il formato di un file, dalla sua radice (anche dentro un ``.p7m``)."""
    found = _ROOT.search(unwrap_p7m(content[:65536]))
    name = found.group(1).decode("ascii", "replace") if found else ""
    return _ROOTS.get(name, default)


@dataclass
class SimulatedDocument:
    """Un documento come lo conosce il fornitore."""

    #: L'identificativo che il fornitore ha restituito.
    key: str
    submission: MockSubmission
    plan: Plan = field(default_factory=Plan)
    #: Quante letture dello stato non diranno ancora l'esito.
    pending_reads: int = 0
    #: Ciò che il servizio vuole ricordare (un numero di sessione, un nome).
    notes: dict[str, Any] = field(default_factory=dict)

    @property
    def content(self) -> bytes:
        return self.submission.content or b""

    @property
    def network_id(self) -> str:
        return self.submission.network_id

    @property
    def is_sdi(self) -> bool:
        return self.submission.workflow.network == "sdi"

    @property
    def rejected(self) -> bool:
        """La rete non l'ha preso: per il fisco la fattura non è stata emessa.

        Un cliente che la rifiuta è un'altra cosa: quella fattura c'è."""
        return self.submission.scenario in _NOT_ISSUED

    def number_and_date(self) -> tuple[str, str]:
        """Il numero e la data ISO della fattura; vuoti se il file non si legge."""
        try:
            invoice = parse_invoice(unwrap_p7m(self.content))
        except (EInvoiceError, ValueError):
            return "", ""
        return invoice.number or "", invoice.date.isoformat()


def _pending(event: MockEvent) -> MockEvent:
    return MockEvent(key="PEND", at=event.at, status=STATUS_PENDING,
                     native_status="In elaborazione", message="Il documento è in elaborazione.")


class SimulatedNetwork:
    """I documenti affidati a un fornitore simulato e la rete che li giudica."""

    def __init__(self, *, clock: Callable[[], datetime] | None = None,
                 ids: IdSource | str | None = None) -> None:
        self.environment = MockEnvironment(clock=clock)
        self.ids = ids if isinstance(ids, IdSource) else IdSource(ids or "einvoice")
        self.documents: dict[str, SimulatedDocument] = {}

    def now(self) -> datetime:
        return self.environment.now()

    def submit(self, content: bytes, *, filename: str, plan: Plan, standard: str = "",
               country: str | None = None, b2g: bool = False) -> MockSubmission:
        """Passa il file alla rete e ne restituisce il percorso.

        ``plan`` porta l'esito chiesto e il passo dei tempi. Con ``auto``
        decide il documento, anche col segno ``[mock:…]`` scritto dentro.
        """
        rendered = RenderedDocument(standard=standard_of(content, standard) or standard,
                                    content=content, mime="application/xml", filename=filename)
        return self._distinct(self.environment.submit(
            rendered, country=country, b2g=b2g, step=plan.step,
            scenario=None if plan.outcome == "auto" else plan.outcome))

    def _distinct(self, submission: MockSubmission) -> MockSubmission:
        """Lo stesso file mandato due volte sono due trasmissioni, e la rete dà un
        numero a ognuna. Il mock ricava il numero dal contenuto: qui si passa al
        successivo ancora libero."""
        taken = {document.network_id for document in self.documents.values()}
        while submission.network_id in taken:
            token = MockToken.decode(submission.provider_id)
            token = replace(token, seed=base36(int(token.seed, 36) + 1))
            submission.network_id = network_id(token.workflow, token.seed, token.submitted_at,
                                               token.extra)
            submission.provider_id = token.encode()
        return submission

    def remember(self, key: str, submission: MockSubmission, plan: Plan,
                 **notes: Any) -> SimulatedDocument:
        """Il fornitore prende in carico il documento con un suo identificativo.

        Dove l'identificativo è il nome del file, lo stesso nome mandato due
        volte sono due documenti: il primo resta quello che si trova con
        :meth:`find`, e l'elenco li ha tutti e due.
        """
        document = SimulatedDocument(key=key, submission=submission, plan=plan,
                                     pending_reads=plan.pending_reads, notes=notes)
        place, copies = key, 1
        while place in self.documents:
            copies += 1
            place = f"{key}#{copies}"
        self.documents[place] = document
        while len(self.documents) > _REMEMBER:
            del self.documents[next(iter(self.documents))]
        return document

    def find(self, key: str, token: MockToken | None = None) -> SimulatedDocument | None:
        """Il documento dietro un identificativo.

        ``token`` è lo stato letto dall'identificativo stesso: serve quando il
        documento è stato mandato da un altro processo.
        """
        known = self.documents.get(key)
        if known is not None or token is None:
            return known
        try:
            submission = self.environment.submission(token.encode())
        except ProviderConfigError:
            return None
        return SimulatedDocument(key=key, submission=submission)

    def events(self, document: SimulatedDocument) -> list[MockEvent]:
        """I passi già accaduti, senza contare una lettura."""
        return document.submission.events(self.now())

    def read(self, document: SimulatedDocument) -> list[MockEvent]:
        """I passi che una lettura dello stato racconta.

        Con ``late_acceptance`` le prime letture si fermano prima dell'esito.
        """
        events = self.events(document)
        if document.pending_reads <= 0 or not events:
            return events
        document.pending_reads -= 1
        return [*events[:1], _pending(events[0])]

    def notified(self, document: SimulatedDocument, *, every_step: bool = False) -> list[MockEvent]:
        """I passi che la rete comunica, nell'ordine e nel numero dello scenario.

        ``every_step`` aggiunge quelli senza una notifica fiscale (la presa in
        carico), per chi avvisa anche di quelli.
        """
        events = [e for e in self.events(document) if every_step or e.notification is not None]
        if document.plan.out_of_order:
            events.reverse()
        return [e for e in events for _ in range(document.plan.repeat)]


def is_customer_refusal(event: MockEvent) -> bool:
    """Il cliente ha detto no: la rete l'aveva accettata."""
    note = event.notification
    return (note is not None and not note.positive
            and note.type in (NotificationType.OUTCOME, NotificationType.CUSTOMER_OUTCOME))
