"""Legalinvoice HUB di InfoCert: le fatture ricevute, il loro file, le notifiche di SdI.

Le forme sono quelle di https://devportal.infocert.digital/linv/documentation/sdigate (1.0.4) e
di https://devportal.infocert.digital/linv/summary/3/4/webhook, lette il 2026-12-26: l'elenco con
``pagination`` e le pagine che partono da 0, il dettaglio da un invoiceId o da un requestId, il
contenuto con ``contentType``, le notifiche col loro file, l'esito committente, la notifica
``NEW_PASSIVE_INVOICE``.

Sono nostri, perché la documentazione non li dice: le date sull'orologio italiano, la pagina di
20 voci al massimo, l'elenco dalla più vecchia, una voce per ogni fattura di un lotto
(``posizioneLotto`` da 1). Un invio ha due identificativi, e le notifiche si chiedono con
l'invoiceId: col requestId qui non si trovano. ``pdf`` e ``partial`` non si simulano.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from ..._clock import european_clock, european_time
from ...errors import EInvoiceError
from ...mock.model import MockEvent
from ...mock.sdi import unwrap_p7m
from ...parsing import parse_invoices
from ..arrivals import ARRIVAL_MARK, SimulatedArrival
from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument
from ._intermediary import IntermediaryInbox, IntermediaryService, buyer_of, encoded, moment_in, seller_of, whole
from .base import Webhook
from .fields import put
from .hub_inbox import _Wrong

__all__ = ["InfocertService"]

_ONE = re.compile(r"/documents/invoices/(?P<id>[^/]+)(?P<part>/content|/notices)?/?$")
_NOTICE = re.compile(r"/documents/notices/(?P<id>[^/]+)/content/?$")
_PAGE = 20
#: Dentro l'invoiceId di un invio, e l'identificativo di una notifica col suo posto.
_NUMBER, _NOTE = f"{TEXT_MARK}N-", re.compile(rf"{TEXT_MARK}T(\d+)-(.+)")
_KINDS = {"RC2": "RC", "NE+": "NE", "NE-": "NE"}
_UNKNOWN = "No invoice with the given identification code exists."


def _clock(at: datetime) -> str:
    return european_clock(at, 1).strftime("%Y-%m-%dT%H:%M:%S")


def _numbered(key: str) -> str:
    """L'invoiceId di un invio, dal suo requestId."""
    return f"{_NUMBER}{key.removeprefix(TEXT_MARK)}"


