"""Chi consegna il file a mano: il portale dell'Agenzia, una PEC, un gestionale.

Non c'è un fornitore da chiamare. Nella prova la consegna la fa il simulatore
(:meth:`~einvoice.simulator.SimulatedWire.deliver`): la rete controlla il file come
farebbe davvero, e lo stato e le ricevute si leggono con l'identificativo restituito.
In produzione li riceve la persona che ha consegnato il file.
"""
from __future__ import annotations

from ..model import SimRequest, SimResponse, json_response
from ..scenarios import Plan
from .base import Service

__all__ = ["FileService"]


class FileService(Service):
    """La consegna a mano, senza richieste."""

    shape = "file"
    #: Non c'è un collegamento, quindi nemmeno un guasto da mettere in scena.
    operations = ()

    def route(self, request: SimRequest) -> str | None:
        return None

    def authorized(self, request: SimRequest) -> bool:
        return True

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        return self.error(404, "Questo canale non ha indirizzi da chiamare")

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        return json_response({"error": message}, status)
