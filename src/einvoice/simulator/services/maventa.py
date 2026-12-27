"""Maventa: le schede delle fatture, i file che le accompagnano, le risposte.

Le forme sono quelle di https://documentation.maventa.com/ (integration-guide/invoice-receiving,
…/peppol/invoice-response, …/peppol/document-exchange, services-and-reach/france, …/germany e
…/poland), lette il 2026-12-26.

Sono nostri: le parole di ``source_format`` e il tipo di un allegato, che Maventa non pubblica; la
conversione in Peppol BIS Billing 3.0, fatta dal pacchetto (le altre non ci sono); l'originale di
KSeF, che qui è il file com'è partito. Il file consegnato qui c'è per chiunque abbia inviato: Maventa
lo conserva solo per le aziende registrate in Germania. Riceve risposte su Peppol chi ha mandato una
delle fatture arrivate. Manca ``href``: un file si chiede col suo identificativo.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ...errors import EInvoiceError
from ...formats import get_renderer
from ...mock.model import MockEvent
from ...mock.sdi import unwrap_p7m
from ...parsing import parse_invoice
from ...transport.base import STATUS_ACCEPTED, STATUS_DELIVERED, STATUS_PENDING, STATUS_SUBMITTED
from ..arrivals import ARRIVAL_MARK, SimulatedArrival
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument, SimulatedNetwork, standard_of
from ..scenarios import Plan
from ._invoice_response import read_response
from .base import Settings, Webhook, keep
from .elements import fields_document
from .hub import HubService
from .hub_inbox import HubInbox, _download

if TYPE_CHECKING:
    from ...models import Invoice, Party
    from ...transport.presets.facts import InboxShape

__all__ = ["MaventaService"]

_USUAL = "PEPPOLBIS30"
#: Il formato di un file → la parola di ``return_format``.
_WRITTEN = {"ubl": _USUAL, "cii": "XRECHNUNG30CII", "fatturapa": "FATTURAPA12", "ksef": "FA3"}
_RETURNED = {
    _USUAL, "VISMAXML60", "SIUBL20", "OIOUBL21", "VISMAUBL30", "FINVOICE30", "TEAPPS30", "FA3", "FATTURAPA12",
    "ORIGINAL_IMAGE", "GENERATED_IMAGE", "ORIGINAL_OR_GENERATED_IMAGE", "EXTENDED_DETAILS",
    *(name + syntax for name in ("XRECHNUNG23", "XRECHNUNG30", "AFNORXPZ12012")
      for syntax in ("UBL", "CII", "EXTUBL", "EXTCII"))}
_CODES = {401: "auth_unauthorized", 403: "forbidden", 404: "not_found", 429: "too_many_requests",
          503: "service_unavailable"}
_STEPS = {STATUS_SUBMITTED: "SENT", STATUS_PENDING: "INFO", STATUS_DELIVERED: "DELIVERED", STATUS_ACCEPTED: "DELIVERED"}
#: I tredici motivi di un rifiuto fra aziende (XP Z12-012, allegato A).
_FRENCH_REASONS = ("TX_TVA_ERR", "MONTANTTOTAL_ERR", "CALCUL_ERR", "NON_CONFORME", "DOUBLON", "DEST_ERR", "TRANSAC_INC",
                   "EMMET_INC", "CONTRAT_TERM", "DOUBLE_FACT", "CMD_ERR", "ADR_ERR", "REF_CT_ABSENT")
_PROFILE = {"document_type": "INVOICE_RESPONSE", "process_identifier": "urn:fdc:peppol.eu:poacc:bis:invoice_response:3",
            "document_identifier": "urn:oasis:names:specification:ubl:schema:xsd:ApplicationResponse-2::"
                                   "ApplicationResponse##urn:fdc:peppol.eu:poacc:trns:invoice_response:3::2.1"}


@dataclass(frozen=True)
class _File:
    """Un file accanto a una fattura."""

    key: str
    name: str
    kind: str
    content: bytes = field(repr=False)
    mime: str = "application/xml"

    def told(self) -> dict[str, str]:
        return {"id": self.key, "filename": self.name, "type": self.kind, "mimetype": self.mime}


class _Received(HubInbox):
    """L'elenco dei ricevuti, con le schede intere."""

    @staticmethod
    def _entry(shape: InboxShape, arrival: SimulatedArrival) -> dict[str, Any]:
        return _card(arrival)


