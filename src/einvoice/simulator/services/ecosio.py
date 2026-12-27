"""ecosio: la casella dei messaggi ricevuti e l'archivio dei documenti di un invio.

Le forme sono quelle di https://connect.ecosio.com/reference (getmessagelist,
getreceivedmessage, callback, get_api-v1-documents-messageid), lette il 2026-12-26: trenta
messaggi per pagina, dal più recente; ``offset`` a multipli di trenta; lo stato di ogni
messaggio; un 202 senza corpo finché l'archivio non è pronto; gli errori in ``failure``.

Sono nostri, perché la documentazione non li dice: il tipo di documento (``SIM-XML``) e la scelta
di tenere nell'elenco un messaggio confermato, con lo stato ``PROCESSED`` dell'esempio pubblicato.
"""
from __future__ import annotations

import base64
import io
import re
import zipfile
from datetime import UTC, datetime
from typing import Any

from ...transport.base import STATUS_PENDING, STATUS_SUBMITTED
from ..arrivals import SimulatedArrival
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import Plan
from .base import Settings
from .elements import fields_document
from .hub import HubService

__all__ = ["EcosioService"]

_PAGE = 30
_LIST = re.compile(r"/fetch/?$")
_MESSAGE = re.compile(r"/(?:msg|callback|documents)/(?P<id>[^/]+)/?$")
_WAITING = frozenset({STATUS_SUBMITTED, STATUS_PENDING})
#: Stato HTTP → codice e nome dell'errore, dalle tabelle di ogni pagina.
_FAILURES = {400: ("200", "ARGUMENT_NULL"), 401: ("102", "CREDENTIALS_INVALID"), 403: ("104", "USER_NOT_PERMITTED"),
             404: ("160", "MESSAGE_RETRIEVAL_FAILED_MESSAGE_ID_UNKNOWN"), 429: ("130", "TOO_MANY_REQUESTS_RECEIVED"),
             500: ("300", "INTERNAL_SERVER_ERROR")}


def _instant(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class EcosioService(HubService):
    """La Messaging API: l'invio e lo stato di ogni hub, la casella di ecosio."""

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        #: I messaggi scaricati almeno una volta.
        self._fetched: set[str] = set()

    def route(self, request: SimRequest) -> str | None:
        """L'elenco esiste con qualunque parametro: a uno sbagliato risponde lui."""
        listing = request.method == "GET" and _LIST.search(request.path)
        return "inbox" if listing else super().route(request)

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        code, reason = _FAILURES.get(status) or _FAILURES[500 if status >= 500 else 400]
        return json_response({"failure": {"errorCode": code, "reason": reason, "details": message}}, status)

    def _refused(self, message: str, status: int = 400) -> SimResponse:
        """Una richiesta scritta male è un errore HTTP: con un 200 ecosio rifiuta il documento."""
        return self.error(status, message)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation == "inbox":
            return self._listed(request)
        if operation not in ("file", "evidence"):
            return super().answer(request, operation, plan)
        found = _MESSAGE.search(request.path)
        key = found["id"] if found else ""
        return self._message(key) if operation == "file" else self._documents(key)

    # ── la casella ────────────────────────────────────────────────────
    def _listed(self, request: SimRequest) -> SimResponse:
        size, first = request.query.get("limit", str(_PAGE)), request.query.get("offset", "0")
        state = request.query.get("state")
        if not size.isdigit() or int(size) < 1:
            return self.error(400, "limit: un numero da 1 in su")
        if not first.isdigit() or int(first) % _PAGE:
            return self.error(400, f"offset: un multiplo di {_PAGE}")
        if state not in (None, "DELIVERED", "FETCHED"):
            return self.error(400, "state: DELIVERED o FETCHED")
        told = [self._told_of(one) for one in reversed(self.arrivals.all() if self.arrivals else [])]
        told = [one for one in told if state in (None, one["state"])]
        after = int(first) + min(int(size), _PAGE)
        return json_response({"messages": told[int(first):after], "availableMessages": str(max(0, len(told) - after))})

    def _told_of(self, arrival: SimulatedArrival) -> dict[str, Any]:
        """Un messaggio come lo racconta l'elenco."""
        at, invoice = _instant(arrival.at), arrival.invoice
        state = "PROCESSED" if arrival.confirmed else "FETCHED" if arrival.key in self._fetched else "DELIVERED"
        return {"messageId": arrival.key, "senderName": invoice.seller.name if invoice else "", "receivedAt": at,
                "state": state, "messageSize": len(arrival.content), "documentTypeId": "SIM-XML", "mimeType": "XML",
                "charset": "UTF-8", "fileName": arrival.filename, "lastChanged": at, "reference": None}

    def _message(self, key: str) -> SimResponse:
        arrival = self.arrivals.find(key) if self.arrivals else None
        if arrival is None:
            return self.error(404, "Unknown messageId")
        self._fetched.add(key)
        return json_response({**self._told_of(arrival), "message": base64.b64encode(arrival.content).decode("ascii")})

    # ── i documenti di un invio ───────────────────────────────────────
    def _documents(self, key: str) -> SimResponse:
        """L'archivio, quando il messaggio è arrivato in fondo."""
        document = self.find(key)
        if document is None:
            return self.error(404, "Unknown messageId")
        if document.pending_reads > 0 or self.network.events(document)[-1].status in _WAITING:
            return SimResponse(202)
        return SimResponse(200, {"Content-Type": "application/zip"}, self._archive(document))

    def _archive(self, document: SimulatedDocument) -> bytes:
        """I nomi sono quelli della tabella dei paesi. La ricevuta è finta e lo dice."""
        last = self.network.events(document)[-1]
        ack = fields_document({"messageId": document.key, "at": _instant(last.at), "status": last.status,
                               "note": "Ricevuta scritta dal simulatore di einvoice"})
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
            for part, content in (("original", document.content), ("final", document.content), ("ack", ack.body)):
                archive.writestr(zipfile.ZipInfo(f"{document.key}_{part}.xml", (2026, 1, 1, 0, 0, 0)), content)
        return packed.getvalue()
