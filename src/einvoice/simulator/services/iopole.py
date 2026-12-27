"""Iopole: la ricerca, lo stato, le risposte e le notifiche nelle forme che pubblica.

Le pagine sono quelle di https://docs.iopole.com/docs/iopole-api/apiDescriptions/, lette il
2026-12-26: invoice/{emitInvoice,searchInvoiceByFilter,searchInvoiceById,downloadInvoice,
markInvoiceAsSeen}, status/{sendStatus,searchStatusById}, webhook/webhookObject, più
https://docs.iopole.com/docs/iopole-api/errors per gli errori.

Sono nostri, perché la documentazione non li dice: il messaggio CDAR, scritto dal simulatore, e
il rifiuto immediato di una risposta che Iopole controllerebbe dopo averla presa. Un motivo che
non è fra quelli pubblicati qui passa.
"""
from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from ...errors import EInvoiceError
from ...mock.model import MockEvent
from ...models import Invoice
from ...parsing import parse_invoice
from ...transport.base import STATUS_NOT_DELIVERED
from ..arrivals import SimulatedArrival
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument
from ..scenarios import Plan
from .base import Webhook
from .elements import fields_document
from .hub import HubService

__all__ = ["IopoleService"]

_SEARCH = re.compile(r"/v1\.1/invoice/search/?$")
_ONE = re.compile(r"/v1/invoice/(?P<id>[^/]+)(?:/(?P<what>download|markAsSeen|status|status-history))?/?$")
#: Il metodo e l'ultimo pezzo dell'indirizzo → l'operazione.
_ON_ONE = {("GET", None): "lookup", ("GET", "download"): "file", ("PUT", "markAsSeen"): "confirm",
           ("POST", "status"): "respond", ("GET", "status-history"): "status"}
#: Una condizione della ricerca; si uniscono con AND.
_TERM = re.compile(r'(?P<field>invoice\.(?:invoiceId|direction|state)):"(?P<value>[^"]+)"'
                   r"|invoice\.createDate:(?P<sign>>=|<=)?(?P<day>\d{4}-\d{2}-\d{2})")
_PAGE_MAX, _OFFSET_MAX = 200, 1000
_CODES = frozenset({"IN_HAND", "APPROVED", "PARTIALLY_APPROVED", "DISPUTED", "SUSPENDED", "COMPLETED", "REFUSED",
                    "PAYMENT_SENT", "PAYMENT_RECEIVED", "CANCELLED"})
#: Il codice di uno stato nella riforma francese (``networkCode``).
_NETWORK = {"SUBMITTED": "200", "ISSUED": "201", "RECEIVED": "202", "MADE_AVAILABLE": "203", "IN_HAND": "204",
            "APPROVED": "205", "PARTIALLY_APPROVED": "206", "DISPUTED": "207", "SUSPENDED": "208",
            "COMPLETED": "209", "REFUSED": "210", "PAYMENT_SENT": "211", "PAYMENT_RECEIVED": "212",
            "REJECTED": "213"}


