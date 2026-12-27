"""Ciò che riceve Fatture in Cloud simulata: le fatture da registrare e quelle registrate.

La forma viene dalla specifica pubblica
(https://github.com/fattureincloud/openapi-fattureincloud, 2.1.8, letta il 2026-12-26) e dalle
pagine della documentazione, stessa data: le forme (…/docs/basics/customize-response/), i filtri
e l'ordine (…/docs/basics/filter-results/queries/, …/docs/basics/sort-results/), i documenti da
registrare (…/docs/guides/pending-documents/), gli eventi (…/docs/webhooks/notification-types/),
gli indirizzi dei file, che valgono sette giorni (…/blog/url-expiration/).

La fattura d'esempio del lunedì è da registrare, le altre sono già registrate. Un file che non
si legge resta da registrare, col suo ``import_error``.

Sono nostri, perché la documentazione non li dice: che cosa porta la forma ``fic_view`` oltre ai
due campi che nomina (qui tutto), i campi di un documento da registrare forma per forma, il
servizio che consegna i file e i suoi rifiuti (400 a chi gli manda il token, 403 a un indirizzo
scaduto).
"""
from __future__ import annotations

import hashlib
import operator
import re
from datetime import date, datetime, timedelta
from operator import itemgetter
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

from ..._clock import european_clock
from ...enums import DocumentType
from ...signer import is_p7m
from ...transport._address import SIMULATOR_DOMAIN
from ..arrivals import ARRIVAL_MARK, Arrivals, SimulatedArrival
from ..model import SimRequest, SimResponse, json_response, text_response
from ..network import SimulatedNetwork
from .base import Settings, Webhook

if TYPE_CHECKING:
    from .fattureincloud import FattureInCloudService

__all__ = ["INBOX_OPERATIONS", "FicInbox"]

#: L'elenco, un documento, il suo file.
INBOX_OPERATIONS = ("inbox", "document", "file")
_LIST = re.compile(r"/c/[^/]+/received_documents(?P<pending>/pending)?/?$")
_DOCUMENT = re.compile(r"/c/[^/]+/received_documents/(?P<pending>pending/)?(?P<id>\d+)/?$")
_FILE = re.compile(r"/attachments/(?P<id>\d+)/[^/]+$")
_PENDING = "pending/"
#: I tipi delle due sezioni.
_TYPES = {True: ("agyo", "mail", "browser"),
          False: ("expense", "passive_credit_note", "passive_delivery_note", "self_invoice")}
_FIELDSETS = ("basic", "detailed", "fic_view")
_BASIC = ("id", "type", "description", "entity", "date", "next_due_date", "amount_net", "amount_vat",
          "amount_gross", "url", "is_marked")
#: I due campi che «need fic_view fieldset».
_ONLY_THERE = ("ei_reception_date", "is_from_pending_expenses")
#: I campi su cui si può filtrare e ordinare un elenco di documenti registrati.
_SORTABLE = ("id", "category", "entity.id", "entity.name", "date", "next_due_date", "amount_gross", "amount_net",
             "amount_vat", "created_at", "updated_at")
_FILTERABLE = (*_SORTABLE, "type", "description", "invoice_number")
_CONDITION = re.compile(r"(?P<field>[\w.]+)\s*(?P<op>>=|<=|<>|!=|=|>|<)\s*(?:'(?P<text>[^']*)'|(?P<number>[\d.]+))")
_COMPARE = {">=": operator.ge, "<=": operator.le, "<>": operator.ne, "!=": operator.ne, "=": operator.eq,
            ">": operator.gt, "<": operator.lt}
#: Un indirizzo smette di funzionare sette giorni dopo che lo si è chiesto.
_LINK_LIFE = timedelta(days=7)
#: Il numero di una fattura d'esempio: 15 cifre, le ultime otto sono il giorno.
_SAMPLE = re.compile(r"9000000(\d{8})")
_EVENT = "it.fattureincloud.webhooks.received_documents"


class FicArrivals(Arrivals):
    """Le fatture arrivate su Fatture in Cloud, col loro numero. ``pending/`` davanti dice che
    sono da registrare."""

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network, self._called)

    def _called(self, key: str, content: bytes, at: datetime) -> str:
        day = key.removeprefix(ARRIVAL_MARK)
        if not re.fullmatch(r"\d{8}", day):
            readable = SimulatedArrival(key, content, "", at).invoice is not None
            return f"{'' if readable else _PENDING}{self._network.ids.digits()}"
        waiting = date.fromisoformat(day).weekday() == 0
        return f"{_PENDING if waiting else ''}9000000{day}"

    def find(self, key: str) -> SimulatedArrival | None:
        sample = _SAMPLE.fullmatch(key.removeprefix(_PENDING))
        found = super().find(f"{ARRIVAL_MARK}{sample[1]}" if sample else key)
        return found if found and found.key == key else None


