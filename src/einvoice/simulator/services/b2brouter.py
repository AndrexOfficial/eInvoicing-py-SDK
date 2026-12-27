"""B2Brouter: ciò che non sta nelle forme di ogni hub.

Le forme sono quelle delle pagine lette il 2026-12-26:
https://developer.b2brouter.net/reference/list-invoice-responses (le ricevute della rete, col file
a un indirizzo suo), https://developer.b2brouter.net/reference/mark-as-invoice (i cambi di stato, e
quali campi ognuno ammette), https://docs.b2brouter.net/en/developers/essential-guides/download-invoice/.

Sono nostri i nomi degli eventi (``notification_rc``): la documentazione ne mostra uno solo. Un
codice di rifiuto fuori dall'elenco della DGFiP qui passa.
"""
from __future__ import annotations

import re
from datetime import UTC, date
from decimal import Decimal, InvalidOperation
from typing import Any

from ...mock.model import MockEvent
from ..arrivals import ARRIVAL_MARK
from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument
from ..scenarios import Plan
from .hub import HubService

__all__ = ["B2BRouterService"]

_ANSWERS = re.compile(r"/invoices/(?P<id>[^/]+)/responses/?$")
_DOWNLOAD = re.compile(r"/attachments/download/(?P<key>[^/]+)/(?P<name>[^/]+)$")
_MARK_AS = re.compile(r"/invoices/(?P<id>[^/]+)/mark_as/?$")
_FILE_MARK = f"{TEXT_MARK}AT-"
_CENTS = re.compile(r"\d{1,13}(\.\d{1,2})?")
#: Gli stati che si possono scrivere su una fattura ricevuta e su una emessa.
_RECEIVED = ("new", "paid", "accepted", "refused", "annotated", "read")
_ISSUED = ("new", "sent", "accepted", "registered", "refused", "paid", "closed")


class B2BRouterService(HubService):
    """L'hub di B2Brouter, con le ricevute della rete e i cambi di stato."""

    def route(self, request: SimRequest) -> str | None:
        if request.method == "GET" and (_ANSWERS.search(request.path) or _DOWNLOAD.search(request.path)):
            return "evidence"
        return super().route(request)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation == "respond":
            return self._marked(request)
        listed, file = _ANSWERS.search(request.path), _DOWNLOAD.search(request.path)
        if operation == "evidence" and listed is not None:
            return self._network_answers(request, listed["id"])
        if operation == "evidence" and file is not None:
            return self._attachment(file["key"], file["name"])
        answer = super().answer(request, operation, plan)
        if operation == "confirm" and answer.status == 204:  # B2Brouter ridà la fattura
            return json_response({"invoice": {"type": "ReceivedInvoice", "state": "received"}})
        return answer

    # ── le ricevute della rete ────────────────────────────────────────
    def _receipts(self, document: SimulatedDocument) -> list[MockEvent]:
        return [event for event in self.network.events(document) if event.artifact is not None]

    def _network_answers(self, request: SimRequest, key: str) -> SimResponse:
        document = self.find(key)
        if document is None:
            return self.error(404, "Not found")
        entries: list[dict[str, Any]] = [
            {"event_name": "notification_sent", "source": "network", "attachment": None,
             "received_at": document.submission.submitted_at.astimezone(UTC).isoformat()}]
        for place, event in enumerate(self._receipts(document)):
            artifact, at = event.artifact, event.at.astimezone(UTC).isoformat()
            assert artifact is not None  # filtrato sopra
            number = f"{_FILE_MARK}{place}-{document.key}"
            entries.append({"event_name": f"notification_{event.key.lower()}", "source": "network", "received_at": at,
                            "attachment": {
                                "id": number, "filename": artifact.name, "content_type": artifact.mime,
                                "filesize": len(artifact.content), "category": None, "created_at": at,
                                "download_url": f"https://{request.host}/attachments/download/{number}/{artifact.name}"}})
        return json_response({"responses": entries})

    def _attachment(self, key: str, name: str) -> SimResponse:
        """Il file di una ricevuta. Il nome si controlla: con un altro è un 404."""
        place, _, owner = key.removeprefix(_FILE_MARK).partition("-")
        document = self.find(owner) if key.startswith(_FILE_MARK) and place.isdigit() else None
        found = self._receipts(document)[int(place):int(place) + 1] if document is not None else []
        artifact = found[0].artifact if found else None
        if artifact is None or artifact.name != name:
            return self.error(404, "Not found")
        return SimResponse(200, {"Content-Type": artifact.mime}, artifact.content)

    # ── i cambi di stato ──────────────────────────────────────────────
    def _marked(self, request: SimRequest) -> SimResponse:
        found = _MARK_AS.search(request.path)
        key, said = found["id"] if found else "", request.json_object()
        received = key.startswith(ARRIVAL_MARK)
        arrival = self.arrivals.find(key) if received and self.arrivals else None
        document = None if received else self.find(key)
        if arrival is None and document is None:
            return self.error(404, "Not found")
        why = self._wrong_mark(said, received)
        if why:
            return json_response({"errors": [why]}, 422)
        told = {"word": said["state"], **{name: str(value) for name, value in said.items() if name != "state"}}
        if arrival is not None:
            arrival.responses.append(told)
        elif document is not None:
            document.notes.setdefault("responses", []).append(told)
        return json_response({"invoice": {"id": key, "state": said["state"]}})

    def _wrong_mark(self, said: dict[str, Any], received: bool) -> str:
        """Perché B2Brouter non prenderebbe questo cambio di stato."""
        state = said.get("state")
        if state not in (_RECEIVED if received else _ISSUED):
            return f"The invoice cannot be marked as {state}"
        if "amount" in said and not (received and state == "accepted" and said.get("reason")
                                     and _is_amount(said["amount"])):
            return "amount: only with state accepted and a reason, greater than zero, at most 2 decimal places"
        if said.get("dispute") and not (received and state == "annotated" and said.get("reason")):
            return "dispute: only with state annotated and a reason"
        if "payment_date" in said and (received or state != "paid" or not self._is_past(said["payment_date"])):
            return "payment_date: only for an issued invoice marked as paid, not in the future"
        return ""

    def _is_past(self, day: Any) -> bool:
        try:
            return date(2000, 1, 1) <= date.fromisoformat(str(day)) <= self.network.now().date()
        except ValueError:
            return False


def _is_amount(value: Any) -> bool:
    """Un numero maggiore di zero, con al massimo due decimali."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return _CENTS.fullmatch(format(Decimal(str(value)), "f")) is not None and value > 0
    except InvalidOperation:
        return False