class _Inbox(IntermediaryInbox):
    """``/documents/invoices/passive`` e ciò che si chiede di una fattura."""

    def _listing(self, request: SimRequest) -> SimResponse:
        size = min(whole(request, "oggetti_per_pagina", _PAGE), _PAGE)
        page = whole(request, "indice_pagina", 0, least=0)
        start = moment_in(request, "data_inizio_ricezione", "%Y-%m-%d")
        found = [entry for arrival in self._arrived() if start is None or arrival.at >= european_time(start, 1)
                 for entry in self._invoices(arrival)]
        return json_response({"data": found[page * size:(page + 1) * size], "pagination": {
            "index": page, "pagesCount": max(1, -(-len(found) // size)), "itemsCount": len(found),
            "itemsPerPage": size}})

    def _invoices(self, arrival: SimulatedArrival) -> list[dict[str, Any]]:
        """Le voci di un file: una per fattura."""
        try:
            invoices = parse_invoices(unwrap_p7m(arrival.content))
        except (EInvoiceError, ValueError):  # un file che non si legge ha lo stesso la sua voce
            return [self._invoice(arrival, arrival.key, 0, None, None)]
        many = len(invoices) > 1
        return [self._invoice(arrival, f"{arrival.key}.{place}" if place > 1 else arrival.key, place if many else 0,
                              one.number, one.date.isoformat()) for place, one in enumerate(invoices, 1)]

    @staticmethod
    def _invoice(arrival: SimulatedArrival, key: str, place: int, number: str | None,
                 day: str | None) -> dict[str, Any]:
        (seller, seller_code), (buyer, buyer_code) = seller_of(arrival), buyer_of(arrival)
        return {
            "datiFattura": {
                "partitaIvaEmittente": seller or None, "codiceFiscaleEmittente": seller_code or None,
                "partitaIvaDestinatario": buyer or None, "codiceFiscaleDestinatario": buyer_code or None,
                "dataFattura": day, "numeroDocumento": number},
            "datiProcesso": {
                "invoiceId": key, "stato": "RICEVUTO", "attivaPassiva": "PASSIVA", "posizioneLotto": place,
                "identificativoSdi": arrival.sdi_id or None, "nomeFile": arrival.filename, "conservato": False,
                "dataRicezione": _clock(arrival.at)},
            "datiAggiuntivi": {}}

    def _arrival(self, key: str) -> SimulatedArrival:
        """Il file di una voce: quelle di un lotto portano il posto in coda."""
        return super()._arrival(key.partition(".")[0])

    # ── una fattura ricevuta ──────────────────────────────────────────
    def _file(self, request: SimRequest) -> SimResponse:
        """Il dettaglio, o il contenuto: ``original`` è il file com'è arrivato."""
        asked = _ONE.search(request.path)
        assert asked is not None  # ci si arriva solo da quel percorso
        arrival = self._arrival(asked["id"])
        if not asked["part"]:
            found = [entry for entry in self._invoices(arrival) if entry["datiProcesso"]["invoiceId"] == asked["id"]]
            if not found:
                raise _Wrong(404, _UNKNOWN)
            return json_response(found[0])
        form = request.query.get("contentType", "xml")
        if form not in ("xml", "original"):
            raise _Wrong(400, f"contentType «{form}»: qui solo xml e original")
        content = arrival.content if form == "original" else unwrap_p7m(arrival.content)
        name = arrival.filename if form == "original" else arrival.filename.removesuffix(".p7m")
        return json_response({"attachment": encoded(content), "nome": name})

    # ── le notifiche di una fattura inviata ───────────────────────────
    def _proofs(self, request: SimRequest) -> SimResponse:
        note = _NOTICE.search(request.path)
        if note is not None:
            return self._note(request.segments[-2])
        key = request.segments[-2]
        document = self._service.find(TEXT_MARK + key.removeprefix(_NUMBER)) if key.startswith(_NUMBER) else None
        if document is None:
            raise _Wrong(404, _UNKNOWN)
        return json_response([self._told(document, place, event) for place, event in enumerate(self._events(document))])

    def _events(self, document: SimulatedDocument) -> list[MockEvent]:
        return [event for event in self._network.events(document) if event.artifact is not None]

    @staticmethod
    def _told(document: SimulatedDocument, place: int, event: MockEvent) -> dict[str, Any]:
        """Una notifica (``notice``), senza il suo file."""
        kind = _KINDS.get(event.key, event.key)
        told = {"noticeId": f"{TEXT_MARK}T{place}-{document.key.removeprefix(TEXT_MARK)}",
                "nomeFile": event.artifact.name if event.artifact else "", "tipologia": {"codice": kind},
                "identificativoSdi": document.network_id, "nomeFileFattura": document.submission.filename,
                "dataOraRicezione": _clock(document.submission.submitted_at), "descrizione": event.message}
        return {**told, "dataOraConsegna": _clock(event.at)} if kind == "RC" else told

    def _note(self, key: str) -> SimResponse:
        found = _NOTE.fullmatch(key)
        document = self._service.find(TEXT_MARK + found[2]) if found else None
        events = self._events(document) if document else []
        if found is None or int(found[1]) >= len(events):
            raise _Wrong(403, "La notifica non c'è")
        artifact = events[int(found[1])].artifact
        assert artifact is not None  # filtrato in _events
        return json_response({"attachment": encoded(artifact.content), "nome": artifact.name})

    def webhooks(self) -> list[Webhook]:
        """``NEW_PASSIVE_INVOICE``: di ogni fattura, anche dello stesso lotto."""
        told = []
        for arrival in self._arrived():
            for entry in self._invoices(arrival):
                key = entry["datiProcesso"]["invoiceId"]
                payload = {"path": f"/documents/invoices/{key}", "resourceId": key, "stato": "RICEVUTO",
                           "type": "INVOICE", "action": "NEW_PASSIVE_INVOICE", "customAttributes": {}}
                told.append(self._service.hook(key, "IN", arrival.at, payload))
        return told


class InfocertService(IntermediaryService):
    """Le fatture inviate, come ogni hub, e quelle ricevute."""

    inbox_class = _Inbox

    def route(self, request: SimRequest) -> str | None:
        if request.method == "GET" and isinstance(self.inbox, _Inbox):
            if _NOTICE.search(request.path):
                return "evidence"
            asked = _ONE.search(request.path)
            if asked and asked["id"].startswith(ARRIVAL_MARK) and asked["part"] != "/notices":
                return "file"
        return super().route(request)

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        if operation not in ("inbox", "file", "evidence", "respond"):
            return super().error(status, message, operation=operation)
        return json_response({"code": str(status), "message": message}, status)

    def _status_fields(self, document: SimulatedDocument, event: MockEvent) -> dict[str, Any]:
        """Lo stato di un invio, coi suoi due identificativi."""
        fields = super()._status_fields(document, event)
        for name, value in (("invoiceId", _numbered(document.key)), ("requestId", document.key),
                            ("attivaPassiva", "ATTIVA"), ("nomeFile", document.submission.filename)):
            put(fields, f"datiProcesso.{name}", value)
        return fields
