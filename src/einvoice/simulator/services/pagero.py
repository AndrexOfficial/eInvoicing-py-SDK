"""Pagero: la lavorazione di un file, i documenti che ne nascono, le risposte.

Le forme sono quelle delle tre API, lette il 2026-12-26: File API 2.7.0
(https://app.swaggerhub.com/apis-docs/pagero-api/file-api/2.7.0), Document API 1.7.3
(https://pagero.github.io/document-api-doc/), Company API 1.0.1
(https://app.swaggerhub.com/apis-docs/pagero-api/company-api/1.0.1). Un file preso si guarda nei suoi
pezzi (``fileparts``): spariscono quando è andato tutto bene, e nasce un documento. Anche una
risposta è un file, nel formato di https://pagero.github.io/puf-invoice-response/: una sbagliata è
presa lo stesso, e il suo pezzo resta in errore.

Sono nostri: gli identificativi, che là sono UUID; i testi dei motivi; le fatture d'esempio, che
hanno il modo di invio che si chiede; gli allegati di una ricevuta, che sono quelli dentro il file.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from xml.etree import ElementTree as ET

from ..._xml import read_root
from ...errors import EInvoiceError
from ...models import Invoice
from ...parsing import parse_invoice
from ...transport.base import (
    STATUS_ACCEPTED,
    STATUS_ERROR,
    STATUS_NOT_DELIVERED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
)
from ..arrivals import Arrivals, SimulatedArrival
from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument, SimulatedNetwork, is_customer_refusal
from ..scenarios import Plan
from .base import Settings
from .hub import HubService, _form_fields, _part

__all__ = ["PageroService"]

_FILE = re.compile(r"/file/v2/files(?:/(?P<id>[^/]+)/(?P<what>payload|fileparts))?/?$")
_DOCUMENT = re.compile(r"/document/v1/documents(?:/(?P<id>[^/]+)(?:/(?P<what>.+?))?)?/?$")
_MODES = ("Production", "Test", "Certification")
#: Come comincia l'identificativo del documento nato da un file, e quello del file di una risposta.
_BORN, _ANSWER = f"{TEXT_MARK}DOC-", f"{TEXT_MARK}RE-"
_COMPANY = {"id": f"{TEXT_MARK}COMPANY", "name": "Azienda d'esempio"}
_STUCK = frozenset({STATUS_REJECTED, STATUS_ERROR, STATUS_NOT_DELIVERED})
_DEEPEST = 10_000

_UBL = "{urn:oasis:names:specification:ubl:schema:xsd:"
_CAC, _CBC = f"{_UBL}CommonAggregateComponents-2}}", f"{_UBL}CommonBasicComponents-2}}"
_PUF = "{urn:pagero:ExtensionComponent:1.0}"
_BUYER, _SELLER = "urn:pagero.com:puf:invoice_response:1.0", "urn:pagero.com:puf:document_status:1.0"
#: Le risposte che vogliono un motivo: PEPPOL-T111-R001 e la tabella 13 della pagina.
_EXPLAINED = frozenset({"UQ", "CA", "RE", "ON_HOLD", "PARTIALLY_ACCEPTED"})
_CODES = _EXPLAINED | {"AB", "IP", "AP", "PD", "PAYMENT_INITIATED", "PAYMENT_RECEIVED"}


@dataclass(frozen=True)
class _Answer:
    """Il file di una risposta che non è passata."""

    key: str
    name: str
    why: str
    mode: str
    at: datetime


class PageroService(HubService):
    """La File API, la Document API e la Company API."""

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self.inbox.arrivals = Arrivals(settings, network)
        #: Quanti file di risposta sono arrivati, e quelli rimasti in errore.
        self._answers = 0
        self._wrong_answers: dict[str, _Answer] = {}

    # ── a che cosa serve una richiesta ────────────────────────────────
    def route(self, request: SimRequest) -> str | None:
        reading, file, document = request.method == "GET", _FILE.search(request.path), _DOCUMENT.search(request.path)
        if document is not None:
            if not reading:
                return "confirm" if document["id"] == "fetch" and not document["what"] else None
            if document["id"] is None:
                return "inbox" if request.query.get("direction") == "Received" else "status"
            return "evidence" if document["id"].startswith(_BORN) else "file"
        if file is None:
            if reading and request.path.endswith("/file/v2/fileparts"):
                return "status"
            return super().route(request)
        if reading:
            return "status" if file["what"] == "fileparts" else "lookup"
        content = _part(request, "payload")[0] if file["id"] is None else b""
        return "respond" if b"ApplicationResponse-2" in content else super().route(request)

    def operation(self, request: SimRequest) -> str | None:
        return "access" if request.path.endswith("/company/v1/companies") else self.route(request)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        replies: dict[str, Callable[[SimRequest], SimResponse]] = {
            "status": self._watched, "lookup": self._files_sent, "inbox": self._received_ones, "file": self._opened,
            "confirm": self._fetched, "evidence": self._born, "respond": self._response}
        reply = replies.get(operation)
        return reply(request) if reply is not None else super().answer(request, operation, plan)

    def search(self, request: SimRequest) -> SimResponse:
        return self._files_sent(request)

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        told = super().error(status, message, operation=operation)
        if operation in self.open_operations:
            return told
        return json_response({"errorCode": f"SIM-{status}", "description": message, "technicalMessage": message},
                             status)

    def account(self, request: SimRequest) -> SimResponse:
        ours = {**_COMPANY, "id": self.settings.company_id or _COMPANY["id"], "region": {"id": "europe1"}}
        return json_response([ours])

    # ── un file mandato ───────────────────────────────────────────────
    def _missing_field(self, request: SimRequest) -> str:
        sent = _form_fields(request)
        if sent.get("sendMode") not in _MODES:
            return f"sendMode: {', '.join(_MODES)}"
        return "" if sent.get("documentType") == "Invoice" else "documentType: Invoice"

    def _taken(self, request: SimRequest, document: SimulatedDocument) -> SimResponse:
        sent = _form_fields(request)
        document.notes.update(mode=sent["sendMode"], reference=str(sent.get("senderReference") or ""))
        return json_response(self._file_told(document), 201)

    def _file_told(self, document: SimulatedDocument) -> dict[str, Any]:
        return {"id": document.key, "sendingCompany": {**_COMPANY, "id": self.settings.company_id or _COMPANY["id"]},
                "sendMode": _mode_of(document), "createTime": _written(document.submission.submitted_at),
                "documentType": "Invoice", "senderReference": document.notes.get("reference", "")}

    def _files_sent(self, request: SimRequest) -> SimResponse:
        """L'elenco dei file, o uno com'è partito."""
        asked = _FILE.search(request.path)
        if asked is not None and asked["id"]:
            document = self.find(asked["id"])
            if document is None or not document.content:
                return self.error(404, "File non trovato")
            return SimResponse(200, {"Content-Type": "application/octet-stream"}, document.content)
        found = [self._file_told(document) for document in self.network.documents.values()]
        wanted = {name: request.query[name] for name in ("senderReference", "sendMode", "documentType")
                  if name in request.query}
        return self._page(request, [one for one in found if all(one[name] == value for name, value in wanted.items())],
                          most=100)

    # ── a che punto è ─────────────────────────────────────────────────
    def _watched(self, request: SimRequest) -> SimResponse:
        """I pezzi di un file, quelli che chiedono attenzione, o il documento nato da un file."""
        asked = _FILE.search(request.path)
        if asked is not None:
            answer, document = self._wrong_answers.get(asked["id"]), self.find(asked["id"])
            if answer is None and document is None:
                return self.error(404, "File non trovato")
            parts = [_answer_part(answer)] if answer is not None else self._parts(document)
            return self._page(request, parts, most=100)
        if request.path.endswith("/fileparts"):
            return self._page(request, self._attention(request), most=100)
        document = self.find(request.query.get("fileId", ""))
        ready = document is not None and not self._parts(document, reading=False)
        return self._page(request, [self._document_told(document)] if document is not None and ready else [])

    def _parts(self, document: SimulatedDocument | None, *, reading: bool = True) -> list[dict[str, Any]]:
        """Il pezzo ancora in lavorazione, o quello che si è fermato. Nessuno: è andato tutto bene."""
        if document is None:
            return []
        event = (self.network.read(document) if reading else self.network.events(document))[-1]
        part: dict[str, Any] = {"id": f"{document.key}-1", "createTime": _written(event.at),
                                "file": {"id": document.key}}
        if event.status in _STUCK and not is_customer_refusal(event):
            return [{**part, "status": "Error", "possibleActions": ["Restart", "Cancel"],
                     "error": {"description": event.message, "documentErrors": []}}]
        if event.status in (STATUS_SUBMITTED, STATUS_PENDING):
            return [{**part, "status": "Processing", "processingStatus": "AwaitingDelivery"}]
        return []

    def _attention(self, request: SimRequest) -> list[dict[str, Any]]:
        """I pezzi fermi di tutti i file, anche delle risposte."""
        mode, wanted = request.query.get("sendMode"), request.query.get("status", "").split(",")
        start = _read(request.query.get("modifiedTimeFrom", ""))
        found = [part for document in self.network.documents.values() if mode in (None, _mode_of(document))
                 for part in self._parts(document, reading=False)]
        found += [_answer_part(answer) for answer in self._wrong_answers.values() if mode in (None, answer.mode)]
        return [part for part in found if part["status"] in wanted and part["createTime"] >= _written(start)]

    # ── i documenti ───────────────────────────────────────────────────
    def _document_told(self, document: SimulatedDocument, *, whole: bool = False) -> dict[str, Any]:
        """Un documento inviato, con l'ultima risposta di chi l'ha ricevuto; ``whole`` aggiunge la storia."""
        said = [{"businessStatus": word, "createTime": _written(event.at), "description": event.message}
                for event in self.network.events(document) if (word := _word(event))]
        told = {"id": _BORN + document.key.removeprefix(TEXT_MARK), "fileId": document.key,
                "createTime": _written(document.submission.submitted_at), "sendMode": _mode_of(document),
                "distribution": "Electronic", "documentInfo": _info(_invoice_in(document.content), "Sent"),
                "attachments": [], **({"latestBusinessStatus": said[-1]} if said else {})}
        return {**told, "businessStatusHistory": said} if whole else told

    def _arrived(self, arrival: SimulatedArrival, mode: str = "Production") -> dict[str, Any]:
        return {"id": arrival.key, "fileId": arrival.key, "createTime": _written(arrival.at), "sendMode": mode,
                "distribution": "Electronic", "documentInfo": _info(arrival.invoice, "Received"),
                "attachments": [{"id": str(place), "name": one.filename, "presentation": False,
                                 "primaryPresentation": False, "legal": False}
                                for place, one in enumerate(_attached(arrival))],
                "isFetched": arrival.confirmed}

    def _received_ones(self, request: SimRequest) -> SimResponse:
        asked, start = request.query, _read(request.query.get("createTimeFrom", ""))
        if asked.get("sort", "createTime") != "createTime" or asked.get("documentType", "Invoice") != "Invoice":
            return self.error(400, "sort o documentType: valore non previsto dal simulatore")
        wanted = {"true": (True,), "false": (False,)}.get(asked.get("showFetchedOnly", ""), (True, False))
        mode = asked.get("sendMode", "Production").split(",")[0]
        found = [self._arrived(one, mode) for one in (self.inbox.arrivals or ()) if one.at >= start
                 and one.confirmed in wanted]
        return self._page(request, found)

    def _page(self, request: SimRequest, found: list[dict[str, Any]], *, most: int = 1000) -> SimResponse:
        """Una pagina di un elenco. Senza ``limit`` le voci sono dieci."""
        try:
            offset, limit = int(request.query.get("offset", 0)), int(request.query.get("limit", 10))
        except ValueError:
            return self.error(400, "offset e limit sono numeri")
        if offset < 0 or not 0 <= limit <= most or offset + limit > _DEEPEST:
            return self.error(400, f"limit va fino a {most}, offset più limit fino a {_DEEPEST}")
        return json_response({"meta": {"offset": offset, "limit": limit, "totalCount": len(found)},
                              "items": found[offset:offset + limit]})

    def _opened(self, request: SimRequest) -> SimResponse:
        """Una fattura ricevuta: i dati, il file, un allegato."""
        asked = _DOCUMENT.search(request.path)
        arrival = self.inbox.arrivals.find(asked["id"]) if asked and self.inbox.arrivals else None
        if asked is None or arrival is None:
            return self.error(404, "Documento non trovato")
        what = asked["what"] or ""
        if not what:
            return json_response(self._arrived(arrival))
        if what in ("targetdocument", "sourcedocument"):
            return SimResponse(200, {"Content-Type": "text/xml"}, arrival.content)
        place = re.fullmatch(r"attachments/(\d+)/payload", what)
        attached = _attached(arrival)
        if place is None or int(place[1]) >= len(attached):
            return self.error(404, "Allegato non trovato")
        return SimResponse(200, {"Content-Type": attached[int(place[1])].mime}, attached[int(place[1])].content)

    def _fetched(self, request: SimRequest) -> SimResponse:
        """Segna i documenti come presi, e dice quali ha segnato."""
        ids, arrivals = request.json_object().get("ids"), self.inbox.arrivals
        if not isinstance(ids, list) or not 1 <= len(ids) <= 100:
            return self.error(400, "ids: da 1 a 100 identificativi")
        found = [one for one in (arrivals.find(str(key)) for key in ids if arrivals) if one is not None]
        if not found:
            return self.error(404, "Nessuno trovato")
        for arrival in found:
            arrival.confirmed = True
        return json_response({"ids": [arrival.key for arrival in found]})

    def _born(self, request: SimRequest) -> SimResponse:
        """Il documento nato da un file inviato: i dati, o il file consegnato."""
        asked = _DOCUMENT.search(request.path)
        document = self._sent_as(asked["id"]) if asked else None
        if asked is None or document is None or asked["what"] not in (None, "targetdocument", "sourcedocument"):
            return self.error(404, "Documento non trovato")
        if asked["what"] is None:
            return json_response(self._document_told(document, whole=True))
        if not document.content:
            return self.error(404, "Il file non c'è")
        return SimResponse(200, {"Content-Type": "text/xml"}, document.content)

    def _sent_as(self, key: str) -> SimulatedDocument | None:
        return self.find(TEXT_MARK + key.removeprefix(_BORN)) if key.startswith(_BORN) else None

    # ── le risposte ───────────────────────────────────────────────────
    def _response(self, request: SimRequest) -> SimResponse:
        """Una risposta è un file come gli altri: si prende, e se è sbagliata il suo pezzo si ferma."""
        sent, (content, name) = _form_fields(request), _part(request, "payload")
        kind, mode = sent.get("documentType"), str(sent.get("sendMode") or "")
        if mode not in _MODES or kind not in (None, "ApplicationResponse"):
            return self.error(400, "sendMode manca, o documentType non è quello del file")
        self._answers += 1
        key = f"{_ANSWER}{self._answers}"
        why = self._answered(content)
        if why:
            self._wrong_answers[key] = _Answer(key, name, why, mode, self.network.now())
        return json_response({"id": key, "sendingCompany": _COMPANY, "sendMode": mode,
                              "createTime": _written(self.network.now()), "documentType": "ApplicationResponse",
                              "senderReference": sent.get("senderReference", "")}, 201)

    def _answered(self, content: bytes) -> str:
        """Scrive la risposta accanto alla sua fattura, o dice perché Pagero la fermerebbe."""
        try:
            root = read_root(content)
        except EInvoiceError:
            return "il file non è XML"
        who, told, why = _read_answer(root)
        if why:
            return why
        arrivals = self.inbox.arrivals
        arrival = arrivals.find(who) if arrivals and not who.startswith(_BORN) else None
        document = self._sent_as(who)
        invoice = arrival.invoice if arrival else _invoice_in(document.content) if document else None
        if (told["word"] == "PAYMENT_RECEIVED") != (document is not None) or invoice is None:
            return "il documento a cui risponde non c'è, o la risposta è dell'altra parte"
        if told.pop("number") != invoice.number:
            return "il numero non è quello del documento a cui risponde"
        given = arrival.responses if arrival else document.notes.setdefault("responses", []) if document else []
        given.append(told)
        return ""


# ── leggere e scrivere ─────────────────────────────────────────────────────


def _written(at: datetime) -> str:
    return f"{at.astimezone(UTC):%Y-%m-%dT%H:%M:%S}.{at.microsecond // 1000:03d}Z"


def _read(text: str) -> datetime:
    """Un istante con il fuso. Senza, si parte dall'inizio."""
    return datetime.fromisoformat(text).astimezone(UTC) if text else datetime.min.replace(tzinfo=UTC)


