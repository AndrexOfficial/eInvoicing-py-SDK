"""Sovos: una busta che porta il documento, le notifiche che ne raccontano l'esito, ciò che arriva, e in Francia
le risposte a una fattura.

Le forme sono quelle delle specifiche «Documents» e «Notifications» sotto
https://docs.sovos.com/en/e-invoicing/indirect-tax-api/e-invoicing/, e delle pagine ``idempotent-requests``,
``http-status-codes`` e ``using-webhooks-for-event-notifications`` sotto
``indirect-tax-api/how-indirect-tax-api-works/``, lette il 2026-12-26.

Sono nostri, perché la documentazione non li dice: il gestionale di ciò che arriva, che qui può chiamarsi in
qualunque modo; il documento nel formato di Sovos, che è una nota; lo stato 413 di una richiesta troppo
grande; i sette giorni di una notifica, contati a giorni interi; il 400 a una risposta sbagliata, che Sovos prende e
respinge dopo. I webhook portano gli esiti e basta: quelli di Sovos portano ogni passo.
"""
from __future__ import annotations

import base64
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, ClassVar
from urllib.parse import quote, unquote

from ...mock.model import MockEvent
from ...transport._address import SIMULATOR_DOMAIN
from ...transport.rehearsal import specimen_tax_id
from ..arrivals import ARRIVAL_MARK, Arrivals, SimulatedArrival
from ..model import SimRequest, SimResponse, decode_base64, json_response, text_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import Plan
from ._french_lifecycle import Answer, traded_if_any
from ._french_specimens import FrenchArrivals
from ._links import SignedLinks, origin_of
from ._sovos_envelope import Opened, carries_answer, opened
from ._sovos_words import PASSED_ON, READY, Step, answered, step_of
from .base import Settings, Webhook, keep
from .elements import fields_document
from .hub import HubService

__all__ = ["SovosService"]

_Reply = Callable[[SimRequest, dict[str, str], Plan], SimResponse]

_COUNTRY, _KEY = "(?P<country>[A-Za-z]{2})", "(?P<key>[^/]+)"
_NOTICE = "-N"
_SENT, _ARRIVED = "0", "1"
_SUBCODES = {400: "invalidParameter", 401: "authorization.invalidCredentials", 403: "notSupported", 404: "notFound",
             409: "duplicated", 412: "config.companyNotRegistered", 429: "tooManyRequests", 503: "serviceUnavailable",
             504: "timeout"}
_MESSAGES = {400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 409: "Conflict",
             412: "Precondition Failed", 429: "Too Many Requests", 503: "Service Unavailable", 504: "Gateway Timeout"}
_MAX_REQUEST = 5_000_000
#: Per quanto si trovano la risposta a una chiave, una notifica letta e una da leggere.
_DAY, _WEEK = timedelta(hours=24), timedelta(days=7)
_LINK_LIFE = timedelta(days=365)

#: Tipo e nome degli allegati di una fattura arrivata.
_ON_ARRIVAL = {
    "DE": (("Integration", "ALL-PEPPOLSCI-1.0-INVOICE-1.0"), ("Legal", "ALL-PEPPOLBISUBL-3.0-INVOICE-1.0"),
           ("PDF", "PDF")),
    "FR": (("Legal", "Sovos Legal Document"), ("PDF", "Sovos PDF")),
    "IT": (("Integration", "CanonicalInvoice.xml"), ("InvoiceReceipt", "InvoiceReceipt.xml"), ("Legal", "Legal.xml"),
           ("PDF", "Pdf.pdf")),
}
#: Quelli di un documento mandato, per paese e codice.
_ON_SENT = {("FR", "204"): (("Legal", "Sovos Legal Document"), ("PDF", "Sovos PDF")),
            ("IT", "209"): (("Legal", "Legal.xml"), ("PDF", "Pdf.pdf")),
            ("IT", "400"): (("Notice", "RejectionNotice.xml"),)}