class MaventaService(HubService):
    """L'API REST di Maventa."""

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self.inbox = _Received(self)
        #: Le risposte già partite, per ``transmission_id``.
        self._transmitted: dict[str, bool] = {}
        #: Fattura → il suo rifiuto francese.
        self._refusals: dict[str, dict[str, Any]] = {}

    def route(self, request: SimRequest) -> str | None:
        reading, last = request.method == "GET", request.segments[-1:]
        if last == ("documents",):
            return "respond" if request.method == "POST" else None
        if last == ("receivers",):
            return "respond" if reading else None
        key, rest = _place(request)
        if not key:
            return super().route(request)
        if rest[:2] == ("responses", "fr"):
            return "respond" if (request.method, rest[2:]) in (("GET", ()), ("POST", ("refused",))) else None
        if not reading or (rest and rest != ("delivered_document",) and (rest[0], len(rest)) != ("files", 2)):
            return None
        return "file" if key.startswith(ARRIVAL_MARK) else "evidence" if rest else "status"

    def error(self, status: int, message: str, *, operation: str = "", code: str = "") -> SimResponse:
        if operation in self.open_operations:
            return self.access.error(status, message)
        if status == 401:
            self.access.expired = True
        usual = "invalid_parameters" if status < 500 else "internal_server_error"
        return json_response({"code": code or _CODES.get(status, usual), "message": message, "details": None}, status)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        key, rest = _place(request)
        if operation == "respond":
            if key:
                return self._refusal(request, key)
            return self._receivers(request) if request.method == "GET" else self._response(request)
        if operation == "file":
            return self._arrived(request, key, rest)
        if operation in ("status", "evidence"):
            return self._sent(key, rest)
        return super().answer(request, operation, plan)

    # ── ciò che arriva ────────────────────────────────────────────────
    def _arrived(self, request: SimRequest, key: str, rest: tuple[str, ...]) -> SimResponse:
        """La scheda di una fattura arrivata, il suo file in un formato, o un allegato."""
        arrival = self.arrivals.find(key) if self.arrivals else None
        if arrival is None:
            return self._unknown()
        if rest:
            return self._stored(rest[-1], _attached(arrival))
        wanted = request.query.get("return_format", "")
        if not wanted:
            return json_response(_card(arrival))
        if wanted not in _RETURNED:
            return self.error(400, "return_format sconosciuto", code="invalid_format")
        if "application/xml" not in request.header("Accept").lower():
            return self.error(406, "serve Accept: application/xml")
        content = _in_format(arrival, wanted)
        if content is None:
            return self.error(400, "La conversione non è riuscita", code="invoice_download_api_error")
        return _download(content, arrival.filename if content == arrival.content else f"{arrival.key}.xml")

    def arrival_webhooks(self) -> list[Webhook]:
        company, found = str(self.settings.credentials.get("client_id") or ""), []
        for one in self.arrivals.all() if self.arrivals else []:
            facts = _facts(one.invoice)
            sender = facts.get("sender") or {}
            found.append(self.hook(one.key, "IN", one.at, {
                "event": "DOCUMENTS.INVOICE.RECEIVED", "company_id": company, "event_timestamp": _instant(one.at),
                "event_data": {"invoice_id": one.key, "invoice_number": facts.get("number"), "origin": "PEPPOL",
                               "sender_name": sender.get("name"), "sender_bid": sender.get("bid")}}))
        return found

    # ── ciò che è partito ─────────────────────────────────────────────
    def _sent(self, key: str, rest: tuple[str, ...]) -> SimResponse:
        """La scheda di una fattura inviata, il file consegnato, o uno dei suoi file."""
        document = self.find(key)
        if document is None:
            return self._unknown()
        events = self.network.events(document) if rest else self.network.read(document)
        registered, word = _registered(document, events), self.dialect.word(document, events[-1])
        delivered = _File(f"{key}-DELIVERED", document.submission.filename or f"{key}.xml", "", document.content)
        if not rest:
            return json_response({
                "id": key, "status": word, **_facts(_invoice_in(document.content)), "received_at": None,
                "created_at": _instant(events[0].at), "source_format": _WRITTEN.get(standard_of(document.content), ""),
                "files": [one.told() for one in registered], "actions": [_action(one) for one in events]})
        if rest != ("delivered_document",):
            return self._stored(rest[-1], registered or ([delivered] if word == "DELIVERED" else []))
        if word != "DELIVERED":
            return self.error(409, "La fattura non è ancora partita, o l'invio è fallito",
                              code="invoice_not_sent" if word == "PENDING" else "invoice_sending_failed")
        if registered:
            return self.error(404, "Non c'è un file consegnato", code="no_delivered_document")
        return json_response({"file_id": delivered.key, "filename": delivered.name, "mimetype": delivered.mime,
                              "created_at": _instant(events[-1].at)})

    def _stored(self, key: str, files: Iterable[_File]) -> SimResponse:
        found = next((one for one in files if one.key == key), None)
        if found is None:
            return self._unknown()
        return _download(found.content, found.name).with_headers(Content_Type=found.mime)

    def _unknown(self) -> SimResponse:
        return self.error(404, "La risorsa non esiste, o è di un'altra azienda")

    # ── le risposte ───────────────────────────────────────────────────
    def _receivers(self, request: SimRequest) -> SimResponse:
        """Chi riceve un tipo di documento a un indirizzo: un elenco vuoto se non è registrato."""
        asked, arrived = request.query, self.arrivals.all() if self.arrivals else []
        if not asked.get("network"):
            return self.error(400, "manca network")
        sellers = [one.invoice.seller for one in arrived if one.invoice is not None]
        seller = next((one for one in sellers if _address(one) == asked.get("eia")), None)
        if seller is None or (asked["network"], asked.get("document_type")) != ("PEPPOL", _PROFILE["document_type"]):
            return json_response([])
        return json_response([{
            "eia": asked["eia"], "network": "PEPPOL", "operator": "PEPPOL", "document_types": [_PROFILE],
            "participant": {"name": seller.name, "country": seller.country_code}}])

    def _response(self, request: SimRequest) -> SimResponse:
        """Una Invoice Response affidata a Peppol. Il destinatario non si cerca: lo dice chi manda."""
        received, sent = self._received(request), self._fields_sent(request)
        if isinstance(received, str):
            return self.error(400, received)
        if not sent.get("recipient_eia") or sent.get("recipient_operator") != "PEPPOL":
            return self.error(400, "servono recipient_eia e recipient_operator=PEPPOL")
        transmission = str(sent.get("transmission_id") or "")
        if transmission in self._transmitted:
            return self.error(422, "transmission_id è già usato", code="document_duplicate_transmission_id")
        try:
            arrival, told = read_response(received[0], self.arrivals.all() if self.arrivals else ())
        except ValueError as exc:
            return self.error(400, str(exc))
        if arrival.invoice is None or _address(arrival.invoice.seller) != sent["recipient_eia"]:
            return self.error(400, "recipient_eia non è l'indirizzo di chi ha emesso la fattura")
        if transmission:
            keep(self._transmitted, transmission, True)
        arrival.responses.append(told)
        return json_response({"id": self.network.ids.text(), "type": "INVOICE_RESPONSE", "status": "PROCESSING",
                              "transmission_id": transmission or None, "created_at": _instant(self.network.now())}, 201)

    def _refusal(self, request: SimRequest, key: str) -> SimResponse:
        """Il rifiuto di una fattura della rete francese: uno solo, definitivo."""
        arrival, given = self.arrivals.find(key) if self.arrivals else None, self._refusals.get(key)
        if arrival is None:
            return self._unknown()
        if request.method == "GET":
            return json_response([given] if given else [])
        sent, invoice = request.json_object(), arrival.invoice
        if sent.get("reason_code") not in _FRENCH_REASONS:
            return self.error(400, "reason_code manca, o non è un motivo fra aziende")
        if invoice is None or {invoice.seller.country_code, invoice.buyer.country_code} != {"FR"}:
            return self.error(422, "La fattura non è della rete francese", code="invoice_not_in_fr_regulated_flow")
        if given:
            return self.error(409, "C'è già una risposta definitiva", code="invoice_response_already_terminal")
        told = {name: sent.get(name) for name in ("reason_code", "requested_action_code", "comment")}
        arrival.responses.append({"word": "REFUSED", "reason": str(told["reason_code"]),
                                  **({"note": str(told["comment"])} if told["comment"] else {})})
        return json_response(keep(self._refusals, key, {
            "id": self.network.ids.text(), "type": "REFUSED", "status": "PENDING", **told,
            "timestamp": _instant(self.network.now())}), 201)


