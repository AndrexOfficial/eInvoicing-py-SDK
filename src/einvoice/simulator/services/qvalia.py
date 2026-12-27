"""Qvalia: un elenco per tipo di documento, il segno di lettura, le risposte di Peppol.

Le forme sono quelle di https://api.qvalia.io/api-documentation/apis/transaction-api (con
/invoice-apis e /credit-note-apis) e di …/apis/partner-api/webhooks/webhook-payload, lette il
2026-12-26: un 204 dove non c'è niente, tre voci per pagina a chi non ne chiede altre, il segno di
lettura messo da una GET, un 422 al documento mandato nell'elenco sbagliato, un 409 a chi manda
due volte lo stesso numero allo stesso destinatario.

Sono nostri il documento in JSON, che qui ha solo il numero, e un CII che arriva: resta com'è,
mentre Qvalia lo darebbe in UBL. Se un documento non consegnato occupi ancora il suo numero la
documentazione non lo dice: qui no.
"""
from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from ...errors import EInvoiceError
from ...mock.model import MockEvent
from ...parsing import parse_invoice
from ..arrivals import SimulatedArrival
from ..model import SimRequest, SimResponse, json_response, xml_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import Plan
from ._invoice_response import read_response
from .base import Settings, Webhook, keep
from .fields import Route
from .hub import HubService

__all__ = ["QvaliaService"]

_PLACE = re.compile(r"/transaction/[^/]+/(?P<name>[a-z]+)/(?P<way>incoming|outgoing)(?:/(?P<call>[a-z]+))?/?$")
#: Elenco → la parola del tipo di documento e il campo col suo numero nella risposta a un invio.
_LISTS = {"invoices": ("Invoice", "invoice_id"), "creditnotes": ("CreditNote", "creditnote_id"),
          "selfbillinginvoices": ("Invoice", "invoice_id"),
          "selfbillingcreditnotes": ("CreditNote", "creditnote_id")}
_USUAL, _DAY = 3, re.compile(r"\d{4}-\d\d-\d\d")
_TYPES = {400: "E_BAD_REQUEST", 401: "E_UNAUTHORIZED_CLIENT", 403: "E_MISSING_PERMISSION", 404: "E_MISSING",
          409: "E_CONFLICT", 413: "E_PAYLOAD_TOO_LARGE", 422: "E_VALIDATION", 429: "E_RATE_LIMITED"}
#: La parola dello stato → il tipo della notifica e quello del registro.
_EVENTS = {"error": ("document_error", "message-log/error"), "delayed": ("document_delayed", "message-log/delayed")}


