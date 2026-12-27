"""Pennylane: le fatture d'acquisto, fra cui quelle arrivate con la riforma francese.

Le forme sono quelle di https://pennylane.readme.io (createcustomerinvoiceeinvoiceimport,
getsupplierinvoices, getsupplierinvoice, putsupplierinvoiceeinvoicestatus), lette il
2026-12-26: l'elenco dalla più recente, una pagina alla volta; ``e_invoicing`` vuoto per una
fattura caricata a mano; l'originale a un indirizzo che vale trenta minuti e che rimanda a un
altro; i cambi di stato ammessi.

Sono nostri, perché la documentazione non li dice: la fattura caricata a mano in cima
all'elenco, il servizio che consegna i file e i suoi rifiuti (400 a chi gli manda il token, 403 a
un indirizzo scaduto). Un motivo che non è fra quelli pubblicati qui passa.
"""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar
from urllib.parse import quote

from ...transport._address import SIMULATOR_DOMAIN
from ..arrivals import SimulatedArrival
from ..model import SimRequest, SimResponse, json_response, text_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import Plan
from ._links import SignedLinks, origin_of
from .base import Settings
from .hub import HubService

__all__ = ["PennylaneService"]

_LIST = re.compile(r"/supplier_invoices/?$")
_ONE = re.compile(r"/supplier_invoices/(?P<id>[^/]+)(?P<status>/e_invoice_status)?/?$")
_LINK = re.compile(r"/rails/active_storage/(?P<place>blobs/redirect|disk)/(?P<mark>[^/]+)/[^/]+$")
_LINK_LIFE = timedelta(minutes=30)
_PAGE_USUAL, _PAGE_MAX = 20, 100
#: Lo stato chiesto → quelli da cui ci si arriva. ``None`` è quello di una fattura appena
#: arrivata, «implicitly approved». Da ``refused`` non si torna: la fattura è archiviata.
_TRANSITIONS: dict[str, tuple[str | None, ...]] = {
    "disputed": (None, "approved", "waiting_for_validation", "collected"),
    "refused": (None, "approved", "waiting_for_validation", "collected", "disputed"),
    "approved": ("disputed",),
}
_BY_HAND = "SIM-HAND"


