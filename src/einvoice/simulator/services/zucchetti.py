"""Zucchetti Digital Hub.

Il contratto non è pubblico: si chiede a un commerciale o a un partner
(https://www.zucchetti.it, pagina del Digital Hub, letta il 2026-12-26). La forma
è quella che l'adattatore usa, quindi è **nostra**. Delle notifiche non c'è
traccia pubblica: il simulatore non ne manda.
"""
from __future__ import annotations

import re

from ..model import SimRequest, SimResponse, decode_base64, json_response
from ..network import is_customer_refusal
from ..scenarios import Plan
from .base import Service

__all__ = ["ZucchettiService"]

_INVOICES = re.compile(r"/invoices/outbound(?:/(?P<id>[^/]+))?/?$")
_WORDS = {"T0": "SENT", "PEND": "SENT", "ERR": "DISCARDED", "NS": "DISCARDED", "RC": "DELIVERED",
          "RC2": "DELIVERED", "MC": "NOT_DELIVERED", "AT": "NOT_DELIVERED", "NE+": "ACCEPTED",
          "NE-": "REJECTED", "DT": "ACCEPTED"}


class ZucchettiService(Service):
    shape = "zucchetti"

    def route(self, request: SimRequest) -> str | None:
        found = _INVOICES.search(request.path)
        if found is None:
            return None
        return {("POST", False): "send", ("GET", True): "status"}.get(
            (request.method, found["id"] is not None))

    def authorized(self, request: SimRequest) -> bool:
        if self.settings.extra.get("auth_scheme", "bearer") == "bearer":
            return self.accepts_bearer(request)
        return self.accepts("api_key", request.header("X-API-Key"))

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        return json_response({"error": {"code": status, "message": message}}, status)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation == "send":
            fields = request.json_object()
            content = decode_base64(fields.get("fileContent"))
            if not content:
                return self.error(400, "Richiesta non valida: fileContent non contiene un file")
            sent = self.remember(content, str(fields.get("fileName") or self.file_name(content)),
                                 plan, standard="fatturapa")
            return json_response({"id": sent.key, "status": "SENT"}, 201)
        document = self.find(request.segments[-1])
        if document is None:
            return self.error(404, "Documento non trovato")
        event = self.network.read(document)[-1]
        word = _WORDS.get(event.key) or ("REJECTED" if is_customer_refusal(event) else "SENT")
        return json_response({"id": document.key, "status": word, "message": event.message,
                              "sdiId": None if event.key == "ERR" else document.network_id})
