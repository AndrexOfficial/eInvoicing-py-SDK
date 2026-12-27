"""Ciò che riceve Aruba simulata: le fatture dei fornitori, le notifiche di SdI, l'esito committente.

Dalla documentazione pubblica (https://fatturazioneelettronica.aruba.it/apidoc/docs.html,
1.25.0, letta il 2026-12-26): elenco e file delle fatture ricevute (§9.1, §9.2), esito
committente coi suoi errori (§10), notifiche (§11.2, §12.2), callback ``createInvoice``
(§13.1), fattura simulata in Demo (§14.1).

Sono nostre, perché la documentazione non le dice: la risposta a un nome che non esiste
(404), quella di una fattura che non ha ancora notifiche (un elenco vuoto) e lo stato di un
esito, che qui è subito «OK».

**Regole applicate.** Con ``vatcodeReceiver`` si vedono solo le fatture di quella partita IVA.
L'esito si prende solo su una fattura alla pubblica amministrazione (002) ricevuta da meno di
15 giorni (001), col suo identificativo di SdI (004).

Con Aruba l'identificativo di una fattura è il nome del file. La fattura d'esempio del lunedì è
per un ufficio pubblico (FPA12): l'esito si prova su quella, e sulle altre si vede il rifiuto.
"""
from __future__ import annotations

import base64
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, TypeVar

from ...enums import TransmissionFormat
from ...formats import get_renderer
from ...mock.sdi import build_receipt, receipt_filename, unwrap_p7m
from ...models import Party
from ...parsing import parse_invoice
from ...signer import is_p7m
from ..arrivals import ARRIVAL_MARK, Arrivals, SimulatedArrival
from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument, SimulatedNetwork
from .base import Settings, Webhook

if TYPE_CHECKING:
    from .aruba import ArubaService

__all__ = ["INBOX_OPERATIONS", "ArubaInbox", "instant", "moment", "page_of"]

_T = TypeVar("_T")
#: L'elenco, il file, le notifiche di una inviata e di una ricevuta, l'esito committente, il
#: suo stato, la fattura simulata.
INBOX_OPERATIONS = ("inbox", "file", "evidence", "metadata", "respond", "outcome", "arrive")
_ROUTES = {
    ("GET", "invoice/in/findByUsername"): "inbox", ("GET", "invoice/in/getByFilename"): "file",
    ("GET", "notification/out/getByInvoiceFilename"): "evidence",
    ("GET", "notification/in/getByInvoiceFilename"): "metadata",
    ("POST", "invoice/in/sendEsitoCommittente"): "respond", ("POST", "sdisimulator/invoiceIn"): "arrive"}
_OUTCOME = "invoice/in/sendEsitoCommittente/"
#: Gli errori dell'esito committente (§10.1).
_OUTCOME_ERRORS = {
    "000": "Operazione effettuata", "001": "Fattura precedente a 15 giorni", "002": "Fattura non FPA12",
    "004": "Fattura non trovata o precedente a 30 giorni"}
_RESULTS = {"NE+": "EC01", "NE-": "EC02"}
_ANSWER_WITHIN = timedelta(days=15)
_FORMAT = re.compile(rb"<FormatoTrasmissione>\s*(\w+)\s*</FormatoTrasmissione>")
#: Il nome di una fattura d'esempio: dentro c'è il giorno.
_SAMPLE_NAME = re.compile(r"IT0{11}_SIMIN(\d{8})\.xml")
#: Il codice di un ufficio che non esiste.
_OFFICE = "UFABCD"


def moment(value: datetime) -> str:
    """Un istante come lo scrive Aruba."""
    return f"{value:%Y-%m-%dT%H:%M:%S}.{value.microsecond // 1000:03d}+0000"


def instant(value: str | None) -> datetime | None:
    """Un istante ISO 8601; senza fuso, UTC."""
    try:
        found = datetime.fromisoformat(value or "")
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=UTC)


