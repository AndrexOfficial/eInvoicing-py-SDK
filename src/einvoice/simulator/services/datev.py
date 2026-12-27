"""DATEV: il postino delle fatture elettroniche, con la TRAFFIQX® Invoice API.

Le forme sono quelle di https://developer.datev.de/de/product-detail/traffiqx-invoice/1.0.0/ (``reference`` e,
sotto ``documentation``, ``sandbox-details``, ``interface-requirements`` e ``fehlerhandling``), lette il
2026-12-26: due intestazioni in ogni chiamata, un PDF accanto a una fattura in XML, elenchi senza pagine,
archivi ZIP, un 202 con lo stato a chi scarica troppo presto, gli errori coi codici della tabella. DATEV non
racconta che cosa risponde chi riceve: dopo «sent» lo stato non cambia più.

Sono nostri, perché la documentazione non li dice: il 422 a un file che non è una fattura, il 400 a chi chiede i
metadati prima di «sent», i codici di uno stato «error», e l'archivio di un invio, che qui porta il file com'è
arrivato mentre DATEV lo riscrive nel formato di chi riceve.
"""
from __future__ import annotations

import io
import json
import re
import textwrap
import zipfile
from datetime import UTC, datetime
from email.message import EmailMessage
from http import HTTPStatus
from typing import Any
from urllib.parse import unquote

from ...errors import EInvoiceError
from ...mock.model import MockEvent
from ...models import Invoice
from ...parsing import parse_invoice
from ...transport.base import STATUS_ACCEPTED, STATUS_DELIVERED, STATUS_ERROR, STATUS_REJECTED
from ...transport.inbound import invoices_in
from ..arrivals import SimulatedArrival
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument, SimulatedNetwork, standard_of
from ..scenarios import Plan
from .base import Settings
from .fields import Route
from .hub import HubService, _parts

__all__ = ["DatevService"]

_PLACE = re.compile(r"/traffiqx-clients/(?P<client>[^/]+)/(?:outbox/(?P<kind>zugferd|structured)-data"
                    r"|(?P<box>inbox|outbox)-documents(?:/(?P<id>[^/]+)(?:/(?P<call>metadata|status))?)?)/?$")
_STATES = ("inProcess", "sent", "error", "deleted", "userAction")
_PDF, _XML, _JSON = "application/pdf", "application/xml", "application/json"
#: Chiamata → le parti del modulo, col tipo che la specifica dà a ognuna.
_FORMS = {"zugferd": {"data": _PDF, "delivery_params": _JSON},
          "structured": {"data": _XML, "view_component": _PDF, "delivery_params": _JSON}}
_FILE_MAX, _VIEW_MAX = 100 * 1024 * 1024, 20 * 1024 * 1024
#: Stato HTTP → il codice dell'errore e la pagina che lo spiega, dalla tabella «Fehlerhandling».
_CODES = {400: ("#TIA40000", "1038619"), 401: ("#TIA10000", "1038620"), 403: ("#TIA30000", "1038621"),
          404: ("#TIA40020", "1038622"), 500: ("#TIA10020", "1038625"), 503: ("#TIA10010", "1038626")}
_HELP = "https://apps.datev.de/help-center/documents/"
#: I testi di uno stato «error» si fermano qui.
_TEXT_MAX = 50


