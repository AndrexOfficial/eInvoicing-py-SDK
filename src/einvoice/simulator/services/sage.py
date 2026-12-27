"""Sage E-Invoicing: la fattura si crea, e il suo file arriva dopo, a un altro indirizzo.

Le forme sono quelle delle guide sotto https://developer.sage.com/e-invoicing/docs/v1.15.0/
(send-an-e-invoice, upload-attachments, query-e-invoices, retrieve-an-e-invoice, send-a-status-update,
status-transitions, notifications) e della pagina di riferimento
https://developer.sage.com/e-invoicing/apis/sage-e-invoicing/1.15.0/e-invoicing, lette il 2026-12-26. Una
chiave ripetuta segue la bozza IETF che citano: la prima risposta alla stessa richiesta, 422 a un'altra.

Sono nostri, perché la documentazione non li dice: quante fatture stanno in una pagina, il servizio che
tiene i file e i suoi rifiuti (400 a chi gli manda il token, 403 a un indirizzo scaduto), la copia
leggibile accanto a una fattura arrivata, l'errore di una risposta a una fattura già chiusa.

L'identificativo nasce prima del file e porta l'esito chiesto allo scenario. Un file sbagliato risulta
respinto qui; un altro processo, che non l'ha visto, lo dà per consegnato.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from http import HTTPStatus
from typing import Any, ClassVar

from ...errors import EInvoiceError
from ...mock.token import MockToken
from ...mock.workflows import WORKFLOWS
from ...models import Invoice
from ...parsing import parse_invoice
from ...transport._address import SIMULATOR_DOMAIN
from ...transport.inbound import invoices_in
from ..arrivals import ARRIVAL_MARK, SimulatedArrival
from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse, json_response, text_response
from ..network import SimulatedDocument, SimulatedNetwork, standard_of
from ..scenarios import Plan
from . import _sage_words as words
from ._links import SignedLinks, origin_of
from .base import _ID_MAX, Settings, Webhook, keep
from .hub import HubService

__all__ = ["SageService"]

_POINT, _OTHER_POINT = "3fa85f64-5717-4562-b3fc-2c963f66afa6", "702dc7ac-1b25-441d-b256-1463188d42e1"
_LINK_LIFE = timedelta(minutes=5)
_PAGE = 5
_SIZE_MAX = 24 * 1024 * 1024
_AUDIENCES = ("snet-cloudops/network/api", "snet-cloudops/sbx/network/api")
_PDF = b"%PDF-1.4\n%%EOF\n"


@dataclass
class _Created:
    """Una fattura creata, coi file dichiarati e quelli arrivati."""

    at: datetime
    #: Ciò che ha scritto chi l'ha creata.
    attributes: dict[str, Any]
    #: Lo scenario di quell'invio: il file lo segue.
    plan: Plan
    #: Il posto di un file fra quelli dichiarati → il suo contenuto.
    files: dict[int, bytes] = field(default_factory=dict)
    #: Perché un file non è stato preso (``attachmentStatus``).
    wrong: str = ""


class SageService(HubService):
    """Le chiamate di Sage; l'accesso è quello di ogni hub."""

    operations = (*HubService.operations, "upload", "download")  # type: ignore[assignment]
    #: Un file va e viene col suo indirizzo, senza il token.
    open_operations: ClassVar[tuple[str, ...]] = (*HubService.open_operations, "upload", "download")
    public_operations: ClassVar[tuple[str, ...]] = ("upload", "download")

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._links = SignedLinks(network, _LINK_LIFE)
        self._point = str(settings.extra.get("access_point_id") or _POINT)
        self._created: dict[str, _Created] = {}
        #: Le risposte mandate, come passi della cronologia.
        self._told_steps: dict[str, list[dict[str, Any]]] = {}
        #: Chiave di idempotenza → la richiesta e la risposta della prima volta.
        self._answers: dict[str, tuple[tuple[str, bytes], SimResponse]] = {}

    def route(self, request: SimRequest) -> str | None:
        if words.FILE.search(request.path):
            return {"PUT": "upload", "GET": "download"}.get(request.method)
        found = words.ONE.search(request.path)
        if found is not None:
            if found["status"]:
                return "respond" if request.method == "POST" else None
            return ("file" if found["id"].startswith(ARRIVAL_MARK) else "status") if request.method == "GET" else None
        if words.ALL.search(request.path):
            asked = "lookup" if "erpInvoiceId" in request.query.get("filter", "") else "inbox"
            return {"POST": "send", "GET": asked}.get(request.method)
        return super().route(request)

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        usual = super().error(status, message, operation=operation)  # ricorda che un token è stato rifiutato
        if operation in self.public_operations:
            return text_response(message, status)
        if operation in self.open_operations:
            return usual
        return _written({"errors": [{"status": status, "title": HTTPStatus(status).phrase, "detail": message}]}, status)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation in ("auth", "refresh"):
            return self._sign_in(request)
        if operation == "send":
            return self._once(request, lambda: self._create(request, plan))
        if operation == "respond":
            return self._once(request, lambda: self._change(request))
        return {"inbox": self.search, "file": self._open, "status": self._open, "upload": self._upload_file,
                "download": self._download_file}[operation](request)

    def _sign_in(self, request: SimRequest) -> SimResponse:
        """Il token, a chi dice per quale API lo vuole."""
        if request.form().get("audience", "") not in (*_AUDIENCES, self.settings.extra.get("audience")):
            return json_response({"error": "access_denied", "error_description": "Unauthorized"}, 401)
        return self.access.sign_in(request)

    def _once(self, request: SimRequest, act: Callable[[], SimResponse]) -> SimResponse:
        """Una scrittura con la sua chiave: la stessa richiesta non si fa due volte."""
        key, sent = request.header("Idempotency-Key"), (request.path, request.body)
        if not key or not request.header("Content-Type").startswith(words.JSON_API):
            return self.error(400, f"servono Idempotency-Key e Content-Type: {words.JSON_API}")
        known = self._answers.get(key)
        if known is not None and known[0] != sent:
            return self.error(422, "Idempotency-Key: già usata per un'altra richiesta")
        answer = known[1] if known is not None else act()
        if answer.status < 300:
            keep(self._answers, key, (sent, answer))
        return answer

    def account(self, request: SimRequest) -> SimResponse:
        """I punti di accesso: uno è collegato, l'altro no."""
        return _written({"data": [
            {"type": "AccessPoint", "id": self._point, "attributes": {
                "name": "Sage PA France Demo", "status": "CONNECTED", "connectionId": words.uuid("connection")}},
            {"type": "AccessPoint", "id": _OTHER_POINT, "attributes": {
                "name": "Sage PA France", "status": "DISCONNECTED", "connectionId": None}}]})

    # ── un invio ──────────────────────────────────────────────────────
    def _create(self, request: SimRequest, plan: Plan) -> SimResponse:
        sent = request.json_object().get("data") or {}
        wrong = words.wrong_invoice(sent, self._point)
        if wrong:
            return self.error(400, wrong)
        key, made = self._minted(plan), _Created(self.network.now(), sent["attributes"], plan)
        keep(self._created, key, made)
        links = [{**one, "uploadUrl": self._link(request, key, place)}
                 for place, one in enumerate(made.attributes["attachments"])]
        return _written({"data": {"type": "e-Invoice", "id": key, "attributes": {
            **made.attributes, "attachments": links, "hold": False}, "meta": words.stamp(made.at)}}, 201)

    def _minted(self, plan: Plan) -> str:
        """L'identificativo, con dentro lo stato che avrà."""
        network, outcome = WORKFLOWS["fr.pdp"], plan.outcome.partition(":")[0]
        token = MockToken(
            workflow=network.key, scenario=network.default if outcome == "auto" else network.resolve(outcome),
            submitted_at=self.network.now().replace(microsecond=0), step=plan.step,
            seed=self.network.ids.text()[-9:].lower())
        return TEXT_MARK + token.encode(_ID_MAX - len(TEXT_MARK))

    def _link(self, request: SimRequest, key: str, place: int) -> str:
        """L'indirizzo di un file, sull'host che li tiene. Dietro una porta li tiene il simulatore."""
        here = f"https://files.{SIMULATOR_DOMAIN}" if request.host.endswith(SIMULATOR_DOMAIN) else origin_of(request)
        return f"{here}/e-invoicing/documents/{place}?signature={self._links.mark(f'{key}/{place}')}"

    def _linked(self, request: SimRequest) -> tuple[str, int] | SimResponse:
        """Di quale file parla un indirizzo, o il rifiuto."""
        if request.header("Authorization"):
            return text_response("Simulatore: qui il token non si manda.", 400)
        key, _, place = self._links.read(request.query.get("signature", "")).rpartition("/")
        return (key, int(place)) if key else text_response("Request has expired", 403)

    def _upload_file(self, request: SimRequest) -> SimResponse:
        linked = self._linked(request)
        if isinstance(linked, SimResponse):
            return linked
        made, declared = self._created[linked[0]], self._created[linked[0]].attributes["attachments"]
        if request.header("Content-Type") != declared[linked[1]]["mimetype"]:
            return text_response("Content-Type: non è quello dichiarato", 403)
        if linked[1] in made.files:  # «further uploads using the same URL are ignored»
            return SimResponse(200)
        made.files[linked[1]] = request.body
        if len(made.files) == len(declared):
            self._submitted(linked[0], made)
        return SimResponse(200)

    def _submitted(self, key: str, made: _Created) -> None:
        """Tutti i file sono arrivati: la fattura va alla rete."""
        place = words.structured(made.attributes["attachments"])
        name, content = str(made.attributes["attachments"][place]["filename"]), made.files[place]
        if sum(map(len, made.files.values())) > _SIZE_MAX:
            made.wrong = "FILE_TOO_LARGE"
            return
        try:
            _name, xml = invoices_in(content, name)[0]
        except EInvoiceError:
            made.wrong = "INVALID_FILE_TYPE"
            return
        if standard_of(xml) not in ("ubl", "cii"):
            made.wrong = "INVALID_FILE_TYPE"
            return
        submission = self.network.submit(xml, filename=name, plan=made.plan, country="FR")
        self.network.remember(key, submission, made.plan)

    # ── ciò che si legge ──────────────────────────────────────────────
    def _open(self, request: SimRequest) -> SimResponse:
        found = words.ONE.search(request.path)
        key = found["id"] if found else ""
        arrival = self.arrivals.find(key) if self.arrivals else None
        document = self._sent_document(key)
        if arrival is None and document is None and key not in self._created:
            return self.error(404, "E-Invoice not found")
        steps = self._steps(document, self.network.read(document)) if document else None
        return _written({"data": self._arrived(arrival, request) if arrival else self._sent(
            key, document, steps, request)})

    def _sent_document(self, key: str) -> SimulatedDocument | None:
        """La fattura andata alla rete: una creata qui ci va solo col suo file."""
        return self.network.documents.get(key) if key in self._created else self.find(key)

    def _sent(self, key: str, document: SimulatedDocument | None, steps: list[dict[str, Any]] | None,
              request: SimRequest) -> dict[str, Any]:
        """Una fattura inviata. Di un altro processo si sa solo lo stato."""
        made = self._created.get(key)
        at = made.at if made else document.submission.submitted_at if document else self.network.now()
        first = words.step(key, "New", at)
        if made is None:
            return words.resource(key, at, {"eInvoiceTypeCode": "AR_Invoice"}, [first, *(steps or ())])
        files = [{**one, "attachmentId": words.uuid(f"{key}/{place}"),
                  "downloadUrl": self._link(request, key, place) if place in made.files and not made.wrong else "",
                  "attachmentStatus": made.wrong or ("UPLOADED" if place in made.files else "PENDING")}
                 for place, one in enumerate(made.attributes["attachments"])]
        attributes = {**made.attributes, "attachments": files,
                      "availableAttachments": 0 if made.wrong else len(made.files),
                      **(words.facts(_invoice(document.content), document.content) if document else {})}
        uploaded = [words.step(key, "File Uploaded", at)] if document else []
        return words.resource(key, at, attributes, [first, *uploaded, *(steps or ()), *self._told_steps.get(key, ())])

    @staticmethod
    def _steps(document: SimulatedDocument, events: list[Any]) -> list[dict[str, Any]]:
        return [words.step(document.key, words.STEPS[event.key], event.at, words.reasons(document, event))
                for event in events]

    def _arrived(self, arrival: SimulatedArrival, request: SimRequest) -> dict[str, Any]:
        """Una fattura arrivata: il file, e accanto una copia da leggere."""
        name = arrival.filename.rpartition(".")[0]
        pdf = arrival.content.startswith(b"%PDF")
        files = [
            {"attachmentId": words.uuid(f"{arrival.key}/1"), "filename": f"{name}.pdf", "mimetype": "application/pdf",
             "filetype": "Human_Readable", "downloadUrl": self._link(request, arrival.key, 1),
             "attachmentStatus": "UPLOADED"},
            {"attachmentId": words.uuid(f"{arrival.key}/0"), "filename": arrival.filename,
             "mimetype": "application/pdf" if pdf else "ubl-2.1/xml", "filetype": "FacturX" if pdf else "UBL",
             "downloadUrl": self._link(request, arrival.key, 0), "attachmentStatus": "UPLOADED"}]
        attributes = {**words.facts(arrival.invoice, arrival.content), "accessPointId": self._point,
                      "availableAttachments": len(files), "attachments": files}
        return words.resource(arrival.key, arrival.at, attributes, [
            words.step(arrival.key, "Made Available", arrival.at), *self._told_steps.get(arrival.key, ())])

    def _download_file(self, request: SimRequest) -> SimResponse:
        linked = self._linked(request)
        if isinstance(linked, SimResponse):
            return linked
        key, place = linked
        arrival = self.arrivals.find(key) if self.arrivals else None
        content = self._created[key].files[place] if arrival is None else _PDF if place else arrival.content
        kind = "application/pdf" if content.startswith(b"%PDF") else "ubl-2.1/xml"
        return SimResponse(200, {"Content-Type": kind}, content)

    # ── la ricerca ────────────────────────────────────────────────────
    def search(self, request: SimRequest) -> SimResponse:
        """Le fatture del dataset, arrivate e inviate, dalla prima creata."""
        asked = request.query.get("filter", "")
        terms = words.terms(asked)
        if isinstance(terms, str):
            return self.error(400, terms)
        everything = [self._arrived(one, request) for one in (self.arrivals.all() if self.arrivals else [])]
        for key in self._created:
            document = self._sent_document(key)
            steps = self._steps(document, self.network.events(document)) if document else None
            everything.append(self._sent(key, document, steps, request))
        found = sorted((one for one in everything if all(words.fits(term, one) for term in terms)),
                       key=lambda one: str(one["meta"]["createdAt"]))
        first = request.query.get("page[after]", "0")
        if not first.isdigit():
            return self.error(400, "page[after] non valido")
        last = int(first) + _PAGE
        here = request.path[request.path.index("/datasets/"):] + f"?filter={words.quoted(asked)}"
        page = [words.summary(one) for one in found[int(first):last]]
        more = {"next": f"{here}&page[after]={last}"} if last < len(found) else {}
        return _written({"data": page, "links": {"self": here, **more},
                         "meta": {"count": len(page), "hasMore": bool(more)}})

    # ── le risposte ───────────────────────────────────────────────────
    def _change(self, request: SimRequest) -> SimResponse:
        """Un cambio di stato. Che non si possa fare si vede dopo, nella cronologia."""
        found, sent = words.ONE.search(request.path), request.json_object().get("data") or {}
        key, wrong = found["id"] if found else "", words.wrong_status(sent)
        if wrong:
            return self.error(400, wrong)
        arrival = self.arrivals.find(key) if self.arrivals else None
        document = None if arrival else self._sent_document(key)
        if arrival is None and document is None:
            return self.error(404, "E-Invoice not found")
        now = self._arrived(arrival, request) if arrival else self._sent(
            key, document, self._steps(document, self.network.events(document)) if document else None, request)
        code, given = sent["attributes"]["statusCode"], sent["attributes"].get("statusAttributes") or {}
        closed = now["attributes"]["currentStatus"]["status"] in ("Refused", "Rejected")
        step = words.step(key, words.WORDS[code], self.network.now(), given,
                          "ERR-SENDING-STATUS-008" if closed else None)
        self._told_steps.setdefault(key, []).append(step)
        if arrival is not None and not closed:
            arrival.responses.append({"word": code, "statusAttributes": json.dumps(given)})
        return _written({"data": {"type": "e-InvoiceStatus", "id": key, "attributes": {
            "statusCode": code, "status": step["status"], "statusAttributes": given},
            "meta": step["meta"]}}, 201).with_headers(Retry_After="1")

    # ── gli avvisi ────────────────────────────────────────────────────
    def arrival_webhooks(self) -> list[Webhook]:
        """Una fattura è arrivata: l'avviso porta il suo identificativo, e il resto si legge."""
        return [self.hook(one.key, "IN", one.at, {
            "id": words.uuid(f"{one.key}:IN"), "source": "https://api.e-invoicing.network.sage.com",
            "specversion": "1.0", "time": words.instant(one.at),
            "type": "com.sage.network.e-invoicing.api.einvoice.received", "subject": one.key,
            "subscriptionid": words.uuid("subscription"), "accountid": words.uuid("account"),
            "datasetid": self.settings.company_id or words.uuid("dataset"), "datacontenttype": "application/json",
            "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
            "data": {"accessPointId": self._point, "errorCode": None}})
            for one in (self.arrivals.all() if self.arrivals else [])]


def _written(payload: dict[str, Any], status: int = 200) -> SimResponse:
    return SimResponse(status, {"Content-Type": words.JSON_API},
                       json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _invoice(content: bytes) -> Invoice | None:
    try:
        return parse_invoice(content)
    except (EInvoiceError, ValueError):
        return None