def page_of(request: SimRequest, found: Sequence[_T], created: Callable[[_T], datetime],
            told: Callable[[_T], dict[str, Any]]) -> SimResponse | None:
    """Una pagina di ``findByUsername`` (§8.2, §9.1): le fatture create in un periodo, senza i
    file. ``None`` se la richiesta non è valida."""
    asked = request.query
    page, size = asked.get("page", "1"), asked.get("size", "10")
    if not asked.get("username") or not page.isdigit() or not size.isdigit() \
            or not 1 <= int(size) <= 100:
        return None
    start, end = instant(asked.get("startDate")), instant(asked.get("endDate"))
    found = [one for one in found if (start is None or created(one) >= start)
             and (end is None or created(one) <= end)]
    first, count = (int(page) - 1) * int(size), int(size)
    shown = [{**told(one), "file": None} for one in found[first:first + count]]
    return json_response({
        "errorCode": "0000", "errorDescription": None, "content": shown,
        "last": first + count >= len(found), "totalElements": len(found),
        "totalPages": -(-len(found) // count), "size": count, "number": int(page),
        "first": page == "1", "numberOfElements": len(shown)})


class ArubaArrivals(Arrivals):
    """Le fatture arrivate su Aruba, ognuna col suo nome di file per identificativo."""

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network, self._called)
        self._given = ""

    def _called(self, key: str, content: bytes, _at: datetime) -> str:
        serial = key.removeprefix(TEXT_MARK).replace("-", "")
        return self._given or f"IT{'0' * 11}_SIM{serial}.xml{'.p7m' if is_p7m(content) else ''}"

    def add(self, content: bytes, filename: str = "", at: datetime | None = None) -> SimulatedArrival:
        """Fa arrivare un file col nome che gli dà chi lo manda."""
        self._given = filename
        try:
            return super().add(content, filename, at)
        finally:
            self._given = ""

    def find(self, key: str) -> SimulatedArrival | None:
        sample = _SAMPLE_NAME.fullmatch(key)
        return super().find(f"{ARRIVAL_MARK}{sample[1]}" if sample else key)

    def _written(self, day: date) -> tuple[bytes, str]:
        content, filename = super()._written(day)
        if day.weekday():
            return content, filename
        public = replace(parse_invoice(content), transmission_format=TransmissionFormat.PA, recipient_code=_OFFICE)
        rendered = get_renderer("fatturapa", **self._dated("fatturapa", day)).render(public)
        return rendered.content, rendered.filename

    def simulated(self, receiver: Party, number: str) -> SimulatedArrival:
        """Una fattura d'esempio per ``receiver``, arrivata adesso (§14.1)."""
        now = self._network.now()
        invoice = parse_invoice(super()._written(now.date())[0])
        rendered = get_renderer("fatturapa", **self._dated("fatturapa", now.date())).render(
            replace(invoice, buyer=replace(invoice.buyer, vat_number=receiver.vat_number,
                                           tax_code=receiver.tax_code), number=number))
        return self.add(rendered.content)


