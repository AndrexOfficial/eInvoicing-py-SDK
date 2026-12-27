"""Pennylane: la contabilità francese che manda e riceve per la riforma.

L'invio, lo stato e le risposte sono le chiamate del preset. Qui c'è ciò che ha una forma sua:

* l'elenco è quello delle fatture d'acquisto, comprese quelle caricate a mano, dalla più recente
  e senza un filtro sul giorno di arrivo;
* il file sta a un indirizzo che vale trenta minuti e si apre senza credenziali;
* il file di un invio si legge dopo averlo preso, e per un po' il suo numero manca.

Le pagine, lette il 2026-12-26: https://pennylane.readme.io/reference/getsupplierinvoices,
…/getsupplierinvoice, …/putsupplierinvoiceeinvoicestatus, …/createcustomerinvoiceeinvoiceimport.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ..._clock import start_of
from ...errors import ProviderError
from ...formats.base import InvoiceRenderer, RenderedDocument
from ...models import Invoice
from ...naming import safe_filename, storable_name
from .._fields import identifier
from .._hub_inbound import _suffix
from ..base import Recovery, SubmissionResult
from ..generic_hub import GenericHubTransport
from ..inbound import ReceivedDocument, ReceivedPage
from ..presets.facts import InboxShape
from ._answered import require_taken
from ._french_invoice import specimen_renderer, warn_of_refusals
from ._links import linked_file
from ._replies import require_identifier

__all__ = ["PennylaneTransport"]

#: L'originale com'è arrivato, e la copia leggibile: chi ha uno dei due indirizzi apre il file.
_LINKS = ("source_file_url", "public_file_url")


class PennylaneTransport(GenericHubTransport):
    """L'API di Pennylane, con le fatture elettroniche ricevute."""

    def _specimen_renderer(self, invoice: Invoice) -> InvoiceRenderer | None:
        return specimen_renderer(invoice)

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda la fattura. Pennylane la controlla dopo averla presa: se a una francese manca ciò che la
        riforma vuole, un avviso lo dice prima. Il messaggio porta i suoi ``warnings``: la fattura c'è, e
        «part of the data could not be applied».

        :raises OutcomeUnknown: la risposta non porta l'``id`` della fattura.
        """
        warn_of_refusals(self.name, rendered.content)
        result = require_identifier(await super().transmit(rendered, invoice), legacy=self._gate.legacy)
        told = result.raw.get("warnings")
        if isinstance(told, list) and told:
            result.message = (f"{result.message}. Una parte dei dati non è passata: "
                              f"{'; '.join(str(one) for one in told)}")
        return result

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Cerca la fattura per numero. «201 confirms the file was accepted. The invoice is then
        parsed asynchronously»: che manchi non prova che non sia arrivata."""
        found = await super().recover(rendered, invoice, raw=raw)
        if found.state != "not_received":
            return found
        return Recovery.unknown(
            f"{self.name}: nessuna fattura ha questo numero. Il file si legge dopo averlo preso, e il numero può "
            "mancare ancora: cercare di nuovo fra qualche minuto. Ritrasmettere solo se continua a mancare.")

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture elettroniche ricevute, dalla più recente. Quelle caricate a mano non ci
        sono, quindi una pagina può essere vuota e averne un'altra dopo: conta ``next``."""
        page = await super().list_received(after=after, limit=limit)
        start = start_of(since) if since is not None else None
        recent = [one for one in page.documents if start is None or one.received_at is None or one.received_at >= start]
        electronic = [replace(one, raw=_without_links(one.raw)) for one in recent
                      if isinstance(one.raw.get("e_invoicing"), dict)]
        # Una pagina tutta più vecchia di ``since``: quelle dopo lo sono di più.
        ended = bool(page.documents) and not recent
        return replace(page, documents=electronic, next=None if ended else page.next)

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """La fattura col suo file: l'originale, o la copia di Pennylane dove un originale a
        parte non c'è."""
        shape = self._required("inbox", InboxShape, "receive")
        fields = await self._call("GET", self._at(shape.file_path, provider_id))
        document = self._described(shape, fields, ReceivedDocument(
            self.name, provider_id, raw=_without_links(fields)))
        link = next(filter(None, (identifier(fields.get(name)) for name in _LINKS)), None)
        if link is None:
            raise ProviderError(f"{self.name}: di questa fattura non c'è un file da scaricare.", raw=document.raw)
        content, name = await linked_file(self, link)
        return replace(document, content=content, filename=storable_name(
            name or safe_filename(provider_id, suffix=_suffix(content), fallback="documento")))

    # ── le risposte ────────────────────────────────────────────────────
    async def _call(self, method: str, path: str, **sent: Any) -> dict:
        """Una chiamata. A una risposta (``PUT``) Pennylane ridà «the updated supplier invoice»."""
        answer = await super()._call(method, path, **sent)
        if method == "PUT":
            require_taken(self.name, _without_links(answer), answer.get("id"))
        return answer

    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """``disputed`` e ``refused`` vogliono un motivo di Pennylane. ``accepted`` ritira una
        contestazione, e un motivo non lo ammette. ``note``, ``amount`` e ``on`` non hanno un posto."""
        await super().send_response(provider_id, response, reason="" if response == "accepted" else reason,
                                    note=note, amount=amount, on=on)


def _without_links(fields: Mapping[str, Any]) -> dict[str, Any]:
    """I campi di una fattura senza gli indirizzi del file."""
    kept = {name: value for name, value in fields.items() if name not in _LINKS}
    if isinstance(kept.get("e_invoicing"), dict):
        kept["e_invoicing"] = {name: value for name, value in kept["e_invoicing"].items() if name not in _LINKS}
    return kept
