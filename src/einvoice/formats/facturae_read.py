"""Read Facturae (3.2, 3.2.1, 3.2.2) back into the neutral model.

The counterpart of :mod:`einvoice.formats.facturae`, and the reason it exists
is the same as for the other parsers: a Spanish supplier's invoice has to be
*received* too, and the B2B regulation (Real Decreto 238/2026) makes receiving
as mandatory as issuing.

Same rule as the rest of :mod:`einvoice.parsing`: **the totals are recomputed,
not read.** Lines, discounts, taxes and withholdings come out of the file;
:class:`~einvoice.models.Invoice` derives the money. What the file declares is
compared by :func:`compare_facturae_totals` — which uses the Facturae arithmetic
(equivalence surcharge in, withholding out), because that is what
``InvoiceTotal`` means.

The Spanish facts the model has no field for come back in
:class:`~einvoice.formats.facturae.FacturaeDetails`, so that reading a file and
rendering it again gives the same document. What cannot come back is listed in
``docs/PARSING.md``.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from xml.etree import ElementTree as ET

from .._xml import parse_untrusted as parse_untrusted
from .._xml import read_root, reader
from ..enums import DocumentType, PaymentMeans, VatNature
from ..errors import ValidationError
from ..models import (
    Address,
    AllowanceCharge,
    Attachment,
    BankAccount,
    DocumentReference,
    Invoice,
    LineItem,
    Party,
    Payment,
    WithholdingTax,
)
from ..money import D, q2
from ..taxid import normalize_tax_id
from .facturae import (
    COUNTRY_ALPHA3,
    EQUIVALENCE_SURCHARGE_RATES,
    EVENT_REASONS,
    FACTURAE_32_NS,
    FACTURAE_321_NS,
    FACTURAE_NS,
    PAYMENT_MEANS,
    REVERSE_CHARGE_REASON,
    UNIT_CODES,
    AdministrativeCentre,
    FacturaeCorrection,
    FacturaeDetails,
    facturae_totals,
)

__all__ = [
    "FacturaeDocument", "read_facturae", "parse_facturae_xml", "parse_facturae_batch",
    "compare_facturae_totals", "is_facturae",
]

_NAMESPACES = {FACTURAE_NS: "3.2.2", FACTURAE_321_NS: "3.2.1", FACTURAE_32_NS: "3.2"}
_ALPHA2 = {v: k for k, v in COUNTRY_ALPHA3.items()}
_UNITS = {v: k for k, v in UNIT_CODES.items()}
_MIMES = {
    "xml": "application/xml", "doc": "application/msword", "gif": "image/gif",
    "rtf": "application/rtf", "pdf": "application/pdf", "xls": "application/vnd.ms-excel",
    "jpg": "image/jpeg", "bmp": "image/bmp", "tiff": "image/tiff", "html": "text/html",
}

#: Facturae ``PaymentMeans`` → the model. The first value the renderer maps to
#: each code comes back; the Spanish means with no counterpart get the nearest
#: one (a bill of exchange is a promissory note here, cash on delivery is
#: cash). 06 (documentary credit), 07 (contract award), 12 (reposición) and 13
#: (especiales) have none, and their installment is not read rather than
#: given a means it does not have.
_PAYMENT_MEANS: dict[str, PaymentMeans] = {}
for _means, _code in PAYMENT_MEANS.items():
    _PAYMENT_MEANS.setdefault(_code, _means)
_PAYMENT_MEANS.update({
    "05": PaymentMeans.PROMISSORY_NOTE, "08": PaymentMeans.PROMISSORY_NOTE,
    "10": PaymentMeans.PROMISSORY_NOTE, "16": PaymentMeans.CHEQUE,
    "18": PaymentMeans.CASH,
})

_OUTPUT_TAXES = ("01", "02", "03")


@dataclass
class FacturaeDocument:
    """One invoice of a Facturae file, with what only Facturae says about it."""

    invoice: Invoice
    details: FacturaeDetails
    #: ``InvoiceTotal`` as the file declares it (signed: a credit note by
    #: differences is negative). Never used as a fact — see
    #: :func:`compare_facturae_totals`.
    declared_total: Decimal | None
    version: str
    warnings: list[str] = field(default_factory=list)


def is_facturae(root_tag: str) -> bool:
    """Whether an element tag is the root of a Facturae file (any version)."""
    return any(root_tag == f"{{{ns}}}Facturae" for ns in _NAMESPACES)


def _t(el: ET.Element | None, path: str) -> str | None:
    if el is None:
        return None
    found = el.find(path)
    return found.text.strip() if found is not None and found.text and found.text.strip() else None


def _d(value: str | None) -> Decimal | None:
    return D(value.strip()) if value and value.strip() else None


def _date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _required_date(el: ET.Element | None, path: str) -> date:
    """A date the schema makes mandatory. Without it the document was read as
    of the first of January of the year 1."""
    found = _date(_t(el, path))
    if found is None:
        raise ValidationError(f"Facturae: {path} mancante o non valida")
    return found


def _amount(el: ET.Element | None, tag: str) -> Decimal | None:
    return _d(_t(el, f"{tag}/TotalAmount"))


def _address(el: ET.Element | None) -> tuple[Address | None, str | None]:
    """``(address, alpha-2 country)`` of whichever address block is there."""
    if el is None:
        return None, None
    spain = el.find("AddressInSpain")
    if spain is not None:
        return Address(
            street=_t(spain, "Address") or "", postcode=_t(spain, "PostCode") or "",
            city=_t(spain, "Town") or "", province=_t(spain, "Province"), country="ES",
        ), "ES"
    abroad = el.find("OverseasAddress")
    if abroad is None:
        return None, None
    country = _ALPHA2.get(_t(abroad, "CountryCode") or "", "")
    joined = _t(abroad, "PostCodeAndTown") or ""
    postcode, _, city = joined.partition(" ")
    if not city:
        postcode, city = "", joined
    province = _t(abroad, "Province")
    if province == city:
        # The renderer writes the town where a country has no province.
        province = None
    return Address(street=_t(abroad, "Address") or "", postcode=postcode, city=city,
                   province=province, country=country), country


def _party(el: ET.Element | None) -> tuple[Party, str, list[AdministrativeCentre]]:
    """``(party, person type, DIR3 units)``."""
    if el is None:
        return Party(name="—"), "J", []
    kind = _t(el, "TaxIdentification/PersonTypeCode") or "J"
    number = _t(el, "TaxIdentification/TaxIdentificationNumber")
    body = el.find("Individual")
    individual = body is not None
    if body is None:
        body = el.find("LegalEntity")
    address, country = _address(body)
    country = country or "ES"
    party = Party(address=address, country_code=country)
    if number:
        bare = normalize_tax_id(country, number)
        party.vat_number = bare
    if individual and body is not None:
        party.first_name = _t(body, "Name")
        surnames = [s for s in (_t(body, "FirstSurname"), _t(body, "SecondSurname")) if s]
        party.last_name = " ".join(surnames) or None
    elif body is not None:
        party.name = _t(body, "CorporateName")
        party.registration_number = _t(body, "RegistrationData/AdditionalRegistrationData")
    contact = body.find("ContactDetails") if body is not None else None
    if contact is not None:
        party.phone = _t(contact, "Telephone")
        party.email = _t(contact, "ElectronicMail")
        party.contact_name = _t(contact, "ContactPersons")
    centres: list[AdministrativeCentre] = []
    for c in el.findall("AdministrativeCentres/AdministrativeCentre"):
        c_address, _ = _address(c)
        centres.append(AdministrativeCentre(
            code=_t(c, "CentreCode") or "", role=_t(c, "RoleTypeCode") or "",
            name=_t(c, "Name"),
            address=None if c_address == address else c_address,
            description=_t(c, "CentreDescription"),
        ))
    return party, kind, centres


def _default_person_type(party: Party) -> str:
    return "F" if (not party.name and party.first_name and party.last_name) else "J"


def _strip_tax_prefix(text: str | None, tax_type: str) -> str | None:
    """Drop the leading tax code the documentation asks the reason to open with."""
    if not text:
        return None
    head, _, tail = text.partition(" ")
    return tail.strip() if head == tax_type and tail.strip() else text


def _line(el: ET.Element, number: int, sign: Decimal, tax_type_seen: list[str],
          warnings: list[str]) -> LineItem:
    outputs = [tax for tax in el.findall("TaxesOutputs/Tax")
               if (_t(tax, "TaxTypeCode") or "") in _OUTPUT_TAXES]
    output = outputs[0] if outputs else None
    tax_type = _t(output, "TaxTypeCode") or "01"
    tax_type_seen.append(tax_type)
    if len(outputs) > 1:
        # The model has one rate per line. The other taxes are not invented
        # away: compare_facturae_totals shows them as a difference.
        warnings.append(
            f"Riga {number}: {len(outputs)} imposte indirette, letta "
            f"solo la prima ({tax_type})")
    rate = _d(_t(output, "TaxRate")) or Decimal("0")
    quantity = (_d(_t(el, "Quantity")) or Decimal("0")) * sign
    unit_code = _t(el, "UnitOfMeasure")
    line = LineItem(
        description=_t(el, "ItemDescription") or "",
        quantity=quantity,
        unit_price=_d(_t(el, "UnitPriceWithoutTax")) or Decimal("0"),
        vat_rate=rate.normalize() if rate == rate.to_integral() else rate,
        unit_of_measure=_UNITS.get(unit_code or "") if unit_code else None,
        article_code=_t(el, "ArticleCode"),
    )
    for d in el.findall("DiscountsAndRebates/Discount"):
        reason = _t(d, "DiscountReason")
        line.discounts.append(AllowanceCharge(
            amount=(_d(_t(d, "DiscountAmount")) or Decimal("0")) * sign, is_charge=False,
            reason=None if reason == "Descuento" else reason))
    for c in el.findall("Charges/Charge"):
        reason = _t(c, "ChargeReason")
        line.discounts.append(AllowanceCharge(
            amount=(_d(_t(c, "ChargeAmount")) or Decimal("0")) * sign, is_charge=True,
            reason=None if reason == "Cargo" else reason))
    line.period_start = _date(_t(el, "LineItemPeriod/StartDate"))
    line.period_end = _date(_t(el, "LineItemPeriod/EndDate"))
    if line.period_start is None:
        line.period_start = _date(_t(el, "TransactionDate"))
    event = _t(el, "SpecialTaxableEvent/SpecialTaxableEventCode")
    if line.vat_rate == 0 and event in ("01", "02"):
        line.nature = VatNature.EXEMPT if event == "01" else VatNature.NOT_SUBJECT
        reason = _strip_tax_prefix(_t(el, "SpecialTaxableEvent/SpecialTaxableEventReason"), tax_type)
        line.exemption_reason = None if reason == EVENT_REASONS[event] else reason
    elif line.vat_rate == 0:
        note = _strip_tax_prefix(_t(el, "AdditionalLineItemInformation"), tax_type)
        if note == REVERSE_CHARGE_REASON:
            line.nature = VatNature.REVERSE_CHARGE_OTHER
        elif note:
            line.exemption_reason = note
    return line


def _attribute_allowances(invoice: Invoice, declared: dict[Decimal, Decimal]) -> None:
    """Give each general discount/surcharge the VAT rate it was taxed at.

    ``GeneralDiscounts`` carry no rate: the information is in the header
    ``TaxesOutputs``, whose base per rate minus the lines at that rate *is* the
    allowance. Assigned only on an exact match, or when a single bucket moved —
    a guessed rate would move taxable base between rates, which is the bug
    :func:`einvoice.parsing` documents for FatturaPA.
    """
    pending = [ac for ac in invoice.allowances_charges if ac.vat_rate is None]
    if not pending or not declared:
        return
    computed: dict[Decimal, Decimal] = {}
    for ln in invoice.lines:
        computed[ln.vat_rate] = computed.get(ln.vat_rate, Decimal("0")) + ln.total
    for rate in declared:
        computed.setdefault(rate, Decimal("0"))
    deltas = {rate: q2(value) - declared[rate] for rate, value in computed.items()
              if rate in declared and q2(value) != declared[rate]}
    moved: dict[Decimal, list[Decimal]] = {}
    for rate, delta in reversed(deltas.items()):
        moved.setdefault(delta, []).append(rate)
    for ac in pending:
        wanted = -ac.signed
        if moved.get(wanted):
            ac.vat_rate = moved[wanted].pop()
        elif len(deltas) == 1 and len(pending) == 1:
            ac.vat_rate = next(iter(deltas))


def _document(root: ET.Element, inv: ET.Element, version: str) -> FacturaeDocument:
    warnings: list[str] = []
    header = inv.find("InvoiceHeader")
    issue = inv.find("InvoiceIssueData")
    totals = inv.find("InvoiceTotals")
    declared_total = _d(_t(totals, "InvoiceTotal"))

    doc_kind = _t(header, "InvoiceDocumentType") or "FC"
    klass = _t(header, "InvoiceClass") or "OO"
    corrective = header.find("Corrective") if header is not None else None
    correction = None
    if corrective is not None:
        correction = FacturaeCorrection(
            reason=_t(corrective, "ReasonCode") or "",
            period_start=_required_date(corrective, "TaxPeriod/StartDate"),
            period_end=_required_date(corrective, "TaxPeriod/EndDate"),
            method=_t(corrective, "CorrectionMethod") or "02",
            additional_reason=_t(corrective, "AdditionalReasonDescription"),
        )
    corrects = klass in ("OR", "CR") or correction is not None
    differences = correction is not None and correction.method in ("02", "03")
    negative = declared_total is not None and declared_total < 0
    sign = Decimal("-1") if (corrects and differences and negative) else Decimal("1")
    simplified = doc_kind == "FA"
    if corrects:
        credit = (differences and negative) or (correction is not None and not differences)
        if simplified:
            doc_type = DocumentType.SIMPLIFIED_CREDIT_NOTE if credit else DocumentType.SIMPLIFIED_DEBIT_NOTE
        else:
            doc_type = DocumentType.CREDIT_NOTE if credit else DocumentType.DEBIT_NOTE
    else:
        doc_type = DocumentType.SIMPLIFIED_INVOICE if simplified else DocumentType.INVOICE

    seller, seller_kind, _ = _party(root.find("Parties/SellerParty"))
    buyer, buyer_kind, centres = _party(root.find("Parties/BuyerParty"))

    tax_types: list[str] = []
    lines = [_line(el, number, sign, tax_types, warnings)
             for number, el in enumerate(inv.findall("Items/InvoiceLine"), start=1)]
    tax_type = tax_types[0] if tax_types else "01"
    invoice = Invoice(
        number=_t(header, "InvoiceNumber") or "",
        date=_required_date(issue, "IssueDate"),
        seller=seller, buyer=buyer, lines=lines, document_type=doc_type,
        currency=_t(issue, "InvoiceCurrencyCode") or "EUR",
        causale=_t(issue, "InvoiceDescription"),
    )
    issuer_type = _t(root, "FileHeader/InvoiceIssuerType")
    if issuer_type == "RE":
        warnings.append("InvoiceIssuerType RE: fattura emessa dal destinatario "
                        "(il modello lo esprime solo con i tipi documento italiani)")

    # References.
    order = _t(issue, "ReceiverTransactionReference")
    if order:
        invoice.references.append(DocumentReference(kind="order", doc_id=order))
    contract = _t(issue, "ReceiverContractReference")
    if contract:
        invoice.references.append(DocumentReference(kind="contract", doc_id=contract))
    if corrective is not None and _t(corrective, "InvoiceNumber"):
        invoice.references.append(DocumentReference(
            kind="invoice", doc_id=_t(corrective, "InvoiceNumber") or "",
            date=_date(_t(corrective, "InvoiceIssueDate"))))
    related = _t(inv, "AdditionalData/RelatedInvoice")
    if related:
        invoice.references.append(DocumentReference(kind="invoice", doc_id=related))
    notes: dict[tuple[str, date | None], list[int]] = {}
    for number, el in enumerate(inv.findall("Items/InvoiceLine"), start=1):
        for dn in el.findall("DeliveryNotesReferences/DeliveryNote"):
            key = (_t(dn, "DeliveryNoteNumber") or "", _date(_t(dn, "DeliveryNoteDate")))
            notes.setdefault(key, []).append(number)
    every_line = list(range(1, len(lines) + 1))
    for (doc_id, day), numbers in notes.items():
        invoice.references.append(DocumentReference(
            kind="ddt", doc_id=doc_id, date=day,
            line_numbers=[] if numbers == every_line else numbers))

    # Document-level discounts and surcharges.
    for d in inv.findall("InvoiceTotals/GeneralDiscounts/Discount"):
        reason = _t(d, "DiscountReason")
        invoice.allowances_charges.append(AllowanceCharge(
            amount=(_d(_t(d, "DiscountAmount")) or Decimal("0")) * sign, is_charge=False,
            reason=None if reason == "Descuento" else reason))
    for c in inv.findall("InvoiceTotals/GeneralSurcharges/Charge"):
        reason = _t(c, "ChargeReason")
        invoice.allowances_charges.append(AllowanceCharge(
            amount=(_d(_t(c, "ChargeAmount")) or Decimal("0")) * sign, is_charge=True,
            reason=None if reason == "Cargo" else reason))
    declared_bases: dict[Decimal, Decimal] = {}
    surcharges: dict[Decimal, Decimal] = {}
    for tax in inv.findall("TaxesOutputs/Tax"):
        if (_t(tax, "TaxTypeCode") or "") != tax_type:
            continue
        rate = _d(_t(tax, "TaxRate")) or Decimal("0")
        base = (_amount(tax, "TaxableBase") or Decimal("0")) * sign
        declared_bases[rate] = declared_bases.get(rate, Decimal("0")) + base
        sr = _d(_t(tax, "EquivalenceSurcharge"))
        if sr:
            surcharges[rate] = sr
    _attribute_allowances(invoice, declared_bases)

    # Withholdings.
    withholding_base = None
    withholding_type = "04"
    for tax in inv.findall("TaxesWithheld/Tax"):
        withholding_type = _t(tax, "TaxTypeCode") or "04"
        invoice.withholdings.append(WithholdingTax(
            amount=(_amount(tax, "TaxAmount") or Decimal("0")) * sign,
            rate=_d(_t(tax, "TaxRate")) or Decimal("0")))
        withholding_base = (_amount(tax, "TaxableBase") or Decimal("0")) * sign
    if withholding_base is not None and withholding_base == invoice.taxable_total():
        withholding_base = None

    # Payments.
    for inst in inv.findall("PaymentDetails/Installment"):
        means = _PAYMENT_MEANS.get(_t(inst, "PaymentMeans") or "")
        if means is None:
            warnings.append(f"PaymentMeans {_t(inst, 'PaymentMeans')} senza corrispondente: "
                            "scadenza non letta")
            continue
        iban = _t(inst, "AccountToBeCredited/IBAN")
        invoice.payments.append(Payment(
            means=means, amount=_d(_t(inst, "InstallmentAmount")),
            due_date=_date(_t(inst, "InstallmentDueDate")),
            account=BankAccount(iban=iban, bic=_t(inst, "AccountToBeCredited/BIC")) if iban else None,
        ))

    # Attachments, notes, literals.
    for number, att in enumerate(inv.findall("AdditionalData/RelatedDocuments/Attachment"), 1):
        fmt = _t(att, "AttachmentFormat") or "pdf"
        data = _t(att, "AttachmentData") or ""
        try:
            content = base64.b64decode(data)
        except (ValueError, TypeError):
            warnings.append(f"Allegato {number}: base64 non valido, ignorato")
            continue
        invoice.attachments.append(Attachment(
            filename=f"allegato-{number}.{fmt}", content=content,
            mime=_MIMES.get(fmt, "application/octet-stream"),
            description=_t(att, "AttachmentDescription")))
    invoice.payment_terms_note = _t(inv, "AdditionalData/InvoiceAdditionalInformation")

    rates_off_statute = {
        rate: sr for rate, sr in surcharges.items()
        if EQUIVALENCE_SURCHARGE_RATES.get(rate) != sr
    }
    details = FacturaeDetails(
        series=_t(header, "InvoiceSeriesCode"),
        centres=centres,
        correction=correction,
        equivalence_surcharge=bool(surcharges),
        surcharge_rates=rates_off_statute,
        tax_type=tax_type,
        withholding_base=withholding_base,
        withholding_tax_type=withholding_type,
        file_reference=_t(issue, "FileReference"),
        language=_t(issue, "LanguageName") or "es",
        legal_literals=[t.text.strip() for t in inv.findall("LegalLiterals/LegalReference")
                        if t.text and t.text.strip()],
        seller_person_type=None if seller_kind == _default_person_type(seller) else seller_kind,
        buyer_person_type=None if buyer_kind == _default_person_type(buyer) else buyer_kind,
        operation_date=_date(_t(issue, "OperationDate")),
    )
    if invoice.currency != "EUR":
        warnings.append(f"Valuta {invoice.currency}: il controvalore in euro non è letto")
    return FacturaeDocument(invoice=invoice, details=details, declared_total=declared_total,
                            version=version, warnings=warnings)


@reader
def read_facturae(xml: bytes | str) -> list[FacturaeDocument]:
    """Every invoice of a Facturae file (``Modality`` L carries several), with
    its :class:`~einvoice.formats.facturae.FacturaeDetails`.

    A signature, if present, is ignored here: checking it is
    :func:`einvoice.xades.verify_xades`'s job.
    """
    return facturae_documents(read_root(xml))


def facturae_documents(root: ET.Element) -> list[FacturaeDocument]:
    """:func:`read_facturae` on a file already parsed."""
    version = next((v for ns, v in _NAMESPACES.items() if root.tag == f"{{{ns}}}Facturae"), None)
    if version is None:
        raise ValidationError(
            f"Non è un file Facturae: elemento radice {root.tag[:120]!r} (attesi i namespace "
            "delle versioni 3.2, 3.2.1, 3.2.2)")
    invoices = root.findall("Invoices/Invoice")
    if not invoices:
        raise ValidationError("Facturae senza fatture (Invoices/Invoice)")
    return [_document(root, inv, version) for inv in invoices]


@reader
def parse_facturae_batch(xml: bytes | str) -> list[Invoice]:
    """All the invoices of a Facturae file."""
    return [doc.invoice for doc in read_facturae(xml)]


@reader
def parse_facturae_xml(xml: bytes | str) -> Invoice:
    """The invoice of a single-invoice Facturae file.

    :raises ValidationError: the file is a batch — use
        :func:`parse_facturae_batch` (or :func:`einvoice.parse_invoices`), as
        returning the first and dropping the others loses invoices silently.
    """
    return facturae_invoice(read_root(xml))


def facturae_invoice(root: ET.Element) -> Invoice:
    """:func:`parse_facturae_xml` on a file already parsed."""
    docs = facturae_documents(root)
    if len(docs) > 1:
        raise ValidationError(
            f"Il file Facturae contiene {len(docs)} fatture: usare parse_invoices() o "
            "parse_facturae_batch() per non perderne nessuna")
    return docs[0].invoice


@reader
def compare_facturae_totals(xml: bytes | str) -> dict[str, Decimal | None]:
    """``InvoiceTotal`` as declared beside the one the lines produce, with the
    Facturae arithmetic (surcharge included, withholding deducted). Same shape
    as :func:`einvoice.parsing.compare_declared_totals`, for the first invoice
    of the file."""
    return facturae_difference(read_root(xml))


def facturae_difference(root: ET.Element) -> dict[str, Decimal | None]:
    """:func:`compare_facturae_totals` on a file already parsed."""
    doc = facturae_documents(root)[0]
    computed = facturae_totals(doc.invoice, doc.details).invoice_total
    declared = doc.declared_total
    return {
        "declared": declared,
        "computed": computed,
        # Facturae has no bollo (the renderer refuses it): nothing to explain.
        "stamp_duty_recharged": None,
        "difference": None if declared is None else declared - computed,
    }