def _instant(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class PennylaneService(HubService):
    """Le fatture inviate, come ogni hub, e quelle d'acquisto nella forma di Pennylane."""

    operations = (*HubService.operations, "download")  # type: ignore[assignment]
    #: Il file si apre col suo indirizzo, senza il token.
    open_operations: ClassVar[tuple[str, ...]] = (*HubService.open_operations, "download")
    public_operations: ClassVar[tuple[str, ...]] = ("download",)

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._links = SignedLinks(network, _LINK_LIFE)

    def route(self, request: SimRequest) -> str | None:
        if _LINK.search(request.path):
            return "download" if request.method == "GET" else None
        found = _ONE.search(request.path)
        if found is not None:
            return {("GET", None): "file", ("PUT", "/e_invoice_status"): "respond"}.get(
                (request.method, found["status"]))
        if _LIST.search(request.path):
            return "inbox" if request.method == "GET" else None
        return super().route(request)

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        return text_response(message, status) if operation == "download" else json_response(
            {"error": message, "status": status}, status)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation == "inbox":
            return self._listed(request)
        if operation == "download":
            return self._download(request)
        if operation not in ("file", "respond"):
            return super().answer(request, operation, plan)
        found = _ONE.search(request.path)
        arrival = self.arrivals.find(found["id"]) if found and self.arrivals else None
        if arrival is None:
            return self.error(404, "Not Found")
        return json_response(self._purchase(arrival, request)) if operation == "file" else self._move(arrival, request)

    def _taken(self, request: SimRequest, document: SimulatedDocument) -> SimResponse:
        """``id``, ``url`` e ``warnings`` ci sono sempre; ``warnings`` è vuoto «when there is no issue»."""
        answer = super()._taken(request, document)
        where = f"{origin_of(request)}/api/external/v2/customer_invoices/{document.key}"
        return json_response({**answer.json(), "url": where, "warnings": []}, answer.status)

    # ── l'elenco ──────────────────────────────────────────────────────
    def _listed(self, request: SimRequest) -> SimResponse:
        size, first = request.query.get("limit", str(_PAGE_USUAL)), request.query.get("cursor", "0")
        if not size.isdigit() or not 1 <= int(size) <= _PAGE_MAX:
            return self.error(400, f"limit: da 1 a {_PAGE_MAX}")
        if not first.isdigit():
            return self.error(400, "cursor non valido")
        arrived = [self._purchase(one, request) for one in (self.arrivals.all() if self.arrivals else [])]
        items = [self._by_hand(), *reversed(arrived)]
        after = int(first) + int(size)
        more = after < len(items)
        return json_response({"has_more": more, "next_cursor": str(after) if more else None,
                              "items": items[int(first):after]})

    def _by_hand(self) -> dict[str, Any]:
        """Una fattura che non è passata dalla riforma: chi legge la deve saltare."""
        at = _instant(self.network.now())
        return {"id": _BY_HAND, "label": "Fattura caricata a mano", "invoice_number": "A-MANO", "date": None,
                "filename": "scansione.pdf", "public_file_url": None, "source_file_url": None, "supplier": None,
                "e_invoicing": None, "archived_at": None, "created_at": at, "updated_at": at}

    def _purchase(self, arrival: SimulatedArrival, request: SimRequest) -> dict[str, Any]:
        facts, last = arrival.facts(), arrival.responses[-1] if arrival.responses else {}
        archived = last.get("word") == "refused"
        return {"id": arrival.key, "label": facts.get("sender"), "invoice_number": facts.get("number") or "",
                "date": facts.get("date"), "filename": f"{arrival.key}.pdf",
                # La copia leggibile non è l'originale: qui un PDF vuoto.
                "public_file_url": self._link(arrival, request, "disk", f"{arrival.key}.pdf"),
                "source_file_url": self._link(arrival, request, "blobs/redirect", arrival.filename),
                "supplier": {"id": 456, "url": f"https://{request.host}/api/external/v2/suppliers/456"},
                "e_invoicing": {"status": last.get("word"), "reason": last.get("reason"),
                                "flow": {"id": arrival.key}, "source_file_url": None,
                                "electronic_billing_address": None},
                "archived_at": _instant(self.network.now()) if archived else None,
                "created_at": _instant(arrival.at), "updated_at": _instant(arrival.at)}

    # ── il file ───────────────────────────────────────────────────────
    def _link(self, arrival: SimulatedArrival, request: SimRequest, place: str, name: str) -> str:
        mark = self._links.mark(arrival.key)
        return f"{origin_of(request)}/rails/active_storage/{place}/{mark}/{quote(name, safe='')}"

    def _download(self, request: SimRequest) -> SimResponse:
        """L'originale, dopo un rimando a dove i file stanno davvero."""
        found = _LINK.search(request.path)
        key = self._links.read(found["mark"] if found else "")
        if request.header("Authorization"):
            return text_response("Simulatore: qui il token non si manda.", 400)
        if not key:
            return text_response("L'indirizzo è scaduto.", 403)
        arrival = self.arrivals.find(key) if self.arrivals else None
        if found is None or arrival is None:
            return text_response("Il file non c'è.", 404)
        if found["place"] != "disk":
            return SimResponse(302, {"Location": self._stored(request)})
        if request.path.endswith(".pdf") and not arrival.filename.endswith(".pdf"):
            return SimResponse(200, {"Content-Type": "application/pdf"}, b"%PDF-1.4\n%%EOF\n")
        return SimResponse(200, {"Content-Type": "application/xml"}, arrival.content)

    @staticmethod
    def _stored(request: SimRequest) -> str:
        """Lo stesso file, sull'host che li tiene. Dietro una porta li dà il simulatore."""
        path = request.path.replace("/blobs/redirect/", "/disk/")
        return f"https://files.{SIMULATOR_DOMAIN}{path}" if request.host.endswith(SIMULATOR_DOMAIN) else path

    # ── le risposte ───────────────────────────────────────────────────
    def _move(self, arrival: SimulatedArrival, request: SimRequest) -> SimResponse:
        sent = request.json_object()
        wanted, reason = str(sent.get("status") or ""), sent.get("reason")
        if wanted not in _TRANSITIONS or set(sent) - {"status", "reason"}:
            return self.error(400, "status: disputed, refused o approved, col solo reason accanto")
        if bool(reason) == (wanted == "approved"):
            return self.error(400, "reason: va con disputed e refused, e non con approved")
        now = arrival.responses[-1]["word"] if arrival.responses else None
        if now not in _TRANSITIONS[wanted]:
            return self.error(422, f"Da «{now or 'approvata'}» non si passa a «{wanted}»")
        arrival.responses.append({"word": wanted, **({"reason": str(reason)} if reason else {})})
        return json_response(self._purchase(arrival, request))
