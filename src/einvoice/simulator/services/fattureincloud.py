"""Fatture in Cloud, API v2: il documento, il file che ne esce, l'invio, lo stato.

La forma viene dalla specifica pubblica
(https://github.com/fattureincloud/openapi-fattureincloud, 2.1.8, letta il
2026-12-26) e dalla guida alle notifiche
(https://developers.fattureincloud.it/docs/webhooks/notification/, stessa data):
indirizzi, risposte, valori di ``ei_status``, limiti, evento
``e_invoices.status_update``.

L'API riceve i dati della fattura e scrive lei la FatturaPA. Il simulatore fa lo
stesso, col cedente di comodo di un account di prova (:mod:`.fic_account`): fa i
conti, ci mette gli attributi avanzati (:mod:`.fic_writer`) e affida il file alla
rete. Le fatture ricevute sono in :mod:`.fic_inbox`.

Un allegato si carica prima, e il documento lo prende col suo gettone
(https://developers.fattureincloud.it/docs/guides/upload-attachments/, letta il
2026-12-27; i formati sono quelli di
https://help-center.fattureincloud.it/help/articolo/159). Nel file che si scarica
c'è solo se lo si chiede con ``include_attachment``.

Nella specifica **non c'è** un indirizzo che riceva una FatturaPA già pronta:
chi lo chiama riceve un 404, qui come in produzione.

La specifica descrive ``sent`` con «The invoice was sent» e ``processing`` con
«The SDI is delivering the invoice to the customer»: una fattura consegnata a un
privato, che non risponde, qui resta ``sent``. È la lettura nostra. Nostra è anche
la scelta fra 403 e 404 per un'azienda che il token non vede: li elenca tutti e
due.
"""
from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import replace
from decimal import InvalidOperation
from typing import Any, ClassVar

from ...errors import EInvoiceError
from ...formats.fatturapa import FatturaPARenderer
from ...mock.days import fiscal_day
from ...mock.token import MockToken, base36
from ...models import Attachment
from ..ids import pack_number, unpack_number
from ..model import SimRequest, SimResponse, json_response, xml_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import COMMON_OPERATIONS, Plan
from .base import Limit, Service, Settings, Webhook, keep
from .fic_account import COUNTRIES, SELLER, vat_types_with
from .fic_inbox import INBOX_OPERATIONS, FicArrivals, FicInbox
from .fic_writer import Refused, formal_errors, invoice_of, said_totals, with_attributes, without_attachments
from .hub import _parts

__all__ = ["FattureInCloudService"]

_COMPANY = re.compile(r"/c/([^/]+)/")
_DOCUMENTS = re.compile(r"/c/(?P<company>[^/]+)/issued_documents/?$")
_DOCUMENT = re.compile(r"/c/(?P<company>[^/]+)/issued_documents/(?P<id>\d+)"
                       r"(?P<action>/e_invoice/(?:send|xml|error_reason))?/?$")
_ATTACHMENT = re.compile(r"/c/[^/]+/issued_documents/attachment/?$")
_ACTIONS = {("GET", None): "status", ("POST", "/e_invoice/send"): "confirm",
            ("GET", "/e_invoice/xml"): "xml", ("GET", "/e_invoice/error_reason"): "reason"}
#: Un pezzo del filtro ``q``: ``number = 107``, ``date = '2026-12-26'``.
_CONDITION = re.compile(r"(\w+)\s*=\s*(?:'([^']*)'|(\d+))")
#: Passo di SdI → ``ei_status``.
_WORDS = {"T0": "processing", "PEND": "processing", "ERR": "error", "NS": "discarded",
          "RC": "sent", "RC2": "sent", "MC": "not_delivered", "AT": "not_delivered",
          "NE+": "accepted", "NE-": "rejected", "DT": "no_response"}
_NOT_FOUND = "Risorsa non trovata"
_PER_PAGE = 50
_ATTACHABLE = frozenset(("pdf", "png", "gif", "jpg", "jpeg", "zip", "doc", "docx", "docm", "xls", "xlsx", "xlsm",
                         "xml"))
#: Quanti allegati caricati si tengono a mente.
_UPLOADS = 100


