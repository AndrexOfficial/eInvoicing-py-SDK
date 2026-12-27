"""Read an invoice back: XML → :class:`~einvoice.models.Invoice`.

The package could write FatturaPA, UBL and CII but not read any of them, which
left out half of every real integration — and increasingly the mandatory half.
Germany has required businesses to *accept* structured e-invoices since
2025-01-01, France requires it of everyone from 2026, and Italy has for years:
you cannot be compliant by sending alone.

    from einvoice import parse_invoice

    invoice = parse_invoice(open("incoming.xml", "rb").read())
    invoice.seller.vat_number      # → the supplier's VAT id
    invoice.total_document()       # → recomputed from the lines, not trusted

**The totals are recomputed, never read.** A received document states its own
totals; this parser extracts the *lines* and lets :class:`Invoice` derive the
money from them exactly as it does for an outgoing invoice. That way a
discrepancy between what a supplier claims and what their own lines add up to
becomes visible instead of being imported as fact — use
:func:`compare_declared_totals` to see it.

**What survives the trip.** Everything EN 16931 models: parties, addresses, tax
identifiers, lines with quantities and rates, discounts, payment means and
terms, references, periods. Italian-only blocks (ritenuta, cassa previdenziale,
bollo) round-trip through **FatturaPA**, which has dedicated elements for them;
through UBL and CII the ritenuta is lost and the cassa arrives as an ordinary
charge, because that is all those syntaxes preserve. The bollo comes back from
the zero-amount mark the CIUS-IT gives it (``SAE``). The docstrings on each
parser say which.
"""
from __future__ import annotations

import base64
import re
from datetime import date, datetime
from decimal import Decimal
from xml.etree import ElementTree as ET

from ._xml import parse_untrusted as parse_untrusted
from ._xml import read_root, reader
from .enums import (
    DocumentType,
    PaymentMeans,
    TransmissionFormat,
    TransportBy,
    TransportReason,
    VatExigibility,
    VatNature,
    WithholdingType,
)
from .errors import ValidationError
from .formats.en16931 import CODICE_FISCALE_SCHEME, NATURE_ATTRIBUTE, article_codes_from
from .models import (
    Address,
    AllowanceCharge,
    ArticleCode,
    Attachment,
    BankAccount,
    Carrier,
    DocumentReference,
    Invoice,
    LineItem,
    ManagementData,
    Party,
    Payment,
    SocialSecurityFund,
    TransportDetails,
    WithholdingTax,
)
from .money import D, q2, q6
from .stamp_duty import STAMP_DUTY_AMOUNT, is_en16931_stamp_duty_mark
from .taxid import normalize_tax_id
from .units import UNIT_ATTRIBUTE, UNKNOWN_UNIT, unit_code

__all__ = [
    "detect_standard",
    "parse_invoice",
    "parse_ubl_xml",
    "parse_cii_xml",
    "parse_fattura_xml",
    "parse_fattura_batch",
    "parse_invoices",
    "compare_declared_totals",
]

# ── namespaces ─────────────────────────────────────────────────────────────

CBC = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
CAC = "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
INV_NS = "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
CN_NS = "urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2"
RSM = "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
RAM = "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
UDT = "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100"
FPA = "http://ivaservizi.agenziaentrate.gov.it/docs/xsd/fatture/v1.2"
#: The simplified invoice (FSM10) lives in a namespace of its own.
FSM = "http://ivaservizi.agenziaentrate.gov.it/docs/xsd/fatture/v1.0"

_UBL = {"cbc": CBC, "cac": CAC}
_CII = {"rsm": RSM, "ram": RAM, "udt": UDT}


# ── small helpers ──────────────────────────────────────────────────────────


def _text(el: ET.Element | None, path: str, ns: dict) -> str | None:
    if el is None:
        return None
    found = el.find(path, ns)
    return found.text.strip() if found is not None and found.text else None


def _dec(value: str | None, default: str = "0") -> Decimal:
    """An amount of the file, ``default`` when it is not there.

    One that is there and is not a number («1.234,56») is an error: up to 0.12.1
    it was read as zero, and the invoice of the supplier lost that line.
    """
    return D(value.strip()) if value and value.strip() else Decimal(default)


def _opt_dec(value: str | None) -> Decimal | None:
    return None if value in (None, "") else _dec(value)


def _iso_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def _cii_date(el: ET.Element | None) -> date | None:
    """CII wraps dates in ``DateTimeString`` with a format code.

    ``udt:``, or ``qdt:`` in the date of a referenced document: read with
    ``udt:`` alone, every conforming credit note lost the date of its invoice.
    """
    if el is None:
        return None
    stamp = el.find("{*}DateTimeString")
    raw = (stamp.text if stamp is not None and stamp.text else el.text or "").strip()
    if not raw:
        return None
    # Format 102 (CCYYMMDD) is what EN 16931 mandates, but 610/616 and a plain
    # ISO date all turn up in the wild, so try the two shapes that occur.
    for fmt, width in (("%Y%m%d", 8), ("%Y-%m-%d", 10)):
        try:
            return datetime.strptime(raw[:width], fmt).date()
        except ValueError:
            continue
    return None


def _document_type(code: str | None, *, credit_note: bool = False) -> DocumentType:
    """UNCL 1001 → our (Italian-rooted) document type.

    The mapping is lossy in one direction by construction: 380 covers a dozen
    Italian TD codes, so an inbound 380 becomes TD01. What matters downstream —
    is this a credit note? a prepayment? — is preserved.
    """
    if credit_note or code == "381":
        return DocumentType.CREDIT_NOTE
    return {
        "383": DocumentType.DEBIT_NOTE,
        "386": DocumentType.ADVANCE,
    }.get((code or "").strip(), DocumentType.INVOICE)


def _nature(category: str | None, reason: str | None) -> VatNature | None:
    """EN 16931 VAT category → the closest Italian ``Natura``.

    Only meaningful for zero-rated lines, and only the last resort: a line that
    says its Natura (:func:`_line_nature`) keeps it. The EU categories are
    coarser than the Italian list (one "AE" covers all nine N6.x reverse-charge
    cases, one "E" covers N2.1, N2.2, N4 and N5), so this picks the general
    member of each family. "O" is not a category any Italian nature maps to
    since 0.12.1, and still reads as N2.2 in a third party's file.
    """
    mapping = {
        "G": VatNature.NOT_TAXABLE_EXPORT,
        "K": VatNature.NOT_TAXABLE,
        "AE": VatNature.REVERSE_CHARGE_OTHER,
        "E": VatNature.EXEMPT,
        "O": VatNature.NOT_SUBJECT,
    }
    del reason  # kept in LineItem.exemption_reason by the callers
    return mapping.get((category or "").strip().upper())


def _attribute_nature(value: str, category: str | None) -> VatNature | None:
    """A Natura code that belongs to ``category`` (AgID Appendice 5.1), else None.

    A code whose category disagrees with the line's is not trusted: the line's
    category is what the document's arithmetic rests on.
    """
    try:
        nature = VatNature(value.strip().upper())
    except ValueError:
        return None
    return nature if nature.en16931_category == (category or "").strip().upper() else None


def _line_nature(category: str | None, attributes: list[tuple[str, str]],
                 by_category: dict[str, VatNature]) -> VatNature | None:
    """The Natura of a zero-rated line, from the most precise source there is.

    1. The item attribute «Natura» (BG-32), the line-level channel of the AgID
       mapping (campo 2.2.1.14), which this package writes since 0.12.1.
    2. The VAT breakdown of the line's category, when its exemption reason
       (BT-120, «Natura riferimento» in the AgID mapping) names a single nature
       (CII BASIC has no item attributes).
    3. The general nature of the category (:func:`_nature`).
    """
    for name, value in attributes:
        if name.strip().casefold() == NATURE_ATTRIBUTE.casefold():
            nature = _attribute_nature(value, category)
            if nature is not None:
                return nature
    found = by_category.get((category or "").strip().upper())
    return found if found is not None else _nature(category, None)


def _without_nature(attributes: list[tuple[str, str]],
                    category: str | None) -> list[tuple[str, str]]:
    """The item attributes that are AltriDatiGestionali: all but the «Natura»
    :func:`_line_nature` took the nature from."""
    out, taken = [], False
    for name, value in attributes:
        if (not taken and name.strip().casefold() == NATURE_ATTRIBUTE.casefold()
                and _attribute_nature(value, category) is not None):
            taken = True
            continue
        out.append((name, value))
    return out


def _line_unit(code: str | None, attributes: list[tuple[str, str]],
               ) -> tuple[str | None, list[tuple[str, str]]]:
    """The unit of a line, and its attributes without the one that spelled it out.

    :func:`einvoice.formats.en16931.line_unit` puts the words beside the code: «PZ»
    beside ``H87``, «Bancale EPAL» beside ``ZZ`` («mutually defined»). An attribute
    with that name which does not say this code is the issuer's own, and stays one.
    A file without the words gives back its code: :func:`einvoice.units.unit_text`
    reads it in Italian.
    """
    for i, (name, value) in enumerate(attributes):
        words = value.strip()
        if name.strip().casefold() != UNIT_ATTRIBUTE.casefold() or not words:
            continue
        if code == UNKNOWN_UNIT or (code and code in (unit_code(words, "IT"), unit_code(words, None))):
            return words, attributes[:i] + attributes[i + 1:]
    return code, attributes


def _natures_by_category(breakdowns: list[tuple[str | None, str | None]]) -> dict[str, VatNature]:
    """Category → the one Natura its breakdowns name in BT-120, where there is one.

    The AgID mapping writes BT-120 as «Natura riferimento» (Appendice 4.2,
    campo 32.2.3.4), and this package joins the natures of one category with
    «; ». A category whose breakdowns name two natures, or none, is left out.
    """
    named: dict[str, set[VatNature]] = {}
    unclear: set[str] = set()        # a reason that does not start with a code
    for category, reason in breakdowns:
        key = (category or "").strip().upper()
        for part in (reason or "").split(";"):
            words = part.split()
            nature = _attribute_nature(words[0], key) if words else None
            if nature is not None:
                named.setdefault(key, set()).add(nature)
            elif words:
                unclear.add(key)
    return {key: next(iter(found)) for key, found in named.items()
            if len(found) == 1 and key not in unclear}


