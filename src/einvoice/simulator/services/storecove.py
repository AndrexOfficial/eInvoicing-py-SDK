"""Storecove: la coda degli avvisi, le prove coi file a un indirizzo che scade, le risposte.

Le forme sono quelle di https://web.archive.org/web/20260716232240/https://www.storecove.com/docs/,
letta il 2026-12-26: gli avvisi (§3.3.4, §3.4.2), la coda che ne dà uno per volta e un 204 quando è
vuota (§5.1.8), la prova (§5.2.46), la risposta a una fattura (§5.2.43, §5.2.57), un 422 fatto di
``source`` e ``details`` (§5.2.53).

Sono nostri: gli identificativi, che là sono UUID; l'host dei file e la loro durata; l'XML della
consegna; il file ricevuto scritto in base64; il «no» a una risposta che cita un documento
sconosciuto, e a un incasso che non è di una fattura francese inviata (§6.1.8): l'avviso che lo segue
non è pubblicato, e non arriva. Di fatture d'esempio ne arriva una sola: le altre starebbero dietro la prima finché
qualcuno non la conferma.
"""
from __future__ import annotations

import base64
import json
import re
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any, ClassVar
from urllib.parse import quote
from xml.etree import ElementTree as ET

from ...errors import EInvoiceError
from ...parsing import parse_invoice
from ...transport.base import STATUS_DELIVERED
from ..arrivals import Arrivals, SimulatedArrival
from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import Plan
from ._links import SignedLinks, origin_of
from ._sbdh import described
from .base import Settings, Webhook
from .elements import fields_document
from .fields import take
from .hub import HubService

__all__ = ["StorecoveService"]

_QUEUE = re.compile(r"/webhook_instances(?:/(?P<id>[^/]+))?/?$")
_PROOF = re.compile(r"/document_submissions/(?P<id>[^/]+)/evidence(?:/(?P<which>sending|clearing))?/?$")
_LINK = re.compile(r"/evidence_documents/[^/]+$")
_LINK_LIFE = timedelta(minutes=15)
#: Come comincia l'identificativo di un avviso.
_NOTICE = f"{TEXT_MARK}WH-"
_TENANT = "SIM-TENANT"
#: Le risposte 401, 403 e 404 non hanno un corpo: «No Content».
_SILENT_ERRORS = (401, 403, 404)
#: I campi con cui un documento parla di un altro, ricevuto o inviato.
_ABOUT = {"forDocumentGuid", "forDocumentSubmissionGuid"}
_CODES = ("AB", "IP", "UQ", "CA", "RE", "AP", "PD")
#: §5.2.102: «Only mode=auto is currently supported».
_COLLECTED = {"documentType": "payment_received_notification", "paymentReceivedNotification": {"mode": "auto"}}
#: Quelle che la rete non prende senza un chiarimento: PEPPOL-T111-R001.
_CLARIFIED = ("CA", "UQ", "RE")
_REASONS = {
    "OPStatusReason": ("NON", "REF", "LEG", "REC", "QUA", "DEL", "PRI", "QTY", "ITM", "PAY", "UNR", "FIN", "PPD",
                       "OTH"),
    "OPStatusAction": ("NOA", "PIN", "NIN", "CNF", "CNP", "CNA")}


class _LastSample(Arrivals):
    """Fra le fatture d'esempio, solo quella dell'ultimo giorno lavorativo."""

    def all(self) -> list[SimulatedArrival]:
        today = self._network.now().date()
        next(filter(None, (self._sample(today - timedelta(days=back)) for back in range(8))), None)
        return sorted(self._known.values(), key=lambda arrival: (arrival.at, arrival.key))