#: Da dove si scaricano i contenuti delle notifiche spinte.
_FILES = f"https://files.{SIMULATOR_DOMAIN}"
_PDF = b"%PDF-1.4\n%%EOF\n"


def _declared(settings: Settings) -> str:
    return str(settings.company_id or settings.credentials.get("company_id") or "")


def _company_id(settings: Settings) -> str:
    """L'azienda di chi prova, col suo paese davanti: decide che cosa le arriva. Un numero senza lettere è
    di una tedesca."""
    number = "".join(_declared(settings).split()).upper()
    country = str(settings.extra.get("country") or (number[:2] if number[:2].isalpha() else "DE")).upper()
    number = number or specimen_tax_id(country)
    return number if number.startswith(country) else f"{country}{number}"


def _taxed(company: str) -> str:
    """L'azienda con la sua partita IVA, dove il numero è un SIREN o un SIRET: le fatture sono per lei."""
    found = re.fullmatch(r"FR(\d{9})(?:\d{5})?", company)
    return f"FR{(12 + 3 * (int(found[1]) % 97)) % 97:02d}{found[1]}" if found else company


@dataclass(frozen=True)
class _Told:
    """Lo stato che l'azienda ha dato a una fattura."""

    at: datetime
    reference: str
    system: str
    company: str


