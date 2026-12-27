"""UBL 2.1 renderer — Peppol BIS Billing 3.0 (EN 16931).

The European semantic model (EN 16931) in OASIS UBL syntax, the format used on
the PEPPOL network and by most EU B2G/cross-border flows. This covers the
mandatory core; national CIUS (XRechnung, etc.) layer extra rules on top and
can be added as thin subclasses that tweak ``CustomizationID`` + a few
constraints.

Credit notes (``DocumentType.is_credit_note``) are emitted on the dedicated
UBL ``CreditNote-2`` root with ``cbc:CreditNoteTypeCode`` and
``cac:CreditNoteLine``/``cbc:CreditedQuantity``, as required by Peppol.

Semantic mapping of the Italian-only blocks (documented contracts):

* ``BuyerReference`` (BT-10) is never absent (PEPPOL-EN16931-R003): explicit
  ``invoice.buyer_reference``, else an ``OrderReference`` from a
  ``kind=="order"`` reference, else the invoice number as fallback. The rule
  is Peppol's: with another ``process`` (France's ``"B1"``) nothing takes its
  place, because there BT-10 is the code of the service that receives.
* ``stamp_duty`` (bollo virtuale) is not money the buyer owes, so it is in no
  total. It is written as the CIUS-IT marks it: a document-level charge of
  **zero** with reason code ``SAE`` and reason ``BOLLO`` in category "Z"
  (BR-IT-DC-480), an allowance coded ``95`` on a credit note (AgID mapping,
  2.1.1.6.1). Up to 0.12.0 it was a 2.00 charge in "O". A recharged bollo is
  a line.
* ``funds`` (cassa previdenziale) are rendered as document-level *charges* in
  their VAT category — they already join the VAT breakdown via
  ``vat_summary()``, so BR-CO-13 holds.
* ``PayableAmount`` is the document total (EN 16931 does not model the Italian
  ritenuta; withholdings do not reduce the payable amount here).
* ``InvoicedQuantity/@unitCode`` is the UN/ECE code of ``unit_of_measure`` («PZ» is
  ``H87``, nothing is ``C62``); a unit without one goes out as ``ZZ``, with its words
  among the item attributes. See :mod:`einvoice.units`.
"""
from __future__ import annotations

import base64
from collections.abc import Mapping
from decimal import Decimal
from xml.etree import ElementTree as ET

from .._xml import serialize
from ..models import Invoice, Party
from ..money import D, fmt2, fmt_price, fmt_quantity, q2
from ..naming import safe_filename
from ..stamp_duty import STAMP_DUTY_REASON, en16931_stamp_duty_mark
from .base import InvoiceRenderer, RenderedDocument, first_reference, require_invoice, xml_text
from .en16931 import NATURE_ATTRIBUTE as NATURE_ATTRIBUTE
from .en16931 import (
    allowance_reason_code,
    billed,
    item_attributes,
    item_codes,
    line_allowances,
    line_unit,
    vat_breakdown,
)
from .en16931 import tax_category as _tax_category
from .fatturapa import legal_reference_on

INV_NS = "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
CN_NS = "urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2"
CBC = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
CAC = "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"

_CUSTOMIZATION = "urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0"
_PROFILE = "urn:fdc:peppol.eu:2017:poacc:billing:01:1.0"


def _e(parent: ET.Element, qname: str, text=None, **attrib) -> ET.Element:
    el = ET.SubElement(parent, qname, {k: xml_text(v) for k, v in attrib.items()})
    if text is not None:
        el.text = xml_text(text)
    return el


def _tax_cat_el(parent: ET.Element, container: str, category: str,
                rate: Decimal | None, reason: str | None = None,
                tax_scheme: str = "VAT", reason_code: str | None = None) -> None:
    """``cac:TaxCategory``/``cac:ClassifiedTaxCategory``. Category "O"
    (outside scope of VAT) carries no ``cbc:Percent``."""
    cat = _e(parent, container)
    _e(cat, "cbc:ID", category)
    if category != "O" and rate is not None:
        _e(cat, "cbc:Percent", fmt2(rate))
    if reason_code:                       # UBL order: Percent, ReasonCode, Reason
        _e(cat, "cbc:TaxExemptionReasonCode", reason_code)
    if reason:
        _e(cat, "cbc:TaxExemptionReason", reason)
    _e(_e(cat, "cac:TaxScheme"), "cbc:ID", tax_scheme)