class FattureInCloudService(Service):
    shape = "fattureincloud"
    operations: ClassVar[tuple[str, ...]] = (
        *COMMON_OPERATIONS, "vat_types", "countries", "attachment", "xml", "confirm", "reason", *INBOX_OPERATIONS)
    #: Un file si scarica col suo indirizzo, senza il token.
    open_operations: ClassVar[tuple[str, ...]] = (*Service.open_operations, "file")
    documented_limits = (Limit((), 300, 300),)

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._inbox = FicInbox(self)
        self._vat_types = vat_types_with(settings.extra.get("vat_ids"))
        self._uploads: dict[str, Attachment] = {}

    @property
    def arrivals(self) -> FicArrivals:
        return self._inbox.arrivals

    def arrival_webhooks(self) -> list[Webhook]:
        return self._inbox.webhooks()

    def route(self, request: SimRequest) -> str | None:
        if _DOCUMENTS.search(request.path):
            return {"POST": "send", "GET": "lookup"}.get(request.method)
        if request.method == "POST" and _ATTACHMENT.search(request.path):
            return "attachment"
        found = _DOCUMENT.search(request.path)
        if found:
            return _ACTIONS.get((request.method, found["action"]))
        if request.method == "GET" and request.path.endswith("/company/info"):
            return "access"
        if request.method == "GET" and request.path.endswith("/info/vat_types"):
            return "vat_types"
        if request.method == "GET" and request.path.endswith("/info/detailed_countries"):
            return "countries"
        return self._inbox.route(request)

    def authorized(self, request: SimRequest) -> bool:
        return self.accepts_bearer(request)

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        response = json_response(
            {"error": {"message": message, "validation_result": None}, "extra": None}, status)
        return response.with_headers(**{
            "RateLimit-HourlyRemaining": "0", "RateLimit-HourlyLimit": "1000",
        }) if status == 429 else response

    @staticmethod
    def _invalid(message: str, result: dict[str, list[str]]) -> SimResponse:
        """Un 422 con ``validation_result``: il campo, o ``xml_errors``, e che cosa non va."""
        return json_response({"error": {"message": message, "validation_result": result}, "extra": None}, 422)

    def respond(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        company = _COMPANY.search(request.path)
        if company and self.authorized(request) and not self.accepts("company_id", company[1]):
            return self.error(403, "Il token non è abilitato a questa azienda")
        return super().respond(request, operation, plan)

    def account(self, request: SimRequest) -> SimResponse:
        """``getCompanyInfo``, coi campi che descrivono l'azienda."""
        company = _COMPANY.search(request.path)
        return json_response({"data": {"id": int(company[1]) if company and company[1].isdigit() else None,
                                       "name": SELLER.name, "email": None, "type": "company"}})

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation == "send":
            return self._create(request, plan)
        if operation == "attachment":
            return self._upload(request)
        if operation in INBOX_OPERATIONS:
            return self._inbox.answer(request, operation)
        if operation in ("vat_types", "countries"):
            return json_response({"data": self._vat_types if operation == "vat_types" else COUNTRIES})
        found = _DOCUMENT.search(request.path)
        document = self._find(found["id"]) if found else None
        if document is None:
            return self.error(404, _NOT_FOUND)
        if operation == "confirm":
            return self._send(request, document)
        if operation == "reason":
            return self._reason(document)
        if operation == "xml":
            return self._file(request, document)
        return json_response({"data": {**self._fields(document), "ei_status": self._status(document)}})

    # ── il documento ──────────────────────────────────────────────────
    def _upload(self, request: SimRequest) -> SimResponse:
        """Il gettone ha la forma dell'esempio nella specifica: un'impronta e il nome, in base64."""
        parts = {name: (part, content) for name, part, content in _parts(request)}
        if "attachment" not in parts:
            return self._invalid("Invalid request.", {"attachment": ["The attachment field is required."]})
        part, content = parts["attachment"]
        sent = part.get_filename() or ""
        if sent.rpartition(".")[2].lower() not in _ATTACHABLE:
            return self.error(422, "Extension not valid")
        name = parts["filename"][1].decode("utf-8", "replace") if "filename" in parts else sent
        mark = f"{hashlib.sha256(content).hexdigest()[:32]}/{name}"
        token = base64.urlsafe_b64encode(mark.encode("utf-8")).decode("ascii").rstrip("=")
        keep(self._uploads, token, Attachment(name, content, part.get_content_type()), _UPLOADS)
        return json_response({"data": {"attachment_token": token}})

    def _file(self, request: SimRequest, document: SimulatedDocument) -> SimResponse:
        """La FatturaPA. Un documento di un altro processo ha uno stato, ma il file no."""
        if not document.content:
            return self.error(404, _NOT_FOUND)
        whole = request.query.get("include_attachment", "").lower() in ("true", "1")
        return xml_response(document.content if whole else without_attachments(document.content))

    def _create(self, request: SimRequest, plan: Plan) -> SimResponse:
        data = request.json_object().get("data")
        if not isinstance(data, dict) or not data.get("type") or not data.get("entity"):
            return self.error(422, "Dati non validi: type ed entity sono obbligatori")
        try:
            invoice = invoice_of(data, len(self.network.documents) + 1, fiscal_day(self.network.now()),
                                 self._vat_types, self._uploads)
            totals = said_totals(invoice)
            if invoice.payments and totals["payments_sum"] != totals["amount_due"]:
                return json_response({"error": {
                    "message": "Il totale dei pagamenti non corrisponde al totale da pagare.",
                    "validation_result": None}, "extra": {"totals": totals}}, 422)
            rendered = FatturaPARenderer(progressivo_invio=self.progressive()).render(invoice)
            content = with_attributes(rendered.content, data)
        except Refused as exc:
            return self._invalid("Invalid request.", {exc.field: [str(exc)]})
        except (EInvoiceError, InvalidOperation, ValueError, TypeError, KeyError) as exc:
            return self.error(422, f"Dati non validi: {exc}")
        submission = self.network.submit(content, filename=rendered.filename, plan=plan, standard="fatturapa")
        stored = {**data, **{name: totals[name] for name in ("amount_net", "amount_vat", "amount_gross")}}
        stored.pop("attachment_token", None)  # «[Write Only]»
        document = self.network.remember(self._number(MockToken.decode(submission.provider_id)), submission, plan,
                                         data=stored, sent=False, formal=formal_errors(data))
        return json_response({"data": {**self._fields(document), "ei_status": "not_sent"}})

    def _number(self, token: MockToken) -> str:
        """Un identificativo libero: lo stato in 15 cifre, o 10 cifre qualunque."""
        seed = int(token.seed, 36)
        while True:
            key = self.network.ids.small_number() if self.settings.remembers else str(
                pack_number(replace(token, seed=base36(seed))))
            if key not in self.network.documents:
                return key
            seed += 1

    def _find(self, key: str) -> SimulatedDocument | None:
        return self.network.find(key, unpack_number(int(key), self.network.now()))

    @staticmethod
    def _fields(document: SimulatedDocument) -> dict[str, Any]:
        return {**document.notes.get("data", {}), "id": int(document.key)}

    def search(self, request: SimRequest) -> SimResponse:
        """``listIssuedDocuments`` col filtro ``q``: qui solo uguaglianze unite da ``and``."""
        wanted = {"type": request.query.get("type", "")}
        for piece in filter(None, re.split(r"\s+and\s+", request.query.get("q", "").strip())):
            found = _CONDITION.fullmatch(piece.strip())
            if found is None:
                return self.error(422, f"Il simulatore non legge il filtro {piece!r}")
            wanted[found[1]] = found[2] if found[2] is not None else found[3]
        documents = [d for d in self.network.documents.values()
                     if all(str(self._fields(d).get(name)) == value for name, value in wanted.items())]
        return json_response({
            "current_page": 1, "last_page": 1, "per_page": _PER_PAGE, "total": len(documents),
            "data": [{**self._fields(d), "ei_status": self._word(d, self.network.events(d)[-1].key)}
                     for d in documents[:_PER_PAGE]]})

    # ── l'invio e lo stato ────────────────────────────────────────────
    def _send(self, request: SimRequest, document: SimulatedDocument) -> SimResponse:
        errors = document.notes.get("formal")
        if errors:
            return self._invalid("Validation step 1", {"xml_errors": errors})
        options = request.json_object().get("options") or {}
        # ``dry_run``: «the e-invoice will not be sent to the SDI».
        if not options.get("dry_run"):
            document.notes["sent"] = True
        return json_response({"data": {
            "name": "CARICATO", "date": f"{self.network.now():%Y-%m-%d %H:%M:%S}"}})

    @staticmethod
    def _word(document: SimulatedDocument, step: str) -> str:
        return _WORDS.get(step, "processing") if document.notes.get("sent", True) else "not_sent"

    def _status(self, document: SimulatedDocument) -> str:
        if not document.notes.get("sent", True):
            return "not_sent"  # senza contare una lettura: a SdI non c'è ancora niente
        return self._word(document, self.network.read(document)[-1].key)

    def _reason(self, document: SimulatedDocument) -> SimResponse:
        errors, last = document.submission.blocking, self.network.events(document)[-1]
        return json_response({"data": {
            "reason": errors[0].message if errors else None, "solution": errors[0].hint if errors else None,
            "code": errors[0].code if errors else None, "ei_status": self._word(document, last.key),
            "date": last.at.isoformat()}})

    # ── le notifiche ──────────────────────────────────────────────────
    def webhooks(self, document: SimulatedDocument) -> list[Webhook]:
        """«È cambiato lo stato»: la notifica porta solo l'identificativo, lo
        stato si legge."""
        if not document.notes.get("sent"):
            return []
        hooks = []
        for event in self.network.notified(document):
            payload = {
                "id": f"{document.key}:{event.key}", "source": "https://api-v2.fattureincloud.it",
                "specversion": "1.0", "subject": "company:1",
                "type": "it.fattureincloud.webhooks.issued_documents.e_invoices.status_update",
                "time": event.at.isoformat(timespec="seconds"), "datacontenttype": "application/json",
                "data": {"ids": [int(document.key)]}}
            hooks.append(self.webhook(document, event, payload,
                                      {"Content-Type": "application/cloudevents+json"}))
        return hooks