class StorecoveService(HubService):
    """L'invio di ogni hub, e ciò che Storecove racconta dopo."""

    operations = (*HubService.operations, "download")  # type: ignore[assignment]
    #: Un file si apre col suo indirizzo, senza la chiave.
    open_operations: ClassVar[tuple[str, ...]] = (*HubService.open_operations, "download")
    public_operations: ClassVar[tuple[str, ...]] = ("download",)

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self.inbox.arrivals = _LastSample(settings, network, named=lambda key, _content, _at: f"{key}/{_NOTICE}{key}")
        self._links = SignedLinks(network, _LINK_LIFE)
        #: Gli avvisi già tolti dalla coda, e quelli sull'esito delle risposte.
        self._deleted: set[str] = set()
        self._outcomes: list[tuple[datetime, str, dict[str, Any]]] = []
        #: Le chiavi degli incassi già dichiarati.
        self._collected_keys: set[str] = set()

    def route(self, request: SimRequest) -> str | None:
        reading = request.method == "GET"
        if _LINK.search(request.path):
            return "download" if reading else None
        if _PROOF.search(request.path):
            return "evidence" if reading else None
        if request.method == "POST" and self._upload_route.match(request) is not None:
            return "respond" if _ABOUT & set(request.json_object()) else "send"
        return super().route(request)

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        super().error(status, message, operation=operation)
        if status in _SILENT_ERRORS:
            return SimResponse(status)
        return json_response([{"source": "simulator", "details": message}], status)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        replies: dict[str, Callable[[SimRequest], SimResponse]] = {
            "inbox": self._head, "confirm": self._delete, "file": self._original, "evidence": self._proof,
            "download": self._download, "respond": self._response}
        reply = replies.get(operation)
        return reply(request) if reply is not None else super().answer(request, operation, plan)

    def _wrong(self, request: SimRequest) -> tuple[int, str] | None:
        if not isinstance(request.json_object().get("legalEntityId"), int):
            return 422, "legalEntityId manca, o non è un numero"
        return super()._wrong(request)

    # ── la coda ───────────────────────────────────────────────────────
    def _queue(self) -> list[tuple[str, dict[str, Any]]]:
        """Gli avvisi ancora da togliere, dal più vecchio."""
        told = sorted((*self._announced(), *self._sent(), *self._outcomes), key=lambda one: one[0])
        return [(key, payload) for _at, key, payload in told if key not in self._deleted]

    def _announced(self) -> Iterator[tuple[datetime, str, dict[str, Any]]]:
        for arrival in self.arrivals.all() if self.arrivals else []:
            if not arrival.confirmed:
                yield arrival.at, arrival.key.partition("/")[2], _arrived(arrival)

    def _sent(self) -> Iterator[tuple[datetime, str, dict[str, Any]]]:
        """Gli esiti degli invii. Lo stesso avviso ripetuto ha un altro identificativo."""
        for document in self.network.documents.values():
            told: Counter[str] = Counter()
            for hook in self.webhooks(document):
                told[hook.kind] += 1
                yield hook.at, f"{_NOTICE}{hook.kind}.{told[hook.kind]}-{document.key}", hook.payload

    def _head(self, _request: SimRequest) -> SimResponse:
        queue = self._queue()
        if not queue:
            return SimResponse(204)
        return json_response({"guid": queue[0][0], "body": json.dumps(queue[0][1], ensure_ascii=False)})

    def _delete(self, request: SimRequest) -> SimResponse:
        found = _QUEUE.search(request.path)
        key = request.segments[-1] if found and found["id"] else ""
        if key not in dict(self._queue()):
            return self.error(404, "Avviso non trovato")
        arrival = self.arrivals.find(key.removeprefix(_NOTICE)) if self.arrivals else None
        if arrival is not None:
            arrival.confirmed = True
        else:
            self._deleted.add(key)
        return SimResponse(204)

    def arrival_webhooks(self) -> list[Webhook]:
        return [self.hook(arrival.key, "IN", arrival.at, _arrived(arrival))
                for arrival in (self.arrivals.all() if self.arrivals else [])]

    def _original(self, request: SimRequest) -> SimResponse:
        key = request.segments[-2]
        arrival = self.arrivals.find(key) if self.arrivals else None
        if arrival is None:
            return self.error(404, "Documento non trovato")
        return json_response({"direction": "in", "guid": key, "legalEntityId": 1,
                              "original": base64.b64encode(arrival.content).decode("ascii")})

    # ── le prove ──────────────────────────────────────────────────────
    def _proof(self, request: SimRequest) -> SimResponse:
        """La prova di una consegna. Di una verifica dell'autorità, su Peppol, non ce n'è."""
        found = _PROOF.search(request.path)
        document = self.find(found["id"]) if found and found["which"] != "clearing" else None
        event = next((one for one in self.network.events(document) if one.status == STATUS_DELIVERED), None) \
            if document is not None else None
        if document is None or event is None:
            return self.error(404, "Non c'è una prova")
        sender, receiver = _parties(document)
        receipt = fields_document({"document": document.key, "at": event.at.isoformat(), "message": event.message})
        expires = self.network.now().astimezone(UTC) + _LINK_LIFE
        return json_response({
            "guid": document.key, "sender": sender, "receiver": receiver, "network": "peppol",
            "documents": [{"mime_type": "application/xml", "expires_at": f"{expires:%Y-%m-%d %H:%M:%S}+00:00",
                           "document": f"{origin_of(request)}/evidence_documents/"
                                       f"{quote(self._links.mark(document.key), safe='')}"}],
            "evidence": {"message_id": document.network_id, "transmission_id": document.network_id,
                         "receiving_accesspoint": "SIM-AP", "xml": receipt.body.decode("utf-8")}})

    def _download(self, request: SimRequest) -> SimResponse:
        key = self._links.read(request.segments[-1])
        document = self.find(key) if key else None
        if request.header("Authorization") or document is None:
            return SimResponse(403)
        return SimResponse(200, {"Content-Type": "application/xml"}, document.content)

    # ── le risposte ───────────────────────────────────────────────────
    def _response(self, request: SimRequest) -> SimResponse:
        sent = request.json_object()
        if "forDocumentGuid" not in sent:
            return self._collected(sent)
        arrival = self.arrivals.find(str(sent["forDocumentGuid"])) if self.arrivals else None
        said, why = _checked(sent)
        if arrival is None or why:
            return json_response([{"source": "document", "details": why or "forDocumentGuid sconosciuto"}], 422)
        arrival.responses.append(said)
        key = f"{TEXT_MARK}RE-{len(self._outcomes)}"
        self._outcomes.append((self.network.now(), f"{_NOTICE}{key}", {
            "event_type": "document_submission", "event_group": "invoice_response", "event": "succeeded",
            "details": "", "response_document": None, "guid": key, "tenant_id": _TENANT}))
        return json_response({"guid": key})

    def _collected(self, sent: dict[str, Any]) -> SimResponse:
        """L'incasso di una fattura inviata."""
        document, key = self.find(str(sent["forDocumentSubmissionGuid"])), str(sent.get("idempotencyGuid") or "")
        why = ""
        if sent.get("document") != _COLLECTED or "legalEntityId" in sent:
            why = "documentType payment_received_notification, con mode auto e senza legalEntityId"
        elif document is None or document.rejected or not _is_french(document):
            why = "forDocumentSubmissionGuid: serve una fattura francese inviata"
        elif key in self._collected_keys:
            why = "idempotencyGuid già usato"
        if why or document is None:
            return json_response([{"source": "document", "details": why}], 422)
        self._collected_keys |= {key} - {""}
        told = document.notes.setdefault("responses", [])
        told.append({"word": _COLLECTED["documentType"]})
        return json_response({"guid": f"{TEXT_MARK}PR-{len(told)}-{document.key}"})


