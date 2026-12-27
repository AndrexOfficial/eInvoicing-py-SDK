"""Openapi (sdi.openapi.it): le fatture ricevute, i file, le notifiche di SdI.

Le forme sono quelle di https://console.openapi.com/oas/en/sdi.openapi.json (1.2.3), letta il
2026-12-26: l'elenco a pagine di 30 al massimo con ``hasMore``, il formato del file scelto con
``Accept``, le notifiche in JSON o nell'originale, l'evento ``supplier-invoice``, i numeri degli
errori (520, 231, 230, 300).

Sono nostri, perché la specifica non li dice: quale originale torna quando le notifiche sono
più d'una (l'ultima), la risposta in XML di una fattura che non ne ha ancora (404), ``marking``
di una fattura ricevuta («received», com'è nell'indice dell'archivio ZIP). La fattura intera in
JSON, che la notifica vera porta, qui ha solo chi l'ha emessa, chi la riceve e i dati generali.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from ...mock.sdi import unwrap_p7m
from ...signer import is_p7m
from ..arrivals import SimulatedArrival
from ..model import SimRequest, SimResponse, json_response
from ._intermediary import IntermediaryInbox, IntermediaryService, buyer_of, moment_in, seller_of, whole
from .base import Webhook
from .hub_inbox import _download, _Wrong

__all__ = ["OpenapiService"]

_PAGE_USUAL, _PAGE_MAX = 10, 30
_WRITTEN = ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d")
_RAW, _XML = "application/octet-stream", "application/xml"
#: Il numero di un errore, per operazione e stato HTTP.
_ERRORS = {("inbox", 400): 520, ("file", 404): 231, ("evidence", 404): 230, ("file", 454): 300}


def _instant(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="seconds")


class _Inbox(IntermediaryInbox):
    """``/invoices``, ``/invoices_download`` e ``/invoices_notifications``."""

    def _listing(self, request: SimRequest) -> SimResponse:
        size = whole(request, "itemsPerPage", _PAGE_USUAL, most=_PAGE_MAX)
        page = whole(request, "page", 1)
        start = moment_in(request, "createdAt[after]", *_WRITTEN)
        since = start and (start if start.tzinfo else start.replace(tzinfo=UTC))
        wanted = {one.strip() for one in request.query.get("recipient", "").split(",") if one.strip()}
        found = [arrival for arrival in self._arrived() if (since is None or arrival.at >= since)
                 and (not wanted or wanted & set(buyer_of(arrival)))]
        return json_response({
            "data": [self._invoice(arrival) for arrival in found[(page - 1) * size:page * size]], "page": page,
            "itemsPerPage": size, "hasMore": page * size < len(found), "success": True, "message": "", "error": None})

    def _invoice(self, arrival: SimulatedArrival) -> dict[str, Any]:
        """Una voce dell'elenco (``Invoice-read``)."""
        signed = is_p7m(arrival.content)
        return {"uuid": arrival.key, "created_at": _instant(arrival.at), "type": 1, "payload": "",
                "sender": _company(seller_of(arrival)), "recipient": _company(buyer_of(arrival)), "notifications": [],
                "sdi_file_name": arrival.filename, "sdi_file_id": arrival.sdi_id, "signed": signed,
                "legally_stored": False, "downloaded": arrival.confirmed, "marking": "received", "to_pa": False}

    def _file(self, request: SimRequest) -> SimResponse:
        """Il file com'è arrivato, o l'XML che c'è dentro."""
        key, accept = request.segments[-1], request.header("Accept")
        if accept not in (_RAW, _XML):
            raise _Wrong(454, "Unsupported media type: qui application/octet-stream o application/xml")
        document = self._service.find(key)
        if document is not None:
            return _download(document.content, document.submission.filename)
        arrival = self._arrival(key)
        arrival.confirmed = True
        content = arrival.content if accept == _RAW else unwrap_p7m(arrival.content)
        return _download(content, arrival.filename)

    def _proofs(self, request: SimRequest) -> SimResponse:
        document = self._service.find(request.segments[-1])
        if document is None:
            raise _Wrong(404, "An error occurred: Invalid identifier value or configuration.")
        found = [event for event in self._network.events(document) if event.artifact is not None]
        if request.header("Accept") == _XML:
            if not found or found[-1].artifact is None:
                raise _Wrong(404, "Non c'è ancora una notifica")
            return _download(found[-1].artifact.content, found[-1].artifact.name)
        tell = self._service.dialect.notification
        assert tell is not None  # la forma di Openapi la dichiara
        return json_response({"data": [tell(document, event)["data"]["notification"] for event in found],
                              "success": True, "message": "", "error": None})

    def webhooks(self) -> list[Webhook]:
        """L'evento ``supplier-invoice``."""
        told = []
        for arrival in self._arrived():
            payload = {"event": "supplier-invoice", "data": {"invoice": {
                "uuid": arrival.key, "created_at": _instant(arrival.at), "filename": arrival.filename,
                "file_id": arrival.sdi_id, "payload": _reread(arrival)}}}
            told.append(self._service.hook(arrival.key, "IN", arrival.at, payload))
        return told


class OpenapiService(IntermediaryService):
    """Le fatture inviate, come ogni hub, e quelle ricevute."""

    inbox_class = _Inbox

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        code = _ERRORS.get((operation, status))
        if code is None:
            return super().error(status, message, operation=operation)
        return json_response({"success": False, "message": message, "error": code, "data": None}, status)


def _company(ids: tuple[str, str]) -> dict[str, Any]:
    vat, tax_code = ids
    return {"business_vat_number_country": "IT" if vat else None, "business_vat_number_code": vat or None,
            "business_fiscal_code": tax_code or None}


def _party(ids: tuple[str, str], name: str) -> dict[str, Any]:
    vat, tax_code = ids
    return {"dati_anagrafici": {"id_fiscale_iva": {"id_paese": "IT", "id_codice": vat} if vat else None,
                                "codice_fiscale": tax_code or None, "anagrafica": {"denominazione": name}}}


def _reread(arrival: SimulatedArrival) -> dict[str, Any]:
    """La fattura riletta in JSON, per la parte che serve a riconoscerla."""
    invoice = arrival.invoice
    if invoice is None:
        return {}
    return {
        "fattura_elettronica_header": {
            "cedente_prestatore": _party(seller_of(arrival), invoice.seller.display_name()),
            "cessionario_committente": _party(buyer_of(arrival), invoice.buyer.display_name())},
        "fattura_elettronica_body": [{"dati_generali": {"dati_generali_documento": {
            "divisa": invoice.currency, "data": invoice.date.isoformat(), "numero": invoice.number}}}]}
