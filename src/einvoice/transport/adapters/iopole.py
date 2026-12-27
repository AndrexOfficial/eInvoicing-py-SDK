"""Iopole: piattaforma francese accreditata (PA) e punto di accesso Peppol.

L'invio, lo stato, l'elenco delle fatture ricevute e il loro file sono le chiamate del preset.
Qui c'è ciò che ha una forma sua:

* dopo una risposta persa la fattura si cerca fra quelle inviate, e si riconosce aprendola;
* una risposta porta il motivo col codice di Iopole, e un pagamento diviso per aliquota;
* le notifiche sono di tre tipi: uno stato, un evento, una fattura ricevuta in un modulo.

Le pagine, lette il 2026-12-26, sotto https://docs.iopole.com/docs/iopole-api/apiDescriptions/:
invoice/{searchInvoiceByFilter,searchInvoiceById,downloadInvoice,markInvoiceAsSeen},
status/{sendStatus,searchStatusById}, webhook/webhookObject.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from ...enums import NotificationType
from ...errors import ProviderError
from ...formats.base import InvoiceRenderer, RenderedDocument
from ...lifecycle import Notification
from ...models import Invoice
from ...naming import safe_filename
from .._document import document_in
from .._fields import identifier, read_path
from .._http import json_bytes, require_list
from .._hub_inbound import document_bytes
from ..base import STATUS_PENDING, STATUS_UNKNOWN, Recovery, SubmissionResult, TransportStatus
from ..generic_hub import GenericHubTransport
from ..inbound import RESPONSES, Evidence, ReceivedDocument, ReceivedPage
from ..presets.facts import EvidenceShape, InboxShape, ResponseShape
from ._answered import require_taken
from ._by_rate import divided_by_rate
from ._french_invoice import specimen_renderer, warn_of_refusals
from ._replies import require_identifier

__all__ = ["IopoleTransport"]

#: Le fatture inviate da un giorno in poi, coi dati letti nel file.
_SENT = ("/v1.1/invoice/search?q=invoice.direction:%22OUTBOUND%22%20AND%20invoice.createDate:%3E%3D{day}"
         "&expand=businessData&offset={offset}&limit=200")
_PAGE = 200
#: «Min: 0 — Max: 1000»: una ricerca non va oltre.
_LAST_OFFSET = 1000
_ONE = "/v1/invoice/{id}"

#: Lo stato di una fattura ricevuta che dice se è già stata consegnata a chi la riceve.
_TAKEN = {"DELIVERED": True, "DELIVERY_PENDING": False, "NOT_DELIVERED": False}
#: Gli eventi che parlano di una fattura inviata.
_EVENTS = {"OUTBOUND_INVOICE_DELIVERED": NotificationType.DELIVERED,
           "OUTBOUND_INVOICE_NOT_DELIVERED": NotificationType.NOT_DELIVERED}

_NO, _DISPUTE, _HOLD = "refused", "disputed", "under_query"
#: I motivi di Iopole, per le risposte che li ammettono, con accanto quello della riforma
#: francese (tabella di sendStatus). Due valgono solo su Peppol.
_REASONS: dict[tuple[str, ...], dict[str, str]] = {
    (_NO, _DISPUTE): {
        "LEGAL_INFORMATION_MISSING": "NON_CONFORME", "INCORRECT_RECIPIENT": "DEST_ERR",
        "EINVOICING_ADDRESS_INCORRECT": "ADR_ERR", "UNKNOWN_TRANSACTION": "TRANSAC_INC",
        "VAT_RATE_INCORRECT": "TX_TVA_ERR", "TOTAL_AMOUNT_INCORRECT": "MONTANTTOTAL_ERR",
        "CALCULATION_ERROR": "CALCUL_ERR", "DUPLICATE_INVOICE": "DOUBLON", "DOUBLE_INVOICING": "DOUBLE_FACT",
        "CONTRACT_TERMINATED": "CONTRAT_TERM", "UNKNOWN_ISSUER": "EMMET_INC",
        "FINANCE_TERMS_INCORRECT": "", "PRICES_INCORRECT": ""},
    (_NO, _DISPUTE, _HOLD): {
        "PO_REFERENCE_INCORRECT_OR_MISSING": "CMD_ERR", "CONTRACT_REFERENCE_MISSING": "REF_CT_ABSENT"},
    (_DISPUTE, _HOLD): {
        "SIRET_INCORRECT_OR_MISSING": "SIRET_ERR", "ROUTING_CODE_INCORRECT": "CODE_ROUTAGE_ERR",
        "REFERENCE_INCORRECT": "REF_ERR", "BANK_DETAILS_INCORRECT": "COORD_BANC_ERR"},
    (_DISPUTE,): {
        "QUANTITY_INCORRECT": "QTE_ERR", "ITEM_INCORRECT": "ART_ERR", "ITEM_QUALITY_INSUFFICIENT": "QUALITE_ERR",
        "DELIVERY_ISSUE": "LIVR_INCOMP", "PAYMENT_TERMS_INCORRECT": "MODPAI_ERR", "OTHER": "AUTRE",
        "UNIT_PRICE_INCORRECT": "PU_ERR", "DISCOUNT_INCORRECT": "REM_ERR"},
    (_HOLD,): {"MISSING_DOCUMENTS": "JUSTIF_ABS"},
}
_ALLOWED = {response: [code for responses, known in _REASONS.items() if response in responses for code in known]
            for response in (_NO, _DISPUTE, _HOLD)}
#: Il codice di Iopole di un motivo, chiamato col suo nome o con quello francese.
_CODES = {name: code for known in _REASONS.values() for code, french in known.items()
          for name in (code, french) if name}
_OTHER = "OTHER"


class IopoleTransport(GenericHubTransport):
    """L'API di Iopole."""

    def _specimen_renderer(self, invoice: Invoice) -> InvoiceRenderer | None:
        return specimen_renderer(invoice)

    # ── un invio ───────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda la fattura. Iopole la controlla dopo averla presa: se a una francese manca ciò che la riforma
        vuole, un avviso lo dice prima. Una risposta senza il suo ``id`` lascia il dubbio (``OutcomeUnknown``)."""
        warn_of_refusals(self.name, rendered.content)
        return require_identifier(await super().transmit(rendered, invoice), legacy=self._gate.legacy)

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """L'ultimo stato. Iopole legge la fattura dopo averla presa: finché la cronologia è vuota
        è in attesa."""
        told = await super().fetch_status(provider_id)
        if told.status == STATUS_UNKNOWN and told.raw.get("data") == []:
            return replace(told, status=STATUS_PENDING, message=f"{self.name} non le ha ancora dato uno stato")
        return told

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Cerca la fattura fra quelle inviate dal giorno della sua data: stesso numero, stessa data,
        stesso venditore."""
        invoice = document_in(rendered, invoice)
        day = min(invoice.date, self._now().date()) - timedelta(days=1)
        for entry in await self._sent_since(day):
            if read_path(entry, "businessData.invoiceId") != invoice.number:
                continue
            provider_id = str(read_path(entry, "metadata.invoiceId"))
            if _same(await self._opened(provider_id), invoice):
                return Recovery.received(self._submitted(
                    rendered, provider_id, entry, f"Trovato fra i documenti inviati su {self.name}"))
        return Recovery.unknown(
            f"{self.name}: la fattura non è fra quelle inviate dal {day:%d/%m/%Y}. {self.name} la legge dopo averla "
            "presa, e può mancare ancora: cercare di nuovo fra qualche minuto. Rimandarla non ne crea una seconda: "
            "un numero che c'è già viene respinto (DUPLICATED_INVOICE), e la fattura buona resta la prima.",
            safe_to_resend=True)

    async def _sent_since(self, day: date) -> list[dict[str, Any]]:
        """Le fatture inviate da ``day``, fin dove arriva una ricerca. Quelle respinte perché doppie
        vengono dopo le altre."""
        found: list[dict[str, Any]] = []
        for offset in range(0, _LAST_OFFSET + 1, _PAGE):
            path = self._path("", _SENT, day=day.isoformat(), offset=str(offset))
            page = require_list(self.name, await self._call("GET", path), "data", "metadata.invoiceId")
            found += page
            if len(page) < _PAGE:
                break
        return sorted(found, key=lambda entry: read_path(entry, "metadata.state") == "DUPLICATED")

    async def _opened(self, provider_id: str) -> dict[str, Any]:
        """Ciò che Iopole ha letto in una fattura."""
        answer = await self._call("GET", self._path("", _ONE, id=provider_id))
        told = answer.get("businessData")
        if not isinstance(told, dict):
            raise ProviderError(f"{self.name}: la risposta non porta i dati della fattura.", raw=answer)
        return told

    def _proof(self, shape: EvidenceShape, provider_id: str, item: dict[str, Any]) -> Evidence:
        """Il messaggio CDAR di uno stato: nel nome del file c'è quale."""
        word = str(read_path(item, "status.code") or "STATUS")
        return replace(super()._proof(shape, provider_id, item),
                       filename=safe_filename(f"{provider_id}-{word}", suffix=".xml"))

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture ricevute da un giorno in poi.

        :raises ProviderError: sono più di 1200: una ricerca di Iopole si ferma lì.
        """
        first = (after or "0").partition("@")[0]
        if int(first) > _LAST_OFFSET:
            raise ProviderError(f"{self.name}: le fatture ricevute in questo periodo sono più di {first}, e una "
                                "ricerca non va oltre. Partire da un giorno più vicino, con since.")
        return await super().list_received(after=after, since=since, limit=limit)

    def _entry(self, shape: InboxShape, item: dict[str, Any]) -> ReceivedDocument:
        state = str(read_path(item, "metadata.state"))
        return replace(super()._entry(shape, item), confirmed=_TAKEN.get(state))

    def parse_received(self, payload: dict) -> ReceivedDocument | None:
        """La fattura che Iopole consegna a un webhook, dai campi del modulo. Chi passa anche
        ``file``, in byte, non la deve scaricare.

        Il modulo coi dati di legge di una fattura inviata ha gli stessi campi, tranne
        ``senderAcceptStatus``.
        """
        provider_id = identifier(payload.get("invoiceId"))
        if provider_id is None or "senderAcceptStatus" not in payload:
            return None
        return ReceivedDocument(
            self.name, provider_id, content=document_bytes(payload.get("file")), environment=self._stamp(),
            raw={name: value for name, value in payload.items() if name != "file"})

    def parse_notification(self, payload: dict) -> Notification | None:
        """Uno stato della fattura, o l'evento che la dice consegnata o no.

        Le risposte dell'amministrazione ai dati di legge (``fluxType``) hanno la forma di uno stato
        e non riguardano la fattura: per loro, come per gli altri eventi, ``None``.
        """
        kind = _EVENTS.get(str(payload.get("eventType")))
        if kind is not None:
            about = read_path(payload, "referencedObject")
            named = identifier(read_path(payload, "payload.invoiceId"))
            if named is None and read_path(about, "type") == "INVOICE":
                named = identifier(read_path(about, "id"))
            return Notification(type=kind, provider_id=named, raw=payload,
                                message=identifier(read_path(payload, "payload.error.statusMessage")))
        if "fluxType" in payload or not payload.get("invoiceId"):
            return None
        return super().parse_notification(payload)

    # ── le risposte ────────────────────────────────────────────────────
    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Risponde a una fattura ricevuta. ``collected`` dice che una inviata è stata incassata, e
        senza ``amount`` vale ciò che resta da pagare.

        ``refused``, ``disputed`` e ``under_query`` vogliono un motivo (``reason``): un codice di Iopole
        (``DUPLICATE_INVOICE``) o quello francese che gli corrisponde (``DOUBLON``). Un testo diverso è il
        messaggio di ``OTHER``, che solo ``disputed`` ammette. ``amount`` è IVA compresa.
        Iopole controlla la risposta dopo averla presa. Se non la può mandare lo dice un evento
        (``OUTBOUND_STATUS_INVALID``, ``OUTBOUND_STATUS_NOT_ALLOWED``), che arriva solo a un account operatore.

        :raises ValueError: il motivo manca, o non va con questa risposta.
        :raises ValidationError: l'importo non si può dividere fra le aliquote della fattura.
        """
        if response not in RESPONSES:
            raise ValueError(f"risposta {response!r} sconosciuta: {', '.join(RESPONSES)}")
        shape = self._required("responses", ResponseShape, "respond")
        if response not in shape.words:
            raise self._not_supported("respond", f"{RESPONSES[response]}» non c'è fra le risposte che manda: «"
                                      + "», «".join(RESPONSES[known] for known in shape.words))
        body: dict[str, Any] = {"code": shape.words[response], **self._explained(response, reason, note)}
        if response in ("paid", "collected"):
            body["paymentDate"] = (on or self._now().date()).isoformat()
            if amount is not None or response == "collected":
                body["payment"] = await self._payment(provider_id, amount)
        answer = await self._call(shape.method, self._at(shape.path, provider_id), document=False,
                                  headers={"Content-Type": "application/json"}, content=json_bytes(body))
        require_taken(self.name, answer, answer.get("id"))

    def _explained(self, response: str, reason: str, note: str) -> dict[str, Any]:
        """Il motivo, col codice di Iopole, e il messaggio. Dove Iopole non ammette motivi va tutto nel
        messaggio. Dove li ammette, le due reti ne vogliono uno (BR-FR-CDV-15 e PEPPOL-T111-R001).

        :raises ValueError: il motivo manca, o non va con questa risposta; o manca la nota di ``OTHER``.
        """
        allowed, text = _ALLOWED.get(response), "; ".join(filter(None, (reason, note)))
        if allowed is None:
            return {"message": text} if text else {}
        code = _CODES.get(reason, "")
        if reason and not code:
            code, note = _OTHER, text
        if code not in allowed:
            raise ValueError(f"{self.name}: «{RESPONSES[response]}» vuole un motivo (reason) fra questi: "
                             f"{', '.join(allowed)}")
        if code == _OTHER and not note:
            raise ValueError(f"{self.name}: il motivo {_OTHER} vuole una spiegazione (note)")
        return {"rejectionDetail": {"reason": code, **({"message": note} if note else {})}}

    async def _payment(self, provider_id: str, amount: Decimal | None) -> list[dict[str, Any]]:
        """L'importo diviso per aliquota: ``payment`` vuole ``vatRate`` in ogni riga."""
        told = await self._opened(provider_id)
        totals: dict[Decimal, Decimal] = {}
        lines = read_path(told, "taxDetails")
        for line in lines if isinstance(lines, list) else ():
            rate = _number(read_path(line, "percent"))
            totals[rate] = totals.get(rate, Decimal(0)) + _number(read_path(line, "taxableAmount.amount")) + _number(
                read_path(line, "taxAmount.amount"))
        currency = read_path(told, "monetary.invoiceCurrency")
        left = _number(read_path(told, "monetary.payableAmount.amount"))
        return [{"vatRate": rate, "amount": part, "currency": currency}
                for rate, part in divided_by_rate(totals, amount if amount is not None else left or None)]


def _number(value: Any) -> Decimal:
    """Un numero di una risposta; 0 dove manca (l'aliquota di un'operazione esente)."""
    return Decimal(str(value)) if value not in (None, "") else Decimal(0)


def _same(told: dict[str, Any], invoice: Invoice) -> bool:
    """La fattura letta da Iopole è questa: i numeri ricominciano ogni anno, e lo stesso cliente può
    inviare per più aziende."""
    seller = told.get("seller") or {}
    ours = {invoice.seller.name, invoice.seller.vat_number, invoice.seller.tax_code} - {None, ""}
    return (told.get("invoiceId") == invoice.number and str(told.get("invoiceDate"))[:10] == invoice.date.isoformat()
            and not ours.isdisjoint({seller.get(name) for name in ("name", "vatNumber", "siren", "siret")}))