def _party(parent: ET.Element, party: Party, tax_scheme: str = "VAT") -> None:
    p = _e(parent, "cac:Party")
    scheme, endpoint = party.peppol_endpoint()
    if scheme and endpoint:
        _e(p, "cbc:EndpointID", endpoint, schemeID=scheme)
    # BT-29: the party's own identifier. Emitted whenever there is a tax code,
    # not only when the VAT number is absent — an Italian party routinely has
    # both, and dropping the codice fiscale loses the one that identifies a
    # natural person.
    if party.tax_code:
        _e(_e(p, "cac:PartyIdentification"), "cbc:ID", party.normalized_tax_code())
    addr_ = party.postal_address
    addr = _e(p, "cac:PostalAddress")
    _e(addr, "cbc:StreetName", addr_.street)
    _e(addr, "cbc:CityName", addr_.city)
    _e(addr, "cbc:PostalZone", addr_.postcode)
    if addr_.province:
        _e(addr, "cbc:CountrySubentity", addr_.province)
    country = _e(addr, "cac:Country")
    _e(country, "cbc:IdentificationCode", addr_.country)
    if party.vat_number:
        pts = _e(p, "cac:PartyTaxScheme")
        _e(pts, "cbc:CompanyID", party.tax_company_id())
        _e(_e(pts, "cac:TaxScheme"), "cbc:ID", tax_scheme)
    ple = _e(p, "cac:PartyLegalEntity")
    _e(ple, "cbc:RegistrationName", party.display_name())
    if party.registration_number:
        scheme = party.legal_id_scheme()
        if scheme:
            _e(ple, "cbc:CompanyID", "".join(party.registration_number.split()),
               schemeID=scheme)
        else:
            _e(ple, "cbc:CompanyID", party.registration_number)
    # BG-6 / BG-9 contact. The email is how a human chases a query about the
    # invoice, and dropping it silently made the document less useful than the
    # data it was built from. Sequence: Contact follows PartyLegalEntity.
    mail = party.email or party.pec
    if mail or party.phone or party.contact_name:
        contact = _e(p, "cac:Contact")
        if party.contact_name:
            _e(contact, "cbc:Name", party.contact_name)
        if party.phone:
            _e(contact, "cbc:Telephone", party.phone)
        if mail:
            _e(contact, "cbc:ElectronicMail", mail)


def _allowance_charge(parent: ET.Element, *, is_charge: bool, amount, currency: str,
                      reason: str | None, category: str, rate,
                      tax_scheme: str = "VAT", reason_code: str | None = None) -> None:
    ac = _e(parent, "cac:AllowanceCharge")
    _e(ac, "cbc:ChargeIndicator", "true" if is_charge else "false")
    reason_code = reason_code or allowance_reason_code(is_charge, reason)
    if reason_code:
        _e(ac, "cbc:AllowanceChargeReasonCode", reason_code)
    if reason:
        _e(ac, "cbc:AllowanceChargeReason", reason)
    _e(ac, "cbc:Amount", fmt2(amount), currencyID=currency)
    _tax_cat_el(ac, "cac:TaxCategory", category, rate, tax_scheme=tax_scheme)


