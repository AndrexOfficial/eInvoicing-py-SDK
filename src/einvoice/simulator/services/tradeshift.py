"""Tradeshift: i documenti, i loro metadati, le etichette, la risposta.

Le forme sono quelle di https://developers.tradeshift.com/rest/docs/api, letta il 2026-12-26:
``DocumentDispatchResponse``, ``DocumentMetadata`` e ``ResponseError`` in XML, l'elenco dei
documenti e degli invii in JSON.

Sono nostri: il nome dell'elemento attorno a un invio in XML e del campo col motivo di un invio
fallito, che la pagina non scrive; la risposta a un ``documentId`` ripetuto, che è quella della prima
volta; gli identificativi dei documenti, che là sono UUID.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from xml.etree import ElementTree as ET

from ..._xml import read_root
from ...errors import EInvoiceError
from ...mock.model import MockEvent
from ...models import Invoice
from ...parsing import parse_invoice
from ...transport.base import STATUS_ERROR, STATUS_NOT_DELIVERED, STATUS_PENDING, STATUS_REJECTED, STATUS_SUBMITTED
from ..arrivals import ARRIVAL_MARK, SimulatedArrival
from ..model import SimRequest, SimResponse, json_response, text_response, xml_response
from ..network import SimulatedDocument, SimulatedNetwork, is_customer_refusal
from ..scenarios import Plan
from .base import Settings
from .hub import HubService

__all__ = ["TradeshiftService"]

_DOCUMENTS = re.compile(r"/documents(?:/(?P<id>[^/]+)(?:/(?P<what>.+?))?)?/?$")
_UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_PUBLIC, _REST = "http://tradeshift.com/api/public/1.0", "http://tradeshift.com/api/1.0"
#: Le due aziende: quella che usa l'API e quella che le manda le fatture d'esempio.
_OURS, _SUPPLIER = "51a7ed00-0000-4000-8000-000000000001", "51a7ed00-0000-4000-8000-000000000002"
_FAILED = frozenset({STATUS_REJECTED, STATUS_ERROR, STATUS_NOT_DELIVERED})
_READINGS = {"metadata": "status", "dispatches/latest": "evidence", "sendercompany": "respond"}
#: Il solo codice che la pagina pubblica.
_ACCEPTED = "BusinessAccept"

_UBL = "{urn:oasis:names:specification:ubl:schema:xsd:"
_CAC, _CBC = f"{_UBL}CommonAggregateComponents-2}}", f"{_UBL}CommonBasicComponents-2}}"


class TradeshiftService(HubService):
    """I documenti di un'azienda in Tradeshift."""

    operations = (*HubService.operations, "validate")  # type: ignore[assignment]

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        #: Le etichette di ogni fattura ricevuta.
        self._tags: dict[str, set[str]] = {}

    # ── a che cosa serve una richiesta ────────────────────────────────
    def route(self, request: SimRequest) -> str | None:
        found = _DOCUMENTS.search(request.path)
        if found is None:
            return super().route(request)
        key, what = found["id"], found["what"] or ""
        if request.method == "POST":
            return {"dispatcher": "send", "validate": "validate"}.get(key) if not what else None
        if request.method == "PUT":
            return "confirm" if what.startswith("tags/") else "respond" if what == "statechange" else None
        if what or key is None:
            return _READINGS.get(what) if what else "inbox"
        return "status" if key == "dispatches" else "file" if key.startswith(ARRIVAL_MARK) else "lookup"

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        replies: dict[str, Callable[[SimRequest], SimResponse]] = {
            "status": self._state, "inbox": self._listing, "file": self._opened, "confirm": self._tagged,
            "evidence": self._latest, "respond": self._answered, "validate": self._validated}
        reply = replies.get(operation)
        return reply(request) if reply is not None else super().answer(request, operation, plan)

    def search(self, request: SimRequest) -> SimResponse:
        """Un documento inviato, com'è partito."""
        document = self._sent(request)
        return self._missing() if document is None else xml_response(document.content)

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        super().error(status, message, operation=operation)  # ricorda un token scaduto
        return _xml("ResponseError", {"ErrorCode": f"SIM-{status}", "Message": message, "ErrorDetail": [
            {"Key": "message", "Value": message}, {"Key": "stacktrace", "Value": "at simulator (Service.java:1)"}]},
            status, _REST)

    def _missing(self) -> SimResponse:
        return self.error(404, "Documento non trovato")

    def account(self, request: SimRequest) -> SimResponse:
        told = {"CompanyName": "Azienda d'esempio", "Country": "DE", "CompanyAccountId": _OURS, "State": "ACTIVE"}
        return json_response(told) if _wants_json(request) else _xml("CompanyAccountInfo", told)

    # ── un documento mandato ──────────────────────────────────────────
    def _wrong(self, request: SimRequest) -> tuple[int, str] | None:
        if not _UUID.fullmatch(request.query.get("documentId", "")):
            return 400, "documentId: serve un UUID scelto da chi invia"
        return self._misfit(request)

    def _misfit(self, request: SimRequest) -> tuple[int, str] | None:
        """Ciò che non va nel file o nel suo profilo."""
        if not request.header("Content-Type").lower().startswith("text/xml"):
            return 415, "serve Content-Type: text/xml"
        invoice, profile = _invoice_in(request.body), request.query.get("documentProfileId", "")
        if invoice is None:
            return 400, "il documento non è una fattura UBL"
        if _kind(invoice) not in profile.lower():
            return 400, f"documentProfileId: per questo documento serve un profilo {_kind(invoice)}"
        return None

    def _taken(self, request: SimRequest, document: SimulatedDocument) -> SimResponse:
        document.notes.setdefault("profile", request.query.get("documentProfileId", ""))
        where = f"{request.path.rpartition('/')[0]}/{document.key}/dispatches/{_dispatch_id(document)}"
        return _xml("DocumentDispatchResponse", {
            "DocumentId": document.key, "DispatchId": _dispatch_id(document)}, 201).with_headers(Location=where)

    def _validated(self, request: SimRequest) -> SimResponse:
        wrong, receiver = self._misfit(request), request.query.get("receiverCompanyId")
        if wrong is not None:
            return self.error(*wrong)
        if receiver is not None and not _UUID.fullmatch(receiver):
            return self.error(412, "Nessuna connessione attiva con questa azienda")
        return SimResponse(204)

    # ── a che punto è ─────────────────────────────────────────────────
    def _sent(self, request: SimRequest) -> SimulatedDocument | None:
        """Il documento della richiesta: col suo identificativo, o con quello scelto da chi l'ha mandato."""
        found = _DOCUMENTS.search(request.path)
        key = request.query.get("documentId") or (found["id"] if found else "")
        return self._keys.get(key) or self.find(key)

    def _state(self, request: SimRequest) -> SimResponse:
        """I metadati di un documento, o il suo ultimo invio nell'elenco degli invii."""
        document = self._sent(request)
        if request.path.rstrip("/").endswith("/dispatches"):
            return json_response([self._dispatch(document)] if document else []) if _wants_json(request) else (
                self.error(406, "qui l'elenco si scrive in JSON"))
        if document is None:
            return self._missing()
        event = self.network.read(document)[-1]
        return _xml("DocumentMetadata", {
            "DocumentId": document.key, "State": "LOCKED", "Created": _written(document.submission.submitted_at),
            "LastEdit": _written(event.at), "Tags": "", "PropertyList": "",
            "DispatchState": _dispatch_state(event), "Received": "false", "ProcessState": "PENDING",
            "UnifiedState": self._word(document, event), "OwnerCompanyAccountId": _OURS})

    def _word(self, document: SimulatedDocument, event: MockEvent) -> str:
        return "PAID_CONFIRMED" if event.key.endswith("-PD") else self.dialect.word(document, event) or "UNDETERMINED"

    def _dispatch(self, document: SimulatedDocument) -> dict[str, Any]:
        event = self.network.events(document)[-1]
        state = _dispatch_state(event)
        return {"DispatchId": _dispatch_id(document), "ObjectId": document.key,
                "Created": _written(document.submission.submitted_at), "DispatchState": state,
                "LastStateChange": _written(event.at), "DispatchChannel": "TRADESHIFT",
                **({"FailureReason": event.message} if state == "FAILED" else {})}

    def _latest(self, request: SimRequest) -> SimResponse:
        document = self._sent(request)
        return self._missing() if document is None else _xml("Dispatch", self._dispatch(document))

    # ── ciò che arriva ────────────────────────────────────────────────
    def _listing(self, request: SimRequest) -> SimResponse:
        """Una pagina della posta in arrivo."""
        asked = request.query
        if not _wants_json(request):
            return self.error(406, "Accept: application/json (l'elenco in XML qui non c'è)")
        if asked.get("stag") != "inbox" or asked.get("type") not in ("invoice", "creditnote"):
            return self.error(400, "qui si chiedono solo le fatture della posta in arrivo: stag=inbox, type=invoice")
        try:
            page, limit = int(asked.get("page", 0)), min(int(asked.get("limit", 25)), 100)
            start = datetime.fromisoformat(asked["createdAfter"]) if "createdAfter" in asked else None
        except ValueError:
            return self.error(400, "page, limit o createdAfter non si leggono")
        found = [one for one in (self.inbox.arrivals or ()) if (start is None or one.at > start)
                 and asked.get("withouttag") not in self._tags.get(one.key, ())]
        if asked.get("ascending") != "true":
            found.reverse()
        shown = found[page * limit:(page + 1) * limit]
        return json_response({"itemsPerPage": limit, "itemCount": len(found), "indexing": False, "pageId": page,
                              "numPages": -(-len(found) // limit), "Document": [self._told_of(one) for one in shown]})

    def _told_of(self, arrival: SimulatedArrival) -> dict[str, Any]:
        invoice, at = arrival.invoice, _written(arrival.at)
        kind = _kind(invoice) if invoice else "invoice"
        about = {"document.total": str(invoice.total_document()), "document.currency": invoice.currency,
                 "document.issuedate": invoice.date.isoformat()} if invoice else {}
        return {"DocumentId": arrival.key, "ID": invoice.number if invoice else "", "LastEdit": at,
                "DocumentType": {"mimeType": "text/xml", "documentProfileId": f"tradeshift.{kind}.ubl.1.0",
                                 "type": kind},
                "ReceiverCompanyName": "Azienda d'esempio", "Tags": {"Tag": sorted(self._tags.get(arrival.key, ()))},
                "ItemInfos": [{"type": name, "value": value} for name, value in about.items()],
                "SentReceivedTimestamp": at, "ProcessState": "PENDING", "UnifiedState": "DELIVERED",
                "Deleted": False, "Properties": []}

    def _arrival(self, request: SimRequest) -> SimulatedArrival | None:
        found = _DOCUMENTS.search(request.path)
        return self.inbox.arrivals.find(found["id"]) if found and self.inbox.arrivals else None

    def _opened(self, request: SimRequest) -> SimResponse:
        arrival = self._arrival(request)
        if arrival is None:
            return self._missing()
        if "text/xml" not in request.header("Accept"):
            return self.error(406, "Accept: text/xml")
        return xml_response(arrival.content)

    def _tagged(self, request: SimRequest) -> SimResponse:
        arrival = self._arrival(request)
        if arrival is None:
            return self._missing()
        self._tags.setdefault(arrival.key, set()).add(request.segments[-1])
        arrival.confirmed = True
        return SimResponse(201)

    def _answered(self, request: SimRequest) -> SimResponse:
        """Chi ha mandato una fattura, o la risposta che la accetta."""
        arrival = self._arrival(request)
        if arrival is None or arrival.invoice is None:
            return self._missing()
        if request.method == "GET":
            return text_response(_SUPPLIER, mime="text/plain")
        if not request.header("Content-Type").lower().startswith(("text/xml", "application/xml")):
            return self.error(400, "serve Content-Type: text/xml")
        told, why = _read_answer(request.body, arrival.invoice)
        if why:
            return self.error(400, why)
        arrival.responses.append(told)
        return SimResponse(204)


# ── leggere e scrivere ─────────────────────────────────────────────────────


def _wants_json(request: SimRequest) -> bool:
    return "application/json" in request.header("Accept").lower()


def _written(at: datetime) -> str:
    """«2016-09-02T01:07:21.461Z», come negli esempi."""
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _dispatch_id(document: SimulatedDocument) -> str:
    return f"{document.key}-D1"


def _dispatch_state(event: MockEvent) -> str:
    if event.status in _FAILED and not is_customer_refusal(event):
        return "FAILED"
    return "PROCESSING" if event.status in (STATUS_SUBMITTED, STATUS_PENDING) else "COMPLETED"


def _invoice_in(content: bytes) -> Invoice | None:
    try:
        return parse_invoice(content)
    except (EInvoiceError, ValueError):
        return None


def _kind(invoice: Invoice) -> str:
    return "creditnote" if invoice.document_type.is_credit_note else "invoice"


def _xml(name: str, fields: Mapping[str, Any], status: int = 200, namespace: str = _PUBLIC) -> SimResponse:
    """Una risposta coi campi negli elementi; le voci di un elenco ripetono il nome."""
    root = ET.Element(name, {"xmlns": namespace})
    for field, value in fields.items():
        for one in value if isinstance(value, list) else [value]:
            child = ET.SubElement(root, field)
            if not isinstance(one, Mapping):
                child.text = str(one)
                continue
            for inner, text in one.items():
                ET.SubElement(child, inner).text = str(text)
    return xml_response(ET.tostring(root, encoding="utf-8"), status)


def _read_answer(content: bytes, invoice: Invoice) -> tuple[dict[str, str], str]:
    """Che cosa dice una risposta, e che cosa non va."""
    try:
        root = read_root(content)
    except EInvoiceError:
        return {}, "il corpo non è XML"

    def text(path: str) -> str:
        return (root.findtext(path) or "").strip()

    def company(side: str) -> str:
        found = root.find(f"{_CAC}{side}Party/{_CAC}PartyIdentification/{_CBC}ID")
        return (found.text or "").strip() if found is not None and found.get("schemeID") == "TS:ID" else ""

    response, reference = (f"{_CAC}DocumentResponse/{_CAC}{name}" for name in ("Response", "DocumentReference"))
    if (company("Sender"), company("Receiver")) != (_OURS, _SUPPLIER):
        return {}, "SenderParty e ReceiverParty non sono chi ha ricevuto la fattura e chi l'ha mandata"
    if text(f"{response}/{_CBC}ResponseCode") != _ACCEPTED:
        return {}, f"ResponseCode: la documentazione pubblica solo {_ACCEPTED}"
    if (text(f"{reference}/{_CBC}ID"), text(f"{reference}/{_CBC}IssueDate")) != (
            invoice.number, invoice.date.isoformat()):
        return {}, "DocumentReference non è la fattura a cui si risponde"
    if text(f"{reference}/{_CBC}DocumentTypeCode") != "Invoice" or invoice.document_type.is_credit_note:
        return {}, "DocumentTypeCode: la documentazione pubblica solo Invoice"
    return {"word": _ACCEPTED, "note": text(f"{response}/{_CBC}Description")}, ""
