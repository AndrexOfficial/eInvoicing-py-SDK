"""Saphety Invoice Network: l'invio in due tempi, l'archivio, i documenti ricevuti.

Le forme sono quelle di
https://dcn-solution.saphety.com/Dcn.Sandbox.Client/assets/api-docs/notebooks/, lette il 2026-12-26:
get-token, country-format-async-request, get-document, get-document-status-transitions,
get-document-formats, search-inbound-electronic-invoices, receive-electronic-invoices,
set-inbound-document-status.

Sono nostri, perché la documentazione non li dice: lo stato HTTP di un rifiuto, le voci di
``Errors`` (scritte come i motivi della cronologia), il massimo di cento righe per pagina, la durata
degli indirizzi dei file (tre giorni, come negli esempi).
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any, ClassVar

from ...errors import EInvoiceError
from ...mock.model import MockEvent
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
from ..arrivals import SimulatedArrival
from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse, json_response, text_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import Plan
from ._links import SignedLinks, origin_of
from .base import Settings
from .hub import HubService

__all__ = ["SaphetyService"]

_SENT = re.compile(r"/api/OutboundFinancialDocument/(?:(?P<what>statusTransitions|documentFormats)/)?(?P<id>[^/]+)/?$")
_RECEIVED = re.compile(r"/api/InboundFinancialDocument/(?P<what>search|status|pullDocument)(?:/(?P<id>[^/]+))?/?$")
_ON_RECEIVED = {("POST", "search"): "inbox", ("PATCH", "status"): "respond", ("GET", "pullDocument"): "file"}
_LINK = re.compile(r"/IN2\.ContentStorage\.WebApi/api/Content/?$")
_LINK_LIFE = timedelta(days=3)
#: L'identificativo di una fattura nell'archivio, che non è quello della richiesta d'invio.
_ARCHIVE_MARK = f"{TEXT_MARK}DOC-"
_TYPES = ["INVOICE", "CREDIT_NOTE", "DEBIT_NOTE", "INVOICE_RECEIPT", "SIMPLIFIED_INVOICE"]
_ORDERS = ("DocumentNumber", "DocumentDate", "CreationDate")
_CRITERIA = frozenset({
    "CompanyIntlVatCodes", "DocumentIds", "DocumentsType", "DocumentDateStart", "DocumentDateEnd", "DocumentNumber",
    "DocumentTotalMin", "DocumentTotalMax", "SenderIntlVatCode", "SenderName", "IntegrationsStatus",
    "IntegrationDateStart", "IntegrationDateEnd", "CreationDateStart", "CreationDateEnd", "IsDocumentBlocked"})
_ROWS_MAX = 100
_PDF = b"%PDF-1.4\n%%EOF\n"


def _written(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _envelope(data: Any, errors: Iterable[str] = (), status: int = 200) -> SimResponse:
    """La busta di ogni risposta."""
    told = [{"Code": "SIMULATOR", "Field": None, "Values": [text]} for text in errors]
    return json_response({"CorrelationId": "00000000-0000-4000-8000-000000000000", "IsValid": not told,
                          "Errors": told, "Data": data}, status)


class SaphetyService(HubService):
    """L'invio della UBL, come ogni hub; il resto nella forma di Saphety."""

    operations = (*HubService.operations, "download")  # type: ignore[assignment]
    #: Un file si apre col suo indirizzo, senza il token.
    open_operations: ClassVar[tuple[str, ...]] = (*HubService.open_operations, "download")
    public_operations: ClassVar[tuple[str, ...]] = ("download",)

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._links = SignedLinks(network, _LINK_LIFE)

    def route(self, request: SimRequest) -> str | None:
        if _LINK.search(request.path):
            return "download" if request.method == "GET" else None
        found = _RECEIVED.search(request.path)
        if found is not None:
            return _ON_RECEIVED.get((request.method, found["what"]))
        found = _SENT.search(request.path)
        if found is not None and request.method == "GET":
            return "evidence" if found["what"] == "documentFormats" else "status"
        return super().route(request)

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        super().error(status, message, operation=operation)  # ricorda che un token è stato rifiutato
        return text_response(message, status) if operation == "download" else _envelope(None, [message], status)

    def _refused(self, message: str, status: int = 400) -> SimResponse:
        return _envelope(None, [message])

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        mine = {"download": self._download, "inbox": self._search, "file": self._pull, "respond": self._answered,
                "evidence": self._archived}.get(operation)
        if mine is not None:
            return mine(request)
        if operation == "status" and _SENT.search(request.path):
            return self._archived(request)
        told = super().answer(request, operation, plan)
        if operation not in self.open_operations:
            return told
        fields = told.json()  # l'accesso, che di serie ha la forma di OAuth
        return _envelope(fields.get("Data"), [] if told.status == 200 else [fields["error_description"]], told.status)

    # ── un invio ──────────────────────────────────────────────────────
    def _document_types(self) -> list[str]:
        return _TYPES

    def _taken(self, request: SimRequest, document: SimulatedDocument) -> SimResponse:
        return _envelope(document.key)

    def _told(self, document: SimulatedDocument) -> SimResponse:
        """La richiesta d'invio: il file è in coda, sbagliato, o nella rete con un altro identificativo."""
        last = self.network.read(document)[-1]
        wrong = document.rejected and last.status == STATUS_REJECTED
        word = "Running" if last.key == "PEND" else "Error" if wrong else "Finished"
        return _envelope({
            "Id": document.key, "AsyncStatus": word, "ErrorList": [last.message] if wrong else [],
            "OutboundFinancialDocumentId": _ARCHIVE_MARK + document.key if word == "Finished" else None})

    # ── l'archivio ────────────────────────────────────────────────────
    def _archived(self, request: SimRequest) -> SimResponse:
        found = _SENT.search(request.path)
        key = found["id"] if found else ""
        document = self.find(key.removeprefix(_ARCHIVE_MARK)) if key.startswith(_ARCHIVE_MARK) else None
        if found is None or document is None:
            return self.error(404, "Document not found")
        steps = [_step(event) for event in self.network.events(document)]
        if found["what"] == "statusTransitions":
            before = ["Not_Sent", *(step["IntegrationStatus"] for step in steps)]
            return _envelope([{"Id": f"{key}:{place}", "OutboundFinancialDocumentId": key, "PreviousStatus": previous,
                               **step} for place, (previous, step) in enumerate(zip(before, steps, strict=False))])
        if found["what"] == "documentFormats":
            kinds = (("signed", "application/xml", "Xml"), ("pdf", "application/pdf", "Pdf"))
            return _envelope([{"OutboundFinancialDocumentId": key, "FormatType": kind, "ContentType": mime,
                               "SignatureProvider": signer, "DocumentLink": self._link(request, kind, document.key)}
                              for kind, mime, signer in kinds])
        return _envelope(self._document(key, document, steps[-1]))

    def _document(self, key: str, document: SimulatedDocument, last: dict[str, Any]) -> dict[str, Any]:
        invoice, word, at = _invoice(document.content), last["IntegrationStatus"], last["StatusDate"]
        sent = _written(document.submission.submitted_at)
        return {"Id": key, "VirtualOperatorCode": None, "DocumentStatus": "Final", "DocumentSource": "Integration",
                "DocumentLink": "", "IntegrationStatus": word, "IntegrationDate": at, "LastUpdateDate": at,
                "NotificationStatus": "NoEmails", "Errors": None, "CreationDate": sent, **_facts(invoice, "Receiver")}

    # ── i file ────────────────────────────────────────────────────────
    def _link(self, request: SimRequest, kind: str, key: str) -> str:
        return f"{origin_of(request)}/IN2.ContentStorage.WebApi/api/Content?token={self._links.mark(f'{kind}:{key}')}"

    def _download(self, request: SimRequest) -> SimResponse:
        if request.header("Authorization"):
            return text_response("Simulatore: qui il token non si manda.", 400)
        kind, _, key = self._links.read(request.query.get("token", "")).partition(":")
        document = self.find(key)
        if document is None:
            return text_response("L'indirizzo è scaduto.", 403)
        content, mime = (_PDF, "application/pdf") if kind == "pdf" else (document.content, "application/xml")
        return SimResponse(200, {"Content-Type": mime}, content)

    # ── i documenti ricevuti ──────────────────────────────────────────
    def _search(self, request: SimRequest) -> SimResponse:
        asked = request.json_object()
        wanted = asked.get("RestrictionCriteria")
        if not isinstance(wanted, dict) or set(wanted) - _CRITERIA:
            return self.error(400, "RestrictionCriteria is required on payload")
        page, size, order = asked.get("PageNumber"), asked.get("RowsPerPage"), asked.get("OrderBy", "CreationDate")
        if not isinstance(page, int) or not isinstance(size, int) or page < 0 or not 1 <= size <= _ROWS_MAX:
            return self.error(400, "PageNumber and RowsPerPage are required")
        if order not in _ORDERS:
            return self.error(400, "OrderBy: DocumentNumber, DocumentDate, CreationDate")
        try:
            start = date.fromisoformat(wanted.get("CreationDateStart") or "0001-01-01")
        except ValueError:
            return self.error(400, "CreationDateStart: yyyy-MM-dd")
        companies = wanted.get("CompanyIntlVatCodes") or []
        arrived = self.arrivals.all() if self.arrivals else []
        found = [one for one in arrived if one.at.astimezone(UTC).date() >= start]
        if companies and not any(self.accepts("company_id", str(code)) for code in companies):
            found = []
        states = wanted.get("IntegrationsStatus")
        entries = [entry for entry in (_received(one, companies) for one in found)
                   if not states or entry["IntegrationStatus"] in states]
        entries.sort(key=lambda entry: str(entry[order]), reverse=asked.get("OrderDescending") is True)
        return _envelope(entries[page * size:(page + 1) * size])

    def _arrival(self, key: Any) -> SimulatedArrival | None:
        return self.arrivals.find(str(key or "")) if self.arrivals else None

    def _pull(self, request: SimRequest) -> SimResponse:
        """Il file, che da qui in poi è «Sent»."""
        found = _RECEIVED.search(request.path)
        arrival = self._arrival(found["id"] if found else "")
        if arrival is None:
            return _envelope(None, ["Document not found"])
        arrival.confirmed = True
        return SimResponse(200, {"Content-Type": "application/xml"}, arrival.content)

    def _answered(self, request: SimRequest) -> SimResponse:
        sent = request.json_object()
        word, arrival = sent.get("Status"), self._arrival(sent.get("Id"))
        if word not in ("Accepted", "Rejected", "Paid") or set(sent) - {"Id", "Status", "Reason"}:
            return self.error(400, "Status: Accepted, Rejected, Paid")
        if word == "Rejected" and not sent.get("Reason"):
            return self.error(400, "Reason is required")
        if arrival is None:
            return _envelope(None, ["Document not found"])
        arrival.confirmed = True
        arrival.responses.append({"word": word, **({"reason": sent["Reason"]} if sent.get("Reason") else {})})
        return _envelope({})


