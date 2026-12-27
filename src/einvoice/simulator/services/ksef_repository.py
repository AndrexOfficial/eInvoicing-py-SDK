"""L'archivio di KSeF visto da un'azienda: le fatture che le hanno mandato e le sue.

``POST /invoices/query/metadata`` e ``GET /invoices/ksef/{numero}``, dall'OpenAPI
2.11.0-te letta il 2026-12-26. La ricerca applica i limiti documentati: periodo di 100
giorni al massimo, pagine da 10 a 250 voci, istanti col fuso.

Il momento fino a cui l'elenco è completo (``permanentStorageHwmDate``) qui è un minuto
fa; nel vero KSeF non è scritto quanto resta indietro.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any

from ...errors import EInvoiceError
from ...models import Invoice
from ...parsing import parse_invoice
from ..arrivals import Arrivals
from ..model import SimRequest, SimResponse, json_response, xml_response
from ..network import SimulatedNetwork
from .base import Settings
from .ksef_files import Faktura, ksef_number, number_of, read_faktura
from .ksef_keys import sha256_base64

__all__ = ["AHEAD", "KsefRepository", "Search", "Stored"]

_BUYER, _SELLER = "Subject2", "Subject1"
_ROLES = (_SELLER, _BUYER, "Subject3", "SubjectAuthorized")
_LONGEST, _SETTLING = timedelta(days=100), timedelta(minutes=1)
#: Quanto passa fra il numero e il salvataggio definitivo.
_STORING = timedelta(seconds=1)
#: ``RodzajFaktury`` del file → ``invoiceType`` dell'elenco.
_KINDS = {"VAT": "Vat", "ZAL": "Zal", "KOR": "Kor", "ROZ": "Roz", "UPR": "Upr", "KOR_ZAL": "KorZal",
          "KOR_ROZ": "KorRoz"}

#: Il periodo comincia dove l'elenco non è ancora completo.
AHEAD = ("Parametr dateRange.from jest późniejszy niż PermanentStorageHwmDate przy włączonym "
         "restrictToPermanentStorageHwmDate.")

#: Come il servizio rifiuta: il codice di KSeF e i suoi dettagli.
_Refuse = Callable[..., SimResponse]


@dataclass(frozen=True)
class Stored:
    """Una fattura in archivio."""

    number: str
    content: bytes
    faktura: Faktura
    #: Quando ha avuto il numero: è la data di ricezione.
    at: datetime
    offline: bool = False

    @property
    def stored(self) -> datetime:
        return self.at + _STORING

    def date_of(self, kind: str) -> datetime:
        """La data su cui filtra la ricerca (``dateType``)."""
        if kind == "Issue":
            return datetime.combine(self.faktura.issued or self.at.date(), time(), UTC)
        return self.at if kind == "Invoicing" else self.stored

    def told(self) -> dict[str, Any]:
        """La voce dell'elenco (``InvoiceMetadata``)."""
        invoice = _read(self.content)
        return {
            "ksefNumber": self.number, "invoiceNumber": self.faktura.number,
            "issueDate": self.date_of("Issue").date().isoformat(), "invoicingDate": self.at.isoformat(),
            "acquisitionDate": self.at.isoformat(), "permanentStorageDate": self.stored.isoformat(),
            "seller": {"nip": self.faktura.seller, "name": invoice.seller.name if invoice else None},
            "buyer": {"identifier": {"type": "Nip", "value": invoice.buyer.normalized_vat()}
                      if invoice and invoice.buyer.vat_number else {"type": "None", "value": None},
                      "name": invoice.buyer.name if invoice else None},
            "netAmount": float(invoice.taxable_total()) if invoice else 0.0,
            "grossAmount": float(invoice.total_document()) if invoice else 0.0,
            "vatAmount": float(invoice.tax_total()) if invoice else 0.0,
            "currency": invoice.currency if invoice else "PLN",
            "invoicingMode": "Offline" if self.offline else "Online",
            "invoiceType": _KINDS.get(self.faktura.kind, "Vat"),
            "formCode": {"systemCode": "FA (3)", "schemaVersion": "1-0E", "value": "FA"},
            "isSelfInvoicing": bool(invoice and invoice.issued_by_buyer), "hasAttachment": False,
            "invoiceHash": sha256_base64(self.content)}


def _read(content: bytes) -> Invoice | None:
    try:
        return parse_invoice(content)
    except (EInvoiceError, ValueError):
        return None


def _moment(value: Any) -> datetime:
    """:raises ValueError: non è un istante ISO 8601 col suo fuso."""
    read = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if read.tzinfo is None:
        raise ValueError(value)
    return read


