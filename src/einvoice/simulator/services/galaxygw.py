"""Galaxy Gateway (Tickstar): le transazioni di una piattaforma Peppol.

Le forme sono quelle della Transaction API 2.1.30
(https://app.swaggerhub.com/apis/galaxygateway/Transaction-API/2.1.30, letta il 2026-12-26):
la busta che ``POST /transactions`` pretende, la transazione con ``state``,
``transmissionStatus``, ``outcome`` e ``correlations``, i file, la conferma che si dà una volta
sola, gli errori in ``application/problem+json``.

Nostro è il modo di raccontarci la rete: uno scarto per le regole è la risposta negativa di chi
ha ricevuto (Message Level Status), un destinatario che non c'è è una consegna fallita. La
risposta dell'access point che ha ricevuto è un riepilogo, e lo dice: la ricevuta AS4 vera è
firmata.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote

from ...mock.model import MockEvent
from ...transport.base import (
    STATUS_ACCEPTED,
    STATUS_DELIVERED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
)
from ..arrivals import ARRIVAL_MARK, SimulatedArrival
from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument, is_customer_refusal
from ..scenarios import Plan
from ._sbdh import Opened, described, opened, wrapped
from .base import Webhook, keep
from .elements import fields_document
from .hub import HubService

__all__ = ["GalaxyGatewayService"]

_PATH = re.compile(r"/transactions(?:/([^/]+)(?:/(acknowledge|artefacts)(?:/([^/]+))?)?)?/?$")
_WHEN = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,3})?Z")
_ACTORS = "iso6523-actorid-upis::"
_SOURCE = {"INBOUND": "INBOUND_SOURCE", "OUTBOUND": "OUTBOUND_SOURCE"}
_RECEIPT = "C2_C3_AP_RESPONSE"
_PROBLEM = "application/problem+json"
_KEY_MAX, _PAGE_MAX, _PAGE_USUAL = 36, 50, 10


def _instant(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _progress(event: MockEvent) -> dict[str, Any]:
    """Un passo della rete, con le tre voci della transazione."""
    if event.status in (STATUS_SUBMITTED, STATUS_PENDING):
        return {"state": "PROCESSING", "transmissionStatus": "PENDING"}
    if event.status in (STATUS_DELIVERED, STATUS_ACCEPTED) or is_customer_refusal(event):
        return {"state": "COMPLETED", "transmissionStatus": "DELIVERED", "outcome": "SUCCESS"}
    if event.status == STATUS_REJECTED:
        return {"state": "COMPLETED", "transmissionStatus": "DELIVERED", "outcome": "FAILED"}
    if not event.final:
        return {"state": "QUARANTINED", "transmissionStatus": "FAILED"}
    return {"state": "COMPLETED", "transmissionStatus": "FAILED", "outcome": "FAILED"}


class GalaxyGatewayService(HubService):
    """Le transazioni inviate e quelle arrivate."""

    def route(self, request: SimRequest) -> str | None:
        signing_in = self.access.operation(request)
        if signing_in:
            return signing_in
        if request.path.endswith("/secure-ping"):
            return "access" if request.method == "GET" else None
        found = _PATH.search(request.path)
        if found is None:
            return None
        key, what, _artefact = found.groups()
        if key is None:
            outbound = request.query.get("direction") == "OUTBOUND"
            return {"POST": "send", "GET": "lookup" if outbound else "inbox"}.get(request.method)
        if what == "acknowledge":
            return "confirm" if request.method == "PUT" else None
        if request.method != "GET":
            return None
        if unquote(key).startswith(ARRIVAL_MARK):
            return "file"
        return "evidence" if what else "status"

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        if operation in self.open_operations:
            return self.access.error(status, message)
        if status == 401:  # senza corpo, come dice la specifica
            self.access.expired = True
            return SimResponse(401)
        told = {"type": "about:blank", "title": message, "detail": message}
        return SimResponse(status, {"Content-Type": _PROBLEM}, json.dumps(told, ensure_ascii=False).encode("utf-8"))

    def account(self, request: SimRequest) -> SimResponse:
        return SimResponse(200)

    def search(self, request: SimRequest) -> SimResponse:
        return self._transactions(request)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation in ("auth", "refresh", "send"):
            return super().answer(request, operation, plan)
        if operation == "inbox":
            return self._transactions(request)
        found = _PATH.search(request.path)
        assert found is not None  # l'operazione esiste solo se il percorso è questo
        key, what, artefact = (unquote(part or "") for part in found.groups())
        if operation == "confirm":
            return self._acknowledge(request, key)
        transaction = self._transaction(key)
        if transaction is None:
            return self.error(404, "Transazione non trovata")
        if not what:
            return json_response(transaction)
        return self._artefact(key, transaction, artefact) if artefact else self._artefacts(request, key, transaction)

    # ── l'invio ───────────────────────────────────────────────────────
    def _upload(self, request: SimRequest, plan: Plan) -> SimResponse:
        key, document = self._repeated(request)
        replayed = document is not None
        if document is None:
            wrong = self._wrong(request) or self._wrong_parameters(request, key)
            if wrong is not None:
                return self.error(*wrong)
            try:
                envelope = opened(request.body)
            except ValueError as exc:
                return self.error(400, f"Busta SBDH non valida: {exc}")
            document = self.remember(envelope.document, self.file_name(envelope.document), plan, standard="ubl",
                                     envelope=envelope, source=request.body)
            if key:
                keep(self._keys, key, document)
        return json_response({"transactionId": document.key}, 201).with_headers(
            X_Ggw_Idempotent_Replayed=str(replayed).lower())

    @staticmethod
    def _wrong_parameters(request: SimRequest, key: str) -> tuple[int, str] | None:
        if request.query.get("networkType") != "PEPPOL":
            return 400, "networkType: serve PEPPOL"
        return (400, f"Idempotency-Key: al massimo {_KEY_MAX} caratteri") if len(key) > _KEY_MAX else None

    # ── le transazioni ────────────────────────────────────────────────
    def _transaction(self, key: str) -> dict[str, Any] | None:
        arrival = self.arrivals.find(key) if self.arrivals and key.startswith(ARRIVAL_MARK) else None
        if arrival is not None:
            return self._arrived(arrival)
        document = self.find(key)
        return self._sent(document, self.network.read(document)[-1]) if document is not None else None

    def _item(self, key: str, direction: str, created: datetime, told: dict[str, Any],
              envelope: Opened | None) -> dict[str, Any]:
        metadata = {} if envelope is None else {
            "messageIdentifier": envelope.instance_id or key, "corner1Identifier": _ACTORS + envelope.sender,
            "corner4Identifier": _ACTORS + envelope.receiver, "documentIdentifier": envelope.document_type,
            "processIdentifier": envelope.process, "mlsType": envelope.mls_type or "FAILURE_ONLY"}
        return {"transactionId": key, "organisationId": "0123abcd", "direction": direction, "networkType": "PEPPOL",
                "transactionSource": "EXTERNAL", "metadata": metadata, "created": _instant(created),
                "documentValidationOutcome": "OK", **told}

    def _sent(self, document: SimulatedDocument, event: MockEvent) -> dict[str, Any]:
        told = {**_progress(event), "updated": _instant(event.at), "events": [
            {"level": "ERROR" if "FAILED" in _progress(one).values() else "INFO", "description": one.message,
             "time": _instant(one.at)} for one in self.network.events(document) if one.at <= event.at]}
        if event.status == STATUS_REJECTED and not is_customer_refusal(event):
            told["correlations"] = [{
                "type": "MLS", "status": "REJECTED", "created": _instant(document.submission.submitted_at),
                "updated": _instant(event.at), "mlsDetail": {
                    "scheme": "peppol:mls", "code": "RE", "reason": {"code": "BV", "text": event.message}}}]
        return self._item(document.key, "OUTBOUND", document.submission.submitted_at, told,
                          document.notes.get("envelope"))

    def _arrived(self, arrival: SimulatedArrival) -> dict[str, Any]:
        told = {"state": "ACKNOWLEDGED" if arrival.confirmed else "COMPLETED", "transmissionStatus": "DELIVERED",
                "outcome": "SUCCESS", "updated": _instant(arrival.at)}
        try:
            envelope = described(arrival.content)
        except (SyntaxError, ValueError):  # un file che chi prova ha voluto rotto
            envelope = Opened("0000:SIM", "0000:SIM", "::Invoice##", "")
        return self._item(arrival.key, "INBOUND", arrival.at, told, envelope)

    def _transactions(self, request: SimRequest) -> SimResponse:
        """L'elenco, coi filtri che la richiesta porta. Il segno di una pagina porta con sé la
        domanda, come nei collegamenti della specifica."""
        asked = _turned(request.query["paginationToken"]) if "paginationToken" in request.query else dict(request.query)
        wrong = _wrong_question(asked)
        if wrong:
            return self.error(400, wrong)
        found = sorted(self._matching(asked), key=lambda one: (one["created"], one["transactionId"]),
                       reverse=not asked.get("sort", "").startswith("created"))
        first, size = int(asked.get("from") or 0), int(asked.get("limit") or _PAGE_USUAL)
        here = f"https://{request.host}{request.path}?paginationToken="
        links = {"first": here + _mark({**asked, "from": "0"})}
        if first + size < len(found):
            links["next"] = here + _mark({**asked, "from": str(first + size)})
        return json_response({"pagination": {"links": links}, "items": found[first:first + size]})

    def _matching(self, asked: dict[str, str]) -> Iterator[dict[str, Any]]:
        arrivals = [self._arrived(one) for one in self.arrivals.all()] if self.arrivals else []
        sent = [self._sent(one, self.network.events(one)[-1]) for one in self.network.documents.values()]
        states = [state for state in asked.get("state", "").split(",") if state]
        for item in (*arrivals, *sent):
            facts = {**item["metadata"], **item}
            same = all(facts.get(name) == asked[name] for name in (
                "direction", "networkType", "outcome", "messageIdentifier", "documentIdentifier",
                "corner1Identifier", "corner4Identifier") if asked.get(name))
            if same and (not states or item["state"] in states) and item["created"] > asked.get("createdAfter", ""):
                yield item

    def _acknowledge(self, request: SimRequest, key: str) -> SimResponse:
        arrival = self.arrivals.find(key) if self.arrivals else None
        if arrival is None:
            return self.error(404, "Transazione non trovata")
        if request.body.strip():
            return self.error(400, "Il simulatore conferma senza corpo: un esito MLS non lo sa mandare")
        if arrival.confirmed:
            return self.error(409, "La transazione è già stata confermata")
        arrival.confirmed = True
        return SimResponse(204)

    # ── i file ────────────────────────────────────────────────────────
    def _kept_files(self, key: str, transaction: dict[str, Any]) -> dict[str, bytes]:
        """I file di una transazione, per tipo."""
        arrival = self.arrivals.find(key) if self.arrivals and key.startswith(ARRIVAL_MARK) else None
        if arrival is not None:
            return {"INBOUND_SOURCE": wrapped(arrival.content, instance_id=key, at=arrival.at)}
        document = self.find(key)
        if document is None:
            return {}
        files = {"OUTBOUND_SOURCE": document.notes.get("source") or document.content}
        if transaction["transmissionStatus"] == "DELIVERED":
            files[_RECEIPT] = fields_document({
                "transactionId": key, "at": transaction["updated"],
                "note": "Riepilogo scritto dal simulatore di einvoice: la ricevuta AS4 vera è firmata"}).body
        return {kind: content for kind, content in files.items() if content}

    def _artefacts(self, request: SimRequest, key: str, transaction: dict[str, Any]) -> SimResponse:
        wanted = request.query.get("type")
        items = [{"artefactId": f"{TEXT_MARK}{kind}", "type": kind, "size": len(content),
                  "contentType": "application/xml", "purged": False}
                 for kind, content in sorted(self._kept_files(key, transaction).items()) if wanted in (None, kind)]
        return json_response({"pagination": {"links": {"first": f"https://{request.host}{request.path}"}},
                              "items": items})

    def _artefact(self, key: str, transaction: dict[str, Any], artefact: str) -> SimResponse:
        content = self._kept_files(key, transaction).get(artefact.removeprefix(TEXT_MARK))
        return SimResponse(200, {"Content-Type": "application/xml"}, content) if content is not None else (
            self.error(404, "File non trovato"))

    # ── le notifiche ──────────────────────────────────────────────────
    def webhooks(self, document: SimulatedDocument) -> list[Webhook]:
        """Una per transazione, quando arriva alla fine: porta la transazione intera."""
        ended = next((one for one in self.network.events(document) if _progress(one)["state"] == "COMPLETED"), None)
        return [self.webhook(document, event, self._sent(document, event))
                for event in self.network.notified(document, every_step=True) if event == ended]

    def arrival_webhooks(self) -> list[Webhook]:
        return [self.hook(one.key, "IN", one.at, self._arrived(one)) for one in (
            self.arrivals.all() if self.arrivals else [])]


def _wrong_question(asked: dict[str, str]) -> str:
    limit = asked.get("limit", str(_PAGE_USUAL))
    if not limit.isdigit() or not 1 <= int(limit) <= _PAGE_MAX:
        return f"limit: da 1 a {_PAGE_MAX}"
    if "createdAfter" in asked and not _WHEN.fullmatch(asked["createdAfter"]):
        return "createdAfter: serve YYYY-MM-DDThh:mm:ssZ"
    return "" if asked.get("direction", "INBOUND") in _SOURCE else "direction: INBOUND o OUTBOUND"


def _mark(question: dict[str, str]) -> str:
    return base64.urlsafe_b64encode(json.dumps(question).encode()).decode("ascii").rstrip("=")


def _turned(mark: str) -> dict[str, str]:
    """La domanda dentro il segno di una pagina."""
    try:
        return dict(json.loads(base64.urlsafe_b64decode(mark + "=" * (-len(mark) % 4))))
    except (binascii.Error, ValueError, TypeError):
        return {"limit": "0"}  # un segno inventato è una domanda non valida
