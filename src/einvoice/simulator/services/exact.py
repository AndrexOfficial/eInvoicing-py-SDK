"""Exact Online, API REST v1: le voci dell'azienda, il cliente, la fattura aperta, la stampa che la registra e la manda.

Percorsi e campi sono quelli di https://start.exactonline.nl/docs/HlpRestAPIResources.aspx, letta il 2026-12-26. Che
cosa si può chiedere e scrivere sta in :mod:`._exact_query`; che cosa ha l'azienda, e che cosa una fattura rifiuta, in
:mod:`._exact_account`.

L'azienda consueta dà il numero appena la fattura nasce, e non ha clienti; accanto ai suoi codici ha quelli che chi
chiama nomina in ``extra`` (registro, IVA, articoli, condizioni di pagamento). ``extra={"simulated_account": {...}}``
la cambia: gli elenchi si danno interi (``journals``, ``vat_codes``, ``items``, ``units``, ``conditions``,
``accounts``), di ``company`` i soli campi che cambiano (``{"VATNumber": "NL…"}``), e poi ``numbering``
(``"printing"``: il numero arriva con la stampa), ``next_number``, ``division``, ``peppol: False`` (mai attivato) e
``description_limit`` (quanti caratteri tiene una descrizione). Così si prova la propria azienda.

Sono nostri, perché le pagine non li dicono: un 500 per ciò che la fattura rifiuta e un 400 per una richiesta che non si
legge, il testo degli errori, di ``…CreationSuccess`` e di ``InvoiceStatusInformation``, ``Retry-After`` accanto alle
intestazioni dei limiti, il rifiuto di una seconda stampa.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from datetime import date
from decimal import InvalidOperation
from typing import Any
from urllib.parse import quote, unquote, urlencode

from ...countries import renderer_for_country
from ...errors import EInvoiceError
from ...formats.base import RenderedDocument
from ...mock.days import fiscal_day
from ...transport.base import STATUS_ERROR, STATUS_NOT_DELIVERED, STATUS_REJECTED
from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse, json_response, text_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import Fault, Plan
from . import _exact_account as company
from ._exact_query import ACCOUNTS, ATTACHMENTS, DIVISIONS, DOCUMENTS, FIELDS, INVOICES, ITEMS, LINES, PRINTED, picked
from .base import Settings, keep
from .hub import HubService

__all__ = ["ExactService"]

#: Risorsa → la voce dell'azienda.
_LISTS = {"financial/Journals": "journals", "vat/VATCodes": "vat_codes", ITEMS: "items", "logistics/Units": "units",
          "cashflow/PaymentConditions": "conditions", ACCOUNTS: "accounts"}
_CALLS = {
    **{("GET", resource): name for resource, name in _LISTS.items()}, ("GET", "Me"): "me", ("GET", DIVISIONS): "access",
    ("POST", ACCOUNTS): "account", ("POST", INVOICES): "send", ("GET", INVOICES): "lookup", ("GET", LINES): "lines",
    ("PUT", INVOICES): "edit", ("DELETE", INVOICES): "discard", ("POST", PRINTED): "print",
    ("GET", DOCUMENTS): "documents", ("GET", ATTACHMENTS): "attachments"}
_PLACE = re.compile(r"/api/v1/(?P<division>[^/]+)/(?P<resource>[A-Za-z]+(?:/[A-Za-z]+)?)(?:\(guid'(?P<key>[^']+)'\))?$")
_FILE = "/docs/SysAttachment.aspx"
_ONE_INVOICE, _GUID = re.compile(r"InvoiceID eq guid'[^']+'"), re.compile(r"guid'([^']+)'")
#: Le voci di una pagina.
_PAGE = 60
#: Come si manda: l'inizio dei campi che rispondono, il campo che lo chiede, ``InvoicingMethod`` di una scheda.
_WAYS = (("Peppol", "SendInvoiceViaPeppol", 32), ("Email", "SendEmailToCustomer", 2),
         ("PostboxMessage", "SendInvoiceToCustomerPostbox", 4))
#: Ciò da cui Exact ricava l'indirizzo Peppol di un cliente.
_IDENTIFIERS = ("PeppolIdentifier", "VATNumber", "ChamberOfCommerce", "OINNumber", "GlnNumber")
_WRONG = frozenset({STATUS_REJECTED, STATUS_ERROR, STATUS_NOT_DELIVERED})
_PDF = b"%PDF-1.4\n%%EOF\n"


class ExactService(HubService):
    """Le chiamate di Exact Online; l'accesso col token è quello di ogni hub."""

    operations = (  # type: ignore[assignment]
        *HubService.operations, *_LISTS.values(), "me", "account", "lines", "edit", "discard", "print", "documents",
        "attachments")

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._account = company.account_with(settings.extra.get("simulated_account") or {}, settings.extra)
        #: Le fatture eliminate: il loro identificativo dice ancora com'erano.
        self._gone: dict[str, bool] = {}
        #: Documento → fattura, e allegato → fattura e tipo di file.
        self._papers: dict[str, str] = {}
        self._files_of: dict[str, tuple[str, str]] = {}

    def route(self, request: SimRequest) -> str | None:
        if request.method == "GET" and request.path.endswith(_FILE):
            return "file"
        found = _PLACE.search(unquote(request.path))
        if found is None or bool(found["key"]) != (request.method in ("PUT", "DELETE")):
            return None
        operation = _CALLS.get((request.method, found["resource"]))
        one = operation == "lookup" and _ONE_INVOICE.fullmatch(request.query.get("$filter", ""))
        return "status" if one else operation

    def _division(self, request: SimRequest) -> str:
        found = _PLACE.search(unquote(request.path))
        return found["division"] if found else ""

    def private_parts(self, request: SimRequest) -> tuple[str, ...]:
        return tuple({self._division(request)} - {"", "current"})

    # ── le risposte ───────────────────────────────────────────────────
    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        super().error(status, message, operation=operation)  # ricorda che un accesso è stato rifiutato
        return json_response({"error": {"code": "", "message": {"lang": "", "value": message}}}, status)

    def refuse(self, fault: Fault, operation: str) -> SimResponse:
        return _with_limits(super().refuse(fault, operation))

    def limited(self, wait: int, operation: str) -> SimResponse:
        return _with_limits(super().limited(wait, operation))

    def respond(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        """Chi non chiede JSON riceve XML, e un'azienda risponde solo a chi la vede."""
        if operation != "file" and self.authorized(request):
            if request.header("Accept").lower() != "application/json":
                return text_response("<feed/>", mime="application/atom+xml")
            if operation not in ("me", "access") and not self._sees(self._division(request)):
                return self.error(403, "Simulatore: chi ha dato il token non vede questa azienda")
            if request.method in ("POST", "PUT") and not request.json_object():
                return self.error(400, "Simulatore: il corpo non è un oggetto JSON")
        return super().respond(request, operation, plan)

    def _sees(self, division: str) -> bool:
        ours = self._account["division"]
        return self.accepts("company_id", division) and ours in (None, division, int(division))

    def _listed(self, request: SimRequest, resource: str, entries: Iterable[Mapping[str, Any]]) -> SimResponse:
        """Le voci chieste, una pagina per volta."""
        start = int(request.query.get("$skiptoken") or 0)
        try:
            found = picked(resource, request.query, entries)
        except ValueError as exc:
            return self.error(400, f"Simulatore: {exc}")
        answer: dict[str, Any] = {"results": found[start:start + _PAGE]}
        if len(found) > start + _PAGE:
            following = urlencode({**request.query, "$skiptoken": start + _PAGE}, quote_via=quote)
            answer["__next"] = f"https://{request.host}{request.path}?{following}"
        return json_response({"d": answer})

    @staticmethod
    def _saved(resource: str, entry: Mapping[str, Any]) -> SimResponse:
        return json_response({"d": {name: entry.get(name) for name in FIELDS[resource]}}, 201)

    def account(self, request: SimRequest) -> SimResponse:
        number = int(self._account["division"] or self._division(request))
        return self._listed(request, DIVISIONS, [{**self._account["company"], "Code": number}])

    def search(self, request: SimRequest) -> SimResponse:
        return self._listed(request, INVOICES, [self._header(one, read=False)
                                                for one in self.network.documents.values()])

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation == "send":
            return self._create(request, plan)
        if operation in _LISTS.values():
            resource = next(place for place, name in _LISTS.items() if name == operation)
            return self._listed(request, resource, self._account[operation])
        calls: dict[str, Callable[[SimRequest], SimResponse]] = {
            "me": self._me, "account": self._new_customer, "status": self._status, "lines": self._lines,
            "edit": self._edit, "discard": self._discard, "print": self._print, "documents": self._documents,
            "attachments": self._attachments, "file": self._download}
        return calls[operation](request) if operation in calls else self.error(404, "Simulatore: indirizzo sconosciuto")

    def _me(self, request: SimRequest) -> SimResponse:
        number = int(self._account["division"] or self.settings.credentials.get("company_id") or 0)
        return self._listed(request, "current/Me", [{"CurrentDivision": number}])

    def _new_customer(self, request: SimRequest) -> SimResponse:
        body = request.json_object()
        why = company.why_no_customer(body)
        if why:
            return self.error(500, f"Simulatore: {why}")
        self._account["accounts"].append(company.customer_with(body, self._account))
        return self._saved(ACCOUNTS, self._account["accounts"][-1])

    # ── la fattura ────────────────────────────────────────────────────
    def _named(self, key: str) -> SimulatedDocument | None:
        return None if key in self._gone else self.find(key)

    def _asked(self, request: SimRequest) -> list[SimulatedDocument]:
        """Le fatture nominate nel filtro, anche di un altro processo."""
        return [found for key in _GUID.findall(request.query.get("$filter", "")) if (found := self._named(key))]

    def _header(self, document: SimulatedDocument, *, read: bool) -> dict[str, Any]:
        """La testata. Di una fattura creata da un altro processo si sa che è registrata, e com'è andata."""
        header = document.notes.get("header") or {"InvoiceID": document.key, "Status": company.BOOKED}
        return {**header, "InvoiceStatusInformation": self._trouble(document, read=read) or None}

    def _trouble(self, document: SimulatedDocument, *, read: bool = False) -> str:
        """Perché con Peppol non è arrivata; vuoto se è arrivata, o se non è partita da lì."""
        if document.notes.get("way", "Peppol") != "Peppol":
            return ""
        events = self.network.read(document) if read else self.network.events(document)
        return events[-1].message if events[-1].status in _WRONG else ""

    def _status(self, request: SimRequest) -> SimResponse:
        return self._listed(request, INVOICES, [self._header(one, read=True) for one in self._asked(request)])

    def _lines(self, request: SimRequest) -> SimResponse:
        return self._listed(request, LINES, [
            line for one in self._asked(request) for line in one.notes.get("lines", ())])

    def _written(self, header: Mapping[str, Any], lines: Iterable[Mapping[str, Any]]) -> RenderedDocument | SimResponse:
        """Il file che Exact scrive, o il rifiuto di ciò che non sa scrivere."""
        try:
            return renderer_for_country(self._account["company"]["Country"]).render(
                company.invoice_from(header, lines, self._account))
        except (EInvoiceError, InvalidOperation, ValueError, TypeError, KeyError) as exc:
            return self.error(500, f"Simulatore: {exc}")

    def _next_number(self) -> int:
        number = int(self._account["next_number"])
        self._account["next_number"] = number + 1
        return number

    def _create(self, request: SimRequest, plan: Plan) -> SimResponse:
        body = request.json_object()
        why = company.why_not(body, self._account)
        if why:
            return self.error(500, f"Simulatore: {why}")
        header, lines = company.stored(body, self._account, fiscal_day(self.network.now()))
        written = self._written(header, lines)
        if isinstance(written, SimResponse):
            return written
        document = self.remember(written.content, written.filename, plan, standard="ubl", header=header, lines=lines,
                                 country=str(self._account["company"]["Country"]), way="")
        header |= {"InvoiceID": document.key,
                   "InvoiceNumber": self._next_number() if self._account["numbering"] == "entry" else None}
        for place, line in enumerate(lines, 1):
            line |= {"InvoiceID": document.key, "ID": company.name_for(document.key, place)}
        return self._saved(INVOICES, header)

    def _open(self, request: SimRequest) -> SimulatedDocument | SimResponse:
        """La fattura aperta nominata nel percorso, o perché non si tocca."""
        found = _PLACE.search(unquote(request.path))
        document = self._named(found["key"]) if found else None
        if document is None:
            return self.error(404, "Simulatore: la fattura non esiste")
        if self._header(document, read=False)["Status"] == company.BOOKED:
            return self.error(500, "Simulatore: la fattura è registrata, e non cambia più")
        return document

    def _edit(self, request: SimRequest) -> SimResponse:
        document, body = self._open(request), request.json_object()
        if isinstance(document, SimResponse):
            return document
        why = company.why_not(body, self._account, changing=True)
        if why:
            return self.error(500, f"Simulatore: {why}")
        header: dict[str, Any] = document.notes["header"]
        header.update(body)
        header.update({name: company.dated(date.fromisoformat(body[name])) for name in ("DueDate", "OrderDate")
                       if name in body})
        return SimResponse(204)

    def _discard(self, request: SimRequest) -> SimResponse:
        document = self._open(request)
        if isinstance(document, SimResponse):
            return document
        keep(self._gone, document.key, True)
        del self.network.documents[document.key]
        return SimResponse(204)

    # ── la stampa ─────────────────────────────────────────────────────
    def _print(self, request: SimRequest) -> SimResponse:
        """Registra la fattura, ne scrive il documento e la manda. Una registrata non si riapre."""
        body = request.json_object()
        why, document = company.why_not_printed(body), self._named(str(body.get("InvoiceID") or ""))
        if why or document is None:
            return self.error(500, f"Simulatore: {why or 'la fattura non esiste'}")
        header = {**self._header(document, read=False)}
        if header["Status"] == company.BOOKED:
            return self.error(500, "Simulatore: la fattura è già registrata")
        day = date.fromisoformat(body["InvoiceDate"]) if "InvoiceDate" in body else fiscal_day(self.network.now())
        header |= {"InvoiceDate": company.dated(day), "Status": company.BOOKED,
                   "InvoiceNumber": header["InvoiceNumber"] or self._account["next_number"]}
        written = self._written(header, document.notes["lines"])
        if isinstance(written, SimResponse):
            return written
        if document.notes["header"]["InvoiceNumber"] is None:
            self._next_number()
        document.submission.content, document.notes["header"] = written.content, header
        created = f"Created: Document + Attachment - Invoice number: {header['InvoiceNumber']}"
        return json_response({"d": {"InvoiceID": document.key, "Document": self._paper(document),
                                    "DocumentCreationSuccess": created, **self._delivered(body, document)}}, 201)

    def _delivered(self, body: Mapping[str, Any], document: SimulatedDocument) -> dict[str, str]:
        """Ciò che la stampa dice di ogni modo in cui la fattura doveva partire."""
        customer = company.entry_in(self._account["accounts"], "ID", document.notes["header"]["InvoiceTo"])
        ways = [way for way, flag, _method in _WAYS if body.get(flag)] or [
            way for way, _flag, method in _WAYS if body.get("SendOutputBasedOnAccount") and customer.get(
                "InvoicingMethod") == method]
        told = {}
        for way in ways:
            why = self._unreachable(way, customer)
            if not why:
                document.notes["way"] = document.notes["way"] or way
                why = self._trouble(document) if way == "Peppol" else ""
            told[f"{way}Creation{'Error' if why else 'Success'}"] = why or (
                f"Sent - Invoice number: {document.notes['header']['InvoiceNumber']}")
        return told

    def _unreachable(self, way: str, customer: Mapping[str, Any]) -> str:
        checks = (
            (way == "Peppol" and not self._account["peppol"], "Simulatore: Peppol non è attivo in questa azienda"),
            (way == "Peppol" and not any(customer.get(name) for name in _IDENTIFIERS),
             "Simulatore: il cliente non ha un identificativo Peppol"),
            (way == "Email" and not customer.get("Email"), "Simulatore: il cliente non ha un indirizzo email"))
        return next((why for wrong, why in checks if wrong), "")

    # ── i documenti ───────────────────────────────────────────────────
    def _paper(self, document: SimulatedDocument) -> str:
        """Il documento di una fattura registrata."""
        guid = TEXT_MARK + company.name_for("document", document.key)
        keep(self._papers, guid, document.key)
        return guid

    def _documents(self, request: SimRequest) -> SimResponse:
        booked = [one for one in self._asked(request) if self._header(one, read=False)["Status"] == company.BOOKED]
        return self._listed(request, DOCUMENTS, [
            {"ID": self._paper(one), "FinancialTransactionEntryID": one.key,
             "SalesInvoiceNumber": self._header(one, read=False).get("InvoiceNumber")} for one in booked])

    def _attachments(self, request: SimRequest) -> SimResponse:
        """Il PDF, e l'XML di ciò che è partito con Peppol."""
        entries = []
        for guid in _GUID.findall(request.query.get("$filter", "")):
            document = self._named(self._papers.get(guid, ""))
            if document is None:
                continue
            for kind in ("pdf", "xml") if document.content and document.notes.get("way") == "Peppol" else ("pdf",):
                place = TEXT_MARK + company.name_for(guid, kind)
                keep(self._files_of, place, (document.key, kind))
                entries.append({"ID": place, "Document": guid, "FileName": f"SalesInvoice.{kind}",
                                "Url": f"https://{request.host}{_FILE}?ID={place}"})
        return self._listed(request, ATTACHMENTS, entries)

    def _download(self, request: SimRequest) -> SimResponse:
        """Il file, se lo si chiede con ``Download=1``; altrimenti la pagina che lo mostra."""
        key, kind = self._files_of.get(request.query.get("ID", ""), ("", ""))
        document = self._named(key)
        if document is None:
            return self.error(404, "Simulatore: l'allegato non esiste")
        if request.query.get("Download") != "1":
            return text_response("<html><body>Exact Online</body></html>")
        if kind == "xml":
            return SimResponse(200, {"Content-Type": "text/xml"}, document.content)
        return SimResponse(200, {"Content-Type": "application/pdf"}, _PDF)


def _with_limits(response: SimResponse) -> SimResponse:
    """Le intestazioni che dicono quante chiamate restano in questo minuto."""
    if response.status != 429:
        return response
    return response.with_headers(X_RateLimit_Minutely_Limit="60", X_RateLimit_Minutely_Remaining="0")