def _mode_of(document: SimulatedDocument) -> str:
    return str(document.notes.get("mode") or "Production")


def _word(event: Any) -> str:
    """La risposta di chi compra, nelle parole di ``businessStatus``; vuota se il passo non è una risposta."""
    if is_customer_refusal(event):
        return "Rejected"
    if event.status != STATUS_ACCEPTED:
        return ""
    return "Paid" if event.key.endswith("-PD") else "Accepted"


def _answer_part(answer: _Answer) -> dict[str, Any]:
    return {"id": f"{answer.key}-1", "createTime": _written(answer.at), "file": {"id": answer.key},
            "filename": answer.name, "status": "Error", "possibleActions": ["Cancel"],
            "error": {"description": answer.why}}


def _invoice_in(content: bytes) -> Invoice | None:
    try:
        return parse_invoice(content)
    except (EInvoiceError, ValueError):
        return None


def _attached(arrival: SimulatedArrival) -> list[Any]:
    return list(arrival.invoice.attachments) if arrival.invoice is not None else []


def _info(invoice: Invoice | None, direction: str) -> dict[str, Any]:
    """I dati che Pagero legge nel documento."""
    if invoice is None:
        return {"direction": direction, "documentType": "Invoice"}
    credit = invoice.document_type.is_credit_note
    parties = [{"name": party.display_name(), "address": {"countryCode": party.country_code}}
               for party in (invoice.seller, invoice.buyer)]
    return {"direction": direction, "documentType": "Invoice", "documentSubType": "Credit" if credit else "Debit",
            "documentIdentifier": invoice.number, "issueDate": invoice.date.isoformat(),
            "amounts": {"netAmount": float(invoice.taxable_total()), "vatAmount": float(invoice.tax_total()),
                        "totalAmount": float(invoice.total_document()), "currency": invoice.currency},
            "senderParty": parties[0], "receiverParty": parties[1]}


