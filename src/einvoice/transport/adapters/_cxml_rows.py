"""Le righe di una fattura cXML: a quale ordine rispondono, quanto valgono, e ciò che il cliente vuole in più.

Fonti, lette il 2026-12-26: https://xml.cxml.org/current/cXMLReferenceGuide.pdf (1.2.072, capitolo 15),
https://help.sap.com/doc/225179e7ec894118bc1d97cc28b66d15/2608/en-US/cxmlSolutions.pdf (SAP) e
https://docs.coupa.com/en/supplier-documentation/coupa-for-suppliers/supplier-integration-resources/ (Coupa).

* Ogni riga risponde a un ordine, a un contratto o a tutti e due (``DocumentReference``, con ``line_numbers``
  quando sono più d'uno).
* ``lineNumber`` è il numero della riga **dell'ordine**. Il modello non ha un campo suo: si scrive nei
  ``ManagementData`` della riga.
* In una nota di credito gli importi sono negativi e la quantità resta positiva.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from ..._clock import european_time
from ...errors import ProviderConfigError
from ...models import Attachment, DocumentReference, Invoice, LineItem
from ...money import q2
from ...naming import storable_name
from ._cxml_envelope import Part
from ._invoice_rows import cited, line_taxes, order_line

__all__ = ["Group", "InvoiceOptions", "Placed", "Row", "attached", "midnight", "numbered", "placed", "rows_of"]

_TEXTS = ("contract", "remit_to", "bill_to", "order_line_data")
_SWITCHES = ("same_order_lines", "without_order")
_TABLES = ("units", "extrinsics")
#: Ore di differenza da UTC d'inverno, dove non è una.
_WINTER = {**dict.fromkeys(("GB", "IE", "PT"), 0),
           **dict.fromkeys(("BG", "CY", "EE", "FI", "GR", "LT", "LV", "RO"), 2)}
_NOT_IN_A_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_MIME = re.compile(r"[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+")
#: Il nome di un allegato, per SAP: «70 seven-bit characters».
_LONGEST_NAME = 70


@dataclass(frozen=True)
class InvoiceOptions:
    """Ciò che il cliente vuole e che una fattura non dice: chi integra lo scrive in ``extra``."""

    #: Il contratto delle righe che non citano né un ordine né un contratto.
    contract: str = ""
    #: ``addressID`` di dove si paga e di chi riceve la fattura: i codici li dà il cliente.
    remit_to: str = ""
    bill_to: str = ""
    #: Il ``ManagementData`` che porta il numero della riga dell'ordine.
    order_line_data: str = "ORDER-LINE"
    #: Le righe della fattura hanno gli stessi numeri di quelle dell'ordine.
    same_order_lines: bool = False
    #: Solo SAP: la fattura può non citare né un ordine né un contratto, se il cliente lo ammette.
    without_order: bool = False
    #: Dall'unità di misura della fattura a quella dell'ordine: ``{"pz": "EA"}``.
    units: Mapping[str, str] = field(default_factory=dict)
    #: I dati in più che il cliente chiede: ``{"nome": "valore"}``.
    extrinsics: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def read(cls, extra: Mapping[str, Any], name: str) -> InvoiceOptions:
        """Le opzioni scritte in ``extra``.

        :raises ProviderConfigError: una ha la forma sbagliata.
        """
        given: dict[str, Any] = {knob: str(extra[knob]).strip() for knob in _TEXTS if extra.get(knob)}
        for knobs, shape, said in ((_SWITCHES, bool, "True o False"), (_TABLES, Mapping, "un dizionario")):
            for knob in knobs:
                value = extra.get(knob)
                if value is not None and not isinstance(value, shape):
                    raise ProviderConfigError(f"{name}: extra['{knob}'] vuole {said}")
                if value:
                    given[knob] = {str(k): str(v) for k, v in value.items()} if isinstance(value, Mapping) else value
        return cls(**given)


@dataclass(frozen=True)
class Row:
    """Una riga coi suoi importi, nel segno del documento."""

    number: int
    line: LineItem
    quantity: Decimal
    price: Decimal
    #: Quantità per prezzo, e l'importo dopo gli sconti e le maggiorazioni della riga.
    subtotal: Decimal
    total: Decimal
    charges: Decimal
    allowances: Decimal
    tax: Decimal


def rows_of(invoice: Invoice) -> list[Row]:
    """Le righe della fattura, coi loro importi."""
    sign = -1 if invoice.document_type.is_credit_note else 1
    rows = []
    for number, (line, tax) in enumerate(zip(invoice.lines, line_taxes(invoice), strict=True), start=1):
        charges = sum((q2(d.amount) for d in line.discounts if d.is_charge), Decimal("0"))
        allowances = sum((q2(d.amount) for d in line.discounts if not d.is_charge), Decimal("0"))
        # Una quantità negativa è uno storno: in cXML il segno lo porta il prezzo.
        price = line.unit_price if line.quantity >= 0 else -line.unit_price
        # Lo zero in più toglie il segno allo zero negativo.
        rows.append(Row(number, line, abs(line.quantity), *(sign * amount + 0 for amount in (
            price, line.total - charges + allowances, line.total, charges, allowances, tax))))
    return rows


# ── ordini e contratti ─────────────────────────────────────────────────


@dataclass(frozen=True)
class Group:
    """Le righe che rispondono allo stesso ordine e allo stesso contratto."""

    order: DocumentReference | None
    contract: DocumentReference | None
    rows: tuple[Row, ...]


@dataclass(frozen=True)
class Placed:
    """Le righe divise per ordine e contratto, e i numeri di quelle che non trovano posto."""

    groups: tuple[Group, ...]
    #: Citano più di un ordine, o più di un contratto.
    crowded: tuple[int, ...]
    #: Non citano né un ordine né un contratto.
    orphans: tuple[int, ...]
    #: Citano un ordine e non dicono a quale sua riga rispondono.
    unmatched: tuple[int, ...]


def placed(invoice: Invoice, rows: Iterable[Row], options: InvoiceOptions) -> Placed:
    """Ogni riga con l'ordine e il contratto a cui risponde, nell'ordine in cui compaiono."""
    groups: dict[tuple[str, str], Group] = {}
    crowded, orphans, unmatched = [], [], []
    for row in rows:
        orders, contracts = (cited(invoice, kind, row.number) for kind in ("order", "contract"))
        if not orders and not contracts:
            if options.contract:
                contracts = [DocumentReference("contract", options.contract)]
            elif not options.without_order:
                orphans.append(row.number)
        if len(orders) > 1 or len(contracts) > 1:
            crowded.append(row.number)
        if orders and numbered(row, options) is None:
            unmatched.append(row.number)
        order, contract = (found[0] if found else None for found in (orders, contracts))
        key = (order.doc_id.strip() if order else "", contract.doc_id.strip() if contract else "")
        before = groups.get(key, Group(order, contract, ()))
        groups[key] = Group(before.order, before.contract, (*before.rows, row))
    return Placed(tuple(groups.values()), tuple(crowded), tuple(orphans), tuple(unmatched))


def numbered(row: Row, options: InvoiceOptions) -> int | None:
    """Il numero della riga dell'ordine, se la fattura lo dice."""
    return order_line(row.line, options.order_line_data, row.number if options.same_order_lines else None)