@dataclass(frozen=True)
class Search:
    """I filtri di una ricerca (``InvoiceQueryFilters``), letti."""

    role: str
    kind: str
    start: datetime
    end: datetime
    #: Fino a quando l'elenco è completo.
    complete: datetime

    @property
    def reached(self) -> str | None:
        """``permanentStorageHwmDate``: c'è solo per le ricerche su quella data."""
        return min(self.end, self.complete).isoformat() if self.kind == "PermanentStorage" else None


class KsefRepository:
    """Le due letture dell'archivio."""

    def __init__(self, settings: Settings, network: SimulatedNetwork, refuse: _Refuse) -> None:
        self.arrivals = Arrivals(settings, network, self._named)
        self._network = network
        self._refuse = refuse

    @staticmethod
    def _named(key: str, content: bytes, at: datetime) -> str:
        faktura = read_faktura(content)
        return number_of(key, faktura.seller if faktura else "", at)

    def _received(self) -> Iterator[Stored]:
        for arrival in self.arrivals.all():
            faktura = read_faktura(arrival.content)
            if faktura is not None:  # arriva quando è salvata, e il numero lo ha già
                yield Stored(arrival.key, arrival.content, faktura, arrival.at - _STORING)

    def _sent(self) -> Iterator[Stored]:
        for document in self._network.documents.values():
            last, faktura = self._network.events(document)[-1], document.notes.get("faktura")
            if last.key == "OK" and isinstance(faktura, Faktura):
                yield Stored(ksef_number(document), document.content, faktura, last.at,
                              offline=bool(document.notes.get("offline")))

    # ── la ricerca ────────────────────────────────────────────────────
    def read_search(self, fields: dict[str, Any]) -> Search | None:
        """I filtri di una richiesta, o ``None`` se il validatore di KSeF li rifiuterebbe.

        Con ``restrictToPermanentStorageHwmDate`` il periodo finisce dove l'elenco è
        completo, e può risultarne vuoto: lì l'inizio viene dopo la fine.
        """
        now = self._network.now()
        role, period = fields.get("subjectType"), fields.get("dateRange")
        kind = period.get("dateType") if isinstance(period, dict) else None
        if role not in _ROLES or not isinstance(period, dict) or kind not in ("Issue", "Invoicing", "PermanentStorage"):
            return None
        try:
            start = _moment(period.get("from"))
            end = _moment(period["to"]) if period.get("to") else now
        except ValueError:
            return None
        if end - start > _LONGEST:
            return None
        complete = now - _SETTLING
        if period.get("restrictToPermanentStorageHwmDate"):
            end = min(end, complete)
        return Search(role, kind, start, end, complete)

    def found(self, search: Search, *, newest_first: bool = False) -> list[Stored]:
        """Le fatture che rispondono ai filtri, nell'ordine della data filtrata."""
        entries = {_BUYER: self._received, _SELLER: self._sent}.get(search.role, lambda: iter(()))()
        return sorted((entry for entry in entries if search.start <= entry.date_of(search.kind) <= search.end),
                      key=lambda entry: (entry.date_of(search.kind), entry.number), reverse=newest_first)

    def listing(self, request: SimRequest) -> SimResponse:
        """Una pagina delle fatture che rispondono ai filtri."""
        search, query = self.read_search(request.json_object()), request.query
        offset, limit = query.get("pageOffset", "0"), query.get("pageSize", "10")
        if search is None or not offset.isdigit() or not limit.isdigit() or not 10 <= int(limit) <= 250:
            return self._refuse(21405, "subjectType; dateRange: istanti col fuso, 100 giorni al massimo; "
                                       "pageOffset da 0; pageSize da 10 a 250.")
        if search.start > search.end == search.complete:
            return self._refuse(21183, AHEAD)
        found = self.found(search, newest_first=query.get("sortOrder") == "Desc")
        first, size = int(offset) * int(limit), int(limit)
        return json_response({
            "hasMore": first + size < len(found), "isTruncated": False, "permanentStorageHwmDate": search.reached,
            "invoices": [entry.told() for entry in found[first:first + size]]})

    # ── un file ───────────────────────────────────────────────────────
    def file(self, request: SimRequest) -> SimResponse:
        """Una fattura per numero, con l'impronta e le date nelle intestazioni."""
        number = request.segments[-1]
        found = next((entry for source in (self._received(), self._sent()) for entry in source
                      if entry.number == number), None)
        if found is None:
            return self._refuse(21164, f"Faktura o numerze KSeF {number} nie została znaleziona.")
        return xml_response(found.content, mime="application/xml").with_headers(
            x_ms_meta_hash=sha256_base64(found.content), x_ms_meta_acquisition_date=found.at.isoformat(),
            x_ms_meta_permanent_storage_date=found.stored.isoformat())
