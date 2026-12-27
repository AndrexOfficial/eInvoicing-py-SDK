"""Un messaggio cXML letto da chi lo riceve: la busta, i documenti citati, gli importi, la fattura.

Si fa il percorso dell'adattatore al contrario, apposta senza usare il suo codice. Le regole sono quelle di
https://xml.cxml.org/current/cXMLReferenceGuide.pdf (capitolo 15) e delle DTD in https://xml.cxml.org/schemas/cXML/,
lette il 2026-12-26.

Sono nostri i testi dei rifiuti e la natura di un'aliquota a zero: cXML dice se è esente o a zero, e il motivo
soltanto a parole.
"""
from __future__ import annotations

import email
import email.policy
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree as ET

from ..._xml import parse_untrusted
from ...enums import DocumentType, VatNature
from ...models import Address, AllowanceCharge, DocumentReference, Invoice, LineItem, Party, Payment
from ...money import q2
from ..model import SimRequest

__all__ = ["File", "Message", "Refused", "day_in", "extrinsics_in", "invoice_in", "orders_in", "read_message"]

_DOCTYPE = re.compile(rb'<!DOCTYPE cXML SYSTEM "https?://xml\.cxml\.org/schemas/cXML/(1\.2\.\d{3})/(\w+)\.dtd">',
                      re.IGNORECASE)
#: Un istante col suo scostamento da UTC. «Z» non è ammessa.
_INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?[+-]\d{2}:\d{2}")
#: ``purpose`` → che documento è.
_KINDS = {"standard": DocumentType.INVOICE, "creditMemo": DocumentType.CREDIT_NOTE,
          "lineLevelCreditMemo": DocumentType.CREDIT_NOTE, "lineLevelDebitMemo": DocumentType.DEBIT_NOTE}
#: Dove si cita un ordine e dove un contratto, col loro attributo.
_ORDER = (("OrderIDInfo", "orderID"), ("OrderReference/DocumentReference", "payloadID"))
_CONTRACT = (("MasterAgreementIDInfo", "agreementID"), ("MasterAgreementReference/DocumentReference", "payloadID"))
#: ``IdReference/@domain`` di un identificativo fiscale.
_TAX_IDS = ("vatID", "taxNumber", "gstID", "federalTaxID")


class Refused(Exception):
    """La rete respinge il messaggio."""

    def __init__(self, kind: str, why: str) -> None:
        super().__init__(why)
        #: ``unreadable``, ``schema``, ``version``, ``reference``, ``attributes`` o ``files``.
        self.kind = kind


@dataclass(frozen=True)
class File:
    """Un file accanto al messaggio."""

    filename: str
    disposition: str
    size: int


@dataclass(frozen=True)
class Message:
    """Un messaggio, coi file che l'accompagnano per ``Content-ID``."""

    root: ET.Element
    #: La versione e il nome della DTD che dichiara.
    version: str
    dtd: str
    files: dict[str, File] = field(default_factory=dict)

    @property
    def payload_id(self) -> str:
        return self.root.get("payloadID") or ""

    @property
    def asks(self) -> str:
        """Che cosa chiede: ``InvoiceDetailRequest``, ``ProfileRequest``."""
        found = self.root.find("Request/*")
        return "" if found is None else found.tag

    @property
    def request(self) -> ET.Element:
        found = self.root.find("Request/*")
        if found is None:
            raise Refused("schema", "Request è vuoto")
        return found

    def identity(self, who: str) -> tuple[str, str]:
        """Dominio e valore di ``From``, ``To`` o ``Sender``."""
        found = self.root.find(f"Header/{who}/Credential")
        return ("", "") if found is None else (found.get("domain") or "", (found.findtext("Identity") or "").strip())

    @property
    def secret(self) -> str:
        return self.root.findtext("Header/Sender/Credential/SharedSecret") or ""

    def check(self) -> None:
        """La busta.

        :raises Refused: le manca qualcosa.
        """
        for who in ("From", "To", "Sender"):
            if not all(self.identity(who)):
                raise Refused("schema", f"Header/{who}: servono il dominio e l'identità")
        if not self.payload_id:
            raise Refused("schema", "manca payloadID")
        if self.root.get("version") not in (None, self.version):
            raise Refused("version", "version non è quella della DTD dichiarata")
        day_in(self.root.get("timestamp"), "timestamp")


def read_message(request: SimRequest) -> Message | None:
    """Il messaggio di una richiesta; ``None`` se non è un cXML che dichiara la sua DTD."""
    kind = request.header("Content-Type")
    body, files = _opened(request.body, kind) if kind.lower().startswith("multipart/") else (request.body, {})
    declared = _DOCTYPE.search(body[:2000])
    if declared is None:
        return None
    try:
        root = parse_untrusted(body[:declared.start()] + body[declared.end():])
    except ET.ParseError:
        return None
    return Message(root, declared[1].decode(), declared[2].decode(), files) if root.tag == "cXML" else None