class FicInbox:
    """La parte di :class:`~.fattureincloud.FattureInCloudService` che riceve."""

    def __init__(self, service: FattureInCloudService) -> None:
        self.arrivals = FicArrivals(service.settings, service.network)
        self._service = service
        self._network = service.network

    @staticmethod
    def route(request: SimRequest) -> str | None:
        """Quale delle :data:`INBOX_OPERATIONS` è questa richiesta."""
        if request.method != "GET":
            return None
        for pattern, operation in ((_LIST, "inbox"), (_DOCUMENT, "document"), (_FILE, "file")):
            if pattern.search(request.path):
                return operation
        return None

    def answer(self, request: SimRequest, operation: str) -> SimResponse:
        return {"inbox": self._listing, "document": self._document, "file": self._file}[operation](request)

    def _invalid(self, why: str) -> SimResponse:
        return self._service.error(422, f"Dati non validi: {why}")

    # ── l'elenco ──────────────────────────────────────────────────────
    def _listing(self, request: SimRequest) -> SimResponse:
        found = _LIST.search(request.path)
        pending = bool(found and found["pending"])
        asked = request.query
        page, size = asked.get("page", "1"), asked.get("per_page", "5")
        if asked.get("type") not in _TYPES[pending]:
            return self._invalid("type è obbligatorio")
        if not page.isdigit() or not size.isdigit() or int(page) < 1 or not 1 <= int(size) <= 100:
            return self._invalid("page, per_page")
        if asked.get("fieldset", "basic") not in _FIELDSETS:
            return self._invalid("fieldset")
        rows = [self._told(arrival, request) for arrival in self.arrivals.all()
                if arrival.key.startswith(_PENDING) == pending]
        rows = [row for row in rows if row["type"] == asked["type"]]
        if not pending:
            try:
                rows = _sorted(_filtered(rows, asked.get("q", "")), asked.get("sort", ""))
            except ValueError as exc:
                return self._invalid(str(exc))
        shaped = [_shaped(row, asked.get("fieldset", "basic"), pending) for row in rows]
        return json_response(_paged(shaped, int(page), int(size)))

    # ── un documento ──────────────────────────────────────────────────
    def _document(self, request: SimRequest) -> SimResponse:
        found = _DOCUMENT.search(request.path)
        arrival = self.arrivals.find(f"{found['pending'] or ''}{found['id']}") if found else None
        fieldset = request.query.get("fieldset", "detailed")
        if arrival is None:
            return self._service.error(404, "Risorsa non trovata")
        if fieldset not in _FIELDSETS:
            return self._invalid("fieldset")
        pending = arrival.key.startswith(_PENDING)
        return json_response({"data": _shaped(self._told(arrival, request), fieldset, pending)})

    def _told(self, arrival: SimulatedArrival, request: SimRequest) -> dict[str, Any]:
        """Tutto ciò che si sa di un documento, coi nomi della sua sezione."""
        invoice, at = arrival.invoice, _written(arrival.at)
        pending = arrival.key.startswith(_PENDING)
        kind = "passive_credit_note" if invoice and invoice.document_type is DocumentType.CREDIT_NOTE else "expense"
        gross = invoice.total_document() if invoice else None
        vat = invoice.tax_total() if invoice else None
        day = invoice.date.isoformat() if invoice else None
        seller = invoice.seller if invoice else None
        told: dict[str, Any] = {
            "id": int(arrival.key.removeprefix(_PENDING)), "type": "agyo" if pending else kind, "date": day,
            "amount_net": float(gross - vat) if gross is not None and vat is not None else None,
            "amount_vat": float(vat) if vat is not None else None,
            "amount_gross": float(gross) if gross is not None else None,
            "currency": {"id": invoice.currency if invoice else "EUR", "exchange_rate": "1.00000", "symbol": "€"},
            "category": None, "payments_list": [], "attachment_url": self._link(arrival, request)}
        if pending:
            return {**told, "subject": None, "filename": arrival.filename, "document_type": kind,
                    "supplier_name": seller.display_name() if seller else None, "cost_center": None,
                    "other_attachments": None, "emssion_date": day, "extracted_data": None, "created_at": at,
                    "invoice_number": invoice.number if invoice else None,
                    "import_error": None if invoice else "Il file non è una FatturaPA che si legge"}
        return {**told, "description": "", "next_due_date": None, "is_marked": False, "is_detailed": False,
                "entity": {"id": None, "name": seller.display_name(), "vat_number": seller.vat_number,
                           "tax_code": seller.tax_code} if seller else None,
                "invoice_number": invoice.number if invoice else None, "items_list": None,
                "attachment_preview_url": None, "e_invoice": True, "extra_data": None, "created_at": at,
                "updated_at": at, "ei_reception_date": at, "is_from_pending_expenses": False}

    # ── il file ───────────────────────────────────────────────────────
    def _link(self, arrival: SimulatedArrival, request: SimRequest) -> str:
        """L'indirizzo del file: su un altro host, e per sette giorni."""
        here = request.host or request.header("Host")
        # Dietro una porta i file li dà il simulatore stesso.
        origin = f"https://attachments.{SIMULATOR_DOMAIN}" if here.endswith(SIMULATOR_DOMAIN) else f"http://{here}"
        number, until = arrival.key.removeprefix(_PENDING), str(int((self._network.now() + _LINK_LIFE).timestamp()))
        return (f"{origin}/attachments/{number}/{quote(arrival.filename, safe='')}?"
                + urlencode({"expires": until, "signature": self._signature(number, until)}))

    def _signature(self, number: str, until: str) -> str:
        return hashlib.sha256(f"{id(self)}:{number}:{until}".encode()).hexdigest()

    def _file(self, request: SimRequest) -> SimResponse:
        """Il file, a chi ha l'indirizzo giusto."""
        found, until = _FILE.search(request.path), request.query.get("expires", "")
        number = found["id"] if found else ""
        if request.header("Authorization"):
            return text_response("Simulatore: qui il token non si manda.", 400)
        if request.query.get("signature") != self._signature(number, until) or (
                int(until) < self._network.now().timestamp()):
            return text_response("L'indirizzo è scaduto.", 403)
        arrival = self.arrivals.find(number) or self.arrivals.find(f"{_PENDING}{number}")
        if arrival is None:
            return text_response("Il file non c'è.", 404)
        return SimResponse(200, {"Content-Type": "application/pkcs7-mime" if is_p7m(arrival.content)
                                 else "application/xml"}, arrival.content)

    # ── le notifiche ──────────────────────────────────────────────────
    def webhooks(self) -> list[Webhook]:
        """Una notifica per documento, nel modo «structured»: c'è una fattura da registrare, o
        un documento è stato registrato."""
        return [self._announced(arrival) for arrival in self.arrivals.all()]

    def _announced(self, arrival: SimulatedArrival) -> Webhook:
        pending, number = arrival.key.startswith(_PENDING), arrival.key.removeprefix(_PENDING)
        event = "e_invoices.receive" if pending else "create"
        payload = {
            "id": f"{number}:{event}", "source": "https://api-v2.fattureincloud.it", "specversion": "1.0",
            "type": f"{_EVENT}.{event}", "subject": "company:1",
            "time": european_clock(arrival.at, 1).isoformat(timespec="seconds"),
            "datacontenttype": "application/json", "data": {"ids": [int(number)]}}
        return self._service.hook(arrival.key, event, arrival.at, payload,
                                  {"Content-Type": "application/cloudevents+json"})