# ── leggere ────────────────────────────────────────────────────────────


def _place(request: SimRequest) -> tuple[str, tuple[str, ...]]:
    """L'identificativo di una fattura e ciò che segue nell'indirizzo; vuoti se è un altro."""
    parts = request.segments
    after = parts[parts.index("invoices") + 1:] if "invoices" in parts else ()
    return (after[0], after[1:]) if after else ("", ())


def _invoice_in(content: bytes) -> Invoice | None:
    try:
        return parse_invoice(unwrap_p7m(content))
    except (EInvoiceError, ValueError):
        return None


def _in_format(arrival: SimulatedArrival, wanted: str) -> bytes | None:
    """La fattura in un formato; ``None`` se la conversione non riesce. Una convertita perde gli
    allegati, e una firmata arriva già aperta."""
    content = unwrap_p7m(arrival.content)
    if wanted == _WRITTEN.get(standard_of(content)):
        return content
    if wanted != _USUAL or arrival.invoice is None:
        return None
    try:
        return get_renderer("peppol").render(replace(arrival.invoice, attachments=[])).content
    except EInvoiceError:
        return None


# ── scrivere ───────────────────────────────────────────────────────────


def _instant(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _address(party: Party) -> str | None:
    scheme, key = party.peppol_endpoint()
    return f"{scheme}:{key}" if key else None


def _party(party: Party) -> dict[str, Any]:
    return {"eia": _address(party), "bid": party.vat_number or party.tax_code, "name": party.name,
            "country": party.country_code}


def _facts(invoice: Invoice | None) -> dict[str, Any]:
    """Ciò che la scheda dice del contenuto."""
    if invoice is None:
        return {}
    due = next((one.due_date for one in invoice.payments if one.due_date), None)
    return {"number": invoice.number, "date": invoice.date.isoformat(), "date_due": due.isoformat() if due else None,
            "sum": float(invoice.taxable_total()), "sum_tax": float(invoice.total_document()),
            "currency": invoice.currency, "sender": _party(invoice.seller), "recipient": _party(invoice.buyer)}


def _card(arrival: SimulatedArrival) -> dict[str, Any]:
    """La scheda di una fattura arrivata."""
    at = _instant(arrival.at)
    return {"id": arrival.key, "status": "DELIVERED", **_facts(arrival.invoice), "received_at": at, "created_at": at,
            "source_format": _WRITTEN.get(standard_of(arrival.content), ""), "origin": "PEPPOL",
            "files": [one.told() for one in _attached(arrival)],
            "actions": [{"type": "RECEIVED", "channel": "EINVOICE", "message": None, "happened_at": at}]}


def _attached(arrival: SimulatedArrival) -> list[_File]:
    """Gli allegati di una fattura arrivata."""
    given = arrival.invoice.attachments if arrival.invoice else []
    return [_File(f"{arrival.key}-{place}", one.filename, "ATTACHMENT", one.content, one.mime)
            for place, one in enumerate(given, 1)]


def _registered(document: SimulatedDocument, events: list[MockEvent]) -> list[_File]:
    """L'UPO e l'originale di una fattura che KSeF ha registrato."""
    last = events[-1]
    if document.submission.workflow.network != "ksef" or last.status not in (STATUS_ACCEPTED, STATUS_DELIVERED):
        return []
    seal = fields_document({"document": document.key, "at": _instant(last.at), "message": last.message})
    name = document.submission.filename or f"{document.key}.xml"
    return [_File(f"{document.key}-UPO", f"{name.rpartition('.')[0]}_UPO.xml", "UPO", seal.body),
            _File(f"{document.key}-FA3", name, "CLEARED_DOCUMENT", document.content)]


def _action(event: MockEvent) -> dict[str, Any]:
    """Un passo della fattura, col motivo di un errore."""
    return {"type": _STEPS.get(event.status, "ERROR"), "channel": "EINVOICE", "message": event.message,
            "happened_at": _instant(event.at)}