# ── format detection ───────────────────────────────────────────────────────


@reader
def detect_standard(xml: bytes | str) -> str:
    """``"fatturapa"`` | ``"ubl"`` | ``"cii"`` | ``"ksef"`` | ``"facturae"``, from the
    document's root element.

    Detection is by namespace, not by guessing at content: the root element is
    the one thing every one of these standards agrees to be explicit about.
    """
    return _standard_of(read_root(xml))


def _standard_of(root: ET.Element) -> str:
    tag = root.tag
    if tag.startswith(f"{{{RSM}}}"):
        return "cii"
    if tag.startswith(f"{{{INV_NS}}}") or tag.startswith(f"{{{CN_NS}}}"):
        return "ubl"
    if tag.startswith((f"{{{FPA}}}", f"{{{FSM}}}")) or tag.endswith(
            ("FatturaElettronica", "FatturaElettronicaSemplificata")):
        return "fatturapa"
    from .formats.ksef_read import is_ksef_root  # Polonia, KSeF FA(3)

    if is_ksef_root(root):
        return "ksef"
    from .formats.facturae_read import is_facturae  # Spagna, Facturae 3.2.x

    if is_facturae(tag):
        return "facturae"
    raise ValidationError(
        f"Formato non riconosciuto: elemento radice {tag[:120]!r}. "
        "Attesi FatturaPA, UBL Invoice/CreditNote, CII CrossIndustryInvoice, KSeF FA(3) o Facturae."
    )


@reader
def parse_invoice(xml: bytes | str, *, standard: str | None = None) -> Invoice:
    """Parse any supported e-invoice into the neutral model.

    ``standard`` forces a parser; by default the format is detected from the
    root element.
    """
    root = read_root(xml)
    return _invoice_of(root, standard or _standard_of(root))


def _invoice_of(root: ET.Element, standard: str) -> Invoice:
    from .formats.facturae_read import facturae_invoice
    from .formats.ksef_read import ksef_invoice

    readers = {
        "ubl": _ubl_invoice,
        "peppol": _ubl_invoice,
        "cii": _cii_invoice,
        "facturx": _cii_invoice,
        "zugferd": _cii_invoice,
        "fatturapa": _fattura_invoice,
        "ksef": ksef_invoice,
        "facturae": facturae_invoice,
    }
    read = readers.get(standard.lower())
    if read is None:
        raise ValidationError(
            f"Nessun parser per {standard!r}. Disponibili: {', '.join(sorted(readers))}"
        )
    return read(root)


# ── UBL ────────────────────────────────────────────────────────────────────


def _ubl_party(el: ET.Element | None) -> Party:
    if el is None:
        raise ValidationError("UBL: blocco Party mancante")
    party = el.find("cac:Party", _UBL)
    if party is None:
        raise ValidationError("UBL: cac:Party mancante")
    addr = party.find("cac:PostalAddress", _UBL)
    country = _text(addr, "cac:Country/cbc:IdentificationCode", _UBL) or "IT"
    endpoint = party.find("cbc:EndpointID", _UBL)
    # CompanyID carries the VIES prefix; the model stores the bare number and
    # re-adds it on render, so stripping here keeps a round-trip stable.
    # Delegated to the canonical normalizer rather than re-implemented: a
    # naive "drop two leading letters" turns the Swiss UID CHE116281710 into
    # E116281710, and mangles a French number whose key is "FR".
    vat = normalize_tax_id(country, _text(party, "cac:PartyTaxScheme/cbc:CompanyID", _UBL)) or None
    return Party(
        name=_text(party, "cac:PartyLegalEntity/cbc:RegistrationName", _UBL)
        or _text(party, "cac:PartyName/cbc:Name", _UBL),
        vat_number=vat,
        tax_code=_text(party, "cac:PartyIdentification/cbc:ID", _UBL),
        country_code=country,
        registration_number=_text(party, "cac:PartyLegalEntity/cbc:CompanyID", _UBL),
        endpoint_id=endpoint.text if endpoint is not None else None,
        endpoint_scheme=endpoint.get("schemeID") if endpoint is not None else None,
        email=_text(party, "cac:Contact/cbc:ElectronicMail", _UBL),
        phone=_text(party, "cac:Contact/cbc:Telephone", _UBL),
        contact_name=_text(party, "cac:Contact/cbc:Name", _UBL),
        address=Address(
            street=_text(addr, "cbc:StreetName", _UBL) or "—",
            postcode=_text(addr, "cbc:PostalZone", _UBL) or "00000",
            city=_text(addr, "cbc:CityName", _UBL) or "—",
            province=_text(addr, "cbc:CountrySubentity", _UBL),
            country=country,
        ),
    )


@reader
def parse_ubl_xml(xml: bytes | str) -> Invoice:
    """Parse UBL 2.1 (Peppol BIS 3.0 / EN 16931), Invoice or CreditNote.

    Italian extras arrive as what UBL made of them: the cassa previdenziale
    was rendered as a document charge, so it comes back as an
    :class:`AllowanceCharge` rather than as ``funds``. The bollo comes back as
    ``stamp_duty`` from the CIUS-IT mark (see :func:`_stamp_duty_marks`); the
    2.00 charge written up to 0.12.0 has no mark and stays a charge, which is
    what that file asks the buyer to pay.
    """
    return _ubl_invoice(read_root(xml))


def _ubl_invoice(root: ET.Element) -> Invoice:
    is_cn = root.tag.startswith(f"{{{CN_NS}}}")
    line_tag = "cac:CreditNoteLine" if is_cn else "cac:InvoiceLine"
    qty_tag = "cbc:CreditedQuantity" if is_cn else "cbc:InvoicedQuantity"
    type_tag = "cbc:CreditNoteTypeCode" if is_cn else "cbc:InvoiceTypeCode"

    currency = _text(root, "cbc:DocumentCurrencyCode", _UBL) or "EUR"
    issue = _iso_date(_text(root, "cbc:IssueDate", _UBL))
    if issue is None:
        raise ValidationError("UBL: cbc:IssueDate mancante o non valida")

    breakdown_natures = _natures_by_category([
        (_text(sub, "cac:TaxCategory/cbc:ID", _UBL), _text(sub, "cac:TaxCategory/cbc:TaxExemptionReason", _UBL))
        for sub in root.findall("cac:TaxTotal/cac:TaxSubtotal", _UBL)])
    lines: list[LineItem] = []
    for el in root.findall(line_tag, _UBL):
        qty_el = el.find(qty_tag, _UBL)
        item = el.find("cac:Item", _UBL)
        category = _text(item, "cac:ClassifiedTaxCategory/cbc:ID", _UBL)
        rate = _dec(_text(item, "cac:ClassifiedTaxCategory/cbc:Percent", _UBL))
        reason = _text(item, "cac:ClassifiedTaxCategory/cbc:TaxExemptionReason", _UBL)
        attributes = [(_text(prop, "cbc:Name", _UBL) or "", _text(prop, "cbc:Value", _UBL) or "")
                      for prop in (item.findall("cac:AdditionalItemProperty", _UBL)
                                   if item is not None else [])]
        unit, attributes = _line_unit(qty_el.get("unitCode") if qty_el is not None else None,
                                      attributes)
        period = el.find("cac:InvoicePeriod", _UBL)
        standard = item.find("cac:StandardItemIdentification/cbc:ID", _UBL) if item is not None else None
        line = LineItem(
            description=_text(item, "cbc:Name", _UBL) or "—",
            quantity=_dec(qty_el.text if qty_el is not None else None, "1"),
            unit_price=_unit_price(_text(el, "cac:Price/cbc:PriceAmount", _UBL),
                                   _text(el, "cac:Price/cbc:BaseQuantity", _UBL)),
            vat_rate=rate,
            unit_of_measure=unit,
            nature=_line_nature(category, attributes, breakdown_natures) if rate == 0 else None,
            exemption_reason=reason,
            article_code=_text(item, "cac:SellersItemIdentification/cbc:ID", _UBL),
            article_codes=article_codes_from(
                buyer=_text(item, "cac:BuyersItemIdentification/cbc:ID", _UBL),
                standard=(standard.get("schemeID"), standard.text)
                if standard is not None else (None, None),
                classifications=[
                    (code.get("listID"), code.text) for code in (item.findall(
                        "cac:CommodityClassification/cbc:ItemClassificationCode", _UBL)
                        if item is not None else [])]),
            period_start=_iso_date(_text(period, "cbc:StartDate", _UBL)),
            period_end=_iso_date(_text(period, "cbc:EndDate", _UBL)),
            management_data=_management_data_from_attributes(
                _without_nature(attributes, category) if rate == 0 else attributes),
        )
        for ac in el.findall("cac:AllowanceCharge", _UBL):
            line.discounts.append(AllowanceCharge(
                amount=_dec(_text(ac, "cbc:Amount", _UBL)),
                is_charge=(_text(ac, "cbc:ChargeIndicator", _UBL) or "").lower() == "true",
                reason=_text(ac, "cbc:AllowanceChargeReason", _UBL),
                percent=_opt_dec(_text(ac, "cbc:MultiplierFactorNumeric", _UBL)),
            ))
        _keep_true_percentages(line)
        lines.append(line)

    allowances, stamp_duty = _stamp_duty_marks([
        (AllowanceCharge(
            amount=_dec(_text(ac, "cbc:Amount", _UBL)),
            is_charge=(_text(ac, "cbc:ChargeIndicator", _UBL) or "").lower() == "true",
            vat_rate=_charge_rate(_text(ac, "cac:TaxCategory/cbc:Percent", _UBL),
                                  _text(ac, "cac:TaxCategory/cbc:ID", _UBL)),
            reason=_text(ac, "cbc:AllowanceChargeReason", _UBL),
        ), _text(ac, "cbc:AllowanceChargeReasonCode", _UBL))
        for ac in root.findall("cac:AllowanceCharge", _UBL)
    ])

    payments: list[Payment] = []
    for pm in root.findall("cac:PaymentMeans", _UBL):
        iban = _text(pm, "cac:PayeeFinancialAccount/cbc:ID", _UBL)
        payments.append(Payment(
            means=_payment_means(_text(pm, "cbc:PaymentMeansCode", _UBL)),
            due_date=_iso_date(_text(root, "cbc:DueDate", _UBL) or _text(pm, "cbc:PaymentDueDate", _UBL)),
            account=BankAccount(
                iban=iban,
                holder=_text(pm, "cac:PayeeFinancialAccount/cbc:Name", _UBL),
                bic=_text(pm, "cac:PayeeFinancialAccount/"
                              "cac:FinancialInstitutionBranch/cbc:ID", _UBL),
            ) if iban else None,
        ))

    references: list[DocumentReference] = []
    order = _text(root, "cac:OrderReference/cbc:ID", _UBL)
    if order:
        references.append(DocumentReference("order", order))
    for br in root.findall("cac:BillingReference/cac:InvoiceDocumentReference", _UBL):
        references.append(DocumentReference(
            "invoice", _text(br, "cbc:ID", _UBL) or "—",
            _iso_date(_text(br, "cbc:IssueDate", _UBL))))
    for dr in root.findall("cac:DespatchDocumentReference", _UBL):
        references.append(DocumentReference("ddt", _text(dr, "cbc:ID", _UBL) or "—"))
    for cr in root.findall("cac:ContractDocumentReference", _UBL):
        references.append(DocumentReference("contract", _text(cr, "cbc:ID", _UBL) or "—"))

    attachments = []
    for adr in root.findall("cac:AdditionalDocumentReference", _UBL):
        blob = adr.find("cac:Attachment/cbc:EmbeddedDocumentBinaryObject", _UBL)
        if blob is None or not blob.text:
            continue
        attachments.append(Attachment(
            filename=blob.get("filename") or _text(adr, "cbc:ID", _UBL) or "allegato",
            content=base64.b64decode(blob.text),
            mime=blob.get("mimeCode") or "application/octet-stream",
            description=_text(adr, "cbc:DocumentDescription", _UBL),
        ))

    return Invoice(
        number=_text(root, "cbc:ID", _UBL) or "—",
        date=issue,
        seller=_ubl_party(root.find("cac:AccountingSupplierParty", _UBL)),
        buyer=_ubl_party(root.find("cac:AccountingCustomerParty", _UBL)),
        lines=lines,
        document_type=_document_type(_text(root, type_tag, _UBL), credit_note=is_cn),
        currency=currency,
        causale=_text(root, "cbc:Note", _UBL),
        payments=payments,
        buyer_reference=_text(root, "cbc:BuyerReference", _UBL),
        allowances_charges=allowances,
        references=references,
        attachments=attachments,
        stamp_duty=stamp_duty,
        payment_terms_note=_text(root, "cac:PaymentTerms/cbc:Note", _UBL),
        rounding=_opt_dec(_text(root, "cac:LegalMonetaryTotal/cbc:PayableRoundingAmount", _UBL)),
    )


