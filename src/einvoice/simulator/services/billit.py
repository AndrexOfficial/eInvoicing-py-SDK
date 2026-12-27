"""Billit: la coda di Peppol, con le fatture che arrivano e le risposte a quelle partite.

Le forme sono quelle degli esempi, letti il 2026-12-26:
https://docs.billit.be/docs/get-supplier-invoices-and-responses-from-sales-invoices (dieci voci al
massimo, le più vecchie), …/get-files-peppol-inbox, …/imr (il messaggio di chi risponde),
https://docs.billit.be/reference/v1peppolinboxinboxitemidrefuse.

Sono nostri: gli identificativi, che là sono un numero e un UUID; una voce rifiutata che resta in
coda finché non si conferma; il «no» a un motivo fuori dall'elenco di Peppol.
"""
from __future__ import annotations

import base64
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

from ...errors import EInvoiceError
from ...parsing import parse_invoice
from ..arrivals import Arrivals, SimulatedArrival
from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import Plan
from ._sbdh import Opened, described, wrapped
from .base import Settings
from .hub import HubService

__all__ = ["BillitService"]

_SHOWN = 10
_ANSWER_MARK = f"{TEXT_MARK}IMR-"
#: I passi della rete che sono una risposta di chi compra: ``IMR-AP``.
_ANSWER_STEP = "IMR-"
#: https://docs.peppol.eu/poacc/upgrade-3/codelist/OPStatusReason/
_REASONS = frozenset({"NON", "REF", "LEG", "REC", "QUA", "DEL", "PRI", "QTY", "ITM", "PAY", "UNR", "FIN", "PPD",
                      "OTH"})
_UNKNOWN = Opened("", "", "", "")


class BillitService(HubService):
    """L'invio di ogni hub, e la coda come la mostra Billit."""

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self.inbox.arrivals = Arrivals(settings, network, named=lambda key, _content, _at: f"{key}/{key}")
        #: Le risposte già tolte dalla coda.
        self._removed: set[str] = set()

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation == "inbox":
            items = sorted([*self._invoices(), *self._answers()], key=lambda item: str(item["CreationDate"]))
            return json_response({"InboxItems": items[:_SHOWN]})
        if operation not in ("file", "confirm", "respond"):
            return super().answer(request, operation, plan)
        key = request.segments[-1] if operation == "file" else request.segments[-2]
        reply = {"file": self._file, "confirm": self._confirm, "respond": self._refuse}[operation]
        return reply(key, request)

    # ── la coda ───────────────────────────────────────────────────────
    def _invoices(self) -> Iterator[dict[str, Any]]:
        for arrival in self.arrivals.all() if self.arrivals else []:
            if not arrival.confirmed:
                yield _item(arrival.key.partition("/")[0], arrival.at, _told(arrival.content))

    def _answers(self) -> Iterator[dict[str, Any]]:
        """Le risposte dei destinatari alle fatture inviate, ancora da togliere."""
        for document in self.network.documents.values():
            sent = _told(document.content)
            for event in self.network.events(document):
                key = f"{_ANSWER_MARK}{event.key.removeprefix(_ANSWER_STEP)}-{document.key}"
                if event.key.startswith(_ANSWER_STEP) and key not in self._removed:
                    yield _item(key, event.at, Opened(sent.receiver, sent.sender, "IMR", ""))

    def _arrival(self, key: str) -> SimulatedArrival | None:
        return self.arrivals.find(key) if self.arrivals else None

    def _answered(self, key: str) -> tuple[str, SimulatedDocument] | None:
        """Il codice di una risposta e la fattura a cui risponde."""
        code, _, owner = key.removeprefix(_ANSWER_MARK).partition("-")
        document = self.find(owner) if key.startswith(_ANSWER_MARK) else None
        return (code, document) if document is not None else None

    # ── una voce ──────────────────────────────────────────────────────
    def _file(self, key: str, _request: SimRequest) -> SimResponse:
        arrival, answered = self._arrival(key), self._answered(key)
        if arrival is not None:
            content, name = wrapped(arrival.content, instance_id=key, at=arrival.at), arrival.filename
        elif answered is not None:
            content, name = _message(*answered, self.network.now()), f"{key}.xml"
        else:
            return self.error(404, "File non trovato")
        return json_response({"FileID": key, "FileName": name, "MimeType": "text/xml",
                              "FileContent": base64.b64encode(content).decode("ascii")})

    def _confirm(self, key: str, _request: SimRequest) -> SimResponse:
        arrival = self._arrival(key)
        if arrival is not None:
            arrival.confirmed = True
        elif self._answered(key) is not None:
            self._removed.add(key)
        else:
            return self.error(404, "Voce non trovata")
        return json_response(1)

    def _refuse(self, key: str, request: SimRequest) -> SimResponse:
        arrival, reason = self._arrival(key), request.json_object().get("RefusalReason", "OTH")
        if arrival is None:
            return self.error(404, "Voce non trovata")
        if reason not in _REASONS:
            return json_response({}, 400)
        arrival.responses.append({"word": "refuse", "reason": str(reason)})
        return json_response({})