def _opened(body: bytes, content_type: str) -> tuple[bytes, dict[str, File]]:
    """La prima parte di un ``multipart/related``, e i file che la seguono."""
    whole = email.message_from_bytes(b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\n\r\n" + body,
                                     policy=email.policy.HTTP)
    first, files = b"", {}
    for number, part in enumerate(whole.iter_parts() if whole.is_multipart() else ()):
        content = part.get_payload(decode=True)
        content = content if isinstance(content, bytes) else b""
        if number == 0:
            first = content
        else:
            files[str(part.get("Content-ID") or "").strip().strip("<>")] = File(
                part.get_filename() or "", part.get_content_disposition() or "", len(content))
    return first, files


# ── leggere un valore ──────────────────────────────────────────────────────


def _found(parent: ET.Element, path: str) -> ET.Element:
    found = parent.find(path)
    if found is None:
        raise Refused("schema", f"in {parent.tag} manca {path}")
    return found


def _said(parent: ET.Element, path: str) -> str:
    return " ".join((_found(parent, path).text or "").split())


def _number(text: str | None, where: str) -> Decimal:
    try:
        return Decimal((text or "").strip())
    except InvalidOperation:
        raise Refused("attributes", f"{where} non è un numero") from None


def _money(parent: ET.Element, path: str) -> Decimal:
    return _number(_found(parent, f"{path}/Money").text, path)


def day_in(value: str | None, where: str) -> date:
    """Il giorno di un istante scritto come lo vuole cXML."""
    if _INSTANT.fullmatch(value or "") is None:
        raise Refused("attributes", f"{where}: serve un istante col suo scostamento da UTC")
    return datetime.fromisoformat(str(value)).date()


def extrinsics_in(header: ET.Element) -> dict[str, str]:
    """I dati in più della testata, per nome."""
    return {str(one.get("name")): (one.text or "").strip() for one in header.iterfind("Extrinsic")}


def _agree(name: str, written: Decimal, expected: Decimal, where: str) -> None:
    if written != expected:
        raise Refused("attributes", f"{where}: {name} non torna")


# ── la fattura ─────────────────────────────────────────────────────────────


def orders_in(request: ET.Element) -> Iterator[tuple[str, str]]:
    """L'ordine e il contratto di ogni gruppo di righe; vuoto quello che non c'è."""
    for info in request.iterfind("InvoiceDetailOrder/InvoiceDetailOrderInfo"):
        order, contract = (next((found.get(attribute) or "" for path, attribute in places
                                 if (found := info.find(path)) is not None), "") for places in (_ORDER, _CONTRACT))
        yield order, contract


def _party(header: ET.Element, *roles: str) -> Party:
    """Una parte, dai ruoli che la descrivono."""
    partners = [one for one in header.iterfind("InvoicePartner") if _found(one, "Contact").get("role") in roles]
    if not partners:
        raise Refused("schema", f"manca InvoicePartner col ruolo {roles[0]}")
    contact = _found(partners[0], "Contact")
    postal = _found(contact, "PostalAddress")
    ids = {one.get("domain"): one.get("identifier") for partner in partners for one in partner.iterfind("IdReference")}
    country = _found(postal, "Country").get("isoCountryCode") or ""
    return Party(
        name=_said(contact, "Name"), country_code=country,
        vat_number=next(filter(None, map(ids.get, _TAX_IDS)), None),
        address=Address(_said(postal, "Street"), postal.findtext("PostalCode") or "", _said(postal, "City"),
                        postal.findtext("State"), country=country),
        email=contact.findtext("Email"), contact_name=postal.findtext("DeliverTo"))


def _changes(parent: ET.Element | None, sign: int, rate: Decimal) -> list[AllowanceCharge]:
    """Gli sconti e le maggiorazioni di una riga o della testata."""
    found = []
    for one in parent if parent is not None else ():
        adds = one.find("AdditionalCost") is not None
        amount = sign * _money(one, "AdditionalCost" if adds else "AdditionalDeduction/DeductionAmount")
        found.append(AllowanceCharge(amount, adds, rate, one.findtext("ModificationDetail/Description")))
    return found


def _line(item: ET.Element, sign: int, shared: ET.Element | None) -> LineItem:
    """Una riga. ``shared`` è l'imposta della testata, se le righe non la portano."""
    where, article = f"riga {item.get('invoiceLineNumber')}", _found(item, "InvoiceDetailItemReference")
    if not (article.get("lineNumber") or "").isdigit():
        raise Refused("reference", f"{where}: manca il numero della riga dell'ordine")
    detail = _found(item, "Tax/TaxDetail") if shared is None else shared
    rate = _number(detail.get("percentageRate"), "percentageRate")
    quantity, price = _number(item.get("quantity"), "quantity"), sign * _money(item, "UnitPrice")
    line = LineItem(
        _said(article, "Description"), quantity, price, rate, unit_of_measure=_said(item, "UnitOfMeasure"),
        nature=None if rate else VatNature.EXEMPT, exemption_reason=None if rate else detail.findtext("Description"),
        discounts=_changes(item.find("InvoiceItemModifications"), sign, rate),
        article_code=article.findtext("ItemID/SupplierPartID") or None)
    subtotal, tax = _money(item, "SubtotalAmount"), Decimal(0) if shared is not None else _money(item, "Tax")
    _agree("SubtotalAmount", subtotal, sign * q2(quantity * price), where)
    if item.find("GrossAmount") is not None:
        _agree("GrossAmount", _money(item, "GrossAmount"), subtotal + tax, where)
    if item.find("NetAmount") is not None:
        _agree("NetAmount", _money(item, "NetAmount"), sign * line.total + tax, where)
    return line


