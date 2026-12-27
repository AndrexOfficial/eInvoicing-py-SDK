"""InExchange: il token di un'azienda, il file, la richiesta di consegna, ciò che arriva.

Le forme sono quelle di https://api.inexchange.com/docs/, lette il 2026-12-26: le guide ClientTokens,
SendInvoices e FetchInvoices e la pagina ApiReference. Una risposta ha i nomi scritti come nella pagina
che la mostra: con l'iniziale minuscola nelle guide, con la maiuscola nell'altra.

Sono nostri, perché la documentazione non li dice: gli stati e i testi dei rifiuti (401 a una chiave o a un
token che non vale, 400 a una richiesta che non si legge, 404 a ciò che non c'è) e il nome del formato di ciò
che arriva. Dei due corpi pubblicati per la conferma qui vale quello della guida.
"""
from __future__ import annotations

import hashlib
import re
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from ...mock.model import MockEvent
from ...transport.base import STATUS_ERROR, STATUS_NOT_DELIVERED, STATUS_REJECTED
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import Plan
from .base import Settings, keep
from .hub import HubService, _part

__all__ = ["InExchangeService"]

#: Metodo e fine del percorso → operazione, dalla prima che corrisponde. IIS non distingue le maiuscole.
_ROUTES = tuple((method, re.compile(path + "/?$", re.IGNORECASE), operation) for method, path, operation in (
    ("POST", r"/clienttokens/create", "auth"),
    ("GET", r"/companies/status", "access"),
    ("POST", r"/documents/outbound/list", "lookup"),
    ("POST", r"/documents/outbound", "send"),
    ("GET", r"/documents/outbound/[^/]+", "status"),
    ("POST", r"/documents/handled", "confirm"),
    ("POST", r"/documents", "upload"),
    ("GET", r"/documents/incoming", "inbox"),
    ("GET", r"/documents/[^/]+", "file"),
))
_TOKEN = "client"
#: Un token chiesto senza scadenza non ne ha una.
_FOREVER = 100 * 365 * 86400
_WAYS = frozenset({"PDF", "Paper", "Electronic", "BusinessToConsumer"})
_FORMAT = "Simulator_Format"
_WRONG = frozenset({STATUS_REJECTED, STATUS_ERROR, STATUS_NOT_DELIVERED})


def _moment(text: Any) -> datetime | None:
    """Un istante di una richiesta; senza fuso è UTC."""
    try:
        read = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    return read if read.tzinfo else read.replace(tzinfo=UTC)


def _titled(value: Any) -> Any:
    """I nomi con l'iniziale maiuscola, come nella pagina di riferimento."""
    if isinstance(value, dict):
        return {name[:1].upper() + name[1:]: _titled(inner) for name, inner in value.items()}
    return [_titled(inner) for inner in value] if isinstance(value, list) else value


