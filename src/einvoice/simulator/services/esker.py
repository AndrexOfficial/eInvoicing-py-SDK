"""Esker: il Flow Service della norma francese. Una fattura è un flusso, e ogni suo stato un altro.

Le forme sono quelle delle pagine ``REST/PDP/Flow API/v1.3.0/`` e ``REST/POST_token.html`` sotto
https://doc.esker.com/eskerondemand/cv_ly/en/manager/Content/, lette il 2026-12-26. I codici d'errore che Esker
non elenca sono quelli della norma XP Z12-013 (https://github.com/fnfempe/France_RFE).

Sono nostri, perché la documentazione non li dice: l'ordine di un elenco, che qui è dal più vecchio, e il 400 a
un flusso sbagliato, che Esker prende e respinge dopo. Due cose qui vanno e là no: una fattura a cui mancano i
dati della riforma, e una respinta che si rimanda col suo numero.
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from typing import Any
from urllib.parse import unquote

from ...mock.model import MockEvent
from ..arrivals import ARRIVAL_MARK, SimulatedArrival
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument, SimulatedNetwork, standard_of
from ..scenarios import Plan
from ._french_lifecycle import Answer, Traded, answer_in, message_about, traded, traded_if_any
from ._french_specimens import FrenchArrivals, specimen_for
from .base import Settings, keep
from .hub import HubService, _form_fields, _part

__all__ = ["EskerService"]

_FLOWS = re.compile(r"/api/frb2b/flow-service/v1/flows(?:/(?P<key>[^/]+))?/?$")
_SEARCH = "search"
#: L'identificativo di uno stato: quello della fattura e il codice.
_STEP = re.compile(r"(?P<document>.+)-C(?P<code>\d{3})")
_SALE, _PURCHASE = "CustomerInvoice", "SupplierInvoice"
_LIFECYCLE, _MESSAGE = "LC", "CDAR"
_SYNTAXES = {"ubl": "UBL", "cii": "CII"}
_KNOWN_SYNTAXES = frozenset({*_SYNTAXES.values(), "Factur-X", _MESSAGE, "FRR"})
#: ``Extended-CTC-FR`` è la grafia della norma, l'altra è di Esker.
_PROFILES = frozenset({"Basic", "CIUS", "ExtendedCTCFR", "Extended-CTC-FR", "Undefined"})
_LENGTHS = {"name": 255, "trackingId": 64, "sha256": 64}
_CRITERIA = frozenset({"updatedAfter", "updatedBefore", "flowType", "flowDirection", "trackingId", "ackStatus",
                       "processingRule"})
_TAKEN, _CHECKING, _REFUSED = "Ok", "Pending", "Error"
_CODES = {400: "BAD_REQUEST", 401: "UNAUTHORIZED", 403: "FORBIDDEN_ACCESS", 404: "MISSING_RESOURCE",
          429: "TOO_MANY_REQUESTS", 503: "RESOURCE_ERROR"}


@dataclass(frozen=True)
class _Flow:
    """Una fattura o un messaggio, mandato (``Out``) o arrivato (``In``)."""

    key: str
    kind: str
    direction: str
    at: datetime
    name: str
    syntax: str
    #: Il file: si scrive quando qualcuno lo chiede.
    content: Callable[[], bytes]
    tracking: str = ""
    ack: str = _TAKEN
    #: Il codice e il testo, se la piattaforma non l'ha preso.
    why: tuple[str, str] = ("", "")

    def told(self) -> dict[str, Any]:
        when, (code, message) = _written(self.at), self.why
        details = [{"level": "Error", "item": self.name, "reasonCode": code, "reasonMessage": message}] if code else []
        return {"submittedAt": when, "updatedAt": when, "flowId": self.key, "trackingId": self.tracking,
                "name": self.name, "flowType": "Undefined" if self.ack == _CHECKING else self.kind,
                "flowDirection": self.direction, "flowSyntax": self.syntax, "flowProfile": "Basic",
                "processingRule": "B2B" if self.ack == _TAKEN else "Undefined", "processingRuleSource": "Computed",
                "acknowledgement": {"status": self.ack, "details": details}}


class EskerService(HubService):
    """L'API di Esker per chi manda e riceve fatture francesi."""

    operations = (*HubService.operations, "original", "lifecycles")  # type: ignore[assignment]

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        company = settings.company_id if settings.company_id[:2].upper() == "FR" else ""
        self.inbox.arrivals = FrenchArrivals(replace(settings, company_id=company), network)
        #: I dati delle fatture mandate, e quali erano già arrivate.
        self._invoices: dict[str, Traded] = {}
        self._copies: dict[str, bool] = {}
        #: Le fatture di un altro processo di cui qualcuno ha chiesto qui.
        self._elsewhere: dict[str, SimulatedDocument] = {}
        #: Le risposte mandate dall'azienda.
        self._answers: dict[str, _Flow] = {}

    # ── le richieste ──────────────────────────────────────────────────
    def route(self, request: SimRequest) -> str | None:
        found = _FLOWS.search(request.path)
        if found is None:
            return self.access.operation(request)
        key = unquote(found["key"] or "")
        if request.method == "POST":
            return _operation_of(request) if key == _SEARCH else None if key else (
                "respond" if _info(request).get("flowSyntax") == _MESSAGE else "send")
        if request.method != "GET" or not key:
            return None
        if key.startswith(ARRIVAL_MARK):
            return "file"
        return "status" if _wanted(request) == "Metadata" else "original"

    def error(self, status: int, message: str, *, operation: str = "", code: str = "") -> SimResponse:
        super().error(status, message, operation=operation)  # un 401 ricorda che il token è scaduto
        return json_response({"errorMessage": message, "errorCode": code or _CODES.get(status, "INTERNAL_ERROR")},
                             status)

    def account(self, request: SimRequest) -> SimResponse:
        return self._found(request)

    def search(self, request: SimRequest) -> SimResponse:
        return self._found(request)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        found = _FLOWS.search(request.path)
        if found is None:
            told = self.access.sign_in(request)
            return told if told.status == 200 else self.error(
                told.status, str(told.json().get("error_description")), operation=operation)
        if request.method == "GET":
            return self._read(request, unquote(found["key"]))
        return self._found(request) if found["key"] else self._sent(request, plan)

    # ── un flusso che parte ───────────────────────────────────────────
    def _sent(self, request: SimRequest, plan: Plan) -> SimResponse:
        info, content = _info(request), _part(request, "file")[0]
        wrong = _wrong(info, content)
        if wrong:
            return self.error(400, wrong)
        try:
            key = self._answered(info, content) if info["flowSyntax"] == _MESSAGE else self._taken_in(
                info, content, plan)
        except ValueError as exc:
            return self.error(400, str(exc))
        return json_response({
            "flowId": key, "submittedAt": _written(self.network.now()), "trackingId": info.get("trackingId", ""),
            "name": info["name"], "flowSyntax": info["flowSyntax"], "flowProfile": info.get("flowProfile", "Basic"),
            "processingRule": "B2B", "sha256": hashlib.sha256(content).hexdigest()}, 202)

    def _taken_in(self, info: Mapping[str, Any], content: bytes, plan: Plan) -> str:
        """Una fattura. Quella che c'è già, per numero, venditore e anno, è respinta."""
        about = traded(content)
        copy = any(not one.rejected and _same(self._about(one), about) for one in self.network.documents.values())
        document = self.remember(content, info["name"], replace(plan, outcome="duplicate") if copy else plan,
                                 country="FR", tracking=info.get("trackingId", ""), syntax=info["flowSyntax"])
        keep(self._invoices, document.key, about)
        keep(self._copies, document.key, copy)
        return document.key

    def _answered(self, info: Mapping[str, Any], content: bytes) -> str:
        """Un messaggio di ciclo di vita: la risposta a una fattura che c'è."""
        answer, key = answer_in(content), self.network.ids.text()
        kind, answers = self._answerable(answer)
        answers.append({"word": answer.code, **answer.about})
        keep(self._answers, key, _Flow(key, kind + _LIFECYCLE, "Out", self.network.now(), info["name"], _MESSAGE,
                                       lambda: content, info.get("trackingId", "")))
        return key

    def _answerable(self, answer: Answer) -> tuple[str, list[dict[str, str]]]:
        """Il tipo della fattura di cui parla una risposta, e dove si scrive.

        :raises ValueError: non c'è, o a rispondere è la parte sbagliata.
        """
        for arrival in self.arrivals.all() if self.arrivals else []:
            about = traded_if_any(arrival.content)
            if about is not None and answer.names(about):
                return _side(answer, about, received=True), arrival.responses
        for document in self._documents():
            about = self._about(document)
            if answer.names(about):
                return _side(answer, about, received=False), document.notes.setdefault("responses", [])
        raise ValueError("InvoiceLCRuleError: la fattura di cui parla il messaggio non c'è")

    # ── i flussi ──────────────────────────────────────────────────────
    def _documents(self) -> list[SimulatedDocument]:
        return [*self.network.documents.values(), *self._elsewhere.values()]

    def _document(self, key: str) -> SimulatedDocument | None:
        """Il documento con quell'identificativo; quello di un altro processo da qui in poi si trova."""
        document = self._elsewhere.get(key) or self.find(key)
        if document is not None and key not in self.network.documents:
            keep(self._elsewhere, key, document)
        return document

    def _content(self, document: SimulatedDocument) -> bytes:
        return document.content or specimen_for(document.key, document.submission.submitted_at.date())

    def _about(self, document: SimulatedDocument) -> Traded:
        if document.key not in self._invoices:
            keep(self._invoices, document.key, traded(self._content(document)))
        return self._invoices[document.key]

    def _invoice(self, document: SimulatedDocument, last: MockEvent) -> _Flow:
        """La fattura mandata. ``last`` è l'ultimo passo che si racconta."""
        ack, why = _TAKEN, ("", "")
        if self._copies.get(document.key):
            ack, why = _REFUSED, ("AlreadyExistingFlow", "La piattaforma ha già questa fattura")
        elif last.key == "ERR":
            ack, why = _REFUSED, ("OtherTechnicalError", last.message)
        elif last.key == "PEND":
            ack = _CHECKING
        about, notes = self._about(document), document.notes
        return _Flow(document.key, _PURCHASE if about.self_billed else _SALE, "Out", document.submission.submitted_at,
                     document.submission.filename or "facture.xml", notes.get("syntax", "UBL"),
                     partial(self._content, document), notes.get("tracking", ""), ack, why)

    def _steps(self, document: SimulatedDocument) -> Iterator[_Flow]:
        """I messaggi che raccontano una fattura mandata. Di una copia arriva solo il rifiuto."""
        about, copy = self._about(document), self._copies.get(document.key, False)
        for event in self.network.events(document):
            if event.key == "ERR" or (copy and event.key != "213"):
                continue
            ours = event.key == ("211" if about.self_billed else "212")
            yield _Flow(
                f"{document.key}-C{event.key}", (_PURCHASE if about.self_billed else _SALE) + _LIFECYCLE,
                "Out" if ours else "In", event.at, f"{_plain(about.number)}_{event.key}.xml", _MESSAGE,
                partial(message_about, about, event.key, event.at, note=event.message, copy=copy))

    def _arrived(self, arrival: SimulatedArrival) -> _Flow:
        about = traded_if_any(arrival.content)
        return _Flow(arrival.key, _SALE if about is not None and about.self_billed else _PURCHASE, "In", arrival.at,
                     arrival.filename, _syntax(arrival.content), lambda: arrival.content)

    def _flows(self) -> list[_Flow]:
        """Tutti i flussi, dal più vecchio."""
        found = [flow for one in self._documents()
                 for flow in (self._invoice(one, self.network.events(one)[-1]), *self._steps(one))]
        found += [self._arrived(one) for one in (self.arrivals.all() if self.arrivals else [])]
        return sorted([*found, *self._answers.values()], key=lambda flow: (flow.at, flow.key))

    def _flow(self, key: str) -> _Flow | None:
        if key.startswith(ARRIVAL_MARK):
            arrival = self.arrivals.find(key) if self.arrivals else None
            return self._arrived(arrival) if arrival else None
        if key in self._answers:
            return self._answers[key]
        step = _STEP.fullmatch(key)
        document = self._document(step["document"] if step else key)
        if document is None or step is None:
            return self._invoice(document, self.network.events(document)[-1]) if document else None
        return next((flow for flow in self._steps(document) if flow.key == key), None)

    # ── ciò che si legge ──────────────────────────────────────────────
    def _read(self, request: SimRequest, key: str) -> SimResponse:
        """I dati di un flusso, o il suo file."""
        flow, wanted = self._flow(key), _wanted(request)
        if flow is None or wanted not in ("Metadata", "Original"):
            return self.error(404, "Flow not found")
        if wanted == "Original":
            return SimResponse(200, {"Content-Type": "application/octet-stream",
                                     "Content-Disposition": f'attachment; filename="{_plain(flow.name)}"'},
                               flow.content())
        document = self._elsewhere.get(key) or self.network.documents.get(key)
        if document is not None:  # chi legge lo stato consuma le letture dello scenario
            flow = self._invoice(document, self.network.read(document)[-1])
        return json_response(flow.told())

    def _found(self, request: SimRequest) -> SimResponse:
        """I flussi che rispondono a una ricerca, i primi ``limit``."""
        asked = request.json_object()
        where, limit = asked.get("where"), asked.get("limit", 25)
        if not isinstance(where, dict) or not where or not _CRITERIA.issuperset(where):
            return self.error(400, "where: serve almeno un criterio, fra quelli della documentazione")
        if not isinstance(limit, int) or not 1 <= limit <= 100:
            return self.error(400, "limit: da 1 a 100")
        try:
            after, before = (_instant(where[name]) if name in where else None
                             for name in ("updatedAfter", "updatedBefore"))
        except (TypeError, ValueError):
            return self.error(400, "updatedAfter, updatedBefore: serve una data ISO 8601 col suo fuso")
        found = [told for told in (flow.told() for flow in self._flows()) if _answers(told, where) and (
            after is None or _instant(told["updatedAt"]) > after) and (
            before is None or _instant(told["updatedAt"]) < before)]
        return json_response({"total": len(found), "limit": limit, "filters": where, "results": found[:limit]},
                             200 if len(found) <= limit else 206)