def _unit_price(price: str | None, base_quantity: str | None) -> Decimal:
    """Normalize a price quoted per N units down to a price per one unit.

    Prices per 100, per 1000 or per dozen are ordinary in wholesale, and both
    syntaxes express them by pairing the amount with a base quantity. Reading
    the amount and ignoring the base multiplies the line by that base: "50.00
    per 10" with a quantity of 10 becomes 500.00 instead of 50.00.

    The model has no base-quantity concept — a ``LineItem.unit_price`` is per
    one unit — so the division happens here. The line total then matches what
    the sender stated. Re-rendering emits the per-one price, which is the same
    money written differently.
    """
    amount = _dec(price)
    base = _dec(base_quantity, "1")
    if base in (Decimal("0"), Decimal("1")):
        return amount
    return q6(amount / base)


def _payment_means(code: str | None) -> PaymentMeans:
    """UNCL 4461 → the Italian ``ModalitaPagamento`` that renders back to it."""
    return {
        "10": PaymentMeans.CASH, "20": PaymentMeans.CHEQUE,
        "30": PaymentMeans.BANK_TRANSFER, "42": PaymentMeans.SPECIAL_ACCOUNT_TRANSFER,
        "48": PaymentMeans.CARD, "49": PaymentMeans.RID,
        "59": PaymentMeans.SEPA_DD, "60": PaymentMeans.PROMISSORY_NOTE,
        "68": PaymentMeans.PAGOPA,
    }.get((code or "").strip(), PaymentMeans.BANK_TRANSFER)


# ── CII ────────────────────────────────────────────────────────────────────


def _cii_party(el: ET.Element | None, *, default_country: str = "IT") -> Party:
    """A party. The MINIMUM profile has no address for the buyer: its country is
    then ``default_country``, which for a buyer is the seller's."""
    if el is None:
        raise ValidationError("CII: TradeParty mancante")
    addr = el.find("ram:PostalTradeAddress", _CII)
    country = _text(addr, "ram:CountryID", _CII) or default_country
    # UNCL 1153: "VA" is a VAT registration, "FC" a fiscal number. In a country
    # that levies no VAT the fiscal number IS the tax identifier — a US EIN
    # arrives as "FC" and belongs in ``vat_number``, or it would vanish.
    from .countries import profile_for

    levies_vat = profile_for(country).tax_scheme == "VAT"
    vat, tax_code = None, None
    for reg in el.findall("ram:SpecifiedTaxRegistration/ram:ID", _CII):
        value = (reg.text or "").strip()
        if (reg.get("schemeID") or "").upper() == "VA" or not levies_vat:
            vat = value
        else:
            tax_code = value
    if tax_code is None and country == "IT":
        # A buyer has no "FC" in EN 16931: its codice fiscale is BT-46, under its
        # own ICD. A bare ``ram:ID`` stays unread: it is a customer number.
        tax_code = next(((i.text or "").strip() or None
                         for i in el.findall("ram:GlobalID", _CII)
                         if i.get("schemeID") == CODICE_FISCALE_SCHEME), None)
    vat = normalize_tax_id(country, vat) or None
    uri = el.find("ram:URIUniversalCommunication/ram:URIID", _CII)
    scheme = uri.get("schemeID") if uri is not None else None
    return Party(
        name=_text(el, "ram:Name", _CII),
        vat_number=vat,
        tax_code=tax_code,
        country_code=country,
        registration_number=_text(el, "ram:SpecifiedLegalOrganization/ram:ID", _CII),
        # "EM" is an email address, not a routing endpoint.
        endpoint_id=uri.text if uri is not None and scheme != "EM" else None,
        endpoint_scheme=scheme if scheme != "EM" else None,
        email=_text(el, "ram:DefinedTradeContact/"
                        "ram:EmailURIUniversalCommunication/ram:URIID", _CII)
        or (uri.text if uri is not None and scheme == "EM" else None),
        phone=_text(el, "ram:DefinedTradeContact/"
                        "ram:TelephoneUniversalCommunication/ram:CompleteNumber", _CII),
        contact_name=_text(el, "ram:DefinedTradeContact/ram:PersonName", _CII),
        address=Address(
            street=_text(addr, "ram:LineOne", _CII) or "—",
            postcode=_text(addr, "ram:PostcodeCode", _CII) or "00000",
            city=_text(addr, "ram:CityName", _CII) or "—",
            province=_text(addr, "ram:CountrySubDivisionName", _CII),
            country=country,
        ),
    )


@reader
def parse_cii_xml(xml: bytes | str) -> Invoice:
    """Parse UN/CEFACT CII (EN 16931, Factur-X / ZUGFeRD).

    The header-only Factur-X profiles (MINIMUM, BASIC WL) carry no lines by
    design, so an invoice parsed from one has none either — its declared totals
    are still readable via :func:`compare_declared_totals`.
    """
    return _cii_invoice(read_root(xml))