class ArubaInbox:
    """La parte di :class:`~.aruba.ArubaService` che riceve."""

    def __init__(self, service: ArubaService) -> None:
        self.arrivals = ArubaArrivals(service.settings, service.network)
        self._service = service
        self._network = service.network
        self._outcomes: dict[str, dict[str, Any]] = {}

    @staticmethod
    def route(request: SimRequest) -> str | None:
        called = request.path.rpartition("/services/")[2]
        if request.method == "GET" and called.startswith(_OUTCOME):
            return "outcome"
        return _ROUTES.get((request.method, called))

    def answer(self, request: SimRequest, operation: str) -> SimResponse:
        """La risposta a una delle :data:`INBOX_OPERATIONS`."""
        reply = {"inbox": self._listing, "file": self._file, "evidence": self._receipts, "metadata": self._metadata,
                 "respond": self._outcome, "outcome": self._outcome_state, "arrive": self._simulated}[operation]
        return reply(request)

    # ── l'elenco e il file ────────────────────────────────────────────
    def _listing(self, request: SimRequest) -> SimResponse:
        found = [arrival for arrival in self.arrivals.all() if _concerns(arrival, request.query)]
        return page_of(request, found, lambda arrival: arrival.at, self._told) or self._wrong()

    def _wrong(self) -> SimResponse:
        return self._service.error(400, "Richiesta non valida")

    def _missing(self) -> SimResponse:
        return self._service.error(404, "Fattura non trovata")

    @staticmethod
    def _told(arrival: SimulatedArrival) -> dict[str, Any]:
        invoice, at = arrival.invoice, moment(arrival.at)
        return {
            "errorCode": None, "errorDescription": None, "id": arrival.sdi_id or None,
            "sender": _company(invoice.seller) if invoice else None,
            "receiver": _company(invoice.buyer) if invoice else None,
            "invoiceType": _format_of(arrival), "docType": "in", "filename": arrival.key,
            "invoices": [{"invoiceDate": f"{invoice.date.isoformat()}T00:00:00.000Z", "number": invoice.number,
                          "status": "Ricevuta", "statusDescription": None}] if invoice else [],
            "username": "simulator", "lastUpdate": at, "creationDate": at, "idSdi": arrival.sdi_id or None,
            "pddAvailable": False}

    def _file(self, request: SimRequest) -> SimResponse:
        arrival = self.arrivals.find(request.query.get("filename", ""))
        if arrival is None:
            return self._missing()
        with_file = request.query.get("includeFile", "true") != "false"
        return json_response({**self._told(arrival), "file": _encoded(arrival.content) if with_file else None})

    # ── le notifiche di SdI ───────────────────────────────────────────
    def _receipts(self, request: SimRequest) -> SimResponse:
        document: SimulatedDocument | None = self._service.find(request.query.get("invoiceFilename", ""))
        if document is None:
            return self._missing()
        return self._listed([self._notification(event.artifact.kind, event.artifact.name, event.artifact.content,
                                                document.network_id, event.at, _RESULTS.get(event.key))
                             for event in self._network.events(document) if event.artifact is not None])

    def _metadata(self, request: SimRequest) -> SimResponse:
        arrival = self.arrivals.find(request.query.get("invoiceFilename", ""))
        if arrival is None:
            return self._missing()
        name, content = _metadata_of(arrival)
        return self._listed([self._notification("MT", name, content, arrival.sdi_id, arrival.at, None)])

    @staticmethod
    def _listed(found: list[dict[str, Any]]) -> SimResponse:
        return json_response({"count": len(found), "notifications": found, "errorCode": "0000",
                              "errorDescription": None})

    @staticmethod
    def _notification(kind: str, name: str, content: bytes, invoice_id: str, at: datetime,
                      result: str | None) -> dict[str, Any]:
        told = moment(at).replace("+0000", "Z")
        return {"date": told, "docType": kind, "file": _encoded(content), "filename": name, "invoiceId": invoice_id,
                "notificationDate": told, "number": None, "result": result, "errorCode": "0000",
                "errorDescription": None}

    # ── l'esito committente ───────────────────────────────────────────
    def _outcome(self, request: SimRequest) -> SimResponse:
        fields = request.json_object()
        outcome, sdi_id = fields.get("esito"), fields.get("sdiId")
        if outcome not in ("EC01", "EC02") or not isinstance(sdi_id, int) or not fields.get("filename"):
            return self._wrong()
        arrival = self.arrivals.find(str(fields["filename"]))
        code = self._outcome_error(arrival, str(sdi_id))
        name = None
        if arrival is not None and code == "000":
            told = {"word": outcome, "reason": str(fields.get("descrizione") or "")}
            arrival.responses.append({key: value for key, value in told.items() if value})
            name = receipt_filename(arrival.key, "EC", len(arrival.responses))
            self._outcomes[name] = {**fields, "filename": name, "status": "OK", "errorDescription": None}
        return json_response({"errorCode": code, "errorDescription": _OUTCOME_ERRORS[code], "esitoFileName": name})

    def _outcome_error(self, arrival: SimulatedArrival | None, sdi_id: str) -> str:
        """Il codice del primo controllo che l'esito non passa; ``000`` se va bene."""
        if arrival is None or arrival.sdi_id != sdi_id:
            return "004"
        if _format_of(arrival) != "FPA12":
            return "002"
        return "001" if self._network.now() - arrival.at >= _ANSWER_WITHIN else "000"

    def _outcome_state(self, request: SimRequest) -> SimResponse:
        found = self._outcomes.get(request.segments[-1])
        return json_response(found) if found else self._missing()

    # ── ciò che arriva ────────────────────────────────────────────────
    def _simulated(self, request: SimRequest) -> SimResponse:
        """§14.1: una fattura per la partita IVA indicata."""
        fields = request.json_object()
        if not fields.get("countryReceiver") or not fields.get("vatcodeReceiver"):
            return self._wrong()
        receiver = Party(name="", vat_number=str(fields["vatcodeReceiver"]), tax_code=fields.get("fiscalcodeReceiver"))
        arrival = self.arrivals.simulated(receiver, f"SIM/{self._network.ids.digits()[-6:]}")
        return json_response({**{name: fields.get(name) for name in ("countryReceiver", "vatcodeReceiver",
                                                                     "fiscalcodeReceiver")},
                              "invoiceFileName": arrival.key}, 201)

    def webhooks(self) -> list[Webhook]:
        """Le callback ``createInvoice``: la fattura e i suoi metadati."""
        return [self._service.hook(arrival.key, "MT", arrival.at, self._callback(arrival))
                for arrival in self.arrivals.all()]

    @staticmethod
    def _callback(arrival: SimulatedArrival) -> dict[str, Any]:
        name, content = _metadata_of(arrival)
        buyer = _company(arrival.invoice.buyer) if arrival.invoice else {}
        return {"username": "simulator", "countryCode": buyer.get("countryCode"), "vatCode": buyer.get("vatCode"),
                "fiscalCode": buyer.get("fiscalCode"), "sdiIdentification": arrival.sdi_id,
                "sdiInvoiceFileName": arrival.key, "invoiceXmlBase64": _encoded(arrival.content),
                "sdiMetadataFileName": name, "metadataXmlBase64": _encoded(content)}


