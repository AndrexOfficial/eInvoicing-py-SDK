"""Avalara E-Invoicing: gli obblighi, lo stato con gli eventi, e i file di ogni documento.

Le forme sono quelle di https://developer.avalara.com/products/e-invoicing/api/ (1.6), lette il
2026-12-26: ``GET /mandates`` con ``$filter`` e ``$skip``, ``GET /documents/{id}/status`` con ``$include``,
``GET /documents/{id}/$download`` col tipo in ``Accept``, gli errori di un invio e quelli di uno scarico (404 e
406).

Sono nostri, perché la documentazione non li dice: quali file ha ogni paese (qui la UBL, un XML e un PDF
vuoto), la parola di un cliente che rifiuta e i formati in uscita di un obbligo francese. L'XML del paese è la
UBL di partenza: qui nessuno converte. Gli obblighi sono quello della configurazione e qualcuno di quelli che la
documentazione nomina.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from ...mock.model import MockEvent
from ...transport.base import STATUS_ACCEPTED
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument, SimulatedNetwork, is_customer_refusal
from ..scenarios import Plan
from .base import Settings, Webhook
from .fields import Route, put
from .hub import HubService

__all__ = ["AvalaraService"]

_UBL, _XML, _PDF = "application/vnd.oasis.ubl+xml", "application/xml", "application/pdf"
_BLANK_PDF = b"%PDF-1.4\n%%EOF\n"
_NOT_FOUND = "A transaction for the specified ID was not found."
_NOT_READY = "The requested media type has not been generated yet or is unavailable."
#: L'evento dell'unico avviso pubblicato.
_EVENT = "statusChange"
_MANDATES = ("AU-B2G-PEPPOL", "FR-B2B-PEPPOL", "GB-B2B-PEPPOL", "IT-B2B-SDI")
_FILTER = re.compile(r"(\w+) (eq|contains) '?([^']*)'?")


def _answered(event: MockEvent) -> str | None:
    """La risposta di chi compra (``businessStatus``)."""
    if is_customer_refusal(event):
        return "Rejected"
    return "Approved" if event.status == STATUS_ACCEPTED else None


def _mandate(name: str, country: str) -> dict[str, Any]:
    """Un obbligo coi campi della specifica. Solo dove il formato in uscita va scelto ce n'è un elenco."""
    formats = [{"format": kind, "versions": ["2.1"]} for kind in ("ubl-invoice", "ubl-creditnote")]
    return {"mandateId": name, "countryMandate": name, "countryCode": country, "description": "",
            "supportedByELRAPI": True, "mandateFormat": "xml", "eInvoicingFlow": "Network",
            "getInvoiceAvailableMediaType": [_PDF, _XML], "supportsInboundDigitalDocument": "TRUE",
            "inputDataFormats": formats, "outputDataFormats": formats if country == "FR" else [],
            "workflowIds": [{"name": "partner-einvoicing", "description": ""}],
            "supportedDocumentStatuses": [{"status": "Approved", "description": "Approved by buyer(C4)"}]}


def _kept(listed: list[dict[str, Any]], rule: str | None) -> list[dict[str, Any]] | None:
    """Gli obblighi che passano un ``$filter``; ``None`` se la regola non si legge."""
    if rule is None:
        return listed
    wanted = _FILTER.fullmatch(rule)
    if wanted is None or wanted[1] not in listed[0]:
        return None
    field, operator, value = wanted.groups()
    return [one for one in listed if (one[field] == value if operator == "eq" else value in str(one[field]))]