def _read_answer(root: ET.Element) -> tuple[str, dict[str, str], str]:
    """A quale documento risponde, che cosa dice, e che cosa manca."""
    def text(path: str) -> str:
        return (root.findtext(path) or "").strip()

    answer = f"{_CAC}DocumentResponse/{_CAC}Response"
    kind, code = text(f"{_CBC}CustomizationID"), text(f"{answer}/{_CBC}ResponseCode")
    side = {_BUYER: "receiver", _SELLER: "sender"}.get(kind, "")
    who = next((one.text or "" for one in root.iter(f"{_PUF}{side}DocumentUUID")), "") if side else ""
    reason, note = (text(f"{answer}/{_CAC}Status/{_CBC}{name}") for name in ("StatusReasonCode", "StatusReason"))
    told = {"word": code, "reason": reason, "note": note or text(f"{_CBC}Note"),
            "amount": next((one.text or "" for one in root.iter(f"{_PUF}ValueAmount")), ""),
            "number": text(f"{_CAC}DocumentResponse/{_CAC}DocumentReference/{_CBC}ID")}
    names = [text(f"{_CAC}{party}Party/{_CAC}PartyLegalEntity/{_CBC}RegistrationName")
             for party in ("Sender", "Receiver")]
    if not side or text(f"{_CBC}ProfileID") != kind or not who:
        return "", {}, "CustomizationID, ProfileID o DocumentUUID mancano, o non sono fra loro d'accordo"
    if not all((text(f"{_CBC}ID"), text(f"{_CBC}IssueDate"), text(f"{_CBC}IssueTime"), *names)):
        return "", {}, "manca il numero della risposta, l'ora o il nome di una parte"
    if code not in _CODES or (code in _EXPLAINED and not reason):
        return "", {}, "ResponseCode sconosciuto, o senza il suo motivo"
    return who, {name: value for name, value in told.items() if value or name == "number"}, ""
