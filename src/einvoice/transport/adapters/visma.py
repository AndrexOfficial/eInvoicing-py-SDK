"""Visma AutoInvoice: l'API di Maventa, con la risposta a chi vende in Danimarca.

In Danimarca un gestionale deve saper rispondere alle fatture ricevute. Chi le ha emesse legge la
risposta su Peppol, se è registrato per riceverne; altrimenti la porta Maventa su Nemhandel, con una
chiamata a parte, e il messaggio lo scrive lei. Quella chiamata è chiusa finché l'assistenza di
Maventa non la apre.

Le pagine, lette il 2026-12-26:
https://documentation.maventa.com/services-and-reach/denmark/ (Invoice response messages) e
https://documentation.maventa.com/api-specification/rest-api/invoices-api/. I nomi dei motivi sono
quelli di Peppol: https://docs.peppol.eu/poacc/upgrade-3/codelist/, OPStatusReason e OPStatusAction.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from urllib.parse import quote

from .._fields import identifier
from .._http import require_api
from ._invoice_response import check_answer
from .maventa import MaventaTransport

__all__ = ["VismaTransport"]

_NEMHANDEL = "/v1/invoices/{id}/responses/nemhandel"
_ON_PEPPOL = "/v1/lookup/receivers?network=PEPPOL&eia={address}&document_type=INVOICE_RESPONSE"

#: Le nostre risposte → ``response``.
_WORDS = {"acknowledged": "MessageAcknowledgement", "in_process": "InProcess", "under_query": "UnderQuery",
          "partly_accepted": "ConditionallyAccepted", "refused": "Rejected", "accepted": "Accepted",
          "paid": "FullyPaid"}
#: I motivi di Peppol, a parole: su Nemhandel il codice non viaggia.
_REASONS = {
    "NON": "No Issue", "REF": "References incorrect", "LEG": "Legal information incorrect", "REC": "Receiver unknown",
    "QUA": "Item quality insufficient", "DEL": "Delivery issues", "PRI": "Prices incorrect",
    "QTY": "Quantity incorrect", "ITM": "Items incorrect", "PAY": "Payment terms incorrect", "UNR": "Not recognized",
    "FIN": "Finance incorrect", "PPD": "Partially Paid", "OTH": "Other",
    "NOA": "No action required", "PIN": "Provide information", "NIN": "Issue new invoice", "CNF": "Credit fully",
    "CNP": "Credit partially", "CNA": "Credit the amount"}


class VismaTransport(MaventaTransport):
    """L'API REST di Maventa, più Nemhandel per le risposte."""

    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Risponde a chi ha emesso la fattura. Su Peppol vale ciò che dice :class:`MaventaTransport`.

        A un'azienda danese che su Peppol non riceve risposte arriva su Nemhandel: il motivo a parole,
        con la nota, senza il giorno ``on``. Le risposte seguono l'ordine della norma, e dopo una
        definitiva non se ne mandano altre: ripeterla dopo una risposta persa dà un errore.

        :raises ProviderError: chi ha emesso la fattura non riceve risposte, o la chiamata di
            Nemhandel non è ancora aperta per questo software.
        """
        if not self._own("responses") and (not reason or reason in _REASONS):
            check_answer(self, response, reason, note)
            if await self._only_on_nemhandel(provider_id):
                return await self._answer_on_nemhandel(provider_id, response, reason, note)
        await super().send_response(provider_id, response, reason=reason, note=note, amount=amount, on=on)

    async def _only_on_nemhandel(self, provider_id: str) -> bool:
        """Chi ha emesso la fattura è un'azienda danese che su Peppol non riceve risposte."""
        sender = (await self._invoice(provider_id)).get("sender")
        if not isinstance(sender, dict) or str(sender.get("country") or "").upper() != "DK":
            return False
        address = identifier(sender.get("eia"))
        if address is None:
            return False
        found = await self._call("GET", _ON_PEPPOL.format(address=quote(address, safe="")))
        return found.get("data") == []

    async def _answer_on_nemhandel(self, provider_id: str, response: str, reason: str, note: str) -> None:
        word = "PartiallyPaid" if reason == "PPD" else _WORDS[response]
        said = ": ".join(part for part in (_REASONS.get(reason, ""), note) if part)
        require_api(self.name, await self._call(
            "POST", self._at(_NEMHANDEL, provider_id), document=False,
            json={"response": word, **({"reason": said} if said else {})}))