def _instant(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class IopoleService(HubService):
    """L'invio in un modulo, come ogni hub; il resto nella forma di Iopole."""

    def route(self, request: SimRequest) -> str | None:
        if _SEARCH.search(request.path):
            if request.method != "GET":
                return None
            query = request.query.get("q", "")
            return "inbox" if "INBOUND" in query else "lookup" if query else "access"
        found = _ONE.search(request.path)
        if found is not None:
            return _ON_ONE.get((request.method, found["what"]))
        return super().route(request)

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        if operation in self.open_operations or status == 401:
            return super().error(status, message, operation=operation)
        if status == 429:
            return json_response({"error": message, "reason": "window", "scope": "global", "retry_after": 1}, status)
        return json_response({"code": f"SIMULATOR_{status}", "statusMessage": message}, status)

    def respond(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        missing = "" if operation in self.open_operations else self.access.missing_header(request)
        return self.error(400, missing) if missing else super().respond(request, operation, plan)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation == "inbox":
            return self.search(request)
        if operation == "respond":
            return self._status_sent(request)
        return super().answer(request, operation, plan)

    def account(self, request: SimRequest) -> SimResponse:
        return self.search(request)

    def _taken(self, request: SimRequest, document: SimulatedDocument) -> SimResponse:
        return json_response({"type": "INVOICE", "id": document.key}, 201)

    # ── la ricerca, e una fattura aperta ──────────────────────────────
    def search(self, request: SimRequest) -> SimResponse:
        found = _ONE.search(request.path)
        if found is not None:
            return self._open(found["id"])
        asked = [term for term in request.query.get("q", "").split(" AND ") if term]
        terms = [term for term in map(_TERM.fullmatch, asked) if term is not None]
        if len(terms) < len(asked):
            return self.error(400, "q: una condizione non si legge")
        size, first = request.query.get("limit", "50"), request.query.get("offset", "0")
        if not size.isdigit() or not 1 <= int(size) <= _PAGE_MAX or not first.isdigit() or int(first) > _OFFSET_MAX:
            return self.error(400, f"limit va da 1 a {_PAGE_MAX}, offset da 0 a {_OFFSET_MAX}")
        entries = [entry for entry in self._everything() if all(_fits(term, entry["metadata"]) for term in terms)]
        if "businessData" not in request.query.get("expand", ""):
            entries = [{"metadata": entry["metadata"]} for entry in entries]
        page = entries[int(first):int(first) + int(size)]
        return json_response({"data": page, "meta": {"offset": int(first), "limit": int(size), "count": len(page)}})

    def _everything(self) -> list[dict[str, Any]]:
        """Ciò che è arrivato e ciò che è partito."""
        listed = [self._entry(one.key, "INBOUND", "DELIVERED" if one.confirmed else "DELIVERY_PENDING", one.at,
                              one.invoice) for one in (self.arrivals.all() if self.arrivals else [])]
        for document in self.network.documents.values():
            listed.append(self._entry(document.key, "OUTBOUND", "INVALID" if document.rejected else "DELIVERED",
                                      document.submission.submitted_at, _invoice(document)))
        return listed

    @staticmethod
    def _entry(key: str, direction: str, state: str, at: datetime, invoice: Invoice | None) -> dict[str, Any]:
        entry: dict[str, Any] = {"metadata": {
            "invoiceId": key, "state": state, "direction": direction, "createDate": _instant(at)}}
        if invoice is not None:  # un file che non si legge non ha dati da raccontare
            told = _business(invoice)
            entry["businessData"] = {name: told[name] for name in ("invoiceId", "monetary", "seller", "buyer")}
        return entry

    def _open(self, key: str) -> SimResponse:
        arrival = self.arrivals.find(key) if self.arrivals else None
        document = None if arrival else self.find(key)
        invoice = arrival.invoice if arrival else _invoice(document) if document else None
        if invoice is None:
            return self.error(404, "Invoice not found")
        return json_response({"invoiceId": key, "way": "RECEIVED" if arrival else "EMITTED",
                              "businessData": _business(invoice)})

    # ── lo stato ──────────────────────────────────────────────────────
    def _told(self, document: SimulatedDocument) -> SimResponse:
        """La cronologia, con le risposte date a questa fattura da chi l'ha emessa."""
        steps = [self._step(document, event) for event in self.network.read(document)]
        return json_response([step for step in steps if step is not None])

    def _step(self, document: SimulatedDocument, event: MockEvent) -> dict[str, Any] | None:
        word = None if event.status == STATUS_NOT_DELIVERED else self.dialect.word(document, event)
        if word is None:  # la mancata consegna è un evento, e uno stato non ce l'ha
            return None
        status = {"code": word, **({"networkCode": _NETWORK[word]} if word in _NETWORK else {})}
        told: dict[str, Any] = {"documentStatus": status}
        if word in ("REJECTED", "REFUSED"):
            told["rejectionDetail"] = {"reason": "VALIDATION_FAILURE" if word == "REJECTED" else "OTHER",
                                       "message": event.message}
        seal = fields_document({"invoice": document.key, "status": word, "at": _instant(event.at),
                                "note": "Messaggio scritto dal simulatore di einvoice: non è un CDAR"})
        return {"statusId": f"{document.key}:{event.key}", "date": _instant(event.at), "destType": "OPERATOR",
                "invoiceId": document.key, "status": status, "xml": seal.body.decode("utf-8"),
                "json": {"testIndicator": True, "responses": [told]}}

    # ── le risposte ───────────────────────────────────────────────────
    def _status_sent(self, request: SimRequest) -> SimResponse:
        found, sent = _ONE.search(request.path), request.json_object()
        key, code = found["id"] if found else "", sent.get("code")
        if code not in _CODES:
            return self.error(400, "code: must be one of the allowed statuses")
        lines, detail = sent.get("payment") or [], sent.get("rejectionDetail")
        if any(not {"vatRate", "amount", "currency"} <= line.keys() for line in lines):
            return self.error(400, "payment: vatRate, amount and currency are required")
        if detail is not None and not detail.get("reason"):
            return self.error(400, "rejectionDetail.reason is required")
        if str(sent.get("paymentDate") or "") > self.network.now().date().isoformat():
            return self.error(400, "paymentDate cannot be in the future")
        arrival = self.arrivals.find(key) if self.arrivals else None
        document = None if arrival else self.find(key)
        if arrival is None and document is None:
            return self.error(404, "Invoice not found")
        given = arrival.responses if arrival else document.notes.setdefault("responses", []) if document else []
        given.append({"word": code, **{name: value for name, value in sent.items() if name != "code"}})
        return json_response({"type": "STATUS", "id": f"{key}:S{len(given)}"}, 201)

    # ── le notifiche ──────────────────────────────────────────────────
    def _notification(self, document: SimulatedDocument, event: MockEvent) -> dict[str, Any] | None:
        if event.status != STATUS_NOT_DELIVERED:
            return self._step(document, event)
        return {"eventId": f"{document.key}:{event.key}", "timestamp": _instant(event.at),
                "eventType": "OUTBOUND_INVOICE_NOT_DELIVERED",
                "referencedObject": {"type": "INVOICE", "id": document.key},
                "payload": {"error": {"code": "SIMULATOR", "statusCode": 404, "statusMessage": event.message}}}

    def arrival_webhooks(self) -> list[Webhook]:
        """Una fattura ricevuta arriva in un modulo, col suo file."""
        return [self._delivery(arrival) for arrival in (self.arrivals.all() if self.arrivals else [])]

    def _delivery(self, arrival: SimulatedArrival) -> Webhook:
        fields = {"invoiceId": arrival.key, "senderAcceptStatus": "true"}
        line = "----SimulatorBoundary"
        head = (f'--{line}\r\nContent-Disposition: form-data; name="file"; filename="{arrival.filename}"\r\n'
                "Content-Type: application/xml\r\n\r\n")
        rest = "".join(f'\r\n--{line}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}'
                       for name, value in fields.items())
        return Webhook(
            provider_id=arrival.key, kind="IN", at=arrival.at, payload={**fields, "file": arrival.content},
            body=head.encode("utf-8") + arrival.content + f"{rest}\r\n--{line}--\r\n".encode(),
            headers={"Content-Type": f"multipart/form-data; boundary={line}",
                     "X-Network-Identifier": "DOMESTIC_FR", "X-Idempotency-Key": f"{arrival.key}:IN"})


def _fits(term: re.Match[str], metadata: dict[str, str]) -> bool:
    """Una voce risponde a una condizione. I giorni sono in UTC, quelli ai bordi compresi."""
    if term["field"]:
        return metadata[term["field"].removeprefix("invoice.")] == term["value"]
    day = metadata["createDate"][:10]
    return {">=": day >= term["day"], "<=": day <= term["day"]}.get(term["sign"] or "", day == term["day"])


def _invoice(document: SimulatedDocument) -> Invoice | None:
    try:
        return parse_invoice(document.content)
    except (EInvoiceError, ValueError):
        return None


def _business(invoice: Invoice) -> dict[str, Any]:
    """Una fattura coi nomi dell'oggetto di Iopole (InvoiceObject), per ciò che si legge qui."""
    totals = {"invoiceCurrency": invoice.currency, "invoiceAmount": {"amount": float(invoice.total_document())},
              "taxBasisTotalAmount": {"amount": float(invoice.taxable_total())},
              "taxTotalAmount": {"amount": float(invoice.tax_total())},
              "payableAmount": {"amount": float(invoice.total_payable())}}
    parties = {role: {"name": party.name, "vatNumber": party.vat_number, "country": party.postal_address.country}
               for role, party in (("seller", invoice.seller), ("buyer", invoice.buyer))}
    return {"invoiceId": invoice.number, "invoiceDate": invoice.date.isoformat(), "monetary": totals, **parties,
            "taxDetails": [{"taxableAmount": {"amount": float(line.taxable)}, "taxAmount": {"amount": float(line.tax)},
                            "percent": float(line.vat_rate)} for line in invoice.vat_summary()]}