def _instant(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class QvaliaService(HubService):
    """La Transaction API: gli invii, ciò che arriva, le risposte a una fattura."""

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        #: Quando ogni documento arrivato è stato segnato come letto.
        self._read_at: dict[str, str] = {}
        #: Chiave di idempotenza → la risposta a una fattura già presa, e che cosa si è detto.
        self._answers: dict[str, tuple[bytes, SimResponse]] = {}

    def route(self, request: SimRequest) -> str | None:
        found = _PLACE.search(request.path)
        name, way, call = found.group("name", "way", "call") if found else ("", "", "")
        if name == "invoiceresponses":
            return "respond" if (request.method, way, call) == ("POST", "outgoing", None) else None
        if name not in _LISTS:
            return None
        if way == "outgoing":
            if request.method == "POST":
                return "send" if call is None else None
            return None if call != "status" else "status" if request.query.get("integrationId") else "access"
        calls = {None: "file", "status": "inbox", f"read{name}": "confirm"}
        return calls.get(call) if request.method == "GET" else None

    def routes(self) -> list[Route | None]:
        place = "/transaction/{company_id}/{name}/{way}"
        return [*super().routes(), Route(place), Route(place + "/{call}")]

    def error(self, status: int, message: str, *, operation: str = "", **metadata: Any) -> SimResponse:
        kind = _TYPES.get(status, "E_INTERNAL_PROXY_ERROR")
        told: dict[str, Any] = {"status": "error", "type": kind, "data": message}
        if status != 500:
            told["metadata"] = {"debug_error_message": message, "debug_error_code": status, **metadata}
        return json_response(told, status)

    def account(self, request: SimRequest) -> SimResponse:
        return self._sent(request)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation == "send":
            return self._upload(request, plan)
        reply = {"status": self._sent, "inbox": self._statuses, "file": self._documents, "confirm": self._documents,
                 "respond": self._respond}[operation]
        try:
            return reply(request)
        except ValueError as exc:
            return self.error(400, str(exc))

    # ── l'invio ───────────────────────────────────────────────────────
    def _upload(self, request: SimRequest, plan: Plan) -> SimResponse:
        _key, document = self._repeated(request)
        if document is not None and document.content != request.body:
            return self.error(400, "La chiave di idempotenza è di un altro documento")
        about = _about(request.body) if document is None and request.query.get("overwrite") != "true" else None
        for one in self.network.documents.values() if about else ():
            if one.notes.get("about") == about and not one.rejected:
                return self.error(409, "Duplicate document, request rejected!", integrationId=one.key)
        return super()._upload(request, plan)

    def _wrong(self, request: SimRequest) -> tuple[int, str] | None:
        wrong, right = super()._wrong(request), _list_of(request.body)
        if wrong is not None or right is None or right == _name(request):
            return wrong
        return 422, f"questo documento va a /{right}/outgoing"

    def _taken(self, request: SimRequest, document: SimulatedDocument) -> SimResponse:
        word, field = _LISTS[_name(request)]
        document.notes |= {"list": _name(request), "about": _about(document.content)}
        number, _day = document.number_and_date()
        return json_response({"status": "success", "data": {
            "message": f"{word} sent", field: number, "integrationId": document.key}})

    def _sent(self, request: SimRequest) -> SimResponse:
        """Gli stati di ciò che è partito: di un documento, o degli ultimi. Uno mandato da un altro
        processo non ricorda in quale elenco sta: è fra le fatture."""
        key = request.query.get("integrationId")
        document = self.find(key) if key else None
        known = [document] if document is not None else [] if key else list(self.network.documents.values())[::-1]
        told = []
        for one in _page([one for one in known if one.notes.get("list", "invoices") == _name(request)], request):
            event = (self.network.read(one) if key else self.network.events(one))[-1]
            told.append(_entry(one.key, self._status(one, event)))
        return _data(told)

    def _status(self, document: SimulatedDocument, event: MockEvent, *, notified: bool = False) -> dict[str, Any]:
        word = self.dialect.word(document, event, notified=notified)
        _kind, logged = _EVENTS.get(str(word), ("", "message-log/update"))
        return {"event": logged, "status": word, "deliveryMethod": "peppol", "updatedAt": _instant(event.at),
                **({"error": event.message} if word == "error" else {})}

    # ── ciò che arriva ────────────────────────────────────────────────
    def _arrived(self, request: SimRequest) -> list[SimulatedArrival]:
        """I documenti di un elenco che la richiesta chiede, dal più recente."""
        asked, arrivals = request.query, self.arrivals
        for name in ("from", "to"):
            if name in asked and not _DAY.fullmatch(asked[name]):
                raise ValueError(f"{name}: serve YYYY-MM-DD")
        if arrivals is None:
            return []
        one = arrivals.find(asked["integrationId"]) if asked.get("integrationId") else None
        found = ([one] if one is not None else []) if asked.get("integrationId") else arrivals.all()[::-1]
        return [arrival for arrival in found if (_list_of(arrival.content) or "invoices") == _name(request)
                and _within(arrival, asked)]

    def _statuses(self, request: SimRequest) -> SimResponse:
        """L'elenco leggero: identificativi, segni di lettura, stati. Non segna niente."""
        found = [one for one in self._arrived(request) if _read_too(request) or not one.confirmed]
        return _data([_entry(one.key, {"event": "message-log/update", "status": "processed", "deliveryMethod": "peppol",
                                       "updatedAt": _instant(one.at)}, self._read(one))
                      for one in _page(found, request)])

    def _read(self, arrival: SimulatedArrival) -> str | None:
        return self._read_at.get(arrival.key, _instant(arrival.at)) if arrival.confirmed else None

    def _documents(self, request: SimRequest) -> SimResponse:
        """I documenti interi: in XML uno solo, col suo identificativo nell'intestazione. La lettura
        da ``/read…`` dà quelli non letti e li segna."""
        marks = request.path.rstrip("/").endswith(f"/read{_name(request)}")
        found = [one for one in self._arrived(request) if not marks or _read_too(request) or not one.confirmed]
        as_xml = "application/xml" in request.header("Accept").lower()
        given = _page(found, request)[:1 if as_xml else None]
        for one in given if marks else ():
            keep(self._read_at, one.key, self._read(one) or _instant(self.network.now()))
            one.confirmed = True
        if as_xml and given:
            return xml_response(given[0].content, 200, "application/xml").with_headers(integrationid=given[0].key)
        word, _field = _LISTS[_name(request)]
        return _data([{word: {"ID": one.facts().get("number")}, "integrationId": one.key} for one in given])

    def _respond(self, request: SimRequest) -> SimResponse:
        """Una Invoice Response a una fattura arrivata."""
        key = request.header("Idempotency-Key")
        if key in self._answers:
            body, answer = self._answers[key]
            if body != request.body:
                return self.error(400, "La chiave di idempotenza è di un'altra risposta")
            return answer
        if not request.header("Content-Type").lower().startswith("application/xml"):
            return self.error(400, "serve Content-Type: application/xml")
        try:
            arrival, told = read_response(request.body, self.arrivals.all() if self.arrivals else ())
        except ValueError as exc:
            return self.error(422, str(exc))
        arrival.responses.append(told)
        answer = json_response({"status": "success", "data": {
            "message": "InvoiceResponse sent", "integrationId": self.network.ids.text()}})
        return keep(self._answers, key, (request.body, answer))[1] if key else answer

    # ── le notifiche ──────────────────────────────────────────────────
    def _notification(self, document: SimulatedDocument, event: MockEvent) -> dict[str, Any] | None:
        status = self._status(document, event, notified=True)
        if status["status"] is None:
            return None
        error = status.pop("error", None)
        kind, _logged = _EVENTS.get(str(status["status"]), ("document_delivery", ""))
        word, _field = _LISTS[document.notes.get("list", "invoices")]
        return {**self._announced(kind, word, "outgoing", document.key, event.at), "status": status,
                **({"error": error} if error else {})}

    def arrival_webhooks(self) -> list[Webhook]:
        found = []
        for one in self.arrivals.all() if self.arrivals else []:
            word, _field = _LISTS[_list_of(one.content) or "invoices"]
            told = {**self._announced("new_document", word, "incoming", one.key, one.at),
                    "documentId": one.facts().get("number"), "status": {
                        "event": "message-log/create", "deliveryMethod": "peppol", "updatedAt": _instant(one.at)}}
            found.append(self.hook(one.key, "IN", one.at, told))
        return found

    def _announced(self, kind: str, word: str, direction: str, key: str, at: datetime) -> dict[str, Any]:
        """Ciò che ogni notifica dice. ``eventId`` resta lo stesso se la notifica si ripete."""
        event = uuid.uuid5(uuid.NAMESPACE_URL, f"{kind}:{direction}:{key}:{_instant(at)}")
        return {"eventId": str(event), "eventType": kind, "accountRegNo": self.settings.company_id,
                "documentType": word, "direction": direction, "integrationId": key, "occurredAt": _instant(at),
                "peppol_metadata": {}}


# ── leggere ────────────────────────────────────────────────────────────


def _name(request: SimRequest) -> str:
    found = _PLACE.search(request.path)
    return found["name"] if found else ""


def _read_too(request: SimRequest) -> bool:
    return request.query.get("includeRead") == "true"


def _page(found: list[Any], request: SimRequest) -> list[Any]:
    """:raises ValueError: ``limit`` o ``offset`` non sono numeri."""
    first = int(request.query.get("offset") or 0)
    return found[first:first + int(request.query.get("limit") or _USUAL)]


def _list_of(content: bytes) -> str | None:
    """L'elenco di un documento, dal suo tipo; ``None`` se non si legge."""
    try:
        credit = parse_invoice(content).document_type.is_credit_note
    except (EInvoiceError, ValueError):
        return None
    return ("selfbilling" if b":selfbilling" in content[:4096] else "") + ("creditnotes" if credit else "invoices")


def _about(content: bytes) -> tuple[str, str] | None:
    """Il numero e il destinatario: insieme sono di un documento solo."""
    try:
        invoice = parse_invoice(content)
    except (EInvoiceError, ValueError):
        return None
    buyer = invoice.buyer
    return invoice.number or "", buyer.vat_number or buyer.tax_code or buyer.name or ""


def _within(arrival: SimulatedArrival, asked: Mapping[str, str]) -> bool:
    day, number = arrival.at.astimezone(UTC).date().isoformat(), str(arrival.facts().get("number") or "")
    return asked.get("from", day) <= day <= asked.get("to", day) and asked.get("documentId", number) == number


# ── scrivere ───────────────────────────────────────────────────────────


def _entry(key: str, status: dict[str, Any], read_at: str | None = None) -> dict[str, Any]:
    return {"integrationId": key, "globalTransactionId": None, "readAt": read_at,
            "metadata": {"status": status, "webhooks_dispatched": []}}


def _data(entries: list[dict[str, Any]]) -> SimResponse:
    return json_response({"status": "success", "data": entries}) if entries else SimResponse(204)