def _cii_invoice(root: ET.Element) -> Invoice:
    doc = root.find("rsm:ExchangedDocument", _CII)
    txn = root.find("rsm:SupplyChainTradeTransaction", _CII)
    if doc is None or txn is None:
        raise ValidationError("CII: ExchangedDocument o SupplyChainTradeTransaction mancante")

    issue = _cii_date(doc.find("ram:IssueDateTime", _CII))
    if issue is None:
        raise ValidationError("CII: ram:IssueDateTime mancante o non valida")

    agreement = txn.find("ram:ApplicableHeaderTradeAgreement", _CII)
    delivery = txn.find("ram:ApplicableHeaderTradeDelivery", _CII)
    settlement = txn.find("ram:ApplicableHeaderTradeSettlement", _CII)

    breakdown_natures = _natures_by_category([
        (_text(tax, "ram:CategoryCode", _CII), _text(tax, "ram:ExemptionReason", _CII))
        for tax in (settlement.findall("ram:ApplicableTradeTax", _CII)
                    if settlement is not None else [])])
    lines: list[LineItem] = []
    for el in txn.findall("ram:IncludedSupplyChainTradeLineItem", _CII):
        line_settle = el.find("ram:SpecifiedLineTradeSettlement", _CII)
        tax = line_settle.find("ram:ApplicableTradeTax", _CII) if line_settle is not None else None
        qty = el.find("ram:SpecifiedLineTradeDelivery/ram:BilledQuantity", _CII)
        period = line_settle.find("ram:BillingSpecifiedPeriod", _CII) if line_settle is not None else None
        rate = _dec(_text(tax, "ram:RateApplicablePercent", _CII))
        category = _text(tax, "ram:CategoryCode", _CII)
        attributes = [(_text(pc, "ram:Description", _CII) or "", _text(pc, "ram:Value", _CII) or "")
                      for pc in el.findall(
                          "ram:SpecifiedTradeProduct/ram:ApplicableProductCharacteristic", _CII)]
        unit, attributes = _line_unit(qty.get("unitCode") if qty is not None else None, attributes)
        standard = el.find("ram:SpecifiedTradeProduct/ram:GlobalID", _CII)
        line = LineItem(
            description=_text(el, "ram:SpecifiedTradeProduct/ram:Name", _CII) or "—",
            quantity=_dec(qty.text if qty is not None else None, "1"),
            unit_price=_unit_price(
                _text(el, "ram:SpecifiedLineTradeAgreement/"
                          "ram:NetPriceProductTradePrice/ram:ChargeAmount", _CII),
                _text(el, "ram:SpecifiedLineTradeAgreement/"
                          "ram:NetPriceProductTradePrice/ram:BasisQuantity", _CII)),
            vat_rate=rate,
            unit_of_measure=unit,
            nature=_line_nature(category, attributes, breakdown_natures) if rate == 0 else None,
            article_code=_text(el, "ram:SpecifiedTradeProduct/ram:SellerAssignedID", _CII),
            article_codes=article_codes_from(
                buyer=_text(el, "ram:SpecifiedTradeProduct/ram:BuyerAssignedID", _CII),
                standard=(standard.get("schemeID"), standard.text)
                if standard is not None else (None, None),
                classifications=[(code.get("listID"), code.text) for code in el.findall(
                    "ram:SpecifiedTradeProduct/ram:DesignatedProductClassification/"
                    "ram:ClassCode", _CII)]),
            period_start=_cii_date(period.find("ram:StartDateTime", _CII)) if period is not None else None,
            period_end=_cii_date(period.find("ram:EndDateTime", _CII)) if period is not None else None,
            management_data=_management_data_from_attributes(
                _without_nature(attributes, category) if rate == 0 else attributes),
        )
        if line_settle is not None:
            for ac in line_settle.findall("ram:SpecifiedTradeAllowanceCharge", _CII):
                discount = _cii_allowance(ac)
                discount.vat_rate = None          # it is the line's
                discount.percent = _opt_dec(_text(ac, "ram:CalculationPercent", _CII))
                line.discounts.append(discount)
            _keep_true_percentages(line)
        lines.append(line)

    allowances, stamp_duty = _stamp_duty_marks([
        (_cii_allowance(ac), _text(ac, "ram:ReasonCode", _CII))
        for ac in (settlement.findall("ram:SpecifiedTradeAllowanceCharge", _CII)
                   if settlement is not None else [])])

    payments: list[Payment] = []
    terms = settlement.find("ram:SpecifiedTradePaymentTerms", _CII) if settlement is not None else None
    due = _cii_date(terms.find("ram:DueDateDateTime", _CII)) if terms is not None else None
    for pm in (settlement.findall("ram:SpecifiedTradeSettlementPaymentMeans", _CII)
               if settlement is not None else []):
        iban = _text(pm, "ram:PayeePartyCreditorFinancialAccount/ram:IBANID", _CII)
        bic = _text(pm, "ram:PayeeSpecifiedCreditorFinancialInstitution/ram:BICID", _CII)
        payments.append(Payment(
            means=_payment_means(_text(pm, "ram:TypeCode", _CII)),
            due_date=due,
            account=BankAccount(
                iban=iban,
                holder=_text(pm, "ram:PayeePartyCreditorFinancialAccount/ram:AccountName", _CII),
                bank_name=_text(pm, "ram:PayeeSpecifiedCreditorFinancialInstitution/"
                                    "ram:Name", _CII),
                bic=bic,
            ) if iban else None,
        ))

    references: list[DocumentReference] = []
    order = _text(agreement, "ram:BuyerOrderReferencedDocument/ram:IssuerAssignedID", _CII)
    if order:
        references.append(DocumentReference("order", order))
    for cr in (agreement.findall("ram:ContractReferencedDocument", _CII)
               if agreement is not None else []):
        references.append(DocumentReference("contract", _text(cr, "ram:IssuerAssignedID", _CII) or "—"))
    for dd in (delivery.findall("ram:DespatchAdviceReferencedDocument", _CII)
               if delivery is not None else []):
        references.append(DocumentReference("ddt", _text(dd, "ram:IssuerAssignedID", _CII) or "—"))
    for ird in (settlement.findall("ram:InvoiceReferencedDocument", _CII)
                if settlement is not None else []):
        references.append(DocumentReference(
            "invoice", _text(ird, "ram:IssuerAssignedID", _CII) or "—",
            _cii_date(ird.find("ram:FormattedIssueDateTime", _CII))))

    attachments = []
    for adr in (agreement.findall("ram:AdditionalReferencedDocument", _CII)
                if agreement is not None else []):
        blob = adr.find("ram:AttachmentBinaryObject", _CII)
        if blob is None or not blob.text:
            continue
        attachments.append(Attachment(
            filename=blob.get("filename") or _text(adr, "ram:IssuerAssignedID", _CII) or "allegato",
            content=base64.b64decode(blob.text),
            mime=blob.get("mimeCode") or "application/octet-stream",
            description=_text(adr, "ram:Name", _CII),
        ))

    seller = _cii_party(agreement.find("ram:SellerTradeParty", _CII) if agreement is not None else None)
    buyer = _cii_party(agreement.find("ram:BuyerTradeParty", _CII) if agreement is not None else None,
                       default_country=seller.country_code)
    return Invoice(
        number=_text(doc, "ram:ID", _CII) or "—",
        date=issue,
        seller=seller,
        buyer=buyer,
        lines=lines,
        document_type=_document_type(_text(doc, "ram:TypeCode", _CII)),
        currency=_text(settlement, "ram:InvoiceCurrencyCode", _CII) or "EUR",
        causale=_text(doc, "ram:IncludedNote/ram:Content", _CII),
        payments=payments,
        buyer_reference=_text(agreement, "ram:BuyerReference", _CII),
        allowances_charges=allowances,
        references=references,
        attachments=attachments,
        payment_terms_note=_text(terms, "ram:Description", _CII) if terms is not None else None,
        stamp_duty=stamp_duty,
        rounding=_opt_dec(_text(settlement, "ram:SpecifiedTradeSettlementHeaderMonetarySummation/"
                                            "ram:RoundingAmount", _CII)),
    )


def _charge_rate(percent: str | None, category: str | None) -> Decimal | None:
    """The VAT rate a document charge belongs to.

    A category carrying no percent — "O", outside the scope of VAT, which is how
    both syntaxes rendered an Italian bollo up to 0.12.0 — means a rate of
    **zero**, not "unspecified". Returning ``None`` sent it to the first line's
    bucket, so a 2.00 stamp duty came back attracting 22% VAT and inflated the
    document.
    ``None`` stays reserved for a charge that genuinely names no category.
    """
    if percent not in (None, ""):
        return _dec(percent)
    return Decimal("0") if category else None


def _cii_allowance(el: ET.Element) -> AllowanceCharge:
    flag = el.find("ram:ChargeIndicator/udt:Indicator", _CII)
    return AllowanceCharge(
        amount=_dec(_text(el, "ram:ActualAmount", _CII)),
        is_charge=(flag.text or "").strip().lower() == "true" if flag is not None else False,
        vat_rate=_charge_rate(_text(el, "ram:CategoryTradeTax/ram:RateApplicablePercent", _CII),
                              _text(el, "ram:CategoryTradeTax/ram:CategoryCode", _CII)),
        reason=_text(el, "ram:Reason", _CII),
    )


def _stamp_duty_marks(
        entries: list[tuple[AllowanceCharge, str | None]],
) -> tuple[list[AllowanceCharge], Decimal | None]:
    """The document allowances and charges, and the bollo the CIUS-IT marks among them.

    The mark (code ``SAE``, or ``95`` with reason ``BOLLO`` on a credit note:
    :func:`einvoice.stamp_duty.is_en16931_stamp_duty_mark`) says the bollo is
    paid. At zero, which is what BR-IT-DC-480 prescribes and this package
    writes, it is only that: ``stamp_duty`` is the 2 euro the Agenzia counts for
    every invoice that declares it, whatever the amount written. With an amount,
    the sender charges it to the buyer (the AgID mapping writes ``ImportoBollo``
    there, zero «in caso di mancato addebito»): the charge stays among the
    charges, because it is money the document asks for, and its amount becomes
    ``stamp_duty``.
    """
    kept: list[AllowanceCharge] = []
    stamp_duty: Decimal | None = None
    for entry, code in entries:
        if not is_en16931_stamp_duty_mark(code, entry.reason):
            kept.append(entry)
            continue
        if entry.amount:
            kept.append(entry)
            stamp_duty = entry.amount
        elif stamp_duty is None:
            stamp_duty = STAMP_DUTY_AMOUNT
    return kept, stamp_duty


def _fpa_stamp_duty(general: ET.Element) -> Decimal | None:
    """``DatiBollo``: the bollo is declared whenever the block is there.

    ``BolloVirtuale`` is mandatory in it and only ever ``SI``; ``ImportoBollo``
    is optional (specifiche tecniche 1.10: «va valorizzato BolloVirtuale, mentre
    ImportoBollo è opzionale»), and the AgID mapping writes it as zero when the
    bollo is not charged to the buyer. Reading only the amount lost the
    declaration in both cases: a file with ``BolloVirtuale`` and no amount came
    back without a bollo, and re-issued without ``DatiBollo``. The Agenzia counts
    2 euro for every invoice that declares it, «indipendentemente dalla
    valorizzazione» of the amount (guide of June 2026).
    """
    if general.find("DatiBollo") is None:
        return None
    amount = _opt_dec(_text(general, "DatiBollo/ImportoBollo", {}))
    return amount if amount else STAMP_DUTY_AMOUNT


