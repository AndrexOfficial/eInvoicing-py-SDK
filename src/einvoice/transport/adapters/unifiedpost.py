"""Banqup (Unifiedpost): il cliente, il documento, il suo file, la convalida, la consegna.

Il contratto sta in https://docs.btx.banqup.com/docs/, letto il 2026-12-26: ``recipes/e-invoicing/generate-ubl``
e ``create-send-sales-invoices`` per l'ordine delle chiamate, ``process-purchase-invoices`` per ciò che
arriva, ``api-guides/e-invoicing/sales-invoice-flow`` per gli stati, ``document-validation`` per gli errori,
``einvoicing/einvoicing_core/…`` per ogni operazione.

* Tutto sta dentro uno spazio: ``company_id`` è il suo identificativo (``spaceId``).
* Il documento si crea in JSON, col file UBL accanto (:mod:`._unifiedpost_document`). Il file va a un
  indirizzo firmato, su un altro host e senza token.
* Il documento porta una chiave nostra (``externalKey``), la stessa per lo stesso file. Banqup ne accetta
  uno solo per chiave: un invio ripetuto ritrova il suo documento e riprende da dov'era.
* La consegna è l'ultima chiamata, e prima di quella non parte niente. Senza dire il canale Banqup manda
  per posta elettronica a chi non è su Peppol: ``extra["connector"]`` lo sceglie, e nel preset è Peppol.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from ...errors import CredentialsRejected, DocumentRejected, ProviderError, ProviderUnreachable
from ...formats.base import RenderedDocument
from ...models import Invoice
from ...naming import storable_name
from .. import _http
from .._address import is_loopback
from .._document import document_in
from .._fields import identifier, read_path
from .._http import json_answer, request, require_list, require_receipt
from ..base import (
    STATUS_ERROR,
    STATUS_NOT_DELIVERED,
    STATUS_REJECTED,
    STATUS_UNKNOWN,
    Recovery,
    SubmissionResult,
    TransportStatus,
)
from ..generic_hub import GenericHubTransport
from ..inbound import ReceivedDocument
from ._links import linked_file
from ._unifiedpost_document import Described, described

__all__ = ["UnifiedpostTransport"]

_SPACE = "/spaces/{company_id}"
_CUSTOMER = f"/network/core/business/v4{_SPACE}/network/connections:getOrCreate"
_DOCUMENTS = f"/documents/core/transaction/v2{_SPACE}/documents"
_DOCUMENT = f"{_DOCUMENTS}/{{id}}"
_FILES = f"/documents/core/transaction/v1{_SPACE}/documents/{{id}}/representations"
_VALIDATE = f"/documents/core/v1{_SPACE}/documents/{{id}}:validate"
_DELIVER = f"/documents/core/v2{_SPACE}/documents/{{id}}:send"

_UBL, _XML = "eu.peppol.bis3", "application/xml"
_TO_UPLOAD, _SPOILED = "AWAITING_UPLOAD", frozenset({"VIRUS_ERROR", "REJECTED", "ERROR"})
#: Un file che non si scarica: manca, l'antivirus non ha finito, o non è buono.
_CLOSED = _SPOILED | {_TO_UPLOAD, "VIRUS_SCANNING"}
#: Una pagina della ricerca (il massimo), e quante se ne leggono.
_PAGE, _PAGES = 200, 10
#: Gli stati HTTP di una creazione rifiutata. Quale sia per una chiave già usata non è pubblicato.
_REFUSED = frozenset({400, 409, 422})
#: Quanto si aspetta fra una lettura della convalida e l'altra, in secondi.
_PAUSES = (0, 1, 2, 4, 8)
#: La consegna è cominciata: ``:send`` non si può ripetere, o ripeterlo darebbe lo stesso rifiuto.
_LEFT = frozenset({"SENDING", "READY_TO_SEND", "SENT", "RECEIVED", "DELIVERY_REJECTED"})
#: Ciò che ha risposto il cliente conta più della consegna.
_ANSWERED = frozenset({"FULLY_APPROVED", "REFUSED", "DISPUTED", "CANCELED"})
#: Il documento c'è e non è partito: ripetere l'invio lo riprende.
_RESUMABLE = frozenset({"DELIVERY_FAILED", "VALIDATED", "AWAITING_VALIDATION", "VALIDATING"})
_AGAIN = "Ripetere l'invio (resend) riprende questo documento, senza crearne un altro."
_MEANING = {
    "DELIVERY_FAILED": f"Banqup non è riuscito a consegnare la fattura. {_AGAIN}",
    "DELIVERY_REJECTED": "La piattaforma di chi riceve ha respinto la fattura: non ha superato i suoi controlli.",
    "DISPUTED": "La fattura è arrivata e il cliente l'ha contestata.",
    "CANCELED": "La fattura è stata annullata dopo il rifiuto del cliente.",
    "VALIDATED": f"La fattura è su Banqup, e una consegna non risulta. {_AGAIN}",
    "AWAITING_VALIDATION": f"La fattura è su Banqup, non ancora convalidata né mandata. {_AGAIN}",
    "VALIDATING": f"Banqup sta convalidando la fattura, che non è ancora partita. {_AGAIN}",
    "INVALID": "La convalida ha respinto la fattura, che non è partita.",
}
#: Che cosa vuol dire un errore della convalida («Error code reference»).
_ERRORS = {
    "document.field.missing": "manca un dato obbligatorio",
    "document.field.invalid": "un dato non è valido",
    "document.semanticError": "una regola di Peppol non è rispettata",
    "document.connection": "il cliente non corrisponde a quello in anagrafica",
    "document.connection.delivery.channel.missing": "il cliente non ha un canale di consegna attivo",
    "document.connection.field.missing": "al cliente manca un recapito elettronico",
    "document.number.duplicate": "nello spazio c'è già un documento con questo numero e quest'anno",
}
#: Gli errori che riguardano l'anagrafica: la fattura può andare bene com'è.
_ABOUT_CUSTOMER = "document.connection"
#: I motivi di un rifiuto e di una contestazione (``refuse-document``, ``dispute-document``).
_REFUSALS = frozenset({
    "INCORRECT_VAT_RATE", "NON_COMPLIANT", "INCORRECT_RECIPIENT", "UNKNOWN_TRANSACTION", "UNKNOWN_ISSUER",
    "CONTRACT_TERMINATED", "DUPLICATE_INVOICE", "INVALID_ORDER_NUMBER", "MISSING_REFERENCE", "INCORRECT_TOTAL_AMOUNT",
    "CALCULATION_ERROR", "DUPLICATE_DOCUMENT", "INVALID_ROUTING_ADDRESS"})
_OTHER = "OTHER"
_DISPUTES = frozenset({
    _OTHER, "BANK_DETAILS_MISMATCH", "INCORRECT_VAT_RATE", "MISSING_CONTRACT_REFERENCE", "MISSING_LEGAL_NOTICES",
    "WRONG_LEGAL_ENTITY", "TRANSACTION_INCOMPLETE", "UNKNOWN_ISSUER", "CONTRACT_TERMINATED", "DUPLICATE_INVOICING",
    "PURCHASE_ORDER_ERROR", "RECIPIENT_ESTABLISHMENT_ERROR", "ROUTING_CODE_ERROR", "SPECIFIC_REFERENCE_ERROR",
    "UNIT_PRICE_MISMATCH", "INCORRECT_DISCOUNT", "QUANTITY_MISMATCH", "WRONG_ITEM_BILLED", "PAYMENT_TERMS_ERROR",
    "DEFECTIVE_ITEM", "INCOMPLETE_DELIVERY", "MISSING_ATTACHMENTS", "INCORRECT_TOTAL_AMOUNT", "CALCULATION_ERROR",
    "DUPLICATE_DOCUMENT", "INVALID_ROUTING_ADDRESS"})


@dataclass(frozen=True)
class _Kept:
    """Il documento su Banqup: ciò che ne dice la risposta, e se è nato con questo invio."""

    id: str
    fields: dict[str, Any]
    new: bool


class UnifiedpostTransport(GenericHubTransport):
    """Le API di Banqup, dentro uno spazio."""

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        if not sent.get("json"):  # approvare e consegnare non hanno un corpo: nemmeno uno vuoto
            sent = {name: value for name, value in sent.items() if name != "json"}
        return await super()._send(method, path, token, {"explain": _said, **sent})

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Crea il documento col suo file, lo fa convalidare e ne chiede la consegna.

        :raises ValidationError: il file non è di Peppol BIS Billing 3.0, o porta un valore negativo.
        :raises DocumentRejected: la convalida ha trovato un errore. Il documento, appena creato, è tolto.
        """
        invoice.validate()
        self._late.tell()
        told = described(rendered.content)
        customer = await self._call("POST", self._path("", _CUSTOMER), json=told.customer, document=False)
        kept = await self._created(told, self._idempotency_key(rendered), self._identified(customer, "del cliente"))
        if _delivery(kept.fields) in _LEFT:
            return self._already(rendered, kept.fields)
        try:
            await self._filed(kept, rendered)
            wrong = await self._validated(kept.id)
            why = "" if wrong else await self._delivered(kept.id)
        except ProviderError as exc:
            exc.raw["document_id"] = kept.id
            raise
        if wrong:
            return await self._turned_down(rendered, kept, wrong)
        if why:
            return self._stopped(rendered, kept, why)
        return self._submitted(rendered, kept.id, kept.fields, f"Convalidato e affidato a {self.name} per la consegna")

    def _identified(self, answer: dict, whose: str) -> str:
        """L'identificativo in una risposta che prepara l'invio."""
        found = identifier(answer.get("id"))
        if found is None:
            raise ProviderError(f"{self.name}: la risposta non porta l'identificativo {whose}. La fattura non è "
                                "partita.", raw=answer)
        return found

    async def _created(self, told: Described, key: str, customer_id: str) -> _Kept:
        """Il documento nuovo, o quello che lo stesso file ha già creato."""
        body = {**told.document, "externalKey": key, "folder": "SALES",
                "status": {"pay": "UNPAID", "document": "AWAITING_VALIDATION"},
                "connections": [{"id": customer_id, "relationType": "CUSTOMER"}]}
        try:
            answer = await self._call("POST", self._path("", _DOCUMENTS), json=body, document=False)
        except ProviderError as exc:
            if exc.raw.get("status_code") not in _REFUSED:
                raise
            found = await self._known(key, told.number, told.issued_on)
            if found is None:
                raise DocumentRejected(f"{exc} La fattura non è partita.", raw=exc.raw) from None
            return _Kept(self._identified(found, "del documento"), found, new=False)
        return _Kept(self._identified(answer, "del documento"), answer, new=True)

    async def _known(self, key: str, number: str, issued_on: str) -> dict[str, Any] | None:
        """Il documento con questa chiave. L'API non cerca per chiave: si guarda fra le vendite che
        hanno lo stesso numero e la stessa data."""
        for page in range(_PAGES):
            answer = await self._call("GET", self._path("", _DOCUMENTS), params={
                "folder": "SALES", "documentNumber[istart]": number, "issueDate[eq]": issued_on,
                "page": str(page), "pageSize": str(_PAGE)})
            listed = require_list(self.name, answer, "documents", "id")
            found = next((item for item in listed if item.get("externalKey") == key), None)
            if found is not None or len(listed) < _PAGE:
                return found
        raise ProviderError(f"{self.name}: i documenti con questo numero e questa data sono più di {_PAGE * _PAGES}, "
                            "e fra i primi quello cercato non c'è. Cercarlo nel pannello prima di ritrasmettere.")

    # ── il file ────────────────────────────────────────────────────────
    async def _filed(self, kept: _Kept, rendered: RenderedDocument) -> None:
        """Mette il file accanto al documento, se non c'è già."""
        path = self._path("", _FILES, id=kept.id)
        place = None if kept.new else await self._file_of(path)
        if place is None:
            place = await self._call("POST", path, document=False, json={
                "type": _UBL, "filename": rendered.filename, "contentType": _XML, "fileSize": len(rendered.content),
                "main": True, "original": True})
        if place.get("status") in (None, _TO_UPLOAD):
            await self._uploaded(str(place.get("uploadUrl") or ""), rendered.content)

    async def _file_of(self, path: str) -> dict[str, Any] | None:
        """Il posto del file di un documento che c'era già: preso, o ancora da riempire."""
        listed = require_list(self.name, await self._call("GET", path), "document_representations", "id")
        return next((one for one in listed if one.get("original") is True and one.get("type") == _UBL
                     and one.get("status") not in _SPOILED), None)

    async def _uploaded(self, link: str, content: bytes) -> None:
        """Il file all'indirizzo che Banqup ha appena dato. Chi lo conosce ci può scrivere: il token
        non parte (è un altro servizio) e l'indirizzo non finisce in un errore."""
        address = urlsplit(link)
        origin = f"{address.scheme}://{address.netloc}"
        if not address.netloc or (address.scheme != "https" and not is_loopback(origin)):
            raise ProviderError(f"{self.name}: la risposta non porta un indirizzo https a cui caricare il file. La "
                                "fattura non è partita.")
        origin = str(self.route(origin, field="file", declared=True)).rstrip("/")
        try:
            await request("PUT", f"{origin}{address.path}{'?' if address.query else ''}{address.query}",
                          content=content, headers={"Content-Type": _XML}, wire=self.wire,
                          timeout=self.config.timeout, document=False)
        except ProviderError as exc:
            code = exc.raw.get("status_code")
            # Un rifiuto riguarda quell'indirizzo: il token resta buono.
            kind = ProviderError if isinstance(exc, CredentialsRejected) else type(exc)
            raise kind(f"{self.name}: il file non si carica ({f'HTTP {code}' if code else 'nessuna risposta'}). La "
                       f"fattura non è partita. {_AGAIN}", raw={"status_code": code} if code else {},
                       retry_after=exc.retry_after) from None

    # ── la convalida ───────────────────────────────────────────────────
    async def _validated(self, document_id: str) -> dict[str, list[str]]:
        """Gli errori trovati dalla convalida: il codice e i campi. Vuoto se è passata."""
        await self._call("POST", self._path("", _VALIDATE, id=document_id), json={"dryRun": False}, document=False)
        for pause in _PAUSES:
            if pause:
                await _http._sleep(pause)
            answer = await self._call("GET", self._path("", _DOCUMENT, id=document_id),
                                      params={"include": "validationData"})
            wrong, state = _findings(answer), read_path(answer, "status.document")
            if wrong:
                return wrong
            if state == "VALIDATED" or read_path(answer, "validationData.validated") is True:
                return {}
            if state == "INVALID":
                return {"INVALID": []}
        raise ProviderUnreachable(f"{self.name}: la convalida non è finita in {sum(_PAUSES)} secondi, e la fattura non "
                                  f"è partita. {_AGAIN}")

    async def _turned_down(self, rendered: RenderedDocument, kept: _Kept,
                           wrong: dict[str, list[str]]) -> SubmissionResult:
        """Una fattura che la convalida ha respinto. Quella appena creata si toglie: occuperebbe il
        numero, e quella corretta non passerebbe."""
        why = "; ".join(_worded(code, fields) for code, fields in wrong.items())
        if all(code.startswith(_ABOUT_CUSTOMER) for code in wrong):
            return self._stopped(rendered, kept, f"{self.name}: la convalida si è fermata sul cliente: {why}. "
                                                 f"Sistemarlo nell'anagrafica di Banqup. {_AGAIN}", {"errors": wrong})
        message = f"{self.name}: la convalida ha respinto la fattura: {why}. Non è partita"
        if kept.new and await self._removed(kept.id):
            raise DocumentRejected(f"{message}.", raw={"errors": wrong})
        result = self._stopped(rendered, kept, f"{message}, e resta su Banqup col suo numero ({kept.id}): eliminarla "
                                               "dal pannello prima di mandare quella corretta.", {"errors": wrong})
        result.status, result.resumable = STATUS_REJECTED, False
        return result

    async def _removed(self, document_id: str) -> bool:
        try:
            await self._call("DELETE", self._path("", _DOCUMENT, id=document_id), document=False)
        except ProviderError:
            return False
        return True

    def _stopped(self, rendered: RenderedDocument, kept: _Kept, why: str,
                 raw: dict[str, Any] | None = None) -> SubmissionResult:
        """Il documento c'è e non è partito."""
        result = self._submitted(rendered, kept.id, {**kept.fields, **(raw or {})}, why)
        result.status, result.resumable = STATUS_ERROR, True
        return result

    # ── la consegna ────────────────────────────────────────────────────
    async def _delivered(self, document_id: str) -> str:
        """Chiede la consegna. Restituisce perché Banqup non l'ha presa, o niente."""
        namespace, _, name = str(self.config.extra.get("connector") or "").rpartition(":")
        try:
            answer = await self._call("POST", self._path("", _DELIVER, id=document_id), json={
                "connectorOverride": {"name": name, "namespace": namespace}} if name else None)
        except DocumentRejected as exc:
            if exc.raw.get("status_code") == 409 and _delivery(await self._found(document_id)) in _LEFT:
                return ""  # era già partito
            channel = (f"Il canale scelto ({name}) non può consegnarla: il cliente non è raggiungibile da lì, o il "
                       "canale non è attivo nello spazio. ") if exc.raw.get("status_code") == 422 and name else ""
            return f"{exc} La fattura è su Banqup, e non è partita. {channel}{_AGAIN}"
        require_receipt(self.name, answer, None, plain=True)  # la risposta è vuota: una pagina web non lo è
        return ""

    async def _found(self, document_id: str) -> dict[str, Any]:
        """Il documento, con ciò che ne ha scritto il canale (``processingData``)."""
        return await self._call("GET", self._path("", _DOCUMENT, id=document_id), params={"include": "processingData"})

    def _already(self, rendered: RenderedDocument, found: dict[str, Any]) -> SubmissionResult:
        """Il risultato di un documento che Banqup ha già avuto da consegnare."""
        word = _state(found)
        result = self._submitted(rendered, identifier(found.get("id")), found,
                                 _MEANING.get(word) or f"Era già su {self.name}: {word}")
        if self._normalize(word) in (STATUS_REJECTED, STATUS_NOT_DELIVERED):
            result.status = str(self._normalize(word))
        result.resumable = word in _RESUMABLE
        return result

    # ── un invio dall'esito sconosciuto ────────────────────────────────
    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *, raw: dict | None = None) -> Recovery:
        """Cerca il documento con la chiave di questo file, e guarda se è partito."""
        invoice = document_in(rendered, invoice)
        found = await self._known(self._idempotency_key(rendered), invoice.number or "", invoice.date.isoformat())
        if found is None:
            return Recovery.not_received(f"{self.name}: la fattura non è fra i documenti di vendita. Si può "
                                         "ritrasmettere.")
        if not _delivery(found):
            return Recovery.unknown(f"{self.name}: la fattura c'è, e una consegna non risulta. {_AGAIN}",
                                    safe_to_resend=True)
        return Recovery.received(self._already(rendered, found))

    async def resend(self, rendered: RenderedDocument, invoice: Invoice, *,
                     raw: dict | None = None) -> SubmissionResult:
        """Come dappertutto; dopo una consegna non riuscita Banqup riprova con lo stesso documento."""
        found = (await self.recover(rendered, invoice, raw=raw)).result
        return found if found is not None and not found.resumable else await self.transmit(rendered, invoice)

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        found = await self._found(provider_id)
        word = _state(found)
        return TransportStatus(
            transport=self.name, provider_id=provider_id, status=self._normalize(word) or STATUS_UNKNOWN,
            sdi_status=word or None, message=_MEANING.get(word), raw=found, resumable=word in _RESUMABLE)

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """Il file com'è arrivato, o quello che Banqup ha scritto se non ne è arrivato uno."""
        listed = require_list(self.name, await self._call("GET", self._path("", _FILES, id=provider_id)),
                              "document_representations", "id")
        ready = [one for one in listed if one.get("uploadUrl") and one.get("status") not in _CLOSED]
        if not ready:
            raise ProviderError(f"{self.name}: il documento non ha ancora un file da scaricare.")
        chosen = max(ready, key=lambda one: (one.get("original") is True, "xml" in str(one.get("contentType")),
                                             one.get("main") is True))
        content, name = await linked_file(self, str(chosen["uploadUrl"]))
        return ReceivedDocument(
            self.name, provider_id, content=content, filename=storable_name(str(chosen.get("filename") or name)),
            raw={"representation": {key: value for key, value in chosen.items() if key != "uploadUrl"}})

    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Risponde a una fattura ricevuta. ``reason`` è una parola dell'elenco di Banqup.

        In una contestazione un altro motivo parte come ``OTHER``, col suo testo accanto. Un rifiuto porta
        solo la parola, e ``note`` non viaggia. Un'approvazione non porta né l'una né l'altra. ``amount`` e
        ``on`` non hanno un posto.

        :raises ValueError: il motivo di un rifiuto non è fra quelli di Banqup.
        """
        if response == "refused" and reason and reason not in _REFUSALS:
            raise ValueError(f"{self.name}: il motivo di un rifiuto è uno fra {', '.join(sorted(_REFUSALS))}")
        if response == "disputed" and reason not in _DISPUTES and (reason or note):
            reason, note = _OTHER, "; ".join(filter(None, (reason, note)))
        await super().send_response(provider_id, response, reason="" if response == "accepted" else reason,
                                    note=note if response == "disputed" else "", amount=amount, on=on)


# ── leggere le risposte ────────────────────────────────────────────────


def _said(resp: Any) -> str:
    """Il messaggio di un errore: il titolo, il dettaglio e il codice."""
    told = json_answer(resp) or {}
    parts = (told.get("title"), told.get("detail"), read_path(told, "properties.code"))
    return ": ".join(str(part) for part in parts if part)


def _delivery(found: dict[str, Any]) -> str:
    return str(read_path(found, "status.delivery") or "")


def _state(found: dict[str, Any]) -> str:
    """La parola che dice a che punto è un documento."""
    delivery, document = _delivery(found), str(read_path(found, "status.document") or "")
    return document if document in _ANSWERED or not delivery else delivery


def _findings(answer: dict[str, Any]) -> dict[str, list[str]]:
    """Gli errori della convalida, coi campi che riguardano. Un avviso non ferma niente."""
    found: dict[str, list[str]] = {}
    for validators in _inside(read_path(answer, "validationData.spaceExtensions")).values():
        for validator in _inside(validators).values():
            for code, told in _inside(_inside(validator).get("results")).items():
                if _inside(told).get("level") == "ERROR":
                    places = told.get("locations")
                    fields = [str(place["path"]) for place in (places if isinstance(places, list) else [])
                              if _inside(place).get("path")]
                    found[str(code)] = [*found.get(str(code), []), *fields]
    return found


def _inside(value: Any) -> dict[str, Any]:
    """I campi di un oggetto; nessuno, se è altro."""
    return value if isinstance(value, dict) else {}


def _worded(code: str, fields: list[str]) -> str:
    """Un errore della convalida a parole, col suo codice."""
    where = f" ({', '.join(fields)})" if fields else ""
    return f"{_ERRORS[code]}{where} [{code}]" if code in _ERRORS else f"{code}{where}"
