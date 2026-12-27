"""OpusCapita (GEP Business Network): la Upload API, che prende un file e risponde con una frase.

Le forme e i testi degli errori sono quelli di https://docs.messagesnetwork.com/upload-api e
https://docs.messagesnetwork.com/authentication-api, letti il 2026-12-26.

Sono nostri, perché la documentazione non li dice: il 400 a un file che non porta una fattura o ha un'altra
estensione. I valori di ``process``, ``documentType`` e ``technicalSenderId`` si concordano con GEP: qui passano tutti,
purché ci siano.
"""
from __future__ import annotations

import re

from ...errors import EInvoiceError
from ...transport.inbound import invoices_in
from ..model import SimRequest, SimResponse, json_response
from ..network import standard_of
from ..scenarios import Plan
from .hub import HubService, _parts

__all__ = ["OpusCapitaService"]

_PLACE = re.compile(r"/api/v1/(?P<segment>[^/]+)/bizdoc/?$")
_SEGMENTS = frozenset({"invoicereceiving", "invoicesending", "p2pmessaging", "o2cmessaging", "logisticsMessaging",
                       "direct", "channel", "anyvisualdocument"})
_ROUTING = ("process", "documentType", "technicalSenderId")
_EXTENSIONS = ("xml", "json", "zip")
_FILE_MAX = 100 * 1024 * 1024


class OpusCapitaService(HubService):
    """L'ingresso dei documenti."""

    def route(self, request: SimRequest) -> str | None:
        """A un servizio sconosciuto risponde l'ingresso stesso, con un 404."""
        return "send" if request.method == "POST" and _PLACE.search(request.path) else super().route(request)

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        super().error(status, message, operation=operation)  # tiene il conto dei token scaduti
        return json_response({"status": "Error", "description": "Unauthorized" if status == 401 else message}, status)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        return self._load(request, plan) if operation == "send" else super().answer(request, operation, plan)

    def _load(self, request: SimRequest, plan: Plan) -> SimResponse:
        place, kind = _PLACE.search(request.path), request.header("Content-Type")
        if place is None or place["segment"] not in _SEGMENTS:
            return self.error(404, "Wrong URL.")
        if not kind.lower().startswith("multipart/form-data"):
            return self.error(415, "Content type should be of: application/octet-stream, multipart/form-data, "
                                   f"application/json, not: {kind}")
        if not all(request.query.get(name) for name in _ROUTING):
            return self.error(400, f"Missing some required query params ( check: {', '.join(_ROUTING)} )")
        files = [(part, content) for _name, part, content in _parts(request) if part.get_filename()]
        if len(files) != 1:
            return self.error(400, f"Incorrect number of uploaded files - max one. Received: {len(files)}")
        part, content = files[0]
        name = str(part.get_filename())
        extension = name.rpartition(".")[2].lower()
        if len(content) > _FILE_MAX:
            return self.error(400, "Upload to large")
        if extension not in _EXTENSIONS:
            return self.error(400, f"estensioni: {', '.join(_EXTENSIONS)}")
        try:
            xml = invoices_in(content, name)[0][1]
        except EInvoiceError:
            return self.error(400, "il file non porta una fattura")
        document = self.remember(xml, name, plan, standard=standard_of(xml))
        return json_response({"status": "OK", "description": (
            f"Multipart Message received - {document.key} ( {name}  / {part.get_content_type()} / {extension} )")}, 202)
