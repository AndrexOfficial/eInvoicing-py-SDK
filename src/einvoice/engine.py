"""Multichannel e-invoicing engine.

Ties the three layers together for one document:

    validate → render (country format) → [sign] → transmit (channel) →
    [archive] → advance the unified state machine + audit trail.

Pick the format and channel independently:

    engine = EInvoiceEngine(
        renderer=get_renderer("fatturapa"),     # or "ubl" for PEPPOL
        transport=get_transport("aruba", cfg),  # or "peppol", "file", …
        archive=FileArchive("/var/einvoice"),   # optional conservazione/audit
    )
    result = await engine.process(invoice)
    result.lifecycle.state        # → sent / delivered / accepted / rejected …
    result.lifecycle.audit_trail()

Se l'esito dell'invio è sconosciuto, :class:`~einvoice.errors.OutcomeUnknown`
porta in ``attempt`` il documento partito e il ciclo di vita, che servono a
riprendere con ``transport.recover``. Se dopo l'invio non riesce l'archivio, il
risultato torna lo stesso, con il motivo in ``archive_error``.
"""
from __future__ import annotations

import asyncio
import copy
import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from .enums import InvoiceState
from .errors import OutcomeUnknown
from .formats.base import InvoiceRenderer, RenderedDocument
from .lifecycle import Lifecycle, LifecycleEvent, Notification
from .models import Invoice
from .transport._guard import counted
from .transport.base import (
    STATUS_ACCEPTED,
    STATUS_DELIVERED,
    STATUS_ERROR,
    STATUS_NOT_DELIVERED,
    STATUS_REJECTED,
    STATUS_UNKNOWN,
    ArchiveStore,
    Signer,
    SubmissionResult,
    Transport,
    may_have_left,
)

_LOG = logging.getLogger("einvoice.engine")

# transport status → lifecycle target after SENT.
_STATUS_STATE = {
    STATUS_DELIVERED: InvoiceState.DELIVERED,
    STATUS_ACCEPTED: InvoiceState.ACCEPTED,
    STATUS_REJECTED: InvoiceState.REJECTED,
    STATUS_NOT_DELIVERED: InvoiceState.NOT_DELIVERED,
}


@dataclass
class EngineResult:
    """Che cosa è successo a una fattura: il file, l'invio, il ciclo di vita."""

    rendered: RenderedDocument
    submission: SubmissionResult
    lifecycle: Lifecycle
    archive_ref: str | None = None
    #: Perché il documento, già inviato, non è nell'archivio. Si ritenta con
    #: ``archive.store(result.document, invoice, result=result.submission)``: la
    #: fattura è partita e non va rimandata.
    archive_error: Exception | None = None

    @property
    def document(self) -> RenderedDocument:
        """Il documento da conservare: quello partito. È ``rendered``, tranne dove
        il fornitore ne scrive uno suo: Fatture in Cloud l'XML, Exact l'XML o un PDF,
        bexio e SmartBill un PDF. Un PDF prende il nome di ``rendered`` con ``.pdf``."""
        # Un adattatore scritto fuori dal pacchetto può non avere questo campo.
        sent = getattr(self.submission, "transmitted", None)
        if sent is None:
            return self.rendered
        if not sent.startswith(b"%PDF") or self.rendered.mime == "application/pdf":
            return replace(self.rendered, content=sent)
        name = self.rendered.filename
        return replace(self.rendered, content=sent, mime="application/pdf",
                       filename=f"{name.rpartition('.')[0] or name}.pdf")


def _for_channel(renderer: InvoiceRenderer, transport: Transport) -> InvoiceRenderer:
    """``renderer`` col trasmittente che il canale impone (Aruba), quando chi
    chiama non ne ha scelto uno. Quello passato resta com'era."""
    imposed = getattr(transport, "transmitter", None)
    if imposed is None or getattr(renderer, "transmitter", "") is not None:
        return renderer
    adapted = copy.copy(renderer)
    adapted.transmitter = imposed  # type: ignore[attr-defined]
    return adapted