def build_ubl_xml(invoice: Invoice, *, customization: str = _CUSTOMIZATION,
                  tax_scheme: str = "VAT", process: str = _PROFILE,
                  notes: Mapping[str, str] | None = None) -> bytes:
    """L'XML UBL 2.1 di una fattura o di una nota di credito, secondo Peppol BIS
    Billing 3.0. ``customization`` cambia il profilo nazionale (XRechnung, NLCIUS…).

    ``process`` è il processo (BT-23): quello di Peppol, o il «cadre de facturation»
    francese (``"B1"``). ``notes`` sono le note che hanno un codice (BT-21), col loro
    testo: ``{"PMT": "…"}`` esce come ``#PMT#…``, una nota per codice.

    :raises ValidationError: il documento non è emettibile.
    """

    require_invoice(invoice, "UBL")
    invoice.validate()
    cur = invoice.currency
    is_cn = invoice.document_type.is_credit_note
    root = ET.Element("CreditNote" if is_cn else "Invoice")

    summary = invoice.vat_summary()

    def category_for_rate(rate) -> tuple[str, Decimal]:
        """Category + rate of the VAT bucket a document allowance/charge
        belongs to (first bucket with that rate, mirroring vat_summary)."""
        rate = D(rate)
        vs = next((v for v in summary if v.vat_rate == rate), None)
        nature = vs.nature if vs else None
        return _tax_category(rate, nature), rate

    _e(root, "cbc:CustomizationID", customization)
    _e(root, "cbc:ProfileID", process)
    _e(root, "cbc:ID", invoice.number)
    _e(root, "cbc:IssueDate", invoice.date.isoformat())
    due = next((p.due_date for p in invoice.payments if p.due_date), None)
    if due and not is_cn:
        # UBL 2.1 CreditNote has no document-level DueDate: there it goes in the payment means.
        _e(root, "cbc:DueDate", due.isoformat())
    type_tag = "cbc:CreditNoteTypeCode" if is_cn else "cbc:InvoiceTypeCode"
    _e(root, type_tag, invoice.document_type.uncl1001)
    if invoice.causale:
        _e(root, "cbc:Note", invoice.causale)
    for code, text in (notes or {}).items():
        _e(root, "cbc:Note", f"#{code}#{text}")
    _e(root, "cbc:DocumentCurrencyCode", cur)

    order_ref = next((r for r in invoice.references if r.kind == "order"), None)
    if invoice.buyer_reference:
        _e(root, "cbc:BuyerReference", invoice.buyer_reference)
    elif order_ref is None and process == _PROFILE:
        _e(root, "cbc:BuyerReference", invoice.number)
    if order_ref is not None:
        _e(_e(root, "cac:OrderReference"), "cbc:ID", order_ref.doc_id)

    # Preceding invoice(s) — BG-3. EN 16931 BR-55 requires one on a credit
    # note: without it the receiver cannot tell which invoice is being undone.
    for ref in (r for r in invoice.references if r.kind == "invoice"):
        br = _e(root, "cac:BillingReference")
        idoc = _e(br, "cac:InvoiceDocumentReference")
        _e(idoc, "cbc:ID", ref.doc_id)
        if ref.date:
            _e(idoc, "cbc:IssueDate", ref.date.isoformat())
    # 0..1 each in EN 16931 (UBL-SR-03, UBL-SR-01): a deferred invoice that
    # bills three DDTs keeps all three in FatturaPA, and names the first here.
    despatch = first_reference(invoice, "ddt")
    if despatch is not None:
        _e(_e(root, "cac:DespatchDocumentReference"), "cbc:ID", despatch.doc_id)
    contract = first_reference(invoice, "contract")
    if contract is not None:
        _e(_e(root, "cac:ContractDocumentReference"), "cbc:ID", contract.doc_id)

    # Attachments — BG-24. The bytes travel base64 inside the document.
    for att in invoice.attachments:
        adr = _e(root, "cac:AdditionalDocumentReference")
        _e(adr, "cbc:ID", att.filename)
        if att.description:
            _e(adr, "cbc:DocumentDescription", att.description)
        _e(_e(adr, "cac:Attachment"), "cbc:EmbeddedDocumentBinaryObject",
           base64.b64encode(att.content).decode("ascii"),
           mimeCode=att.mime, filename=att.filename)

    _party(_e(root, "cac:AccountingSupplierParty"), invoice.seller, tax_scheme)
    _party(_e(root, "cac:AccountingCustomerParty"), invoice.buyer, tax_scheme)

    if invoice.payments:
        pm = _e(root, "cac:PaymentMeans")
        _e(pm, "cbc:PaymentMeansCode", invoice.payments[0].means.uncl4461)
        if is_cn and due:
            _e(pm, "cbc:PaymentDueDate", due.isoformat())
        _e(pm, "cbc:PaymentID", invoice.number)
        acc = invoice.payments[0].account
        if acc and acc.iban:
            # BT-84/85/86: account, holder, servicing bank.
            fa = _e(pm, "cac:PayeeFinancialAccount")
            _e(fa, "cbc:ID", acc.iban)
            if acc.holder:
                _e(fa, "cbc:Name", acc.holder)
            if acc.bic:
                _e(_e(fa, "cac:FinancialInstitutionBranch"), "cbc:ID", acc.bic)
    if invoice.payment_terms_note:
        _e(_e(root, "cac:PaymentTerms"), "cbc:Note", invoice.payment_terms_note)

    for ac in invoice.allowances_charges:
        category, rate = category_for_rate(
            ac.vat_rate if ac.vat_rate is not None else invoice.lines[0].vat_rate
        )
        _allowance_charge(root, is_charge=ac.is_charge, amount=ac.amount,
                          currency=cur, reason=ac.reason, category=category, rate=rate,
                          tax_scheme=tax_scheme)
    for fund in invoice.funds:
        category, rate = _tax_category(fund.vat_rate, fund.nature), fund.vat_rate
        _allowance_charge(root, is_charge=True, amount=fund.amount, currency=cur,
                          reason=f"Cassa previdenziale {fund.kind}",
                          category=category, rate=rate, tax_scheme=tax_scheme)
    # The bollo virtuale is not a charge to the buyer: the issuer pays it. The
    # CIUS-IT marks it with a charge of ZERO (BR-IT-DC-480: reason code SAE,
    # reason BOLLO, category Z), an allowance coded 95 on a credit note, which
    # the AgID mapping reads back as BolloVirtuale. Up to 0.12.0 it was a 2.00
    # charge in "O": in every total, asked of the buyer. A recharged bollo is a
    # line, priced like any line.
    mark = en16931_stamp_duty_mark(invoice)
    if mark is not None:
        mark_is_charge, mark_code = mark
        _allowance_charge(root, is_charge=mark_is_charge, amount=Decimal("0"), currency=cur,
                          reason=STAMP_DUTY_REASON, reason_code=mark_code,
                          category="Z", rate=Decimal("0"), tax_scheme=tax_scheme)

    # VAT breakdown: one per exempt category, with the AgID reason and code
    # (see formats/en16931.py), and a "Z" of zero for the bollo mark (BR-Z-01).
    subtotals = vat_breakdown(invoice, zero_rated_mark=mark is not None)

    tax_total = _e(root, "cac:TaxTotal")
    _e(tax_total, "cbc:TaxAmount", fmt2(invoice.tax_total()), currencyID=cur)
    for b in subtotals:
        sub = _e(tax_total, "cac:TaxSubtotal")
        _e(sub, "cbc:TaxableAmount", fmt2(b.taxable), currencyID=cur)
        _e(sub, "cbc:TaxAmount", fmt2(b.tax), currencyID=cur)
        _tax_cat_el(sub, "cac:TaxCategory", b.category, b.rate, b.reason,
                    tax_scheme=tax_scheme, reason_code=b.code)

    # Monetary totals (BR-CO-10/13/15): the funds are document charges, so
    # TaxExclusive = lines − allowances + charges equals taxable_total and
    # everything balances with total_document(). The bollo mark adds zero.
    lines_total = invoice.lines_total()
    allowance_total = invoice.allowance_total()
    charge_total = q2(
        invoice.charge_total()
        + sum((f.amount for f in invoice.funds), Decimal("0"))
    )
    rounding = D(invoice.rounding) if invoice.rounding else None
    tax_inclusive = q2(invoice.total_document() - (rounding or Decimal("0")))

    mon = _e(root, "cac:LegalMonetaryTotal")
    _e(mon, "cbc:LineExtensionAmount", fmt2(lines_total), currencyID=cur)
    _e(mon, "cbc:TaxExclusiveAmount",
       fmt2(lines_total - allowance_total + charge_total), currencyID=cur)
    _e(mon, "cbc:TaxInclusiveAmount", fmt2(tax_inclusive), currencyID=cur)
    # BR-CO-11/12: with an allowance or a charge on the document the sum is
    # stated, even when it is zero, as with the bollo mark alone.
    if allowance_total or (mark is not None and not mark[0]):
        _e(mon, "cbc:AllowanceTotalAmount", fmt2(allowance_total), currencyID=cur)
    if charge_total or (mark is not None and mark[0]):
        _e(mon, "cbc:ChargeTotalAmount", fmt2(charge_total), currencyID=cur)
    if rounding is not None:
        _e(mon, "cbc:PayableRoundingAmount", fmt2(rounding), currencyID=cur)
    _e(mon, "cbc:PayableAmount", fmt2(invoice.total_document()), currencyID=cur)

    line_tag = "cac:CreditNoteLine" if is_cn else "cac:InvoiceLine"
    qty_tag = "cbc:CreditedQuantity" if is_cn else "cbc:InvoicedQuantity"
    issuer_country = invoice.issuer().country_code
    for i, ln in enumerate(invoice.lines, start=1):
        line = _e(root, line_tag)
        _e(line, "cbc:ID", i)
        unit, unit_words = line_unit(ln, issuer_country)
        quantity, net_price = billed(ln)
        _e(line, qty_tag, fmt_quantity(quantity), unitCode=unit)
        _e(line, "cbc:LineExtensionAmount", fmt2(ln.total), currencyID=cur)
        for d in line_allowances(ln):
            lac = _e(line, "cac:AllowanceCharge")
            _e(lac, "cbc:ChargeIndicator", "true" if d.is_charge else "false")
            if d.reason_code:
                _e(lac, "cbc:AllowanceChargeReasonCode", d.reason_code)
            if d.reason:
                _e(lac, "cbc:AllowanceChargeReason", d.reason)
            if d.percent is not None:
                _e(lac, "cbc:MultiplierFactorNumeric", d.percent)     # BT-138
            _e(lac, "cbc:Amount", fmt2(d.amount), currencyID=cur)
            if d.base is not None:
                _e(lac, "cbc:BaseAmount", fmt2(d.base), currencyID=cur)     # BT-137
        # Accounting period the line covers — BG-26. Dropping it loses the
        # only thing that distinguishes twelve identical subscription lines.
        if ln.period_start or ln.period_end:
            per = _e(line, "cac:InvoicePeriod")
            if ln.period_start:
                _e(per, "cbc:StartDate", ln.period_start.isoformat())
            if ln.period_end:
                _e(per, "cbc:EndDate", ln.period_end.isoformat())
        item = _e(line, "cac:Item")
        _e(item, "cbc:Name", ln.description)
        # BT-155…BT-158, in the order of the Item sequence (formats/en16931.py).
        codes = item_codes(ln)
        if codes.buyer:
            _e(_e(item, "cac:BuyersItemIdentification"), "cbc:ID", codes.buyer)
        if codes.seller:
            _e(_e(item, "cac:SellersItemIdentification"), "cbc:ID", codes.seller)
        if codes.standard:
            icd, standard_id = codes.standard
            _e(_e(item, "cac:StandardItemIdentification"), "cbc:ID", standard_id, schemeID=icd)
        for listed, value in codes.classifications:
            _e(_e(item, "cac:CommodityClassification"), "cbc:ItemClassificationCode", value,
               listID=listed)
        _tax_cat_el(item, "cac:ClassifiedTaxCategory",
                    _tax_category(ln.vat_rate, ln.nature), ln.vat_rate,
                    reason=legal_reference_on(ln.exemption_reason, ln.nature, invoice.date)
                    if ln.vat_rate == 0 else None,
                    tax_scheme=tax_scheme)
        # BG-32, after the tax category in the Item sequence.
        for name, value in item_attributes(ln, codes, unit_words):
            prop = _e(item, "cac:AdditionalItemProperty")
            _e(prop, "cbc:Name", name)
            _e(prop, "cbc:Value", value)
        price = _e(line, "cac:Price")
        _e(price, "cbc:PriceAmount", fmt_price(net_price), currencyID=cur)

    return serialize(root, {"": CN_NS if is_cn else INV_NS, "cac": CAC, "cbc": CBC})


class UblRenderer(InvoiceRenderer):
    """UBL 2.1, il formato della rete Peppol (vedi :func:`build_ubl_xml`)."""

    standard = "ubl"

    def __init__(self, *, customization: str = _CUSTOMIZATION, tax_scheme: str = "VAT",
                 process: str = _PROFILE, notes: Mapping[str, str] | None = None):
        self.customization = customization
        self.tax_scheme = tax_scheme
        self.process = process
        self.notes = dict(notes or {})

    def render(self, invoice: Invoice) -> RenderedDocument:
        xml = build_ubl_xml(invoice, customization=self.customization,
                            tax_scheme=self.tax_scheme, process=self.process, notes=self.notes)
        # Peppol carries the payload, not a file, so this name is for humans
        # and archives — it must simply always be valid.
        filename = safe_filename(
            invoice.seller.country_code,
            invoice.seller.normalized_vat() or invoice.seller.tax_code,
            invoice.number,
            suffix="-ubl.xml",
        )
        return RenderedDocument("ubl", xml, "application/xml", filename)