# ── date e file ────────────────────────────────────────────────────────


def midnight(day: date, country: str) -> str:
    """L'inizio di un giorno sull'orologio di chi emette: cXML vuole un istante col suo scostamento.

    Fuori dall'Unione, dal Regno Unito e dagli Stati Uniti vale l'ora dell'Europa centrale.
    """
    start = datetime(day.year, day.month, day.day)
    if country == "US":
        return start.replace(tzinfo=timezone(timedelta(hours=-5))).isoformat()
    return european_time(start, _WINTER.get(country, 1)).isoformat()


def attached(files: Sequence[Attachment], suffix: str = "") -> tuple[Part, ...]:
    """Gli allegati, coi nomi che passano da ogni rete: lettere e cifre senza accenti, punto, trattino e
    trattino basso. ``suffix`` completa l'identificativo con cui il messaggio li cita."""
    parts: dict[str, Part] = {}
    for number, file in enumerate(files, start=1):
        plain = unicodedata.normalize("NFKD", storable_name(file.filename)).encode("ascii", "ignore").decode()
        stem, dot, extension = _NOT_IN_A_NAME.sub("_", plain).strip("._-").rpartition(".")
        if not dot:
            stem, extension = extension, ""
        ending = f".{extension[:10]}" if extension else ""
        room = _LONGEST_NAME - len(ending)
        name, again = f"{stem[:room] or f'file-{number}'}{ending}", number
        while name.casefold() in parts:
            mark = f"-{again}"
            name, again = f"{stem[:room - len(mark)]}{mark}{ending}", again + 1
        mime = file.mime if _MIME.fullmatch(file.mime or "") else "application/octet-stream"
        parts[name.casefold()] = Part(f"{name}{suffix}", name, mime, file.content)
    return tuple(parts.values())