def _encoded(content: bytes) -> str:
    return base64.b64encode(content).decode("ascii")


def _format_of(arrival: SimulatedArrival) -> str | None:
    found = _FORMAT.search(unwrap_p7m(arrival.content))
    return found.group(1).decode("ascii", "replace") if found else None


def _company(party: Party) -> dict[str, Any]:
    return {"description": party.display_name(), "countryCode": party.country_code,
            "vatCode": party.normalized_vat() if party.vat_number else None, "fiscalCode": party.tax_code}


def _concerns(arrival: SimulatedArrival, asked: Mapping[str, str]) -> bool:
    """La fattura è fra quelle chieste: per chi la riceve e per chi l'ha emessa."""
    parties = {"Receiver": arrival.invoice.buyer, "Sender": arrival.invoice.seller} if arrival.invoice else {}
    for role in ("Receiver", "Sender"):
        company = _company(parties[role]) if role in parties else {}
        for name, field in (("country", "countryCode"), ("vatcode", "vatCode"), ("fiscalcode", "fiscalCode")):
            wanted = asked.get(f"{name}{role}")
            if wanted and wanted != company.get(field):
                return False
    return True


def _metadata_of(arrival: SimulatedArrival) -> tuple[str, bytes]:
    """La notifica dei metadati (MT): il nome e il contenuto."""
    flow = "pa" if _format_of(arrival) == "FPA12" else "b2b"
    receipt = build_receipt("MT", flow=flow, sdi_id=arrival.sdi_id or "9" * 12, invoice_filename=arrival.key,
                            content=arrival.content, received_at=arrival.at)
    return receipt_filename(arrival.key, "MT"), receipt.content
