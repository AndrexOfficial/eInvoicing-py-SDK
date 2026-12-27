"""Il gateway REST di un Access Point Peppol.

Peppol pubblica il formato dei messaggi fra access point (AS4), che nessun
prodotto parla da solo. L'interfaccia di un gateway è di chi lo vende: questa è
la forma generica che l'adattatore usa, quindi è **nostra**.

Un access point cerca chi riceve nei registri di Peppol prima di spedire. Qui il
registro è il documento: se la richiesta nomina un partecipante diverso da quello
scritto nella fattura, non si trova.
"""
from __future__ import annotations

import re

from ...errors import EInvoiceError
from ...mock.model import MockEvent
from ...parsing import parse_invoice
from ...transport.base import (
    STATUS_ACCEPTED,
    STATUS_DELIVERED,
    STATUS_ERROR,
    STATUS_NOT_DELIVERED,
    STATUS_REJECTED,
)
from ..model import SimRequest, SimResponse, decode_base64, json_response
from ..network import SimulatedDocument
from ..scenarios import Plan
from .base import Service, Webhook

__all__ = ["PeppolService"]

_MESSAGES = re.compile(r"/messages/outbound(?:/(?P<id>[^/]+))?/?$")
_WORDS = {STATUS_DELIVERED: "delivered", STATUS_ACCEPTED: "acknowledged",
          STATUS_REJECTED: "rejected", STATUS_NOT_DELIVERED: "failed", STATUS_ERROR: "failed"}


def _participant(content: bytes) -> str:
    """Chi riceve secondo la fattura (``9930:DE136695976``); vuoto se non lo dice."""
    try:
        scheme, identifier = parse_invoice(content).buyer.peppol_endpoint()
    except (EInvoiceError, ValueError):
        return ""
    return f"{scheme}:{identifier}" if scheme and identifier else ""


def _word(event: MockEvent) -> str:
    """Un recapito che si ritenta non è ancora fallito."""
    if event.status == STATUS_NOT_DELIVERED and not event.final:
        return "sent"
    return _WORDS.get(event.status, "sent")


class PeppolService(Service):
    shape = "peppol"

    def route(self, request: SimRequest) -> str | None:
        found = _MESSAGES.search(request.path)
        if found is None:
            return None
        return {("POST", False): "send", ("GET", True): "status"}.get(
            (request.method, found["id"] is not None))

    def authorized(self, request: SimRequest) -> bool:
        return self.accepts_bearer(request)

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        return json_response({"error": {"code": status, "message": message}}, status)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation == "send":
            fields = request.json_object()
            content = decode_base64(fields.get("payload"))
            if not content or not fields.get("receiver"):
                return self.error(400, "Richiesta non valida: servono payload e receiver")
            receiver = _participant(content)
            if receiver and str(fields["receiver"]).lower() != receiver.lower():
                return self.error(422, f"Partecipante {fields['receiver']} non trovato nei registri Peppol: "
                                       f"la fattura è per {receiver}")
            document = self.remember(content, "document.xml", plan, standard="ubl")
            return json_response({"messageId": document.key, "status": "sent"}, 202)
        document_id = request.segments[-1]
        found = self.find(document_id)
        if found is None:
            return self.error(404, "Messaggio non trovato")
        event = self.network.read(found)[-1]
        return json_response({"messageId": document_id, "status": _word(event),
                              "description": event.message, "updatedAt": event.at.isoformat()})

    def webhooks(self, document: SimulatedDocument) -> list[Webhook]:
        return [self.webhook(document, event, {
            "messageId": document.key, "status": _word(event),
            "description": event.message, "updatedAt": event.at.isoformat()})
            for event in self.network.notified(document, every_step=True) if _word(event) != "sent"]
