"""Visma AutoInvoice: il Maventa simulato, con le risposte su Nemhandel.

La chiamata è quella di https://documentation.maventa.com/api-specification/rest-api/invoices-api/,
l'ordine delle risposte e quelle definitive sono in …/integration-guide/peppol/invoice-response/
(Response codes), lette il 2026-12-26.

Sono nostri: i codici degli errori, che per questa chiamata Maventa non pubblica; quali risposte
vogliono un motivo, perché la pagina dice solo «some responses»; il posto di chi vende in Danimarca,
che qui è registrato su Nemhandel e mai su Peppol. La chiamata è già aperta: dal vero la apre
l'assistenza di Maventa.
"""
from __future__ import annotations

import json

from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedNetwork
from ..scenarios import Plan
from .base import Settings, keep
from .maventa import MaventaService

__all__ = ["VismaService"]

_NEMHANDEL = ("responses", "nemhandel")
#: ``response`` → a che punto sta della sequenza.
_STEPS = {"MessageAcknowledgement": 1, "InProcess": 2, "UnderQuery": 3, "ConditionallyAccepted": 4, "Rejected": 4,
          "Accepted": 4, "PartiallyPaid": 5, "FullyPaid": 6}
_FINAL = ("Rejected", "FullyPaid")
_EXPLAINED = ("UnderQuery", "ConditionallyAccepted", "Rejected", "PartiallyPaid")


class VismaService(MaventaService):
    """L'API REST di Maventa, con la chiamata danese."""

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        #: Fattura → l'ultima risposta andata su Nemhandel.
        self._last: dict[str, str] = {}

    def route(self, request: SimRequest) -> str | None:
        if request.segments[-2:] == _NEMHANDEL:
            return "respond" if request.method == "POST" else None
        return super().route(request)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation == "respond" and request.segments[-2:] == _NEMHANDEL:
            return self._on_nemhandel(request, request.segments[-3])
        return super().answer(request, operation, plan)

    def _receivers(self, request: SimRequest) -> SimResponse:
        """Come Maventa, ma un'azienda danese su Peppol non c'è."""
        found = super()._receivers(request)
        listed = json.loads(found.body)
        if isinstance(listed, list) and any(one["participant"]["country"] == "DK" for one in listed):
            return json_response([])
        return found

    def _on_nemhandel(self, request: SimRequest, key: str) -> SimResponse:
        """Una risposta che Maventa scrive e porta su Nemhandel."""
        arrival = self.arrivals.find(key) if self.arrivals else None
        if arrival is None:
            return self.error(404, "Invoice not found")
        sent = request.json_object()
        word, reason = str(sent.get("response") or ""), str(sent.get("reason") or "")
        wrong = _wrong(word, reason, self._last.get(key, ""))
        if wrong:
            return self.error(400, wrong)
        if arrival.invoice is None or arrival.invoice.seller.country_code != "DK":
            return self.error(400, "chi ha emesso la fattura non è registrato su Nemhandel")
        keep(self._last, key, word)
        arrival.responses.append({"word": word, **({"reason": reason} if reason else {})})
        return json_response({"is_requested": True})


def _wrong(word: str, reason: str, last: str) -> str:
    """Perché questa risposta non si può dare; vuoto se si può."""
    if word not in _STEPS:
        return f"response manca, o non è fra: {', '.join(_STEPS)}"
    if word in _EXPLAINED and not reason:
        return "questa risposta vuole un motivo (reason)"
    if last in _FINAL:
        return "la fattura ha già una risposta definitiva"
    if word == last or _STEPS[word] < _STEPS.get(last, 0):
        return "le risposte seguono un ordine: questa è già stata data, o viene prima dell'ultima"
    return ""