def _written(when: datetime) -> str:
    """Un istante come lo scrive Fatture in Cloud: qui sull'orologio italiano."""
    return f"{european_clock(when, 1):%Y-%m-%d %H:%M:%S}"


def _shaped(row: dict[str, Any], fieldset: str, pending: bool) -> dict[str, Any]:
    """Il documento coi soli campi della forma chiesta."""
    if fieldset == "basic":
        return {name: value for name, value in row.items() if name in _BASIC}
    if fieldset == "detailed" and not pending:
        return {name: value for name, value in row.items() if name not in _ONLY_THERE}
    return row


def _value(row: dict[str, Any], field: str) -> Any:
    name, _, inner = field.partition(".")
    found = row.get(name)
    return found.get(inner) if inner and isinstance(found, dict) else found


def _filtered(rows: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """Il filtro ``q``: qui solo confronti uniti da ``and``.

    :raises ValueError: un campo che non si filtra, o una condizione che non si legge.
    """
    for piece in filter(None, re.split(r"\s+and\s+", query.strip())):
        found = _CONDITION.fullmatch(piece.strip())
        if found is None or found["field"] not in _FILTERABLE:
            raise ValueError(f"q non si legge: {piece!r}")
        compare, wanted = _COMPARE[found["op"]], found["text"]
        if wanted is not None:
            rows = [row for row in rows if compare(str(_value(row, found["field"]) or ""), wanted)]
        else:
            rows = [row for row in rows if compare(float(_value(row, found["field"]) or 0), float(found["number"]))]
    return rows


def _sorted(rows: list[dict[str, Any]], order: str) -> list[dict[str, Any]]:
    """:raises ValueError: un campo su cui non si ordina."""
    for field in reversed([name.strip() for name in order.split(",") if name.strip()]):
        name = field.removeprefix("-")
        if name not in _SORTABLE:
            raise ValueError(f"sort non conosce {name!r}")
        ranked = [((_value(row, name) is None, _value(row, name)), row) for row in rows]
        rows = [row for _rank, row in sorted(ranked, key=itemgetter(0), reverse=field.startswith("-"))]
    return rows


def _paged(rows: list[dict[str, Any]], page: int, size: int) -> dict[str, Any]:
    """Una pagina, coi campi che la descrivono."""
    first, last_page = (page - 1) * size, max(1, -(-len(rows) // size))
    shown = rows[first:first + size]
    return {
        "current_page": page, "data": shown, "first_page_url": "page=1", "from": first + 1 if shown else None,
        "last_page": last_page, "last_page_url": f"page={last_page}",
        "next_page_url": f"page={page + 1}" if page < last_page else None, "path": "received_documents",
        "per_page": size, "prev_page_url": f"page={page - 1}" if page > 1 else None,
        "to": first + len(shown) if shown else None, "total": len(rows)}