# ── FatturaPA ──────────────────────────────────────────────────────────────


def _fpa_party(el: ET.Element | None, *, seller: bool) -> Party:
    if el is None:
        raise ValidationError("FatturaPA: blocco anagrafico mancante")
    anag = el.find("DatiAnagrafici")
    sede = el.find("Sede")
    country = (_text(sede, "Nazione", {}) or "IT") if sede is not None else "IT"
    office = _text(el, "IscrizioneREA/Ufficio", {})
    number = _text(el, "IscrizioneREA/NumeroREA", {})
    rea = f"{office}-{number}" if office and number else (office or number)
    return Party(
        name=_text(anag, "Anagrafica/Denominazione", {}),
        first_name=_text(anag, "Anagrafica/Nome", {}),
        last_name=_text(anag, "Anagrafica/Cognome", {}),
        vat_number=_text(anag, "IdFiscaleIVA/IdCodice", {}),
        tax_code=_text(anag, "CodiceFiscale", {}),
        country_code=_text(anag, "IdFiscaleIVA/IdPaese", {}) or country,
        tax_regime=(_text(anag, "RegimeFiscale", {}) or "RF01") if seller else "RF01",
        registration_number=rea,
        email=_text(el, "Contatti/Email", {}),
        phone=_text(el, "Contatti/Telefono", {}),
        address=Address(
            street=_text(sede, "Indirizzo", {}) or "—",
            postcode=_text(sede, "CAP", {}) or "00000",
            city=_text(sede, "Comune", {}) or "—",
            province=_text(sede, "Provincia", {}),
            country=country,
        ),
    )


@reader
def parse_fattura_xml(xml: bytes | str) -> Invoice:
    """Parse FatturaPA 1.2 (SdI).

    The one format that preserves the Italian blocks: ritenuta, cassa
    previdenziale, bollo and the ``Natura`` sub-codes all have dedicated
    elements here, so a FatturaPA round-trip is lossless where a UBL one is not.
    """
    return _fattura_invoice(read_root(xml))


def _fattura_invoice(root: ET.Element) -> Invoice:
    bodies = _fattura_bodies(root)
    if len(bodies) > 1:
        # Silenziosamente ne leggeva una sola. Su un flusso di fatture ricevute
        # significa che le altre non entrano in contabilità e nessuno se ne
        # accorge: il file è valido, il parsing non fallisce, e mancano dei
        # soldi. Meglio un errore che nomina il numero esatto.
        raise ValidationError(
            f"FatturaPA: il file contiene {len(bodies)} fatture (lotto). "
            "parse_invoice() ne restituisce una sola: usa parse_invoices() per "
            "leggerle tutte."
        )
    return _parse_fattura_body(root, bodies[0])


def _fattura_bodies(root) -> list:
    """I ``FatturaElettronicaBody`` del file, comunque sia stato spedito.

    FatturaPA arriva col prefisso ``p:``, a volte senza namespace del tutto
    (certi intermediari lo tolgono): si cerca in entrambi i modi.
    """
    bodies = root.findall(f"{{{FPA}}}FatturaElettronicaBody") or \
        root.findall("FatturaElettronicaBody")
    if not bodies:
        raise ValidationError("FatturaPA: header o body mancante")
    return bodies


@reader
def parse_fattura_batch(xml: bytes | str) -> list[Invoice]:
    """Tutte le fatture di un file FatturaPA, anche quando ce n'è una sola.

    Un file può contenere più ``FatturaElettronicaBody`` con lo stesso cedente e
    lo stesso cessionario — è un **lotto**, ed è come si mandano più fatture
    allo stesso cliente in una trasmissione. L'intestazione è condivisa: cambia
    solo il corpo.
    """
    return _fattura_batch(read_root(xml))


def _fattura_batch(root: ET.Element) -> list[Invoice]:
    return [_parse_fattura_body(root, body) for body in _fattura_bodies(root)]


def _fpa_child(root: ET.Element, name: str) -> ET.Element | None:
    """A child of the root, with the namespace or without it."""
    found = root.find(f"{{{FPA}}}{name}")
    return found if found is not None else root.find(name)


def _is_simplified(root: ET.Element) -> bool:
    return root.tag.rsplit("}", 1)[-1] == "FatturaElettronicaSemplificata"


def _simplified_party(el: ET.Element | None, *, seller: bool) -> Party:
    """A party of the simplified invoice.

    The seller is spelled out as in the ordinary one, only flatter. The buyer
    is the reason the format exists: ``IdentificativiFiscali`` is mandatory and
    everything else — name, address — is one optional block, so a buyer with a
    codice fiscale and nothing more is a complete buyer here.
    """
    if el is None:
        raise ValidationError("FatturaPA semplificata: blocco anagrafico mancante")
    ids = el if seller else el.find("IdentificativiFiscali")
    names = el if seller else el.find("AltriDatiIdentificativi")
    sede = names.find("Sede") if names is not None else None
    country = _text(ids, "IdFiscaleIVA/IdPaese", {}) or (
        _text(sede, "Nazione", {}) if sede is not None else None) or "IT"
    office = _text(el, "IscrizioneREA/Ufficio", {})
    number = _text(el, "IscrizioneREA/NumeroREA", {})
    return Party(
        name=_text(names, "Denominazione", {}),
        first_name=_text(names, "Nome", {}),
        last_name=_text(names, "Cognome", {}),
        vat_number=_text(ids, "IdFiscaleIVA/IdCodice", {}),
        tax_code=_text(ids, "CodiceFiscale", {}),
        country_code=country,
        tax_regime=(_text(el, "RegimeFiscale", {}) or "RF01") if seller else "RF01",
        registration_number=f"{office}-{number}" if office and number else None,
        address=Address(
            street=_text(sede, "Indirizzo", {}) or "—",
            postcode=_text(sede, "CAP", {}) or "00000",
            city=_text(sede, "Comune", {}) or "—",
            province=_text(sede, "Provincia", {}),
            country=_text(sede, "Nazione", {}) or country,
        ) if sede is not None else None,
    )


def _parse_simplified_body(root: ET.Element, body: ET.Element) -> Invoice:
    """One body of a *fattura semplificata* (FSM10).

    Each ``DatiBeniServizi`` is an amount with the VAT inside plus what it
    takes to remove it — the rate, or the tax itself. It comes back as a line
    of quantity one whose net price is the amount scorporated, which is the
    only reading that re-adds up to what the document says.
    """
    header = root.find("FatturaElettronicaHeader")
    general = body.find("DatiGenerali/DatiGeneraliDocumento")
    if header is None or general is None:
        raise ValidationError("FatturaPA semplificata: header o DatiGeneraliDocumento mancante")
    issue = _iso_date(_text(general, "Data", {}))
    if issue is None:
        raise ValidationError("FatturaPA semplificata: DatiGeneraliDocumento/Data mancante")

    lines: list[LineItem] = []
    for el in body.findall("DatiBeniServizi"):
        gross = _dec(_text(el, "Importo", {}))
        rate = _opt_dec(_text(el, "DatiIVA/Aliquota", {}))
        tax = _opt_dec(_text(el, "DatiIVA/Imposta", {}))
        if rate is None:
            # Only the tax is given: the rate is whatever turns the net into it.
            net = gross - (tax or Decimal("0"))
            rate = q2((tax or Decimal("0")) / net * Decimal("100")) if net else Decimal("0")
        nature_code = _text(el, "Natura", {})
        line = LineItem.from_gross(_text(el, "Descrizione", {}) or "—", Decimal("1"), gross, rate)
        line.nature = _fpa_nature(nature_code)
        line.exemption_reason = _text(el, "RiferimentoNormativo", {})
        lines.append(line)

    references = []
    rectified = body.find("DatiGenerali/DatiFatturaRettificata")
    causale = None
    if rectified is not None:
        references.append(DocumentReference(
            "invoice", _text(rectified, "NumeroFR", {}) or "—",
            _iso_date(_text(rectified, "DataFR", {}))))
        causale = _text(rectified, "ElementiRettificati", {})
    attachments = []
    for att in body.findall("Allegati"):
        payload = _text(att, "Attachment", {})
        if not payload:
            continue
        fmt = (_text(att, "FormatoAttachment", {}) or "").lower()
        attachments.append(Attachment(
            filename=_text(att, "NomeAttachment", {}) or "allegato",
            content=base64.b64decode(payload),
            mime=f"application/{fmt}" if fmt else "application/octet-stream",
            description=_text(att, "DescrizioneAttachment", {}),
        ))
    doc_type = _text(general, "TipoDocumento", {})
    return Invoice(
        number=_text(general, "Numero", {}) or "—",
        date=issue,
        seller=_simplified_party(header.find("CedentePrestatore"), seller=True),
        buyer=_simplified_party(header.find("CessionarioCommittente"), seller=False),
        lines=lines,
        document_type=DocumentType(doc_type) if doc_type else DocumentType.SIMPLIFIED_INVOICE,
        currency=_text(general, "Divisa", {}) or "EUR",
        causale=causale,
        references=references,
        recipient_code=_text(header, "DatiTrasmissione/CodiceDestinatario", {}),
        recipient_pec=_text(header, "DatiTrasmissione/PECDestinatario", {}),
        attachments=attachments,
        # FSM10 has BolloVirtuale alone, no amount: the bollo is the 2 euro the
        # Agenzia counts. It used to be dropped on the way back.
        stamp_duty=STAMP_DUTY_AMOUNT if _text(general, "BolloVirtuale", {}) == "SI" else None,
    )