class EInvoiceEngine:
    """Da una fattura al suo invio: la convalida, la scrive, la firma, la manda,
    la archivia e ne segue gli esiti."""

    def __init__(
        self,
        renderer: InvoiceRenderer,
        transport: Transport,
        *,
        signer: Signer | None = None,
        archive: ArchiveStore | None = None,
    ):
        self.renderer = _for_channel(renderer, transport)
        self.transport = transport
        self.signer = signer
        self.archive = archive

    async def process(self, invoice: Invoice, *, lifecycle: Lifecycle | None = None) -> EngineResult:
        """Il giro intero di una fattura.

        Un'eccezione vuol dire che non è partita, tranne
        :class:`~einvoice.errors.OutcomeUnknown`: può essere arrivata, e si riprende
        con ``transport.recover``. Un archivio che non risponde è in
        ``archive_error``. Chi interrompe l'invio (``asyncio.wait_for``, una
        richiesta web annullata) legge nel ``lifecycle`` che ha passato se la
        fattura può essere partita.
        """
        lc = lifecycle or Lifecycle()

        invoice.validate()
        lc.transition(InvoiceState.VALIDATED, f"validato ({self.renderer.standard})")

        rendered = self.renderer.render(invoice)

        if self.signer is not None:
            content, fname = self.signer.sign(rendered.content, filename=rendered.filename)
            rendered = replace(rendered, content=content, filename=fname)
            lc.transition(InvoiceState.SIGNED, "firmato")

        lc.transition(InvoiceState.QUEUED, f"in coda ({self.transport.name})")

        submission = await self._transmitted(rendered, invoice, lc)

        if submission.status == STATUS_ERROR:
            lc.transition(InvoiceState.FAILED, submission.message)
            return EngineResult(rendered, submission, lc)

        lc.transition(InvoiceState.SENT, submission.message or submission.status)
        target = _STATUS_STATE.get(submission.status)
        if target:
            lc.transition(target, submission.message)

        result = EngineResult(rendered, submission, lc)
        if self.archive is not None:
            await self._archived(self.archive, invoice, result)
        return result

    async def _transmitted(self, rendered: RenderedDocument, invoice: Invoice, lc: Lifecycle) -> SubmissionResult:
        """L'invio. Se non finisce, ``lc`` dice se il documento può essere arrivato:
        «fallito» inviterebbe a rimandarlo; da «inviato» una ricevuta può ancora
        muoverlo, e ``recover`` può riportarlo a «fallito»."""
        with counted() as traffic:
            try:
                return await self.transport.transmit(rendered, invoice)
            except OutcomeUnknown as exc:
                lc.transition(InvoiceState.SENT, f"esito sconosciuto: {exc}")
                exc.attempt = EngineResult(rendered, SubmissionResult(
                    transport=self.transport.name, status=STATUS_UNKNOWN, filename=rendered.filename,
                    message=str(exc), raw=exc.raw), lc)
                raise
            except asyncio.CancelledError:
                # Chi interrompe riceve la sua eccezione: l'esito resta scritto qui.
                if may_have_left(self.transport, traffic):
                    lc.transition(InvoiceState.SENT, "invio interrotto: esito sconosciuto")
                raise
            except Exception as exc:
                lc.transition(InvoiceState.FAILED, str(exc))
                raise

    @staticmethod
    async def _archived(archive: ArchiveStore, invoice: Invoice, result: EngineResult) -> None:
        """Mette il documento nell'archivio. La fattura è già partita: un'eccezione
        qui sembrerebbe un invio fallito, e la farebbe mandare due volte."""
        lc = result.lifecycle
        try:
            result.archive_ref = await archive.store(result.document, invoice, result=result.submission)
        except Exception as exc:
            result.archive_error = exc
            lc.events.append(LifecycleEvent(lc.state, datetime.now(UTC), f"non conservato: {exc}", ignored=True))
            _LOG.error("Archivio non riuscito dopo un invio riuscito (%s): riprovare l'archivio, non l'invio",
                       type(exc).__name__)
            return
        if lc.can(InvoiceState.ARCHIVED):
            lc.transition(InvoiceState.ARCHIVED, f"conservato: {result.archive_ref}")

    def apply_notification(self, lifecycle: Lifecycle, notification: Notification) -> Lifecycle:
        """Advance the lifecycle from an incoming async notification (esito)."""
        return lifecycle.apply(notification)
