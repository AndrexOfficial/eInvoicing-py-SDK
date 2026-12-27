"""Legalinvoice HUB di InfoCert: le fatture ricevute, i lotti, le notifiche di SdI.

L'invio, lo stato e l'esito committente sono le chiamate del preset. Qui c'è ciò che ha una
forma sua:

* l'elenco è di tutto l'account, e ``pagination`` dice quante pagine ha. Il filtro ``piva_cliente``
  non trova una fattura intestata al solo codice fiscale: con ``company_id`` si guarda ogni voce;
* di un lotto c'è una voce per fattura, e l'originale è sempre il file intero;
* il file arriva senza la data di ricezione, che sta nel dettaglio;
* un invio si conosce col suo requestId, e le notifiche si chiedono con l'invoiceId.

Le pagine, lette il 2026-12-26: https://devportal.infocert.digital/linv/documentation/sdigate
(1.0.4) e https://devportal.infocert.digital/linv/summary/3/4/webhook.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ...errors import ProviderError
from ...naming import storable_name
from .._fields import identifier, read_path
from .._http import require_api
from .._hub_inbound import _Asked, moment
from ..inbound import Evidence, ReceivedDocument, ReceivedPage
from ..presets.facts import EvidenceShape, InboxShape
from ._intermediary import ItalianIntermediary

__all__ = ["InfocertTransport"]

#: Il dettaglio di una fattura, da un invoiceId o da un requestId, e il file di una notifica.
_DETAIL, _NOTICE = "/documents/invoices/{id}", "/documents/notices/{id}/content"
_RECIPIENT = ("partitaIvaDestinatario", "codiceFiscaleDestinatario")


class InfocertTransport(ItalianIntermediary):
    """Legalinvoice HUB, con le fatture ricevute."""

    # ── l'elenco ───────────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture ricevute, e con ``company_id`` solo quelle dell'azienda. Le altre si
        tolgono qui, quindi una pagina può essere vuota e averne un'altra dopo: conta ``next``."""
        mine = set() if self._own("inbox") else set(self._tax_ids())
        page = await super().list_received(after=after, since=since, limit=limit)
        if not mine:
            return page
        named = [(document, _recipient(document)) for document in page.documents]
        unknown = sum(not recipient for _document, recipient in named)
        message = f"{self.name}: fatture senza il destinatario, che qui non ci sono: {unknown}."
        return replace(page, documents=[document for document, recipient in named if recipient & mine],
                       message=message if unknown else page.message)

    def _next(self, shape: InboxShape, answer: dict, asked: _Asked, found: int) -> str | None:
        """La pagina seguente. Quante voci ne ha una lo decide il servizio, anche meno di
        quelle chieste: una pagina corta non è l'ultima."""
        pages = read_path(answer, "pagination.pagesCount")
        if self._own("inbox") or not isinstance(pages, int):
            return super()._next(shape, answer, asked, found)
        following = int(asked.after) + 1
        return str(following) if following < pages else None

    async def _entries(self, since: date | datetime | None, seen: set[str], *,
                       at_once: bool) -> AsyncIterator[ReceivedDocument]:
        """Le voci da scaricare. Di un lotto una sola: il file è lo stesso per tutte."""
        files: set[tuple[str, str]] = set()
        async for entry in super()._entries(since, seen, at_once=at_once):
            file = (entry.sdi_id or "", entry.filename)
            if all(file) and file in files:
                continue
            files.add(file)
            yield entry

    @staticmethod
    def _described(shape: InboxShape, fields: dict[str, Any], document: ReceivedDocument) -> ReceivedDocument:
        told = ItalianIntermediary._described(shape, fields, document)
        return replace(told, sender=told.sender or identifier(read_path(fields, "datiFattura.codiceFiscaleEmittente")))

    # ── una fattura ────────────────────────────────────────────────────
    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """La fattura con la data in cui è arrivata, e il file com'è arrivato da SdI. Di un
        lotto è il file intero: stesso ``sdi_id``, stesso file.

        :raises ProviderError: è una fattura inviata.
        """
        if self._own("inbox"):
            return await super().fetch_received(provider_id)
        shape = self._required("inbox", InboxShape, "receive")
        told = await self._call("GET", self._at(_DETAIL, provider_id))
        if read_path(told, "datiProcesso.attivaPassiva") == "ATTIVA":
            raise ProviderError(f"{self.name}: questa fattura è stata inviata, non ricevuta. Il suo stato si legge "
                                "con fetch_status.")
        document = await super().fetch_received(provider_id)
        name = identifier(document.raw.get("nome"))
        if name:
            document = replace(document, filename=storable_name(name))
        return replace(self._described(shape, told, document), raw=told)

    # ── le prove di una fattura inviata ────────────────────────────────
    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """Le notifiche di SdI di un invio, ognuna col suo file."""
        shape = self._required("evidence", EvidenceShape, "evidence")
        if self._own("evidence"):
            return await super().fetch_evidence(provider_id)
        told = require_api(self.name, await self._call("GET", self._at(_DETAIL, provider_id)))
        number = identifier(read_path(told, "datiProcesso.invoiceId"))
        if number is None:
            return []  # il file è stato preso, e una fattura non c'è ancora
        answer = await self._call("GET", self._at(shape.path, number))
        notices = answer.get("data")
        if not isinstance(notices, list):
            raise ProviderError(f"{self.name}: la risposta non porta le notifiche della fattura.", raw=answer)
        return [await self._notice(provider_id, shape, one) for one in notices if isinstance(one, dict)]

    async def _notice(self, provider_id: str, shape: EvidenceShape, told: dict[str, Any]) -> Evidence:
        """Una notifica col suo file, e l'ora in cui la fattura è stata consegnata o ricevuta."""
        key = identifier(told.get("noticeId"))
        if key is None:
            raise ProviderError(f"{self.name}: una notifica è senza identificativo.", raw=told)
        answer = await self._call("GET", self._at(_NOTICE, key))
        content = self._content(answer, "attachment")
        name = identifier(answer.get("nome")) or identifier(told.get("nomeFile")) or f"{key}.xml"
        at = moment(told.get("dataOraConsegna") or told.get("dataOraRicezione"), utc_offset=1)
        return Evidence(self.name, provider_id, shape.kind, content, filename=storable_name(name), at=at, raw=told)

    # ── l'esito committente ────────────────────────────────────────────
    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """L'esito committente di una fattura alla pubblica amministrazione. InfoCert ha un campo solo, a testo
        libero: motivo e nota viaggiano insieme. ``amount`` e ``on`` non hanno un posto."""
        await super().send_response(provider_id, response, note="; ".join(filter(None, (reason, note))),
                                    amount=amount, on=on)


def _recipient(document: ReceivedDocument) -> set[str]:
    """Partita IVA e codice fiscale di chi ha ricevuto, come li dice l'elenco."""
    found = (identifier(read_path(document.raw, f"datiFattura.{name}")) for name in _RECIPIENT)
    return {one.strip().upper().removeprefix("IT") for one in found if one and one.strip()}