def _parse_fattura_body(root, body) -> Invoice:
    if _is_simplified(root):
        return _parse_simplified_body(root, body)
    header = _fpa_child(root, "FatturaElettronicaHeader")
    if header is None:
        raise ValidationError("FatturaPA: header o body mancante")

    general = body.find("DatiGenerali/DatiGeneraliDocumento")
    if general is None:
        raise ValidationError("FatturaPA: DatiGeneraliDocumento mancante")
    # Previously this block was only reached because a missing DatiGenerali made
    # the date lookup return None too. That is a real invariant resting on an
    # accident: checking the block itself keeps the later `.findall` calls safe
    # even if the date check ever moves.
    issue = _iso_date(_text(general, "Data", {}))
    if issue is None:
        raise ValidationError("FatturaPA: DatiGeneraliDocumento/Data mancante")

    lines: list[LineItem] = []
    line_allowances: list[AllowanceCharge] = []
    for el in body.findall("DatiBeniServizi/DettaglioLinee"):
        allowance = _fpa_allowance_line(el)
        if allowance is not None:
            line_allowances.append(allowance)
            continue
        nature_code = _text(el, "Natura", {})
        codes = _fpa_article_codes(el)
        line = LineItem(
            description=_text(el, "Descrizione", {}) or "—",
            quantity=_dec(_text(el, "Quantita", {}), "1"),
            unit_price=_dec(_text(el, "PrezzoUnitario", {})),
            vat_rate=_dec(_text(el, "AliquotaIVA", {})),
            unit_of_measure=_text(el, "UnitaMisura", {}),
            nature=VatNature(nature_code) if nature_code else None,
            article_code=codes[0].value if codes else None,
            article_code_type=codes[0].kind if codes else "INTERNO",
            period_start=_iso_date(_text(el, "DataInizioPeriodo", {})),
            period_end=_iso_date(_text(el, "DataFinePeriodo", {})),
            management_data=[_fpa_management_data(md) for md in el.findall("AltriDatiGestionali")],
            article_codes=codes[1:],
        )
        line.discounts = _fpa_line_discounts(el, line)
        _keep_true_percentages(line)
        lines.append(line)

    payments: list[Payment] = []
    # Each DatiPagamento has its own condition: an advance already paid (TP03)
    # and the instalments of the rest (TP01) are two blocks of one invoice.
    conditions = {id(dp): _text(block, "CondizioniPagamento", {}) or "TP02"
                  for block in body.findall("DatiPagamento")
                  for dp in block.findall("DettaglioPagamento")}
    for dp in body.findall("DatiPagamento/DettaglioPagamento"):
        iban = _text(dp, "IBAN", {})
        means_code = _text(dp, "ModalitaPagamento", {})
        payments.append(Payment(
            means=PaymentMeans(means_code) if means_code else PaymentMeans.BANK_TRANSFER,
            amount=_opt_dec(_text(dp, "ImportoPagamento", {})),
            due_date=_iso_date(_text(dp, "DataScadenzaPagamento", {})),
            condition=conditions[id(dp)],
            account=BankAccount(
                iban=iban,
                bank_name=_text(dp, "IstitutoFinanziario", {}),
                holder=_text(dp, "Beneficiario", {}),
                bic=_text(dp, "BIC", {}),
            ) if iban else None,
        ))

    references: list[DocumentReference] = []
    for kind, tag in (("order", "DatiOrdineAcquisto"), ("contract", "DatiContratto"),
                      ("invoice", "DatiFattureCollegate"), ("ddt", "DatiDDT")):
        for ref in body.findall(f"DatiGenerali/{tag}"):
            if kind == "ddt":
                # NumeroDDT/DataDDT is the schema; IdDocumento/Data is how this
                # package itself wrote DDTs before 0.10.0, and files of that
                # shape exist in archives.
                doc_id = _text(ref, "NumeroDDT", {}) or _text(ref, "IdDocumento", {})
                when = _text(ref, "DataDDT", {}) or _text(ref, "Data", {})
            else:
                doc_id = _text(ref, "IdDocumento", {})
                when = _text(ref, "Data", {})
            if doc_id:
                # The line numbers were written and never read back: a DDT
                # covering lines 1–3 came back covering the whole invoice.
                lines_ref = [int(n.text) for n in ref.findall("RiferimentoNumeroLinea")
                             if n.text and n.text.strip().isdigit()]
                references.append(DocumentReference(kind, doc_id, _iso_date(when), lines_ref))

    # ── the Italian blocks the other two syntaxes cannot carry ──────────
    withholdings = [
        WithholdingTax(
            amount=_dec(_text(w, "ImportoRitenuta", {})),
            rate=_dec(_text(w, "AliquotaRitenuta", {})),
            kind=WithholdingType(_text(w, "TipoRitenuta", {}) or "RT01"),
            reason=_text(w, "CausalePagamento", {}) or "A",
        )
        for w in general.findall("DatiRitenuta")
    ]
    funds = [
        SocialSecurityFund(
            kind=_text(f, "TipoCassa", {}) or "TC01",
            rate=_dec(_text(f, "AlCassa", {})),
            amount=_dec(_text(f, "ImportoContributoCassa", {})),
            taxable=_opt_dec(_text(f, "ImponibileCassa", {})),
            vat_rate=_dec(_text(f, "AliquotaIVA", {})),
            nature=_fpa_nature(_text(f, "Natura", {})),
            withheld=_text(f, "Ritenuta", {}) == "SI",
        )
        for f in general.findall("DatiCassaPrevidenziale")
    ]
    # A document discount may be written as a percentage only. Its base is not
    # spelled out by the specification; the goods and the fund contribution —
    # what the discount can apply to — is the reading that re-adds up, and if
    # the sender meant something else compare_declared_totals shows the gap.
    # Reading only Importo made every such discount zero.
    goods = sum((ln.total for ln in lines), Decimal("0")) + sum(
        (_dec(_text(f, "ImportoContributoCassa", {})) for f in general.findall("DatiCassaPrevidenziale")),
        Decimal("0"))
    # First the ones written as lines (their rate is explicit), then the
    # 2.1.1.8 block of files written before 0.11.0 or by other software.
    allowances = list(line_allowances)
    for sm in general.findall("ScontoMaggiorazione"):
        amount = _opt_dec(_text(sm, "Importo", {}))
        percent = _opt_dec(_text(sm, "Percentuale", {}))
        if amount is None and percent is not None:
            amount = q2(goods * percent / Decimal("100"))
        if amount is None:
            continue
        allowances.append(AllowanceCharge(amount=amount, is_charge=_text(sm, "Tipo", {}) == "MG"))
    attachments = []
    for att in body.findall("Allegati"):
        payload = _text(att, "Attachment", {})
        if not payload:
            continue
        fmt = (_text(att, "FormatoAttachment", {}) or "").lower()
        attachments.append(Attachment(
            filename=_text(att, "NomeAttachment", {}) or "allegato",
            content=base64.b64decode(payload),
            mime=f"application/{fmt}" if fmt else "application/octet-stream",
            description=_text(att, "DescrizioneAttachment", {}),
        ))

    doc_type = _text(general, "TipoDocumento", {})
    invoice = Invoice(
        number=_text(general, "Numero", {}) or "—",
        date=issue,
        seller=_fpa_party(header.find("CedentePrestatore"), seller=True),
        buyer=_fpa_party(header.find("CessionarioCommittente"), seller=False),
        lines=lines,
        document_type=DocumentType(doc_type) if doc_type else DocumentType.INVOICE,
        currency=_text(general, "Divisa", {}) or "EUR",
        # Causale is 0..N elements of 200 characters: a long one arrives split,
        # and reading only the first cut it off at the 200th character.
        causale=" ".join(c.text.strip() for c in general.findall("Causale")
                         if c.text and c.text.strip()) or None,
        payments=payments,
        references=references,
        buyer_reference=_fpa_buyer_reference(header, body),
        recipient_code=_text(header, "DatiTrasmissione/CodiceDestinatario", {}),
        recipient_pec=_text(header, "DatiTrasmissione/PECDestinatario", {}),
        stamp_duty=_fpa_stamp_duty(general),
        rounding=_opt_dec(_text(general, "Arrotondamento", {})),
        withholdings=withholdings,
        funds=funds,
        allowances_charges=allowances,
        attachments=attachments,
        art73=_text(general, "Art73", {}) == "SI",
        exigibility=_fpa_exigibility(body),
        transport=_fpa_transport(body.find("DatiGenerali/DatiTrasporto")),
        transmission_format=_fpa_transmission_format(header),
    )
    _attribute_document_allowances(invoice, body)
    _attribute_legal_references(invoice, body)
    return invoice


def _attribute_legal_references(invoice: Invoice, body: ET.Element) -> None:
    """``RiferimentoNormativo`` of each summary back onto the lines it covers.

    The renderer writes it from the first line of the (rate, nature) bucket
    that carries one — the caller's «Esente art. 10 n. 18» — and the parser
    used to leave it in the file: on the way back the line had no text, and
    re-issuing the invoice wrote the package's default in its place. Now the
    text goes back on that first line, unless it is the default the package
    itself writes for the document's date (DPR 633/72 up to 2026, the testo
    unico IVA from 2027): that one the renderer produces again from the nature.
    """
    from .formats.latin import to_latin

    first: dict[tuple[VatNature | None, Decimal], LineItem] = {}
    for line in invoice.lines:
        first.setdefault((line.nature, line.vat_rate), line)
    for summary in body.findall("DatiBeniServizi/DatiRiepilogo"):
        text = _text(summary, "RiferimentoNormativo", {})
        nature = _fpa_nature(_text(summary, "Natura", {}))
        if not text or nature is None:
            continue
        default = to_latin(nature.exemption_reason_on(invoice.date),
                           field="RiferimentoNormativo", required=False)
        if text == default:
            continue
        rate = _opt_dec(_text(summary, "AliquotaIVA", {}))
        covered = first.get((nature, rate)) if rate is not None else None
        if covered is not None and covered.exemption_reason is None:
            covered.exemption_reason = text


#: The description this package writes on an allowance line that has no reason.
_FPA_ALLOWANCE_DEFAULTS = {"SC": "Sconto", "AC": "Maggiorazione"}