class SovosService(HubService):
    """La «Indirect Tax API» di Sovos, per Germania, Francia e Italia."""

    operations = (*HubService.operations, "download")  # type: ignore[assignment]
    #: Un allegato si apre col suo indirizzo: Sovos li protegge solo a chi lo chiede.
    open_operations: ClassVar[tuple[str, ...]] = (*HubService.open_operations, "download")
    public_operations: ClassVar[tuple[str, ...]] = ("download",)

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._company = _company_id(settings)
        # Senza il preset, che scriverebbe a tutti una UBL: a un'azienda italiana arriva una FatturaPA.
        arrivals = FrenchArrivals if self._company.startswith("FR") else Arrivals
        self.inbox.arrivals = arrivals(replace(settings, preset=None, company_id=_taxed(self._company)), network)
        self._links = SignedLinks(network, _LINK_LIFE)
        #: Chiave di idempotenza → quando, il corpo della richiesta, la risposta.
        self._answers: dict[str, tuple[datetime, bytes, SimResponse]] = {}
        #: Le notifiche segnate come lette, e quando.
        self._seen: dict[str, datetime] = {}
        #: Le risposte mandate a una fattura.
        self._replies: dict[str, _Told] = {}
        calls: tuple[tuple[str, str, str, _Reply], ...] = (
            ("POST", "/v1/documents", "send", self._document),
            ("GET", f"/v1/documents/{_COUNTRY}/{_KEY}/notifications", "status", self._of_document),
            ("GET", f"/v1/notifications/{_COUNTRY}", "inbox", self._queue),
            ("GET", f"/v1/notifications/{_COUNTRY}/{_KEY}", "file", self._one),
            ("PUT", f"/v1/notifications/{_COUNTRY}", "confirm", self._read),
            ("GET", f"/download/api/v1/download/{_KEY}/plain", "download", self._download),
            ("GET", f"/download/api/v1/download/notification/{_KEY}", "download", self._content))
        self._calls = [(method, re.compile(f"{path}/?$"), operation, reply)
                       for method, path, operation, reply in calls]

    # ── le richieste ──────────────────────────────────────────────────
    def _call(self, request: SimRequest) -> tuple[str, _Reply, dict[str, str]] | None:
        """L'operazione, chi risponde e i pezzi dell'indirizzo."""
        for method, path, operation, reply in self._calls:
            found = path.search(request.path) if method == request.method else None
            if found is not None:
                return operation, reply, {name: unquote(text) for name, text in found.groupdict().items()}
        return None

    def route(self, request: SimRequest) -> str | None:
        found = self._call(request)
        if found is None:
            return self.access.operation(request)
        if found[0] == "inbox" and request.query.get("processType") == _SENT:
            return "lookup" if "senderDocumentId" in request.query else "access"
        if found[0] == "send" and carries_answer(decode_base64(request.json_object().get("data")) or b""):
            return "respond"
        return found[0]

    def begins(self, request: SimRequest, operation: str) -> bool:
        return operation == "send" and self._before(request) is None

    def error(self, status: int, message: str, *, operation: str = "", code: str = "") -> SimResponse:
        usual = super().error(status, message, operation=operation)  # un 401 ricorda che il token è scaduto
        if operation in HubService.open_operations:
            return usual
        if operation == "download":
            return text_response(message, status)
        return json_response({
            "success": False, "status": status, "message": _MESSAGES.get(status, "Internal Server Error"),
            "timestamp": self._milliseconds(), "errors": [{
                "subCode": code or _SUBCODES.get(status, "system.error"), "message": message}]}, status)

    def _milliseconds(self) -> int:
        return int(self.network.now().timestamp() * 1000)

    def _well(self, message: str, data: Any = None, status: int = 200) -> SimResponse:
        told = {"timestamp": self._milliseconds(), "status": status, "success": True, "message": message}
        return json_response(told if data is None else {**told, "data": data}, status)

    def account(self, request: SimRequest) -> SimResponse:
        return self.answer(request, "inbox", Plan())

    def search(self, request: SimRequest) -> SimResponse:
        return self.answer(request, "inbox", Plan())

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        found = self._call(request)
        return self.access.sign_in(request) if found is None else found[1](request, found[2], plan)

    # ── un invio ──────────────────────────────────────────────────────
    def _before(self, request: SimRequest) -> tuple[bytes, SimResponse] | None:
        """La richiesta che ha già usato questa chiave e la risposta che ha avuto: valgono un giorno."""
        known = self._answers.get(request.header("x-idempotency-Key"))
        return known[1:] if known is not None and self.network.now() - known[0] < _DAY else None

    def _document(self, request: SimRequest, _given: Mapping[str, str], plan: Plan) -> SimResponse:
        before = self._before(request)
        if before is not None:
            return before[1] if before[0] == request.body else self.error(
                409, "The idempotency key was used with another request.", code="idempotency.doesNotMatch")
        if len(request.body) > _MAX_REQUEST:
            return self.error(413, "The size limit is five megabytes for API requests")
        sent = request.json_object()
        content = decode_base64(sent.get("data"))
        if not content or sent.get("dataEncoding") != "base64":
            return self.error(400, "data, dataEncoding: servono il documento e «base64»", code="missingParameter")
        try:
            envelope = opened(content)
        except ValueError as exc:
            return self.error(400, str(exc), code="document.invalidParameter")
        trace = request.header("X-Sovos-Correlation-Id")
        if envelope.country == "IT" and not trace:
            return self.error(400, "The following required headers where missing in the request or have no values: "
                                   "[X-Sovos-Correlation-Id].", code="missingParameter")
        answer = self._taken_in(envelope, plan)
        if request.header("x-idempotency-Key"):
            keep(self._answers, request.header("x-idempotency-Key"), (self.network.now(), request.body, answer))
        return answer.with_headers(x_sovos_correlation_id=trace) if trace else answer

    def _taken_in(self, envelope: Opened, plan: Plan) -> SimResponse:
        if _declared(self.settings) and envelope.company not in self._company:
            return self.error(412, "Onboarding or configuration is incomplete for your company")
        if envelope.answer is not None:
            return self._answered(envelope, envelope.answer)
        name = self.file_name(envelope.document) if envelope.country == "IT" else "invoice.xml"
        document = self.remember(
            envelope.document, name, plan, country=envelope.country, b2g=envelope.public, nation=envelope.country,
            reference=envelope.reference, system=envelope.system, company=envelope.company)
        return self._well("Document Received", {"documentId": document.key}, 202)

    def _answered(self, envelope: Opened, answer: Answer) -> SimResponse:
        """Lo stato di una fattura: una arrivata, o una mandata."""
        wrong = "The invoice the lifecycle status refers to was not found"
        for one in (*(self.arrivals.all() if self.arrivals else ()), *self.network.documents.values()):
            about, received = traded_if_any(one.content), isinstance(one, SimulatedArrival)
            if about is None or not answer.names(about):
                continue
            if not answer.comes_from(about, received=received):
                wrong = "This lifecycle status is given by the other party"
                continue
            answers = one.responses if isinstance(one, SimulatedArrival) else one.notes.setdefault("responses", [])
            answers.append({"word": answer.code, **answer.about})
            key = self.network.ids.text()
            keep(self._replies, key, _Told(self.network.now(), envelope.reference, envelope.system, envelope.company))
            return self._well("Document Received", {"documentId": key}, 202)
        return self.error(400, wrong, code="document.documentDataInvalid")

    # ── le notifiche ──────────────────────────────────────────────────
    def _notice(self, key: str, at: datetime, step: Step, about: Mapping[str, Any]) -> dict[str, Any]:
        """Una notifica, senza il suo contenuto."""
        authority = step.authority
        told = {"sciGovtStatusCode": authority[0], "sciGovtStatusMessage": authority[1]} if authority else {}
        return {"notificationId": key, "correlationId": f"{key}-C", "createdDate": int(at.timestamp()),
                "appPrefix": "SIM", "metadata": {
                    "productId": "simulator", **about, "sciCloudStatusCode": step.code,
                    "sciResponseCode": step.response, "sciStatusAction": step.action[0], **told}}

    def _outgoing(self, document: SimulatedDocument, events: Iterable[MockEvent], country: str,
                  here: str) -> list[dict[str, Any]]:
        """Le notifiche di un documento mandato, col loro contenuto."""
        notes, found = document.notes, []
        for event in events:
            step = step_of(country, event)
            if step is None:
                continue
            key = f"{document.key}{_NOTICE}{event.key}"
            files = [(kind, name, self._link(here, f"{kind}:{key}")) for kind, name in _ON_SENT.get(
                (country, step.code), ()) if document.content]
            content = answered(step, key, event.at, attachments=files,
                               sdi_id=document.network_id if country == "IT" and step.authority else "")
            about = {"documentId": document.key, "erpDocumentId": notes.get("reference") or document.key,
                     "erpSystemId": notes.get("system") or "simulator", "processType": _SENT,
                     "taxId": notes.get("company", "")}
            found.append({**self._notice(key, event.at, step, about),
                          "content": base64.b64encode(content).decode("ascii")})
        return found

    def _passed_on(self, key: str) -> list[dict[str, Any]]:
        """Le notifiche di una risposta mandata a una fattura; nessuna se l'identificativo è di altro."""
        told = self._replies.get(key)
        if told is None:
            return []
        about = {"documentId": key, "erpDocumentId": told.reference, "erpSystemId": told.system,
                 "processType": _SENT, "taxId": told.company}
        return [{**self._notice(name, told.at, step, about),
                 "content": base64.b64encode(answered(step, name, told.at)).decode("ascii")}
                for step in PASSED_ON for name in (f"{key}{_NOTICE}{step.code}",)]

    def _incoming(self, here: str) -> list[dict[str, Any]]:
        """Le notifiche delle fatture arrivate, col loro contenuto."""
        country = self._company[:2]
        found = []
        for one in self.arrivals.all() if self.arrivals and country in READY else []:
            files = [(kind, name, self._link(here, f"{kind}:{one.key}")) for kind, name in _ON_ARRIVAL[country]]
            content = answered(READY[country], one.key, one.at, sdi_id=one.sdi_id, attachments=files)
            found.append({**self._arrived(one, country), "content": base64.b64encode(content).decode("ascii")})
        return found

    def _arrived(self, one: SimulatedArrival, country: str) -> dict[str, Any]:
        return self._notice(one.key, one.at, READY[country], {
            "documentId": f"{one.key}-D", "erpDocumentId": one.facts().get("number", one.key),
            "erpSystemId": "simulator", "processType": _ARRIVED, "taxId": self._company.removeprefix("IT")})

    def _kept(self, notices: Iterable[dict[str, Any]], *, seen: bool) -> list[dict[str, Any]]:
        """Quelle che si trovano ancora: sette giorni, o un giorno da quando sono state lette."""
        now, found = self.network.now(), []
        for one in notices:
            read = self._seen.get(one["notificationId"])
            days = now.date() - datetime.fromtimestamp(one["createdDate"], now.tzinfo).date()
            if (seen and now - read < _DAY) if read is not None else days <= _WEEK:
                found.append(one)
        return found

    def _of_document(self, request: SimRequest, given: Mapping[str, str], _plan: Plan) -> SimResponse:
        told = self._passed_on(given["key"])
        document = None if told else self.find(given["key"])
        if document is None:
            return self._listed(request, told) if told else self.error(404, "The invoice or action was not found")
        events = [event for event in self.network.read(document) if event.key != "PEND"]
        return self._listed(request, self._outgoing(document, events, given["country"].upper(), origin_of(request)))

    def _listed(self, request: SimRequest, notices: Iterable[dict[str, Any]]) -> SimResponse:
        """Una pagina di notifiche."""
        page, size = request.query.get("page", "1"), request.query.get("perPage", "50")
        if not page.isdigit() or int(page) < 1 or not size.isdigit() or not 1 <= int(size) <= 100:
            return self.error(400, "page parte da 1, perPage va da 1 a 100")
        found = self._kept(notices, seen=request.query.get("includeAcknowledged", "false").lower() == "true")
        first = (int(page) - 1) * int(size)
        return self._well("Notifications Listed", {
            "pageState": {"page": int(page), "perPage": int(size), "totalEntries": len(found)},
            "notifications": found[first:first + int(size)]})

    def _queue(self, request: SimRequest, given: Mapping[str, str], _plan: Plan) -> SimResponse:
        """La coda di un gestionale: ciò che racconta dei documenti mandati, e ciò che è arrivato."""
        asked, country, here = request.query, given["country"].upper(), origin_of(request)
        if not asked.get("sourceSystemId"):
            return self.error(400, "sourceSystemId", code="missingParameter")
        company, direction, found = asked.get("taxId", ""), asked.get("processType"), []
        if direction != _ARRIVED:
            for document in self.network.documents.values():
                notes = document.notes
                if notes["system"] == asked["sourceSystemId"] and company in ("", notes["company"]) and (
                        asked.get("senderDocumentId") in (None, notes["reference"]) and notes["nation"] == country):
                    found += self._outgoing(document, self.network.events(document), country, here)
            for key, told in self._replies.items():
                if (told.system, told.company) == (asked["sourceSystemId"], company or told.company) and (
                        asked.get("senderDocumentId") in (None, told.reference) and country == "FR"):
                    found += self._passed_on(key)
        if direction != _SENT and country == self._company[:2] and company in self._company:
            found += self._incoming(here)
        return self._listed(request, found)

    def _find(self, key: str, country: str, here: str) -> dict[str, Any] | None:
        """La notifica con quell'identificativo."""
        if key.startswith(ARRIVAL_MARK):
            self._arrival(key)  # un esempio di un altro processo si riscrive
            notices = self._incoming(here)
        else:
            name = key.rpartition(_NOTICE)[0]
            notices = self._passed_on(name)
            document = None if notices else self.find(name)
            if document is not None:
                notices = self._outgoing(document, self.network.events(document), country, here)
        return next((one for one in self._kept(notices, seen=True) if one["notificationId"] == key), None)

    def _arrival(self, key: str) -> SimulatedArrival | None:
        return self.arrivals.find(key) if self.arrivals else None

    def _one(self, request: SimRequest, given: Mapping[str, str], _plan: Plan) -> SimResponse:
        found = self._find(given["key"], given["country"].upper(), origin_of(request))
        return self._well("Notification Retreived", {"notification": found}) if found else self.error(
            404, "The notification was not found")

    def _read(self, request: SimRequest, given: Mapping[str, str], _plan: Plan) -> SimResponse:
        """Segna le notifiche come lette, o come da leggere."""
        sent = request.json()
        if not isinstance(sent, list) or not sent or not all(isinstance(one, dict) and one.get("status") in (
                "read", "unread") and isinstance(one.get("notificationId"), str) for one in sent):
            return self.error(400, "serve un elenco di voci con status (read, unread) e notificationId")
        for one in sent:
            key = one["notificationId"]
            if self._find(key, given["country"].upper(), origin_of(request)) is None:
                return self.error(404, "The notification was not found")
            arrival = self._arrival(key)
            if arrival is not None:
                arrival.confirmed = one["status"] == "read"
            if one["status"] == "read":
                keep(self._seen, key, self.network.now())
            else:
                self._seen.pop(key, None)
        return self._well("Notifications acknowledged successfully.")

    # ── i file ────────────────────────────────────────────────────────
    def _link(self, here: str, what: str) -> str:
        return f"{here}/download/api/v1/download/{quote(self._links.mark(what), safe='')}/plain"

    def _content(self, request: SimRequest, given: Mapping[str, str], _plan: Plan) -> SimResponse:
        """Il contenuto di una notifica spinta, all'indirizzo che portava."""
        country, _, key = self._links.read(given["key"]).partition(":")
        found = self._find(key, country, origin_of(request)) if key else None
        return self.error(404, "L'indirizzo non apre niente, o è scaduto.", operation="download") if found is None \
            else SimResponse(200, {"Content-Type": "application/xml"}, base64.b64decode(found["content"]))

    def _download(self, _request: SimRequest, given: Mapping[str, str], _plan: Plan) -> SimResponse:
        kind, _, key = self._links.read(given["key"]).partition(":")
        arrival = self._arrival(key)
        document = self.find(key.rpartition(_NOTICE)[0]) if arrival is None else None
        if not kind or (arrival is None and document is None):
            return self.error(404, "L'indirizzo non apre niente, o è scaduto.", operation="download")
        if kind == "PDF":
            return SimResponse(200, {"Content-Type": "application/pdf"}, _PDF)
        content = arrival.content if arrival else document.content if document else b""
        if kind == "Notice" and document is not None:
            step = key.rpartition(_NOTICE)[2]
            content = next((event.artifact.content for event in self.network.events(document)
                            if event.key == step and event.artifact is not None), b"")
        elif kind != "Legal":
            content = fields_document({"document": key, "note": "Scritto dal simulatore di einvoice"}).body
        return SimResponse(200, {"Content-Type": "application/xml"}, content)

    # ── le notifiche spinte ───────────────────────────────────────────
    def _pushed(self, notice: dict[str, Any], country: str) -> dict[str, Any]:
        """Una notifica come la porta un webhook: l'indirizzo del contenuto, e l'istante in millisecondi."""
        mark = quote(self._links.mark(f"{country}:{notice['notificationId']}"), safe="")
        return {**{name: value for name, value in notice.items() if name != "content"},
                "contentUrl": f"{_FILES}/download/api/v1/download/notification/{mark}",
                "createdDate": notice["createdDate"] * 1000, "eventType": "document.received", "orgId": "simulator"}

    def webhooks(self, document: SimulatedDocument) -> list[Webhook]:
        country = str(document.notes.get("nation") or self._company[:2])
        return [self.webhook(document, event, self._pushed(notice, country))
                for event in self.network.notified(document)
                for notice in self._outgoing(document, [event], country, _FILES)]

    def arrival_webhooks(self) -> list[Webhook]:
        country = self._company[:2]
        return [self.hook(one.key, "IN", one.at, self._pushed(self._arrived(one, country), country))
                for one in (self.arrivals.all() if self.arrivals and country in READY else [])]