class AvalaraService(HubService):
    """Le chiamate del preset, con gli obblighi, lo stato e i file nella forma di Avalara."""

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        # ``$include`` è facoltativo: senza, la risposta non porta quei campi.
        self._status_route = Route(self._status_path.partition("?")[0])

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        told = super().error(status, message, operation=operation)  # ricorda che un token è stato rifiutato
        return told if operation in self.open_operations else json_response(
            {"error": str(status), "message": message}, status)

    def _refused(self, message: str, status: int = 400) -> SimResponse:
        return json_response({"StatusCode": str(status), "Message": message}, status)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation in ("file", "evidence"):
            return self._download(request)
        if operation != "status":
            return super().answer(request, operation, plan)
        key = (self._status_route.match(request) or {}).get("id", "")
        files = self._stored(key)
        if files is None:
            return self.error(404, _NOT_FOUND)
        told, asked = self._progress(key), request.query.get("$include", "").split(",")
        if "availableMediaTypes" in asked:
            told["availableMediaTypes"] = [
                {"context": context, "mediaType": kind} for kind, (context, _content) in files.items()]
        if "errorAnalysis" in asked and told["status"] == "Error":
            last = told["events"][-1]
            told["errorAnalysis"] = {"summary": last["message"], "categories": [], "confidence": "low",
                                     "recommendedActions": "", "analyzedAt": last["eventDateTime"]}
        return json_response(told)

    def account(self, request: SimRequest) -> SimResponse:
        """``GET /mandates``."""
        extra = self.settings.extra
        countries = {name: name[:2] for name in _MANDATES}
        if extra.get("country_mandate"):
            countries[str(extra["country_mandate"])] = str(extra.get("country_code") or "").upper()
        listed = _kept([_mandate(name, country) for name, country in countries.items()], request.query.get("$filter"))
        if listed is None:
            return self._refused("Invalid $filter.")
        skipped = request.query.get("$skip", "")
        page = listed[int(skipped) if skipped.isdecimal() else 0:]
        return json_response({"@recordsetCount": len(listed), "@nextLink": "", "value": page})

    # ── lo stato ──────────────────────────────────────────────────────
    def _progress(self, key: str) -> dict[str, Any]:
        """Lo stato e gli eventi. Un documento ricevuto è già «Complete»."""
        document = self.find(key)
        if document is None:
            return {"id": key, "status": "Complete", "reports": [], "events": []}
        steps = self.network.read(document)
        answer = _answered(steps[-1])
        return {"id": key, "status": self._word(document, steps[-1]),
                **({"businessStatus": answer} if answer else {}), "reports": [],
                "events": [{"eventDateTime": step.at.isoformat(), "message": step.message, "responseKey": None,
                            "responseValue": None, "category": "DocumentProcessing"} for step in steps]}

    def _word(self, document: SimulatedDocument, step: MockEvent) -> str | None:
        """La risposta di chi compra non cambia ``status``: ha un campo suo."""
        return "Complete" if _answered(step) else self.dialect.word(document, step)

    def hook(self, key: str, kind: str, at: datetime, payload: dict[str, Any],
             headers: Mapping[str, str] | None = None) -> Webhook:
        return super().hook(key, kind, at, put(payload, "items.0.eventName", _EVENT), headers)

    def _notification(self, document: SimulatedDocument, event: MockEvent) -> dict[str, Any] | None:
        told, answer = super()._notification(document, event), _answered(event)
        if told is not None and answer:
            put(told, "items.0.message.status", self._word(document, event))
            put(told, "items.0.message.businessStatus", answer)
        return told

    # ── i file ────────────────────────────────────────────────────────
    def _stored(self, key: str) -> dict[str, tuple[str, bytes]] | None:
        """Tipo → direzione e contenuto; ``None`` se il documento non c'è."""
        arrival = self.arrivals.find(key) if self.arrivals else None
        if arrival is not None:
            return {_UBL: ("OUTPUT", arrival.content), _XML: ("OUTPUT", arrival.content),
                    _PDF: ("OUTPUT", _BLANK_PDF)}
        document = self.find(key)
        if document is None:
            return None
        files = {_UBL: ("INPUT", document.content)} if document.content else {}
        if document.pending_reads > 0 or self._word(document, self.network.events(document)[-1]) != "Complete":
            return files
        converted = {_XML: ("OUTPUT", document.content)} if document.content else {}
        return {**files, **converted, _PDF: ("OUTPUT", _BLANK_PDF)}

    def _download(self, request: SimRequest) -> SimResponse:
        """Il file del tipo chiesto in ``Accept``."""
        route = self.inbox.file_route
        files = self._stored((route.match(request) or {}).get("id", "") if route else "")
        if files is None:
            return self.error(404, _NOT_FOUND)
        wanted = request.header("Accept")
        if wanted in files:
            return SimResponse(200, {"Content-Type": wanted}, files[wanted][1])
        if wanted in (_UBL, _XML, _PDF):
            return self.error(404, _NOT_READY)
        return json_response({"error": "406", "message": "Incorrect Accept header.",
                              "supportedAcceptHeaders": [_UBL, _XML, _PDF]}, 406)