def _fpa_allowance_line(el: ET.Element) -> AllowanceCharge | None:
    """A ``DettaglioLinee`` that is a document allowance or charge, or ``None``.

    Since 0.11.0 the renderer writes document-level allowances as lines typed
    ``TipoCessionePrestazione`` SC / AC, because that is the only place where
    SdI's own arithmetic (check 00422) sees them. Read back, they return to
    being what they are in the model — and with their VAT rate, which the old
    2.1.1.8 block could not carry.

    Recognised strictly by the shape we write: the type, **no** ``Quantita``,
    and the sign that type implies. A discount line another program wrote with
    a quantity, or a "premio" (PR) with goods and a normal value, stays a line:
    turning those into allowances would be a reinterpretation, not a reading.
    """
    kind = _text(el, "TipoCessionePrestazione", {})
    if kind not in _FPA_ALLOWANCE_DEFAULTS or _text(el, "Quantita", {}) is not None:
        return None
    # A line with its own discounts or management data is not one we wrote as
    # an allowance, and an allowance has nowhere to keep them.
    if el.find("ScontoMaggiorazione") is not None or el.find("AltriDatiGestionali") is not None:
        return None
    total = _dec(_text(el, "PrezzoTotale", {}))
    is_charge = kind == "AC"
    if total == 0 or (total > 0) != is_charge:
        return None
    description = _text(el, "Descrizione", {})
    return AllowanceCharge(
        amount=abs(total), is_charge=is_charge,
        vat_rate=_dec(_text(el, "AliquotaIVA", {})),
        reason=None if description == _FPA_ALLOWANCE_DEFAULTS[kind] else description,
    )


def _fpa_article_codes(el: ET.Element) -> list[ArticleCode]:
    """Every ``CodiceArticolo`` of a line, in the order of the file.

    The first is the line's main code. Up to 0.12.1 the others were dropped:
    a supplier's invoice that names an article by its own code, the
    manufacturer's and the EAN came back with one of the three.
    """
    return [ArticleCode(_text(code, "CodiceTipo", {}) or "INTERNO", value)
            for code in el.findall("CodiceArticolo")
            if (value := _text(code, "CodiceValore", {}))]


def _fpa_management_data(el: ET.Element) -> ManagementData:
    """One ``AltriDatiGestionali`` block, every reference as written."""
    return ManagementData(
        kind=_text(el, "TipoDato", {}) or "",
        text=_text(el, "RiferimentoTesto", {}),
        number=_opt_dec(_text(el, "RiferimentoNumero", {})),
        date=_iso_date(_text(el, "RiferimentoData", {})),
    )


#: How a reference travels as an EN 16931 item attribute value (BT-161), and
#: how it is told apart on the way back: an ISO date is a date, a number in the
#: form the renderers write (two to eight decimals) is a number, anything else
#: is text. Declared in docs/PARSING.md: a text that looks like one of the two
#: comes back in the other slot.
_ATTRIBUTE_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ATTRIBUTE_NUMBER = re.compile(r"^-?\d{1,11}\.\d{2,8}$")


def _management_data_from_attributes(pairs: list[tuple[str, str]]) -> list[ManagementData]:
    """EN 16931 item attributes (BG-32: name, value) back into ``AltriDatiGestionali``.

    The renderers write one attribute per reference, named after ``TipoDato``;
    consecutive attributes with the same name fill one block until a slot
    repeats. An attribute without a value keeps its name alone, as
    ``TipoDato`` can stand alone (``NB1``).
    """
    out: list[ManagementData] = []
    for name, value in pairs:
        kind = (name or "").strip()
        if not kind:
            continue
        text = (value or "").strip()
        if text == kind:
            text = ""          # a TipoDato alone (NB1): the name repeated as value
        current = out[-1] if out and out[-1].kind == kind else None
        when = _iso_date(text) if _ATTRIBUTE_DATE.fullmatch(text) else None
        number = _opt_dec(text) if when is None and _ATTRIBUTE_NUMBER.fullmatch(text) else None
        slot = "date" if when is not None else "number" if number is not None else "text"
        if not text:
            if current is None:
                out.append(ManagementData(kind))
            continue
        if current is None or getattr(current, slot) is not None:
            current = ManagementData(kind)
            out.append(current)
        if when is not None:
            current.date = when
        elif number is not None:
            current.number = number
        else:
            current.text = text
    return out


def _keep_true_percentages(line: LineItem) -> None:
    """A received percentage stays only where it gives the amount beside it.

    Suppliers mean different things by it: «50+10» as 45% of the list price or
    as 40%, a UBL factor of 0.05 for 5%. The amount is what they charge; a
    percentage that does not lead to it would be read as a mistake in their
    invoice, by who prints it and by :meth:`Invoice.check`.
    """
    for discount, percent in zip(line.discounts, line.discount_percentages(), strict=True):
        discount.percent = percent


def _fpa_line_discounts(el: ET.Element, line: LineItem) -> list[AllowanceCharge]:
    """The line's ``ScontoMaggiorazione`` as model discounts.

    In FatturaPA a line discount is **per unit**: SdI checks
    ``PrezzoTotale = (PrezzoUnitario − ΣSconti + ΣMaggiorazioni) × Quantita``
    (00423). The model's line discount is a line-total amount, as in EN 16931,
    so the per-unit value is multiplied back by the quantity. A discount may
    also be a ``Percentuale`` instead of an ``Importo``: SdI applies those in
    cascade, each on the unit price left by the previous one, and when both are
    present the ``Importo`` is the one that counts. Reading only ``Importo``
    turned every percentage discount of an incoming invoice into zero — and,
    since totals are recomputed from the lines, overstated what was owed.
    """
    out: list[AllowanceCharge] = []
    running = line.unit_price
    for sm in el.findall("ScontoMaggiorazione"):
        is_charge = _text(sm, "Tipo", {}) == "MG"
        amount = _opt_dec(_text(sm, "Importo", {}))
        percent = _opt_dec(_text(sm, "Percentuale", {}))
        if amount is not None:
            per_unit = amount
        elif percent is not None:
            per_unit = running * percent / Decimal("100")
        else:
            continue
        running = running + per_unit if is_charge else running - per_unit
        out.append(AllowanceCharge(amount=q2(per_unit * line.quantity), is_charge=is_charge,
                                   percent=percent))
    return out


def _fpa_transport(el: ET.Element | None) -> TransportDetails | None:
    """``DatiTrasporto`` → :class:`TransportDetails`.

    Two fields have no home in FatturaPA and cannot come back: *who* transports
    (mittente/destinatario) when there is no carrier block, and the freight
    terms (porto franco/assegnato). Both are declared losses.
    """
    if el is None:
        return None
    from .i18n import translate

    carrier = None
    dav = el.find("DatiAnagraficiVettore")
    if dav is not None:
        name = _text(dav, "Anagrafica/Denominazione", {}) or " ".join(
            p for p in (_text(dav, "Anagrafica/Nome", {}), _text(dav, "Anagrafica/Cognome", {})) if p)
        carrier = Carrier(
            name=name or "—",
            vat_number=_text(dav, "IdFiscaleIVA/IdCodice", {}),
            country_code=_text(dav, "IdFiscaleIVA/IdPaese", {}) or "IT",
            tax_code=_text(dav, "CodiceFiscale", {}),
            license_number=_text(dav, "NumeroLicenzaGuida", {}),
        )
    reason, reason_text = TransportReason.OTHER, _text(el, "CausaleTrasporto", {})
    if reason_text:
        head, _, tail = reason_text.partition(":")
        for candidate in TransportReason:
            if candidate is not TransportReason.OTHER and head.strip().casefold() == \
                    translate(f"transport_reason.{candidate.value}", "it").casefold():
                reason, reason_text = candidate, (tail.strip() or None)
                break
    start = None
    pickup = _text(el, "DataOraRitiro", {})
    if pickup:
        try:
            start = datetime.fromisoformat(pickup)
        except ValueError:
            start = None
    if start is None:
        day = _iso_date(_text(el, "DataInizioTrasporto", {}))
        start = datetime(day.year, day.month, day.day) if day else None
    resa = el.find("IndirizzoResa")
    packages = _text(el, "NumeroColli", {})
    return TransportDetails(
        reason=reason,
        reason_text=reason_text,
        by=TransportBy.CARRIER if carrier is not None else TransportBy.SENDER,
        carrier=carrier,
        means=_text(el, "MezzoTrasporto", {}),
        packages=int(packages) if packages and packages.strip().isdigit() else None,
        goods_appearance=_text(el, "Descrizione", {}),
        gross_weight=_opt_dec(_text(el, "PesoLordo", {})),
        net_weight=_opt_dec(_text(el, "PesoNetto", {})),
        weight_unit=_text(el, "UnitaMisuraPeso", {}) or "kg",
        start=start,
        incoterm=_text(el, "TipoResa", {}),
        delivery_address=Address(
            street=_text(resa, "Indirizzo", {}) or "—",
            postcode=_text(resa, "CAP", {}) or "00000",
            city=_text(resa, "Comune", {}) or "—",
            province=_text(resa, "Provincia", {}),
            country=_text(resa, "Nazione", {}) or "IT",
        ) if resa is not None else None,
    )