class InExchangeService(HubService):
    """Le API di InExchange."""

    operations = (*HubService.operations, "upload")  # type: ignore[assignment]

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        #: Riferimento → contenuto e nome di un file caricato.
        self._uploads: dict[str, tuple[bytes, str]] = {}
        self._taken_in = 0

    def route(self, request: SimRequest) -> str | None:
        found = next((operation for method, path, operation in _ROUTES
                      if request.method == method and path.search(request.path)), None)
        return "refresh" if found == "auth" and self.access.expired else found

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        if status == 401 and operation not in self.open_operations:
            self.access.expired = True
        return json_response({"message": message}, status)

    # ── l'accesso ─────────────────────────────────────────────────────
    def authorized(self, request: SimRequest) -> bool:
        return self.token_is_valid(request.header("ClientToken"), _TOKEN)

    def expire(self, request: SimRequest) -> None:
        keep(self._expired, request.header("ClientToken"), True)

    def _sign_in(self, request: SimRequest) -> SimResponse:
        """Un token per l'azienda registrata con quell'identificativo."""
        sent, now = request.json_object(), self.network.now()
        if not self.accepts("api_key", request.header("APIKey")):
            return self.error(401, "APIKey mancante o sconosciuta", operation="auth")
        if not self.accepts("company_id", str(sent.get("erpId") or "")):
            return self.error(400, "erpId: azienda sconosciuta", operation="auth")
        until, seconds = sent.get("validTo"), _FOREVER
        if until is not None:
            read = _moment(until)
            if read is None or read <= now:
                return self.error(400, "validTo: serve un istante che deve ancora venire", operation="auth")
            seconds = int((read - now).total_seconds())
        self.access.expired = False
        return json_response({"token": self.issue_token(_TOKEN, seconds)})

    def account(self, request: SimRequest) -> SimResponse:
        return json_response({"Status": "Registered", "CompanyId": "00000000-0000-4000-8000-000000000001", "Details": {
            "Name": "Azienda di prova", "CountryCode": "SE", "Processes": ["ReceiveInvoices", "SendInvoices"]}})

    # ── le risposte ───────────────────────────────────────────────────
    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        own = {"auth": self._sign_in, "refresh": self._sign_in, "upload": self._stored, "inbox": self._incoming,
               "confirm": self._handled}.get(operation)
        if own is not None:
            return own(request)
        answer = super().answer(request, operation, plan)
        if operation == "file" and answer.status == 200:
            return answer.with_headers(X_Document_Format=_FORMAT)
        return answer

    # ── un invio ──────────────────────────────────────────────────────
    def _stored(self, request: SimRequest) -> SimResponse:
        """Un file caricato: da solo non parte. Il riferimento non dipende dal momento."""
        content, name = _part(request, "File")
        if not content:
            return self.error(400, "File: manca il file")
        self._taken_in += 1
        mark = hashlib.sha256(b"%d:" % self._taken_in + content).hexdigest()
        reference = f"urn:inexchangedocument:{uuid.UUID(mark[:32])}"
        keep(self._uploads, reference, (content, name))
        return SimResponse(202, {"Location": reference})

    def _upload(self, request: SimRequest, plan: Plan) -> SimResponse:
        """La richiesta di consegnare un file già caricato."""
        sent = request.json_object()
        way, document = sent.get("sendDocumentAs") or {}, sent.get("document") or {}
        if way.get("type") not in _WAYS:
            return self.error(400, f"sendDocumentAs.type: {', '.join(sorted(_WAYS))}")
        if not document.get("documentFormat"):
            return self.error(400, "document.documentFormat: è obbligatorio")
        file = self._uploads.get(str(document.get("documentUri")))
        if file is None:
            return self.error(400, "document.documentUri: nessun file caricato ha questo riferimento")
        preset = self.settings.preset
        kept = self.remember(*file, plan, standard=preset.renderer if preset else "",
                             erp_document_id=str(document.get("erpDocumentId") or ""))
        # L'esempio della guida porta un indirizzo http, anche se si chiama in https.
        return SimResponse(200, {
            "Location": f"http://{request.host}{request.path.rstrip('/')}/{quote(kept.key, safe='')}"})

    # ── lo stato, e la ricerca ────────────────────────────────────────
    def _told(self, document: SimulatedDocument) -> SimResponse:
        return json_response(self._outbound(document, self.network.read(document)))

    def _outbound(self, document: SimulatedDocument, events: list[MockEvent]) -> dict[str, Any]:
        """Un documento inviato, con la sua storia."""
        history = [{"status": self.dialect.word(document, event),
                    "time": event.at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+0000")} for event in events]
        told: dict[str, Any] = {
            "statusHistory": history, "id": document.key, "currentStatus": history[-1],
            "documentType": "Invoice" if len(history) > 1 else "Document"}  # «Document» finché non è letto
        if document.notes.get("erp_document_id"):
            told["erpDocumentId"] = document.notes["erp_document_id"]
        if events[-1].status in _WRONG:
            told["error"] = {"message": events[-1].message, "moreInfoUri": None, "status": history[-1]["status"]}
        return told

    def search(self, request: SimRequest) -> SimResponse:
        """I documenti inviati, dal più vecchio."""
        sent = request.json_object()
        take, skip, start = sent.get("take"), sent.get("skip", 0), _moment(sent.get("createdFrom", "2000-01-01"))
        if not isinstance(take, int) or take < 1 or not isinstance(skip, int) or skip < 0 or start is None:
            return self.error(400, "take da 1 in su, skip da 0 in su, createdFrom un istante")
        found = [document for document in self.network.documents.values()
                 if document.submission.submitted_at >= start]
        page = [self._outbound(document, self.network.events(document)) for document in found[skip:skip + take]]
        return json_response(_titled({"totalCount": len(found), "documents": page}))

    # ── ciò che arriva ────────────────────────────────────────────────
    def _incoming(self, request: SimRequest) -> SimResponse:
        """Le fatture da gestire. Con ``sequenceNo`` anche le altre, da quel numero in poi."""
        first, here = request.query.get("sequenceNo", ""), f"https://{request.host}{request.path.rpartition('/')[0]}"
        numbered = enumerate(self.arrivals.all() if self.arrivals else [], start=1)
        listed = [{"id": one.key, "documentType": "Invoice", "documentFormat": _FORMAT, "sequenceNo": number,
                   "infoUrl": f"{here}/{one.key}/info", "downloadUrl": f"{here}/{one.key}"}
                  for number, one in numbered
                  if (number >= int(first) if first.isdigit() else not one.confirmed)]
        if request.query.get("type", "invoice").lower() != "invoice":
            listed = []
        return json_response({"documents": listed, "total": len(listed)})

    def _handled(self, request: SimRequest) -> SimResponse:
        """La conferma: i documenti spariscono dall'elenco."""
        keys = request.json_object().get("documents")
        if not isinstance(keys, list) or not keys:
            return self.error(400, "documents: serve l'elenco degli identificativi")
        found = [self.arrivals.find(str(key)) if self.arrivals else None for key in keys]
        for arrival in found:
            if arrival is None:
                return self.error(404, "Documento non trovato")
        for arrival in filter(None, found):
            arrival.confirmed = True
        return SimResponse(200)
