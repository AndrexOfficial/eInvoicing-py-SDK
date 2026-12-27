"""Basware: gli allegati, la fattura nel loro JSON, la coda sola di esiti e arrivi.

Le forme sono quelle di https://web.archive.org/web/20250117085442/https://network-developer.basware.com/api/ («API for
Invoices v3», «API for Notifications v2», «Error codes», «Notification details») e dei comandi di
https://web.archive.org/web/20260611075114/https://developer.basware.com/en/api/network/guide, lette il 2026-12-26.

Sono nostri, perché le pagine non li dicono:

* lo stato HTTP di ogni codice d'errore, gli errori senza un codice (401, 404 di un file, 415, 429), lo stato di un
  allegato preso;
* i passi di una fattura, che sono quelli di Peppol. Le sue regole qui non valgono;
* gli identificativi, che là sono UUID, l'ordine della coda, il file di validazione;
* la risposta a un ``bumId`` ripetuto con lo stesso ``clientToken``: vale come presa, e non nasce niente.

La coda è una sola. Finché non si è mandato niente leggerla è l'operazione ``inbox``; dopo è ``status``, perché è lì
che si leggono gli esiti. L'identificativo di una fattura lo sceglie chi la manda: il suo stato lo sa solo il
simulatore che l'ha ricevuta.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import unquote

from ...errors import EInvoiceError
from ...formats import get_renderer
from ...mock.model import MockEvent
from ..arrivals import ARRIVAL_MARK, Arrivals, SimulatedArrival
from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import Plan
from ._basware_invoice import BAD_FIELD, BAD_FORMAT, NOTICE, Refused, check, data_of, invoice_in, opened, read_document
from ._links import origin_of
from .base import Settings, Webhook, keep
from .elements import fields_document
from .hub import HubService, _parts

__all__ = ["BaswareService"]

_PATH = re.compile(r"/(?P<version>v[23])/(?P<what>invoices|files|notifications)(?:/(?P<id>[^/]+))?$")
#: Metodo, risorsa, con un identificativo → l'operazione.
_ROUTES = {
    ("POST", "files", False): "attach", ("GET", "files", True): "download", ("POST", "invoices", True): "send",
    ("GET", "invoices", True): "lookup", ("GET", "notifications", False): "inbox",
    ("DELETE", "notifications", True): "confirm", ("POST", "notifications", False): "respond"}
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_BUM_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
#: Un paese che non c'è: la rete è la stessa per tutti, senza le regole nazionali di chi emette.
_NOWHERE = "XX"
#: Come comincia l'identificativo di una notifica, e quello di un file di validazione.
_MARK, _REPORT = f"{TEXT_MARK}WH-", f"{TEXT_MARK}VAL-"

_ABSENT, _TAKEN, _DISABLED, _BROKEN = "Error.003.0001", "Error.003.0038", "Error.001.0012", "Error.001.0006"
_BAD_BUM_ID, _BAD_FILE_TYPE, _BAD_EXTENSION = "Error.004.0003", "Error.003.0020", "Error.004.0005"
#: Il tipo di un errore che non è ``VALIDATION``.
_TYPES = {"": "SECURITY", _DISABLED: "BUSINESS", _BROKEN: "TECHNICAL"}
_FILE_TYPES = ("imageFile", "attachmentFile", "dataFile")
_EXTENSIONS = ("csv", "doc", "docx", "htm", "html", "jpeg", "jpg", "odt", "pdf", "png", "ppt", "pptx", "rtf", "tif",
               "tiff", "txt", "xls", "xlsx", "xml", "zip")

_LOST = ("TechnicalReject", "Undelivered", "The business document cannot be delivered to the recipient")
#: Un passo della rete → ``responseCode``, ``actionCode`` e che cosa vuol dire. Degli altri passi non si avvisa.
_TOLD = {
    "C2": ("TechnicalAccept", "ReceivedForProcessing",
           "Basware Network has received the business document for processing"),
    "AS4": ("TechnicalAccept", "Delivered", "The business document has been delivered to the recipient"),
    "RETRY": ("TechnicalInformation", "DeliveryDelayed", "A temporary delivery failure has occurred"),
    "MLR-RE": ("TechnicalReject", "InvalidContent",
               "The business document has been rejected because its content is invalid"),
    "IMR-AP": ("BusinessAccept", "DocumentAccepted", "The recipient has accepted the business document"),
    "IMR-RE": ("BusinessReject", "DocumentRejected", "The recipient has rejected the business document"),
    "IMR-PD": ("BusinessInformation", "Paid", "Recipient has initiated the bank payment"),
    **dict.fromkeys(("FAIL", "SMP", "ERR"), _LOST)}
#: Ciò che chi riceve può dire di una fattura: «Can be sent by API client?».
_ANSWERS = (("BusinessAccept", "DocumentAccepted"), ("BusinessReject", "DocumentRejected"))


@dataclass(frozen=True)
class _File:
    """Un allegato caricato."""

    bum_id: str
    kind: str
    mime: str
    content: bytes = field(repr=False)


class BaswareService(HubService):
    """La rete, vista da un'azienda che manda e che riceve."""

    operations = (*HubService.operations, "attach", "download")  # type: ignore[assignment]

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        network.environment.enforce_rules = False
        self.inbox.arrivals = Arrivals(settings, network, named=lambda key, _content, _at: f"{key}/{_MARK}{key}")
        self._uploads: dict[str, _File] = {}
        #: Le notifiche già tolte dalla coda.
        self._deleted: dict[str, bool] = {}
        self._replies: dict[str, Callable[[SimRequest, Plan], SimResponse]] = {
            "attach": self._attach, "download": self._download, "send": self._send, "lookup": self._stored,
            "file": self._stored, "access": self._page, "inbox": self._page, "status": self._page,
            "confirm": self._acknowledge, "respond": self._answered}

    def route(self, request: SimRequest) -> str | None:
        found = _PATH.search(request.path)
        if found is None or (found["what"] == "invoices") != (found["version"] == "v3"):
            return None
        operation = _ROUTES.get((request.method, found["what"], found["id"] is not None))
        if operation == "lookup" and unquote(found["id"]).startswith(ARRIVAL_MARK):
            return "file"
        if operation != "inbox":
            return operation
        if self._access is not None and self._access.match(request) is not None:
            return "access"
        return "status" if self.network.documents else "inbox"

    def respond(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if not self.authorized(request):
            return self.error(401, "Credenziali mancanti o non valide", operation=operation)
        try:
            if _UUID.fullmatch(request.header("X-BW-REQUEST-ID")) is None:
                raise Refused(BAD_FORMAT, "X-BW-REQUEST-ID manca, o non è un UUID")
            return self._replies[operation](request, plan)
        except Refused as exc:
            return self._refusal(exc.status, exc.code, str(exc))

    def arrival_webhooks(self) -> list[Webhook]:
        return []

    # ── le risposte ───────────────────────────────────────────────────
    @staticmethod
    def _told_as(fields: dict[str, Any], status: int = 200) -> SimResponse:
        """Una risposta in JSON, con gli importi scritti come numeri."""
        return SimResponse(status, {"Content-Type": "application/json"},
                           json.dumps(fields, ensure_ascii=False, default=float).encode())

    def _refusal(self, status: int, code: str, message: str) -> SimResponse:
        return self._told_as({"error": {
            "id": self.network.ids.text(), "type": _TYPES.get(code, "VALIDATION"), "message": message,
            **({"code": code} if code else {}), "info": "Errore simulato"}}, status)

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        code = _BROKEN if status >= 500 else _DISABLED if status == 403 else ""
        return self._refusal(status, code, message)

    @staticmethod
    def _wants(request: SimRequest, kind: str) -> None:
        if not request.header("Content-Type").lower().startswith(kind):
            raise Refused(BAD_FORMAT, f"serve Content-Type: {kind}", 415)

    # ── gli allegati ──────────────────────────────────────────────────
    def _attach(self, request: SimRequest, _plan: Plan) -> SimResponse:
        self._wants(request, "multipart/mixed")
        parts = {name: (part, content) for name, part, content in _parts(request)}
        if set(parts) != {"request", "file"}:
            raise Refused(BAD_FORMAT, "servono due parti, request e file")
        told, (part, content) = opened(parts["request"][1]), parts["file"]
        check(told, {"bumId*": "text", "fileType*": "text"}, "request")
        name = part.get_filename() or ""
        if _BUM_ID.fullmatch(told["bumId"]) is None:
            raise Refused(_BAD_BUM_ID, "bumId è un UUID in minuscolo")
        if told["fileType"] not in _FILE_TYPES:
            raise Refused(_BAD_FILE_TYPE, f"fileType è uno fra {', '.join(_FILE_TYPES)}")
        if not name.isascii():
            raise Refused(BAD_FORMAT, "nelle intestazioni, nomi di file compresi, ci sono solo caratteri US-ASCII")
        if name.rpartition(".")[2].lower() not in _EXTENSIONS:
            raise Refused(_BAD_EXTENSION, "la rete non prende file di questo formato")
        key = self.network.ids.text()
        keep(self._uploads, key, _File(told["bumId"], told["fileType"], part.get_content_type(), content))
        return self._told_as({"version": "1.0", "fileId": key})

    def _download(self, request: SimRequest, _plan: Plan) -> SimResponse:
        found = self._file(request.segments[-1])
        if found is None:
            raise Refused("", "questo file non c'è", 404)
        return SimResponse(200, {"Content-Type": found.mime, "X-BW-BUM-ID": found.bum_id,
                                 "X-BW-FILE-TYPE": found.kind}, found.content)

    def _file(self, key: str) -> _File | None:
        """Un file caricato, un file di validazione o l'allegato di una fattura arrivata."""
        if key.startswith(_REPORT):
            document = self.network.documents.get(key.removeprefix(_REPORT))
            return self._validation(document) if document is not None else None
        if not key.startswith(ARRIVAL_MARK):
            return self._uploads.get(key)
        bum_id, _, number = key.rpartition("-")
        arrival = self._arrival(bum_id)
        attached = arrival.invoice.attachments if arrival is not None and arrival.invoice else []
        if not number.isdigit() or not 1 <= int(number) <= len(attached):
            return None
        one = attached[int(number) - 1]
        return _File(bum_id, "attachmentFile", one.mime, one.content)

    def _validation(self, document: SimulatedDocument) -> _File:
        """Che cosa ha trovato la rete in una fattura."""
        last = self.network.events(document)[-1]
        report = fields_document({"document": document.key, "outcome": last.native_status, "message": last.message})
        return _File(document.key, "dataFile", "application/xml", report.body)

    # ── una fattura ───────────────────────────────────────────────────
    def _send(self, request: SimRequest, plan: Plan) -> SimResponse:
        bum_id = request.segments[-1]
        self._wants(request, "application/json")
        if _BUM_ID.fullmatch(bum_id) is None:
            raise Refused(_BAD_BUM_ID, "bumId è un UUID in minuscolo")
        if request.query.get("action", "startDelivery") != "startDelivery":
            raise Refused(BAD_FIELD, "qui una fattura si consegna sempre: action è startDelivery")
        told, known = read_document(request.body), self.network.documents.get(bum_id)
        if known is not None and known.notes["told"]["clientToken"] != told["clientToken"]:
            raise Refused(_TAKEN, "c'è già un documento con questo bumId", 409)
        if known is None:
            uploads = [self._uploads.get(one["refId"]) for one in told.get("fileRefs") or []]
            if any(one is None or one.bum_id != bum_id for one in uploads):
                raise Refused(BAD_FIELD, "fileRefs cita un file che non è stato caricato per questo documento")
            self._keep(bum_id, told, plan)
        return SimResponse(201)

    def _keep(self, bum_id: str, told: dict[str, Any], plan: Plan) -> None:
        """Affida la fattura alla rete, riscritta in un formato che lei legge."""
        invoice = invoice_in(told)
        try:
            content = get_renderer("ubl").render(invoice).content
        except EInvoiceError:
            content = json.dumps(told, default=float).encode()
        submission = self.network.submit(content, filename="invoice.xml", plan=plan, standard="ubl", country=_NOWHERE)
        # Restano i rilievi chiesti dallo scenario: quelli di Peppol su questa rete non contano, e non fanno di un
        # destinatario che non c'è un documento sbagliato.
        submission.findings = [one for one in submission.findings
                               if one.rule_set == "mock" and one.code != "MOCK-UNREADABLE"]
        if submission.requested == "unknown_recipient":
            submission.scenario = submission.requested
        self.network.remember(bum_id, submission, plan, told=told)

    def _stored(self, request: SimRequest, _plan: Plan) -> SimResponse:
        """Un documento, mandato o arrivato."""
        key = request.segments[-1]
        arrival, sent = self._arrival(key), self.network.documents.get(key)
        if arrival is not None:
            invoice = arrival.invoice
            files = [{"refId": f"{key}-{number}", "fileType": "attachmentFile"}
                     for number in range(1, len(invoice.attachments) + 1)] if invoice else []
            return self._told_as({"bumId": key, "documentType": _kind(arrival), "fileRefs": files,
                                  "data": data_of(invoice) if invoice else {}})
        if sent is None:
            raise Refused(_ABSENT, "questo documento non c'è", 404)
        told = sent.notes["told"]
        files = [{"refId": one["refId"], "fileType": self._uploads[one["refId"]].kind}
                 for one in told.get("fileRefs") or [] if one["refId"] in self._uploads]
        return self._told_as({"bumId": key, "documentType": told["documentType"], "fileRefs": files,
                              "data": told["data"]})

    # ── la coda ───────────────────────────────────────────────────────
    def _arrival(self, bum_id: str) -> SimulatedArrival | None:
        return self.arrivals.find(bum_id) if self.arrivals is not None else None

    def _queue(self, origin: str, *, read: bool = False) -> list[dict[str, Any]]:
        """Le notifiche non ancora tolte: prima gli arrivi, poi gli esiti. ``read``: contano come una lettura."""
        waiting = [self._notice(origin, arrival.key.partition("/")[0], _kind(arrival), arrival.at,
                                arrival.key.partition("/")[2], ("TechnicalInformation", "Received",
                                                                "The recipient has received the business document"))
                   for arrival in (self.arrivals.all() if self.arrivals else []) if not arrival.confirmed]
        for document in self.network.documents.values():
            kind, seen = document.notes["told"]["documentType"], Counter[str]()
            for event in self._steps(document, read=read):
                seen[event.key] += 1
                mark = f"{_MARK}{event.key}.{seen[event.key]}-{document.key}"
                waiting.append(self._notice(origin, document.key, kind, event.at, mark, _TOLD[event.key],
                                            event.message))
        return [one for one in waiting if one["acknowledgementId"] not in self._deleted]

    def _steps(self, document: SimulatedDocument, *, read: bool) -> Iterator[MockEvent]:
        """I passi di cui la rete avvisa, nell'ordine e nel numero dello scenario."""
        events = [one for one in (self.network.read(document) if read else self.network.events(document))
                  if one.key in _TOLD]
        for event in reversed(events) if document.plan.out_of_order else events:
            yield from [event] * document.plan.repeat

    @staticmethod
    def _notice(origin: str, bum_id: str, kind: str, at: datetime, mark: str, told: tuple[str, str, str],
                details: str = "") -> dict[str, Any]:
        code, action, meaning = told
        more = [{"name": "DeliveryMeansCode", "value": "ElectronicDelivery"}] if action == "Delivered" else []
        if action in ("Delivered", "InvalidContent"):
            more.append({"name": "ValidationFileReference", "value": f"{_REPORT}{bum_id}"})
        return {
            "resourceId": bum_id, "notificationType": "BusinessDocument", "resourceType": _resource(kind),
            "acknowledgementId": mark, "responseCode": code, "responseType": "BCN:responsecode-v1",
            "actionCode": action, "actionType": "BCN:actioncode-v1",
            **({"additionalActionProperties": more} if more else {}),
            "notificationCreated": str(int(at.timestamp() * 1000)), "description": meaning,
            **({"detailedDescription": details} if details else {}),
            "links": [{"rel": "businessDocument", "href": f"{origin}/v3/invoices/{bum_id}", "method": "GET"},
                      {"rel": "notification", "href": f"{origin}/v2/notifications/{mark}", "method": "DELETE"}]}

    def _page(self, request: SimRequest, _plan: Plan) -> SimResponse:
        asked = [request.query.get(name, "") for name in ("page", "pageSize")]
        page, size = (int(one) if one.isdigit() else 0 for one in asked)
        if page < 1 or not 1 <= size <= 5000:
            raise Refused(BAD_FIELD, "page parte da 1, pageSize va da 1 a 5000")
        # Una lettura è la coda intera: le pagine dopo la prima, e la prova dell'accesso, non contano.
        queue = self._queue(origin_of(request), read=page == 1 and size > 1)
        wanted = request.query.get("documentType")
        queue = [one for one in queue if wanted in (None, one["resourceType"])]
        return self._told_as({"hasMoreItems": len(queue) > page * size,
                              "notifications": queue[(page - 1) * size:page * size]})

    def _acknowledge(self, request: SimRequest, _plan: Plan) -> SimResponse:
        key = request.segments[-1]
        notice = next((one for one in self._queue("") if one["acknowledgementId"] == key), None)
        if notice is None:
            raise Refused("", "questa notifica non c'è", 404)
        arrival = self._arrival(notice["resourceId"])
        if arrival is not None:
            arrival.confirmed = True
        else:
            keep(self._deleted, key, True)
        return SimResponse(200)

    def _answered(self, request: SimRequest, _plan: Plan) -> SimResponse:
        """Chi riceve approva o rifiuta una fattura."""
        self._wants(request, "application/json")
        told = opened(request.body)
        check(told, NOTICE, "notifica")
        if (told["responseCode"], told["actionCode"]) not in _ANSWERS:
            raise Refused(BAD_FIELD, "chi riceve può dire solo DocumentAccepted o DocumentRejected")
        if re.fullmatch(r"\d{13}", told["notificationCreated"]) is None:
            raise Refused(BAD_FIELD, "notificationCreated sono i millisecondi dal 1970")
        arrival = self._arrival(told["resourceId"])
        if arrival is None:
            raise Refused(_ABSENT, "questo documento non c'è", 404)
        if told["resourceType"] != _resource(_kind(arrival)):
            raise Refused(BAD_FIELD, "resourceType non è quello del documento")
        note = told.get("detailedDescription")
        arrival.responses.append({"word": told["actionCode"], **({"note": note} if note else {})})
        return SimResponse(201)


def _kind(arrival: SimulatedArrival) -> str:
    """``documentType``. Un file che non si legge arriva come una fattura vuota."""
    invoice = arrival.invoice
    return "CreditNote" if invoice is not None and invoice.document_type.is_credit_note else "Invoice"


def _resource(kind: str) -> str:
    """``documentType`` → ``resourceType``, scritto come nella documentazione."""
    return "CreditNode" if kind == "CreditNote" else kind