def _attribute_document_allowances(invoice: Invoice, body: ET.Element) -> None:
    """Rimette allo sconto documento l'aliquota a cui appartiene.

    ``ScontoMaggiorazione`` a livello documento, nello schema FatturaPA, **non
    ha** ``AliquotaIVA``: il campo non esiste, quindi non è che il renderer lo
    perda — il formato non lo trasporta. Rileggendo il file lo sconto restava
    senza aliquota e, alla riemissione, finiva nel bucket di default (quello
    della prima riga). Su una fattura con più aliquote questo **sposta
    imponibile da un'aliquota all'altra**: cinque euro di sconto che nascono
    sull'esente e rinascono sul 22% inventano 1,10 € di IVA, e il flusso
    «ricevi → archivia → inoltra» che questo pacchetto documenta lo faceva in
    silenzio.

    L'informazione però nel file c'è, solo in un altro punto: i
    ``DatiRiepilogo`` dichiarano l'imponibile per aliquota, e la differenza fra
    quello e la somma delle righe *è* lo sconto. Qui si legge quella
    differenza.

    Si assegna **solo su corrispondenza esatta**, o quando un solo bucket si
    muove. Nel dubbio si lascia ``None``: un'attribuzione inventata sarebbe lo
    stesso spostamento di imponibile di prima, con l'aggravante di sembrare
    intenzionale. Quel che resta non attribuito lo segnala
    :func:`compare_declared_totals`.
    """
    pending = [ac for ac in invoice.allowances_charges if ac.vat_rate is None]
    if not pending:
        return

    declared: dict[str, Decimal] = {}
    for riep in body.findall("DatiBeniServizi/DatiRiepilogo"):
        rate, taxable = _text(riep, "AliquotaIVA", {}), _text(riep, "ImponibileImporto", {})
        if rate is None or taxable is None:
            continue
        declared[f"{_dec(rate):.2f}"] = declared.get(f"{_dec(rate):.2f}", Decimal("0")) + _dec(taxable)
    if not declared:
        return

    # L'imponibile per aliquota *senza* gli sconti documento: righe più cassa
    # previdenziale, esattamente come lo compone ``vat_summary``.
    computed: dict[str, Decimal] = {}
    for ln in invoice.lines:
        key = f"{ln.vat_rate:.2f}"
        computed[key] = computed.get(key, Decimal("0")) + ln.total
    for fund in invoice.funds:
        key = f"{fund.vat_rate:.2f}"
        computed[key] = computed.get(key, Decimal("0")) + fund.amount
    # Gli sconti scritti come riga (dalla 0.11.0) la loro aliquota la portano
    # già, e nel riepilogo dichiarato ci sono: vanno contati qui, altrimenti la
    # loro differenza verrebbe attribuita a uno sconto del vecchio blocco.
    for ac in invoice.allowances_charges:
        if ac.vat_rate is not None:
            key = f"{ac.vat_rate:.2f}"
            computed[key] = computed.get(key, Decimal("0")) + ac.signed

    # Anche le aliquote che NESSUNA riga usa: una maggiorazione di documento al
    # 4% su una fattura di sole righe al 22% ha un riepilogo tutto suo, e senza
    # guardare lì restava senza aliquota — per rinascere al 22% alla
    # riemissione, con 0,54 € di IVA in più su tre euro di maggiorazione.
    for key in declared:
        computed.setdefault(key, Decimal("0"))
    deltas = {
        key: q2(value) - declared[key]
        for key, value in computed.items()
        if key in declared and q2(value) != declared[key]
    }
    if not deltas:
        return

    moved: dict[Decimal, list[str]] = {}
    for key, delta in reversed(deltas.items()):
        moved.setdefault(delta, []).append(key)
    for ac in pending:
        wanted = -ac.signed          # uno sconto abbassa il bucket in cui sta
        match = moved[wanted].pop() if moved.get(wanted) else None
        if match is None and len(deltas) == 1 and len(pending) == 1:
            # Un solo bucket si è mosso: lo sconto non può che stare lì, anche
            # se l'importo non torna al centesimo — quello è un problema di
            # aritmetica del fornitore, e lo dice compare_declared_totals.
            match = next(iter(deltas))
        if match is None:
            continue
        ac.vat_rate = D(match)


def _fpa_transmission_format(header: ET.Element) -> TransmissionFormat:
    """A chi va il file: un ente pubblico (FPA12) o un privato.

    Decide la lunghezza del codice destinatario. Persa, una fattura a un ente riletta dal
    suo file non passava più i controlli, e riscritta diventava una fattura fra privati.
    """
    public = _text(header, "DatiTrasmissione/FormatoTrasmissione", {}) == TransmissionFormat.PA.value
    return TransmissionFormat.PA if public else TransmissionFormat.PRIVATE


def _fpa_nature(code: str | None) -> VatNature | None:
    """A FatturaPA ``Natura`` is the exact code — no narrowing needed here."""
    try:
        return VatNature(code) if code else None
    except ValueError:
        return None


def _fpa_exigibility(body: ET.Element) -> VatExigibility | None:
    """``EsigibilitaIVA`` lives on each riepilogo; they agree in practice, so
    the first one that states it speaks for the document."""
    for riep in body.findall("DatiBeniServizi/DatiRiepilogo"):
        value = _text(riep, "EsigibilitaIVA", {})
        if value:
            try:
                return VatExigibility(value)
            except ValueError:
                return None
    return None


def _fpa_buyer_reference(header: ET.Element, body: ET.Element) -> str | None:
    """BT-10: ``CodiceCommessaConvenzione`` of the purchase orders that cover the whole
    document, when they agree on one (AgID, Regole tecniche v2.4, 2.1.2.5). On a line-level
    order it is BT-128, not BT-10.

    Up to 0.10.0 this package wrote it as ``CessionarioCommittente/RiferimentoAmministrazione``:
    SdI discards those files, but they may sit in an archive."""
    codes = {_text(order, "CodiceCommessaConvenzione", {})
             for order in body.findall("DatiGenerali/DatiOrdineAcquisto")
             if order.find("RiferimentoNumeroLinea") is None} - {None}
    if len(codes) == 1:
        return codes.pop()
    return _text(header, "CessionarioCommittente/RiferimentoAmministrazione", {})


# ── declared vs computed ───────────────────────────────────────────────────


@reader
def compare_declared_totals(xml: bytes | str) -> dict[str, Decimal | None]:
    """The totals a document *claims*, beside the ones its lines *produce*.

    A supplier's arithmetic is their own; importing their stated total as fact
    hides the case where it disagrees with their own lines. This returns both so
    the difference is visible:

        result = compare_declared_totals(received_xml)
        if result["difference"]:
            ...  # query it before paying

    ``declared`` is ``None`` when the document states no total (a header-only
    Factur-X profile, or a stripped-down FatturaPA).

    ``stamp_duty_recharged`` names the one gap that is not an arithmetic error.
    Some programs charge the bollo virtuale to the buyer without a line: the
    FatturaPA declares ``ImportoTotaleDocumento`` = riepiloghi + ``ImportoBollo``
    and no riepilogo carries it. A gap exactly equal to the declared bollo is
    read as that, and reported here instead of in ``difference``, which is
    what is left unexplained: ``declared − computed − stamp_duty_recharged``.
    The buyer is asked that amount on top of the lines; this package never
    writes a document that way (a recharged bollo is a line, see
    :mod:`einvoice.stamp_duty`). Always ``None`` for UBL and CII, where money
    asked of the buyer is a line or a charge and is already in ``computed``.
    """
    root = read_root(xml)
    standard = _standard_of(root)
    if standard == "facturae":
        # Facturae's InvoiceTotal includes the equivalence surcharge and is net
        # of the withholding: compared with the Facturae arithmetic.
        from .formats.facturae_read import facturae_difference

        return facturae_difference(root)
    if standard == "ksef":
        from .formats.ksef_read import declared_total

        declared = declared_total(root)
    elif standard == "ubl":
        declared = _opt_dec(_text(root, "cac:LegalMonetaryTotal/cbc:PayableAmount", _UBL))
    elif standard == "cii":
        # The document total is the grand total (BT-112 = basis + VAT, BR-CO-15)
        # plus the rounding (BT-114), as total_document() computes it. Up to
        # 0.12.0 this package put the rounding inside the grand total too: such
        # a file shows its rounding here as a difference, because its grand
        # total does not add up.
        money = ("rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeSettlement/"
                 "ram:SpecifiedTradeSettlementHeaderMonetarySummation/")
        grand = _opt_dec(_text(root, money + "ram:GrandTotalAmount", _CII))
        rounding = _opt_dec(_text(root, money + "ram:RoundingAmount", _CII))
        declared = None if grand is None else grand + (rounding or Decimal("0"))
    else:
        body = _fpa_child(root, "FatturaElettronicaBody")
        if _is_simplified(root):
            # The simplified invoice states no total: it IS its amounts.
            amounts = [_opt_dec(_text(el, "Importo", {}))
                       for el in (body.findall("DatiBeniServizi") if body is not None else [])]
            declared = sum((a for a in amounts if a is not None), Decimal("0")) if amounts else None
        else:
            declared = _opt_dec(_text(
                body, "DatiGenerali/DatiGeneraliDocumento/ImportoTotaleDocumento", {}))

    parsed = _invoice_of(root, standard)
    computed = parsed.total_document()
    recharged: Decimal | None = None
    if standard == "fatturapa" and declared is not None and parsed.stamp_duty:
        gap = declared - computed
        if gap and gap == q2(D(parsed.stamp_duty)):
            recharged = gap
    return {
        "declared": declared,
        "computed": computed,
        "stamp_duty_recharged": recharged,
        "difference": (None if declared is None
                       else declared - computed - (recharged or Decimal("0"))),
    }


@reader
def parse_invoices(xml: bytes | str) -> list[Invoice]:
    """Tutte le fatture di un documento, qualunque sia il formato.

    UBL e CII portano una fattura per file: la lista ne contiene una. FatturaPA
    può portarne più d'una nello stesso file — ed è il caso per cui questa
    funzione esiste, perché :func:`parse_invoice` ne restituiva una sola e le
    altre sparivano senza un errore.

    Chi legge fatture in ingresso dovrebbe usare questa e ciclare: costa una
    riga in più e toglie la possibilità di perdere una fattura per sempre.
    """
    root = read_root(xml)
    standard = _standard_of(root)
    if standard == "fatturapa":
        return _fattura_batch(root)
    if standard == "facturae":  # Modality L: several invoices in one file
        from .formats.facturae_read import facturae_documents

        return [doc.invoice for doc in facturae_documents(root)]
    return [_invoice_of(root, standard)]