# ── leggere una richiesta ──────────────────────────────────────────────


def _info(request: SimRequest) -> dict[str, Any]:
    """I dati di un flusso che parte; vuoti se non sono un oggetto JSON."""
    info = _form_fields(request).get("flowInfo")
    return info if isinstance(info, dict) else {}


def _wanted(request: SimRequest) -> str:
    return request.query.get("docType") or "Metadata"


def _operation_of(request: SimRequest) -> str:
    """A che cosa serve una ricerca."""
    where = request.json_object().get("where")
    if not isinstance(where, dict) or "trackingId" in where:
        return "lookup"
    if any(str(kind).endswith(_LIFECYCLE) for kind in where.get("flowType") or ()):
        return "lifecycles"
    return "inbox" if "updatedAfter" in where or "updatedBefore" in where else "access"


def _wrong(info: Mapping[str, Any], content: bytes) -> str:
    """Che cosa non va nei dati di un flusso; vuoto se va tutto bene."""
    syntax = info.get("flowSyntax")
    if not info.get("name") or syntax not in _KNOWN_SYNTAXES or not content:
        return "servono flowInfo, in JSON con name e flowSyntax, e file"
    if info.get("flowProfile", "Basic") not in _PROFILES:
        return "flowProfile: non è fra quelli ammessi"
    for name, most in _LENGTHS.items():
        if len(str(info.get(name) or "")) > most:
            return f"{name}: al massimo {most} caratteri"
    if info.get("sha256", hashlib.sha256(content).hexdigest()) != hashlib.sha256(content).hexdigest():
        return "ChecksumMismatch: sha256 non è quello del file"
    return "" if syntax in (_MESSAGE, _syntax(content)) else f"FlowTypeError: il file non è {syntax}"


