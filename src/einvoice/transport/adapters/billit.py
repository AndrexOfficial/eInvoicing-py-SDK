"""Billit: l'invio è quello del preset, qui c'è la coda di ciò che arriva da Peppol.

* A un invio Billit risponde con l'``InboxItemID``. Che forma ha la risposta la pagina non lo mostra: vale il
  numero da solo e vale dentro un oggetto.
* ``GET /peppol/inbox`` dà le dieci voci più vecchie, senza pagine e senza filtri: le altre
  compaiono quando se ne conferma una. Ogni voce ha due identificativi, uno per il file e uno per
  la conferma: qui viaggiano insieme, ``voce/file``.
* Nella stessa coda stanno le risposte dei destinatari alle fatture inviate (IMR e MLR). Se
  nessuno le legge riempiono i dieci posti e nascondono le fatture:
  :meth:`BillitTransport.list_answers` le dà, ``confirm_received`` le toglie.
* Una fattura si può rifiutare. Che è arrivata lo dice Billit da solo, e un modo di accettarla da
  questa coda non è pubblicato.

Le pagine, lette il 2026-12-26: https://docs.billit.be/docs/send-ubl-to-peppol-1, …/get-the-inbox,
…/get-supplier-invoices-and-responses-from-sales-invoices, …/get-files-peppol-inbox,
…/mark-inbox-as-readconfirmed-copy, https://docs.billit.be/reference/v1peppolinboxinboxitemidrefuse.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from ..._clock import start_of
from ...errors import CredentialsRejected, ProviderError, ProviderUnreachable, RateLimited
from .._fields import identifier
from .._http import json_answer
from .._hub_inbound import moment
from ..generic_hub import GenericHubTransport
from ..inbound import ReceivedDocument, ReceivedPage
from ..presets.facts import InboxShape
from ._answers import NetworkAnswer, answer_read
from ._replies import require_identifier

if TYPE_CHECKING:
    from ...formats.base import RenderedDocument
    from ...models import Invoice
    from ..base import SubmissionResult

__all__ = ["BillitTransport"]

#: ``PeppolDocumentType`` di ciò che non è una fattura. Una parola nuova passa per fattura: di
#: troppo si vede, una che manca no.
_ANSWERS = ("IMR", "MLR", "MLS")
_ANSWER_TYPE = "::ApplicationResponse##"
#: Quante voci mostra la coda.
_SHOWN = 10
#: «Reason for status is not defined by code»: il motivo che Billit usa quando non ne riceve uno.
_OTHER = "OTH"


class BillitTransport(GenericHubTransport):
    """L'API di Billit, con la coda di Peppol."""

    def _upload(self, rendered: RenderedDocument, invoice: Invoice) -> dict[str, Any]:
        return {**super()._upload(rendered, invoice), "read": _receipt}

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda il documento. Una risposta senza l'``InboxItemID`` lascia il dubbio (``OutcomeUnknown``)."""
        return require_identifier(await super().transmit(rendered, invoice), legacy=self._gate.legacy)

    # ── la coda ────────────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture fra le dieci voci più vecchie della coda. ``message`` dice che cos'altro ne
        occupa i posti: una voce che nessuno conferma nasconde quelle dopo."""
        page = await super().list_received(after=after, limit=limit)
        invoices = [one for one in page.documents if not _is_answer(one.raw)]
        start = start_of(since) if since is not None else None
        recent = [one for one in invoices if start is None or one.received_at is None or one.received_at >= start]
        answers, older = len(page.documents) - len(invoices), len(invoices) - len(recent)
        told = [page.message]
        if answers:
            told.append(f"{self.name}: nella coda ci sono anche risposte a fatture inviate (IMR, MLR): {answers}. Si "
                        "leggono con list_answers, e si tolgono con confirm_received.")
        if older:
            told.append(f"{self.name}: fatture arrivate prima del giorno chiesto e ancora da confermare: {older}.")
        if len(page.documents) >= _SHOWN:
            told.append(f"{self.name}: la coda mostra le {_SHOWN} voci più vecchie. Le altre compaiono quando queste "
                        "sono confermate.")
        return replace(page, documents=recent, message="\n".join(filter(None, told)))

    def _entry(self, shape: InboxShape, item: dict[str, Any]) -> ReceivedDocument:
        """Una voce, coi suoi due identificativi. Senza quello del file si può solo confermare."""
        document = super()._entry(shape, item)
        file_id = identifier(item.get("PeppolFileID"))
        return replace(document, provider_id=f"{document.provider_id}/{file_id}") if file_id else document

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """Il documento com'è arrivato: l'UBL nella busta di Peppol."""
        _item, _, file_id = provider_id.partition("/")
        if not file_id:
            raise ProviderError(f"{self.name}: l'identificativo di un documento ricevuto è «voce/file», come lo dà "
                                "list_received: questo è senza il file.")
        return replace(await super().fetch_received(file_id), provider_id=provider_id)

    async def confirm_received(self, provider_id: str) -> None:
        """Toglie dalla coda una fattura, o una risposta letta con :meth:`list_answers`."""
        await super().confirm_received(provider_id.partition("/")[0])

    # ── le risposte ────────────────────────────────────────────────────
    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Rifiuta una fattura ricevuta: le altre risposte non sono pubblicate. ``reason`` è un
        codice di https://docs.peppol.eu/poacc/upgrade-3/codelist/OPStatusReason/, e senza vale
        ``OTH``; ``note`` non viaggia. Dopo il rifiuto la voce si conferma come le altre."""
        await super().send_response(provider_id.partition("/")[0], response, reason=reason or _OTHER)

    async def list_answers(self) -> list[NetworkAnswer]:
        """Ciò che hanno risposto i destinatari delle fatture inviate, fra le dieci voci più
        vecchie della coda. Dopo averle registrate si tolgono, una per una, con
        ``confirm_received(answer.provider_id)``."""
        page = await super().list_received()
        return [await self._answer(entry) for entry in page.documents if _is_answer(entry.raw)]

    async def _answer(self, entry: ReceivedDocument) -> NetworkAnswer:
        """Una risposta, letta. Una che non si legge non ferma le altre."""
        told = NetworkAnswer(entry.provider_id, at=moment(entry.raw.get("CreationDate")), raw=entry.raw)
        try:
            content = (await self.fetch_received(entry.provider_id)).content or b""
        except (CredentialsRejected, RateLimited, ProviderUnreachable):
            raise
        except ProviderError as exc:
            return replace(told, problem=str(exc))
        return answer_read(told, content)


def _receipt(resp: Any) -> dict[str, Any] | None:
    """La risposta a un invio."""
    answer = json_answer(resp)
    alone = identifier(answer.get("data")) if answer else None
    return {**(answer or {}), "InboxItemID": alone} if alone and alone.isdigit() else answer


def _is_answer(item: dict[str, Any]) -> bool:
    kind = str(item.get("PeppolDocumentType") or "")
    return kind.upper() in _ANSWERS or _ANSWER_TYPE in kind