def _arrived(arrival: SimulatedArrival) -> dict[str, Any]:
    return {"event_type": "received_document", "event_group": "invoice", "event": "received",
            "document_guid": arrival.key.partition("/")[0], "processing_notes": [], "tenant_id": _TENANT,
            "parseable": arrival.invoice is not None}


def _is_french(document: SimulatedDocument) -> bool:
    try:
        return parse_invoice(document.content).seller.country_code == "FR"
    except EInvoiceError:
        return False


def _parties(document: SimulatedDocument) -> tuple[str, str]:
    """Mittente e destinatario come li dice il documento; vuoti se non è un UBL."""
    try:
        told = described(document.content)
    except (ET.ParseError, ValueError):
        return "", ""
    return told.sender, told.receiver


def _checked(sent: dict[str, Any]) -> tuple[dict[str, str], str]:
    """Ciò che dice una risposta, e perché Storecove o la rete non la prenderebbero."""
    said = take(sent, "document.invoiceResponse")
    if take(sent, "document.documentType") != "invoice_response" or not isinstance(said, dict):
        return {}, "documentType: invoice_response, con invoiceResponse"
    if "legalEntityId" in sent:
        return {}, "forDocumentGuid sta al posto di legalEntityId"
    unknown = set(said) - {"responseCode", "note", "effectiveDate", "clarifications"}
    code, why = said.get("responseCode"), said.get("clarifications") or []
    if unknown or code not in _CODES or not _is_day(said.get("effectiveDate")):
        return {}, f"invoiceResponse: responseCode fra {', '.join(_CODES)}, effectiveDate aaaa-mm-gg"
    for one in why:
        listed = _REASONS.get(str(take(one, "clarificationCodeType")), sum(_REASONS.values(), ()))
        if take(one, "clarificationCode") not in listed:
            return {}, "clarifications: il codice non è dell'elenco che dice"
    if code in _CLARIFIED and not why:
        return {}, "[PEPPOL-T111-R001] serve un chiarimento"
    reason = {"reason": str(why[0]["clarificationCode"])} if why else {}
    return {"word": str(code), **reason, **({"note": str(said["note"])} if said.get("note") else {})}, ""


def _is_day(value: Any) -> bool:
    try:
        return value is None or date.fromisoformat(value).isoformat() == value
    except (TypeError, ValueError):
        return False
