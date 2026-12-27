"""Fattura Elettronica API: le fatture ricevute, col file in ogni voce.

Le forme sono quelle di https://www.fattura-elettronica-api.it/docs/fattura-elettronica-api.yaml
e di https://www.fattura-elettronica-api.it/documentazione/, lette il 2026-12-26: l'elenco nudo
con ``Link`` alla pagina seguente, la voce con l'originale e la copia senza firma, il filtro per
partita IVA, la notifica ``fattura-ricezione`` del formato v2.

Sono nostri, perché la documentazione non li dice: le date sull'orologio italiano, l'elenco
dalla più vecchia, ``origine`` sempre «S», quale notifica di SdI si scarica (l'ultima). Il
filtro prende la partita IVA com'è scritta nelle aziende dell'account, senza prefisso.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any
from urllib.parse import quote, urlencode

from ..._clock import european_clock, european_time
from ...mock.sdi import unwrap_p7m
from ..arrivals import SimulatedArrival
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument
from ._intermediary import IntermediaryInbox, IntermediaryService, buyer_of, encoded, moment_in, whole
from .base import Webhook

__all__ = ["FatturaElettronicaApiService"]

_WRITTEN = "%Y-%m-%d %H:%M:%S"
_PAGE_USUAL, _PAGE_MAX = 100, 1000


class _Inbox(IntermediaryInbox):
    """``GET /fatture``, ``GET /fatture/{id}`` e le notifiche."""

    def _listing(self, request: SimRequest) -> SimResponse:
        size = whole(request, "per_page", _PAGE_USUAL, most=_PAGE_MAX)
        page = whole(request, "page", 1)
        start = moment_in(request, "date_from", _WRITTEN, "%Y-%m-%d")
        found = [arrival for arrival in self._arrived()
                 if (start is None or arrival.at >= european_time(start, 1)) and _belongs(arrival, request)]
        shown = json_response([self._update(arrival) for arrival in found[(page - 1) * size:page * size]])
        if page * size >= len(found):
            return shown
        here = request.host or request.header("Host")
        following = urlencode({**request.query, "page": str(page + 1)}, quote_via=quote)
        return shown.with_headers(Link=f'<https://{here}{request.path}?{following}> rel="next"')

    def _update(self, arrival: SimulatedArrival) -> dict[str, Any]:
        """Una voce dell'elenco, col file."""
        return {
            "ricezione": 1, "id": arrival.key, "partita_iva": buyer_of(arrival)[0],
            "sdi_fattura_base64": encoded(arrival.content),
            "sdi_fattura_xml": unwrap_p7m(arrival.content).decode("utf-8", "replace"),
            "sdi_identificativo": int(arrival.sdi_id) if arrival.sdi_id else None,
            "sdi_data_aggiornamento": _clock(arrival.at), "sdi_messaggio": None,
            "sdi_nome_file": arrival.filename, "origine": "S", "dati_documento": {}}

    def _file(self, request: SimRequest) -> SimResponse:
        return json_response(self._update(self._arrival(request.segments[-1])))

    def webhooks(self) -> list[Webhook]:
        """``fattura-ricezione``, con la fattura intera."""
        told = []
        for arrival in self._arrived():
            facts = arrival.facts()
            payload = {"event": "fattura-ricezione", "fattura": {
                **self._update(arrival), "numero_documento": facts.get("number"),
                "data_documento": facts.get("date")}}
            told.append(self._service.hook(arrival.key, "IN", arrival.at, payload))
        return told


class FatturaElettronicaApiService(IntermediaryService):
    """Le fatture inviate, come ogni hub, e quelle ricevute."""

    inbox_class = _Inbox

    def _told(self, document: SimulatedDocument) -> SimResponse:
        """Lo stato di una fattura inviata: ``ricezione`` è 0."""
        told = super()._told(document)
        return json_response({"ricezione": 0, **told.json()}, told.status)


def _clock(at: datetime) -> str:
    return european_clock(at, 1).strftime(_WRITTEN)


def _belongs(arrival: SimulatedArrival, request: SimRequest) -> bool:
    """La fattura è dell'azienda chiesta, se ne è stata chiesta una."""
    wanted = request.query.get("partita_iva")
    return wanted is None or buyer_of(arrival)[0] == wanted