def _told(content: bytes) -> Opened:
    """Mittente, destinatario e tipo, come li dice il documento; vuoti se non è un UBL."""
    try:
        return described(content)
    except (ET.ParseError, ValueError):
        return _UNKNOWN


def _item(key: str, at: datetime, told: Opened) -> dict[str, Any]:
    # Sette cifre dopo i secondi e nessun fuso, come negli esempi.
    return {"InboxItemID": key, "SenderPeppolID": told.sender, "PeppolDocumentType": told.document_type,
            "ReceiverPeppolID": told.receiver, "ReceiverCompanyID": told.receiver.partition(":")[2],
            "CreationDate": f"{at.astimezone(UTC):%Y-%m-%dT%H:%M:%S.%f}0", "PeppolFileID": key}


def _message(code: str, document: SimulatedDocument, now: datetime) -> bytes:
    """L'Invoice Response a una fattura inviata, nella sua busta ridotta all'essenziale."""
    sent, number, kind = _told(document.content), "", "380"
    try:
        invoice = parse_invoice(document.content)
        number, kind = invoice.number or "", "381" if invoice.document_type.is_credit_note else "380"
    except EInvoiceError:
        pass
    sender, receiver = sent.receiver.partition(":"), sent.sender.partition(":")
    values = (sent.receiver, sent.sender, f"{code}-{document.key}", f"{now:%Y-%m-%d}", sender[0], sender[2],
              receiver[0], receiver[2], code, number, kind)
    return _MESSAGE.format(*map(escape, values)).encode("utf-8")


_MESSAGE = """<?xml version="1.0" encoding="UTF-8"?>
<sh:StandardBusinessDocument xmlns:sh="http://www.unece.org/cefact/namespaces/StandardBusinessDocumentHeader">
  <sh:StandardBusinessDocumentHeader>
    <sh:HeaderVersion>1.0</sh:HeaderVersion>
    <sh:Sender><sh:Identifier Authority="iso6523-actorid-upis">{}</sh:Identifier></sh:Sender>
    <sh:Receiver><sh:Identifier Authority="iso6523-actorid-upis">{}</sh:Identifier></sh:Receiver>
  </sh:StandardBusinessDocumentHeader>
  <ApplicationResponse xmlns="urn:oasis:names:specification:ubl:schema:xsd:ApplicationResponse-2"
      xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
      xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">
    <cbc:CustomizationID>urn:fdc:peppol.eu:poacc:trns:invoice_response:3</cbc:CustomizationID>
    <cbc:ProfileID>urn:fdc:peppol.eu:poacc:bis:invoice_response:3</cbc:ProfileID>
    <cbc:ID>{}</cbc:ID>
    <cbc:IssueDate>{}</cbc:IssueDate>
    <cac:SenderParty><cbc:EndpointID schemeID="{}">{}</cbc:EndpointID></cac:SenderParty>
    <cac:ReceiverParty><cbc:EndpointID schemeID="{}">{}</cbc:EndpointID></cac:ReceiverParty>
    <cac:DocumentResponse>
      <cac:Response>
        <cbc:ResponseCode>{}</cbc:ResponseCode>
        <cac:Status>
          <cbc:StatusReasonCode listID="OPStatusReason">OTH</cbc:StatusReasonCode>
          <cbc:StatusReason>Risposta scritta dal simulatore di einvoice</cbc:StatusReason>
        </cac:Status>
      </cac:Response>
      <cac:DocumentReference><cbc:ID>{}</cbc:ID><cbc:DocumentTypeCode>{}</cbc:DocumentTypeCode></cac:DocumentReference>
    </cac:DocumentResponse>
  </ApplicationResponse>
</sh:StandardBusinessDocument>
"""