def _references(request: ET.Element) -> list[DocumentReference]:
    """I documenti che la fattura cita: l'ordine, se è uno solo, i contratti, la fattura rettificata."""
    orders, contracts = ({pair[place]: None for pair in orders_in(request) if pair[place]} for place in (0, 1))
    found = [DocumentReference("order", key) for key in orders] if len(orders) == 1 else []
    found += [DocumentReference("contract", key) for key in contracts]
    header = _found(request, "InvoiceDetailRequestHeader")
    original, cited = header.find("InvoiceIDInfo"), header.find("DocumentReference")
    if original is not None:
        day = original.get("invoiceDate")
        found.append(DocumentReference("invoice", original.get("invoiceID") or "",
                                       day_in(day, "InvoiceIDInfo") if day else None))
    elif cited is not None:
        found.append(DocumentReference("invoice", cited.get("payloadID") or ""))
    return found


def _due(header: ET.Element, day: date) -> date | None:
    term, told = header.find("PaymentTerm"), extrinsics_in(header).get("DueDate")
    if term is not None:
        return day + timedelta(days=int(_number(term.get("payInNumberOfDays"), "PaymentTerm")))
    return day_in(told, "DueDate") if told else None


def invoice_in(request: ET.Element) -> Invoice:
    """La fattura descritta da un ``InvoiceDetailRequest``, dopo averne rifatto i conti.

    :raises Refused: manca qualcosa, o un importo non torna.
    """
    header, summary = _found(request, "InvoiceDetailRequestHeader"), _found(request, "InvoiceDetailSummary")
    kind, number = _KINDS.get(header.get("purpose") or ""), header.get("invoiceID")
    if kind is None or not number or header.get("operation") != "new":
        raise Refused("attributes", "invoiceID, purpose e operation non dicono che documento è")
    currencies = {money.get("currency") or "" for part in (*request.iterfind("InvoiceDetailOrder"), summary)
                  for money in part.iter("Money")}
    if len(currencies) != 1:
        raise Refused("attributes", "gli importi non sono tutti nella stessa valuta")
    sign, details = -1 if kind.is_credit_note else 1, summary.findall("Tax/TaxDetail")
    shared = None if _found(header, "InvoiceDetailLineIndicator").get("isTaxInLine") == "yes" else _found(
        summary, "Tax/TaxDetail")
    items = request.findall("InvoiceDetailOrder/InvoiceDetailItem")
    if not items or (shared is not None and len(details) != 1):
        raise Refused("schema", "servono almeno una riga e la sua imposta")
    day, terms = day_in(header.get("invoiceDate"), "invoiceDate"), next(orders_in(request), ("", ""))
    due, lines = _due(header, day), [_line(item, sign, shared) for item in items]
    invoice = Invoice(
        number=number, date=day, seller=_party(header, "from", "remitTo"), buyer=_party(header, "soldTo", "billTo"),
        lines=lines, document_type=kind, currency=currencies.pop(), references=_references(request),
        payments=[Payment(due_date=due)] if due else [], payment_terms_note=None if due else "Secondo l'ordine",
        buyer_reference=terms[0] or terms[1] or "Senza ordine", causale=header.findtext("Comments") or None,
        allowances_charges=_changes(summary.find("InvoiceHeaderModifications"), sign, lines[0].vat_rate))
    _summed(invoice, items, summary, sign, in_line=shared is None)
    return invoice


def _summed(invoice: Invoice, items: list[ET.Element], summary: ET.Element, sign: int, *, in_line: bool) -> None:
    """I totali del riepilogo, contro le righe."""
    subtotal, tax = sum((_money(item, "SubtotalAmount") for item in items), Decimal(0)), _money(summary, "Tax")
    expected = {"SubtotalAmount": subtotal, "Tax": sign * invoice.tax_total(), "GrossAmount": subtotal + tax,
                "NetAmount": sign * invoice.total_document(), "DueAmount": sign * invoice.total_payable()}
    for name, amount in expected.items():
        _agree(name, _money(summary, name), amount, "riepilogo")
    if in_line:
        _agree("Tax", sum((_money(item, "Tax") for item in items), Decimal(0)), tax, "righe")