def _step(event: MockEvent) -> dict[str, Any]:
    """Un passo della rete come lo racconta la cronologia."""
    word = "Paid" if event.key == "IMR-PD" else {
        STATUS_PENDING: "Not_Sent", STATUS_SUBMITTED: "Sent", STATUS_REJECTED: "Rejected",
        STATUS_ERROR: "NotIntegrated", STATUS_NOT_DELIVERED: "NotIntegrated"}.get(event.status, "Received")
    accepted = word == "Received" and event.status == STATUS_ACCEPTED
    code = "REJECT" if word == "Rejected" else "ACCEPTED" if accepted else ""
    reason = [{"Code": code, "Field": None, "Values": [event.message] if word == "Rejected" else []}] if code else None
    return {"IntegrationStatus": word, "StatusDate": _written(event.at), "Reason": reason}


def _invoice(content: bytes) -> Invoice | None:
    try:
        return parse_invoice(content)
    except (EInvoiceError, ValueError):
        return None


def _facts(invoice: Invoice | None, other: str) -> dict[str, Any]:
    """Ciò che l'archivio dice di una fattura, vista da chi la manda o da chi la riceve."""
    if invoice is None:
        return {"DocumentType": "INVOICE", "DocumentNumber": "", "DocumentDate": None}
    party = invoice.seller if other == "Sender" else invoice.buyer
    return {"DocumentType": "CREDIT_NOTE" if invoice.document_type.is_credit_note else "INVOICE",
            "DocumentDate": f"{invoice.date.isoformat()} 00:00:00", "DocumentNumber": invoice.number,
            f"{other}IntlVatCode": party.vat_number, f"{other}Name": party.name,
            "DocumentTotal": float(invoice.total_document()), "CurrencyCode": invoice.currency}


def _received(arrival: SimulatedArrival, companies: list[str]) -> dict[str, Any]:
    """Una voce dell'elenco dei ricevuti."""
    at = _written(arrival.at)
    word = arrival.responses[-1]["word"] if arrival.responses else "Sent" if arrival.confirmed else "Not_Sent"
    return {"Id": arrival.key, "VirtualOperatorCode": "Saphety", "CompanyIntlVatCode": next(iter(companies), ""),
            "DocumentStatus": "Final", "DocumentSource": "Integration", "DocumentLink": "https://simulator.invalid/",
            "IntegrationStatus": word, "IntegrationDate": at, "LastUpdateDate": at, "Errors": None,
            "CreationDate": at, "IsDocumentBlocked": False, **_facts(arrival.invoice, "Sender")}