class DatevService(HubService):
    """Il postino in entrata e in uscita di un'azienda."""

    operations = (*HubService.operations, "metadata")  # type: ignore[assignment]

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        #: Il file di ogni invio com'è arrivato: di un PDF la rete vede solo la fattura che porta.
        self._files_sent: dict[str, tuple[str, bytes]] = {}
        self._downloaded: set[str] = set()

    def route(self, request: SimRequest) -> str | None:
        found = _PLACE.search(request.path)
        if found is None:
            return None
        if found["kind"]:
            return "send" if request.method == "POST" else None
        if request.method != "GET":
            return None
        sent = found["box"] == "outbox"
        if found["call"] == "status":
            return "status" if sent else None
        if found["call"] or found["id"]:
            return found["call"] or ("evidence" if sent else "file")
        return ("access" if dict(request.query) == {"status": "inProcess"} else "lookup") if sent else "inbox"

    def routes(self) -> list[Route | None]:
        place = "/traffiqx-clients/{company_id}/"
        return [*super().routes(), *(Route(place + rest) for rest in ("{box}/{id}", "{box}/{id}/{call}"))]

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        title, page = _CODES.get(status, (HTTPStatus(status).phrase, ""))
        told = {"type": "about:blank", "title": title, "status": status, "detail": message}
        return SimResponse(status, {"Content-Type": "application/problem+json"}, json.dumps(
            {**told, "instance": _HELP + page} if page else told, ensure_ascii=False).encode("utf-8"))

    def respond(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if self.authorized(request):
            missing = self.access.missing_header(request)
            if missing:
                return self.error(400, missing)
            if not self.accepts("company_id", unquote(self._place(request)["client"])):
                return self.error(403, "Nessun diritto su questo ID TRAFFIQX")
        return super().respond(request, operation, plan)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation == "send":
            return self._load(request, plan)
        if operation == "inbox":
            return self._inbox_list(request)
        place = self._place(request)
        key = unquote(place["id"] or "")
        if place["box"] == "inbox":
            arrival = self.arrivals.find(key) if self.arrivals else None
            if arrival is None:
                return self.error(404, "Documento non trovato")
            return self._opened(arrival) if operation == "file" else json_response(_arrived(arrival))
        document = self.find(key)
        if document is None:
            return self.error(404, "Documento non trovato")
        return {"status": self._told_state, "metadata": self._told_metadata, "evidence": self._original}[operation](
            document)

    @staticmethod
    def _place(request: SimRequest) -> re.Match[str]:
        found = _PLACE.search(request.path)
        assert found is not None  # senza, l'operazione non c'è
        return found

    def _href(self, request: SimRequest, box: str, key: str) -> str:
        place = self._place(request)
        return f"https://{request.host}{request.path[:place.start()]}/traffiqx-clients/{place['client']}/{box}/{key}"

    # ── un invio ──────────────────────────────────────────────────────
    def _load(self, request: SimRequest, plan: Plan) -> SimResponse:
        if not request.header("Content-Type").lower().startswith("multipart/form-data"):
            return self.error(415, "serve Content-Type: multipart/form-data")
        parts = {name: (part, content) for name, part, content in _parts(request)}
        wrong = _wrong_parts(self._place(request)["kind"], parts)
        if wrong is not None:
            return self.error(*wrong)
        part, content = parts["data"]
        name = part.get_filename() or self.file_name(content)
        xml = invoices_in(content, name)[0][1] if content.startswith(b"%PDF") else content
        document = self.remember(xml, name, plan, standard=standard_of(xml), country="DE")
        self._files_sent[document.key] = name, content
        href = self._href(request, "outbox-documents", document.key)
        return json_response({"document_id": document.key, "href": href}, 201).with_headers(Location=href)

    # ── ciò che è partito ─────────────────────────────────────────────
    def account(self, request: SimRequest) -> SimResponse:
        return self.search(request)

    def search(self, request: SimRequest) -> SimResponse:
        """L'elenco degli invii: lo stato, senza il numero della fattura."""
        asked = request.query
        if asked.get("status", _STATES[0]) not in _STATES or not _is_flag(asked):
            return self.error(400, f"status: {', '.join(_STATES)}; downloaded: true o false")
        told = [(document.key, self._state(document, self._events(document)))
                for document in self.network.documents.values()]
        return json_response([
            {"document_id": key, "status": state["status"], "downloaded": state["downloaded"],
             "href": self._href(request, "outbox-documents", key)} for key, state in told
            if asked.get("status") in (None, state["status"]) and _fits(asked, state["downloaded"])])

    def _events(self, document: SimulatedDocument) -> list[MockEvent]:
        """I passi che DATEV racconta adesso, senza contare una lettura dello stato."""
        events = self.network.events(document)
        return events[:1] if document.pending_reads > 0 else events

    def _state(self, document: SimulatedDocument, events: list[MockEvent]) -> dict[str, Any]:
        """Lo stato di DATEV dopo questi passi."""
        last, told = events[-1], {"downloaded": document.key in self._downloaded}
        if any(event.status in (STATUS_DELIVERED, STATUS_ACCEPTED) for event in events):
            return {"status": "sent", **told}
        if last.status in (STATUS_REJECTED, STATUS_ERROR) or last.key == "FAIL":
            return {"status": "error", "error_code": f"SIM-{last.key}"[:_TEXT_MAX],
                    "error_details": textwrap.shorten(last.message, _TEXT_MAX, placeholder="…"), **told}
        return {"status": "inProcess", **told}

    def _told_state(self, document: SimulatedDocument) -> SimResponse:
        return json_response(self._state(document, self.network.read(document)))

    def _told_metadata(self, document: SimulatedDocument) -> SimResponse:
        events = self._events(document)
        state = self._state(document, events)
        if state["status"] != "sent":
            return self.error(400, "I metadati ci sono solo dopo lo stato «sent»")
        _name, content = self._files_sent.get(document.key, ("", document.content))
        return json_response({**_facts(_invoice(document.content), content), "send_date": _instant(events[-1].at),
                              "delivery_channel": _channel(_invoice(document.content)), "status": state})

    def _original(self, document: SimulatedDocument) -> SimResponse:
        """La fattura com'è partita: un archivio, o lo stato finché non c'è."""
        state = self._state(document, self._events(document))
        if state["status"] != "sent":
            return json_response(state, 202)
        if document.key not in self._files_sent:  # l'ha mandata un altro processo: qui il file non c'è
            return self.error(404, "Documento non trovato")
        self._downloaded.add(document.key)
        return _archive(document.key, *self._files_sent[document.key])

    # ── ciò che arriva ────────────────────────────────────────────────
    def _inbox_list(self, request: SimRequest) -> SimResponse:
        asked = request.query
        try:
            start, end = (_read(asked[name]) if name in asked else None for name in ("from_date", "to_date"))
        except ValueError:
            return self.error(400, "from_date e to_date: un istante UTC, come 2024-01-01T08:30:00Z")
        if not _is_flag(asked):
            return self.error(400, "downloaded: true o false")
        return json_response([
            {"document_id": one.key, "downloaded": one.confirmed,
             "href": self._href(request, "inbox-documents", one.key)}
            for one in (self.arrivals.all() if self.arrivals else [])
            if (start is None or one.at >= start) and (end is None or one.at <= end) and _fits(asked, one.confirmed)])

    @staticmethod
    def _opened(arrival: SimulatedArrival) -> SimResponse:
        """L'archivio di una fattura arrivata. Scaricarlo la segna come presa."""
        arrival.confirmed = True
        return _archive(arrival.key, arrival.filename, arrival.content)


# ── i controlli su un invio ────────────────────────────────────────────


def _wrong_parts(kind: str, parts: dict[str, tuple[EmailMessage, bytes]]) -> tuple[int, str] | None:
    """Ciò che nel modulo non segue la specifica."""
    wanted = _FORMS[kind]
    for name, (part, _content) in parts.items():
        if name not in wanted:
            return 400, f"la parte «{name}» non c'è in questa chiamata"
        if part.get_content_type() != wanted[name]:
            return 400, f"la parte «{name}» è {wanted[name]}"
    missing = next((name for name in wanted if name not in parts and name != "delivery_params"), None)
    if missing:
        return 400, f"manca la parte «{missing}»"
    return _wrong_file(kind, parts["data"][1]) or _wrong_view(parts) or _wrong_params(parts)


def _wrong_file(kind: str, content: bytes) -> tuple[int, str] | None:
    if len(content) > _FILE_MAX:
        return 413, "il file supera i 100 MB"
    if (kind == "zugferd") != content.startswith(b"%PDF"):
        return 422, "il file non è del tipo di questa chiamata"
    try:
        xml = invoices_in(content, "documento.pdf")[0][1]
    except EInvoiceError:
        return 422, "il file non porta una fattura"
    if standard_of(xml) not in ("ubl", "cii"):
        return 422, "il file non è una fattura EN 16931"
    return (422, "il profilo Extended non parte") if b":extended<" in xml else None


def _wrong_view(parts: dict[str, tuple[EmailMessage, bytes]]) -> tuple[int, str] | None:
    if "view_component" not in parts:
        return None
    content = parts["view_component"][1]
    if not content.startswith(b"%PDF") or b"/EmbeddedFile" in content:
        return 422, "la copia leggibile è un PDF/A-3 senza allegati"
    return (413, "la copia leggibile supera i 20 MB") if len(content) > _VIEW_MAX else None


def _wrong_params(parts: dict[str, tuple[EmailMessage, bytes]]) -> tuple[int, str] | None:
    if "delivery_params" not in parts:
        return None
    try:
        asked = json.loads(parts["delivery_params"][1])
    except ValueError:
        asked = None
    if not isinstance(asked, dict) or asked.get("preferred_format", "XRechnung") not in ("XRechnung", "ZUGFeRD"):
        return 400, "preferred_format: XRechnung o ZUGFeRD"
    return None


# ── le risposte ────────────────────────────────────────────────────────


def _is_flag(asked: Any) -> bool:
    return asked.get("downloaded", "true") in ("true", "false")


def _fits(asked: Any, downloaded: bool) -> bool:
    return asked.get("downloaded") in (None, str(downloaded).lower())


def _instant(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def _invoice(content: bytes) -> Invoice | None:
    try:
        return parse_invoice(content)
    except (EInvoiceError, ValueError):
        return None


def _facts(invoice: Invoice | None, content: bytes) -> dict[str, Any]:
    """I metadati comuni ai due postini. Di un file che non si legge non si sa niente."""
    if invoice is None:
        return {"document_format": "PDF" if content.startswith(b"%PDF") else None}
    return {"invoice_date": invoice.date.isoformat(), "invoice_number": invoice.number,
            "gross_total": float(invoice.total_document()), "currency_code": invoice.currency,
            "seller_name": invoice.seller.name, "buyer_name": invoice.buyer.name,
            "invoice_type": "381" if invoice.document_type.is_credit_note else "380",
            "document_format": "ZUGFeRD" if content.startswith(b"%PDF") else "XRechnung"}


def _channel(invoice: Invoice | None) -> dict[str, str]:
    """La strada che DATEV sceglie: prima BT-10, poi BT-49."""
    if invoice is None:  # l'ha mandata un altro processo: di chi la riceve qui non si sa niente
        return {"name": "peppol", "address": ""}
    reference, address = str(invoice.buyer_reference or ""), str(invoice.buyer.endpoint_id or "")
    if reference.startswith("TX:"):
        return {"name": "traffiqx", "address": reference.removeprefix("TX:")}
    return {"name": "email" if "@" in address else "peppol", "address": address or reference}


def _arrived(arrival: SimulatedArrival) -> dict[str, Any]:
    """I metadati di una fattura arrivata."""
    return {**_facts(arrival.invoice, arrival.content), "date_of_receipt": _instant(arrival.at),
            "en_16931_compliant": arrival.invoice is not None, "downloaded": arrival.confirmed}


def _archive(key: str, name: str, content: bytes) -> SimResponse:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), content)
    return SimResponse(200, {"Content-Type": "application/zip",
                             "Content-Disposition": f'attachment; filename="{key}.zip"'}, packed.getvalue())