def _syntax(content: bytes) -> str:
    return "Factur-X" if content.startswith(b"%PDF") else _SYNTAXES.get(standard_of(content), "")


def _answers(told: Mapping[str, Any], where: Mapping[str, Any]) -> bool:
    """Un flusso ha ciò che la ricerca chiede, date a parte."""
    return (told["flowType"] in where.get("flowType", (told["flowType"],))
            and told["flowDirection"] in where.get("flowDirection", (told["flowDirection"],))
            and told["processingRule"] in where.get("processingRule", (told["processingRule"],))
            and told["trackingId"] == where.get("trackingId", told["trackingId"])
            and told["acknowledgement"]["status"] == where.get("ackStatus", told["acknowledgement"]["status"]))


def _side(answer: Answer, about: Traded, *, received: bool) -> str:
    """Il tipo della fattura per chi risponde, che la vende o la compra.

    :raises ValueError: questa risposta la dà l'altra parte.
    """
    if not answer.comes_from(about, received=received):
        raise ValueError("InvoiceLCAccessDenied: a questa fattura risponde l'altra parte")
    return _SALE if received == about.self_billed else _PURCHASE


def _same(one: Traded, other: Traded) -> bool:
    """Lo stesso numero, venditore e anno: per una piattaforma francese è la stessa fattura."""
    return (one.number, one.seller.siren, one.issued_on.year) == (
        other.number, other.seller.siren, other.issued_on.year)


def _plain(name: str) -> str:
    """Un nome di file senza ciò che in un'intestazione non può stare."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def _instant(text: str) -> datetime:
    """:raises ValueError: non è un istante, o non dice il fuso."""
    when = datetime.fromisoformat(text)
    if when.tzinfo is None:
        raise ValueError("manca il fuso")
    return when


def _written(at: datetime) -> str:
    instant = at.astimezone(UTC)
    return f"{instant:%Y-%m-%dT%H:%M:%S}.{instant.microsecond // 1000:03d}Z"
