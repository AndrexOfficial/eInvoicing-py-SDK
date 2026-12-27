"""UN/CEFACT CII renderer — EN 16931, Factur-X / ZUGFeRD / Chorus Pro.

EN 16931 has **two** permitted syntaxes: OASIS UBL (see :mod:`~einvoice.formats.ubl`)
and UN/CEFACT Cross Industry Invoice. They carry the same semantics and are not
interchangeable on the wire — a receiver accepts one or the other — so a package
that only speaks UBL cannot serve:

* **France** — the B2B reform admits Factur-X, UBL and CII; Factur-X (a PDF/A-3
  carrying this XML) is the format most French software actually exchanges, and
  Chorus Pro has taken CII since the B2G mandate.
* **Germany** — ZUGFeRD is Factur-X under a different name, and is accepted
  alongside XRechnung for the B2B rollout.
* Anyone integrating with SAP, DATEV or the many ERPs whose native e-invoice
  export is CII.

Profiles (the ``GuidelineSpecifiedDocumentContextParameter/ID``) declare which
rule set the document follows; :data:`FACTURX_PROFILES` holds the ones worth
naming. The default is plain EN 16931 ("COMFORT"), which is what both Chorus Pro
and ZUGFeRD's EN 16931 profile expect.

**Element order is load-bearing.** Unlike a dictionary, the CII schema is a
sequence: emitting ``ram:Name`` before ``ram:ID`` produces a document that is
semantically right and schema-invalid. The order below follows D16B and is the
reason this module is written as a straight line rather than as helpers that
"add a field wherever".

Not implemented here: embedding the XML into a PDF/A-3 container (that is what
turns CII into *Factur-X* proper). This renders the XML payload; wrapping it in
a PDF needs a PDF toolkit and is a deliberate boundary — see the README.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from xml.etree import ElementTree as ET

from .._xml import serialize
from ..errors import RenderError
from ..models import Invoice, Party
from ..money import D, fmt2, fmt_price, fmt_quantity, q2
from ..naming import safe_filename
from ..stamp_duty import STAMP_DUTY_REASON, en16931_stamp_duty_mark
from .base import InvoiceRenderer, RenderedDocument, first_reference, require_invoice, xml_text
from .en16931 import (
    CODICE_FISCALE_SCHEME,
    allowance_reason_code,
    billed,
    item_attributes,
    item_codes,
    line_allowances,
    line_unit,
    vat_breakdown,
)
from .en16931 import NATURE_ATTRIBUTE as NATURE_ATTRIBUTE
from .en16931 import tax_category as _tax_category

RSM = "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
RAM = "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
UDT = "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100"
QDT = "urn:un:unece:uncefact:data:standard:QualifiedDataType:100"

_NS = {"rsm": RSM, "ram": RAM, "udt": UDT, "qdt": QDT}

#: Named Factur-X / ZUGFeRD profiles. ``en16931`` is the interoperable default:
#: the lighter profiles drop line detail and the extended one adds fields no
#: generic receiver is obliged to understand.
FACTURX_PROFILES = {
    "minimum": "urn:factur-x.eu:1p0:minimum",
    "basicwl": "urn:factur-x.eu:1p0:basicwl",
    "basic": "urn:cen.eu:en16931:2017#compliant#urn:factur-x.eu:1p0:basic",
    "en16931": "urn:cen.eu:en16931:2017",
    "extended": "urn:cen.eu:en16931:2017#conformant#urn:factur-x.eu:1p0:extended",
    "xrechnung": "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0",
}

_DEFAULT_GUIDELINE = FACTURX_PROFILES["en16931"]


@dataclass(frozen=True)
class _Room:
    """What a profile has a place for, after its official schema (Factur-X 1.10.0).

    The lighter profiles are not EN 16931 with some fields left empty: their
    schemas do not have those fields, and a file that carries one is refused whole.
    What is left out is listed in ``docs/PARSING.md``.
    """

    #: The lines. "BASIC WL" is literally "Basic Without Lines", and MINIMUM is
    #: smaller still: both describe the document at header level.
    lines: bool = True
    #: The people to ask (BG-6, BG-9), the attachments (BG-24), holder and bank of
    #: the account (BT-85, BT-86), the rounding (BT-114); on a line every code but
    #: the GTIN, the attributes and the percentage of a discount.
    details: bool = True
    #: Whatever is not a party, the number of an order or a total. MINIMUM has none.
    header: bool = True


_ROOM = {
    FACTURX_PROFILES["minimum"]: _Room(lines=False, details=False, header=False),
    FACTURX_PROFILES["basicwl"]: _Room(lines=False, details=False),
    FACTURX_PROFILES["basic"]: _Room(details=False),
}

#: ``udt:DateTimeString/@format`` 102 = CCYYMMDD, the only form EN 16931 uses.
_DATE_FORMAT = "102"


def _e(parent: ET.Element, qname: str, text=None, **attrib) -> ET.Element:
    el = ET.SubElement(parent, qname, {k: xml_text(v) for k, v in attrib.items()})
    if text is not None:
        el.text = xml_text(text)
    return el


def _date(parent: ET.Element, qname: str, value, *, wrapper: str = "udt:DateTimeString") -> None:
    """A CII date is always wrapped in a formatted ``DateTimeString``.

    ``udt:`` everywhere but in ``FormattedIssueDateTime``, the date of a
    referenced document, whose type is ``qdt:FormattedDateTimeType``. Written
    with ``udt:`` there up to 0.12.1, it made every credit note that said the
    date of its invoice invalid against the schema.
    """
    _e(_e(parent, qname), wrapper, value.strftime("%Y%m%d"), format=_DATE_FORMAT)


def _trade_party(parent: ET.Element, tag: str, party: Party, tax_scheme: str,
                 room: _Room) -> None:
    """``ram:SellerTradeParty`` / ``ram:BuyerTradeParty``.

    Schema order: ID, GlobalID, Name, SpecifiedLegalOrganization,
    DefinedTradeContact, PostalTradeAddress, URIUniversalCommunication,
    SpecifiedTaxRegistration.
    MINIMUM has the country and the tax numbers of the seller, and of the buyer
    the name and the registration number alone.
    """
    p = _e(parent, tag)
    buyer = tag == "ram:BuyerTradeParty"
    if buyer and room.header and party.tax_code:
        # BT-46. EN 16931 gives a tax registration to the seller alone (BT-32):
        # of the buyer it knows the VAT number, and every Factur-X profile
        # refuses a buyer's "FC". The Italian codice fiscale has its own ICD.
        if party.country_code == "IT":
            _e(p, "ram:GlobalID", party.normalized_tax_code(), schemeID=CODICE_FISCALE_SCHEME)
        else:
            _e(p, "ram:ID", party.normalized_tax_code())
    _e(p, "ram:Name", party.display_name())
    if party.registration_number:
        org = _e(p, "ram:SpecifiedLegalOrganization")
        scheme = party.legal_id_scheme()
        if scheme:
            _e(org, "ram:ID", "".join(party.registration_number.split()), schemeID=scheme)
        else:
            _e(org, "ram:ID", party.registration_number)
    if not room.header and buyer:
        return
    mail = party.email or party.pec
    if room.details and (mail or party.phone or party.contact_name):
        # BG-6 / BG-9. Schema order: DefinedTradeContact precedes the address,
        # and inside it the name, the telephone, then the email.
        contact = _e(p, "ram:DefinedTradeContact")
        if party.contact_name:
            _e(contact, "ram:PersonName", party.contact_name)
        if party.phone:
            _e(_e(contact, "ram:TelephoneUniversalCommunication"), "ram:CompleteNumber",
               party.phone)
        if mail:
            _e(_e(contact, "ram:EmailURIUniversalCommunication"), "ram:URIID", mail)
    addr_ = party.postal_address
    addr = _e(p, "ram:PostalTradeAddress")
    if room.header:
        _e(addr, "ram:PostcodeCode", addr_.postcode)
        _e(addr, "ram:LineOne", addr_.street)
        _e(addr, "ram:CityName", addr_.city)
    _e(addr, "ram:CountryID", addr_.country)
    if room.header and addr_.province:
        _e(addr, "ram:CountrySubDivisionName", addr_.province)
    scheme, endpoint = party.peppol_endpoint() if room.header else (None, None)
    if scheme and endpoint:
        # BT-34/BT-49: the electronic address the document routes to.
        _e(_e(p, "ram:URIUniversalCommunication"), "ram:URIID", endpoint,
           schemeID=scheme)
    elif room.header and party.email:
        _e(_e(p, "ram:URIUniversalCommunication"), "ram:URIID", party.email,
           schemeID="EM")
    if party.vat_number:
        # UNCL 1153: "VA" = VAT registration, "FC" = fiscal number. A US EIN is
        # not a VAT registration — stamping it "VA" asserts the seller is
        # registered for a tax the United States does not levy.
        _e(_e(p, "ram:SpecifiedTaxRegistration"), "ram:ID",
           party.tax_company_id(), schemeID="VA" if tax_scheme == "VAT" else "FC")
    if party.tax_code and not buyer:
        _e(_e(p, "ram:SpecifiedTaxRegistration"), "ram:ID",
           party.normalized_tax_code(), schemeID="FC")


def _trade_tax(parent: ET.Element, *, taxable, tax, category: str,
               rate, reason: str | None, tax_scheme: str,
               reason_code: str | None = None) -> None:
    """A ``ram:ApplicableTradeTax`` bucket, in schema order (D16B: the reason
    text before the basis, the reason code after the category)."""
    t = _e(parent, "ram:ApplicableTradeTax")
    _e(t, "ram:CalculatedAmount", fmt2(tax))
    _e(t, "ram:TypeCode", tax_scheme)
    if reason:
        _e(t, "ram:ExemptionReason", reason)
    _e(t, "ram:BasisAmount", fmt2(taxable))
    _e(t, "ram:CategoryCode", category)
    if reason_code:
        _e(t, "ram:ExemptionReasonCode", reason_code)
    if category != "O" and rate is not None:
        _e(t, "ram:RateApplicablePercent", fmt2(rate))


def _allowance_charge(parent: ET.Element, *, is_charge: bool, amount,
                      reason: str | None, category: str | None = None, rate=None,
                      tax_scheme: str = "VAT", reason_code: str | None = None,
                      percent: str | None = None, base: Decimal | None = None) -> None:
    ac = _e(parent, "ram:SpecifiedTradeAllowanceCharge")
    # CII wraps the boolean one level deeper than UBL does: the flag is a
    # udt:Indicator child, not the element's own text.
    _e(_e(ac, "ram:ChargeIndicator"), "udt:Indicator",
       "true" if is_charge else "false")
    if percent is not None and base is not None:
        _e(ac, "ram:CalculationPercent", percent)
        _e(ac, "ram:BasisAmount", fmt2(base))
    _e(ac, "ram:ActualAmount", fmt2(amount))
    reason_code = reason_code or allowance_reason_code(is_charge, reason)
    if reason_code:                      # D16B: ReasonCode, then Reason
        _e(ac, "ram:ReasonCode", reason_code)
    if reason:
        _e(ac, "ram:Reason", reason)
    if category is None:                 # on a line: its VAT is the line's
        return
    cat = _e(ac, "ram:CategoryTradeTax")
    _e(cat, "ram:TypeCode", tax_scheme)
    _e(cat, "ram:CategoryCode", category)
    if category != "O" and rate is not None:
        _e(cat, "ram:RateApplicablePercent", fmt2(rate))


def _settlement_details(stl: ET.Element, invoice: Invoice, *, room: _Room,
                        mark: tuple[bool, str] | None, tax_scheme: str) -> None:
    """What the settlement says between the currency and the totals: how it is
    paid, the VAT breakdown, the discounts and charges, the terms."""
    for pay in invoice.payments:
        # One code for the whole document (BT-81 is 0..1; CII-SR-467 refuses two):
        # the first payment's, as in UBL. The instalments of one RiBa plan all go out.
        if pay.means.uncl4461 != invoice.payments[0].means.uncl4461:
            continue
        pm = _e(stl, "ram:SpecifiedTradeSettlementPaymentMeans")
        _e(pm, "ram:TypeCode", pay.means.uncl4461)
        if pay.account and pay.account.iban:
            acct = _e(pm, "ram:PayeePartyCreditorFinancialAccount")
            _e(acct, "ram:IBANID", pay.account.iban)
            if pay.account.holder and room.details:
                _e(acct, "ram:AccountName", pay.account.holder)
            if pay.account.bic and room.details:
                # The BIC alone: EN 16931 has no name for the bank, and the schema
                # refused the one written here up to 0.12.1.
                _e(_e(pm, "ram:PayeeSpecifiedCreditorFinancialInstitution"), "ram:BICID",
                   pay.account.bic)

    # One breakdown per exempt category, with the AgID reason and code (see
    # formats/en16931.py), and a "Z" of zero for the bollo mark (BR-Z-01).
    for b in vat_breakdown(invoice, zero_rated_mark=mark is not None):
        _trade_tax(stl, taxable=b.taxable, tax=b.tax, category=b.category, rate=b.rate,
                   reason=b.reason, reason_code=b.code, tax_scheme=tax_scheme)

    summary = invoice.vat_summary()
    for ac in invoice.allowances_charges:
        rate = ac.vat_rate if ac.vat_rate is not None else invoice.lines[0].vat_rate
        bucket = next((v for v in summary if v.vat_rate == D(rate)), None)
        _allowance_charge(stl, is_charge=ac.is_charge, amount=ac.amount,
                          reason=ac.reason,
                          category=_tax_category(D(rate), bucket.nature if bucket else None),
                          rate=rate, tax_scheme=tax_scheme)
    for fund in invoice.funds:
        _allowance_charge(stl, is_charge=True, amount=fund.amount,
                          reason=f"Cassa previdenziale {fund.kind}",
                          category=_tax_category(fund.vat_rate, fund.nature),
                          rate=fund.vat_rate, tax_scheme=tax_scheme)
    if mark is not None:
        _allowance_charge(stl, is_charge=mark[0], amount=Decimal("0"),
                          reason=STAMP_DUTY_REASON, reason_code=mark[1],
                          category="Z", rate=Decimal("0"), tax_scheme=tax_scheme)

    if invoice.payment_terms_note or any(p.due_date for p in invoice.payments):
        terms = _e(stl, "ram:SpecifiedTradePaymentTerms")
        if invoice.payment_terms_note:
            _e(terms, "ram:Description", invoice.payment_terms_note)
        due = next((p.due_date for p in invoice.payments if p.due_date), None)
        if due:
            _date(terms, "ram:DueDateDateTime", due)


def build_cii_xml(invoice: Invoice, *, guideline: str = _DEFAULT_GUIDELINE,
                  tax_scheme: str = "VAT", process: str | None = None,
                  notes: Mapping[str, str] | None = None) -> bytes:
    """Render an :class:`~einvoice.models.Invoice` as EN 16931 CII (D16B).

    ``process`` is BT-23, in France the «cadre de facturation» (``"B1"``).
    ``notes`` are the notes that carry a subject code (BT-21) with their text:
    ``{"PMT": "…"}``.

    Under a lighter Factur-X profile only what that profile has a place for is
    written (:class:`_Room`). A rounding has none in BASIC and BASIC WL, and
    without it the amount due would not follow from the other totals (BR-CO-16):
    there the document is refused, because no file could tell the right figure.
    """
    require_invoice(invoice, "CII")
    invoice.validate()
    cur = invoice.currency
    room = _ROOM.get(guideline, _Room())
    rounding = D(invoice.rounding) if invoice.rounding else None
    if rounding is not None and room.header and not room.details:
        raise RenderError(
            "I profili Factur-X BASIC e BASIC WL non hanno l'arrotondamento "
            f"({fmt2(rounding)} {cur}), e senza il totale da pagare non torna. "
            "Usare il profilo en16931.")

    root = ET.Element("rsm:CrossIndustryInvoice")

    # ── context: which rule set this document claims to follow ──────────
    ctx = _e(root, "rsm:ExchangedDocumentContext")
    if process:
        _e(_e(ctx, "ram:BusinessProcessSpecifiedDocumentContextParameter"), "ram:ID", process)
    _e(_e(ctx, "ram:GuidelineSpecifiedDocumentContextParameter"), "ram:ID", guideline)

    # ── the document header ─────────────────────────────────────────────
    doc = _e(root, "rsm:ExchangedDocument")
    _e(doc, "ram:ID", invoice.number)
    _e(doc, "ram:TypeCode", invoice.document_type.uncl1001)
    _date(doc, "ram:IssueDateTime", invoice.date)
    if invoice.causale and room.header:
        _e(_e(doc, "ram:IncludedNote"), "ram:Content", invoice.causale)
    for code, text in (notes or {}).items() if room.header else ():
        note = _e(doc, "ram:IncludedNote")
        _e(note, "ram:Content", text)
        _e(note, "ram:SubjectCode", code)

    txn = _e(root, "rsm:SupplyChainTradeTransaction")

    # ── lines ───────────────────────────────────────────────────────────
    # Suppressed entirely for the header-only profiles; the totals below still
    # describe the whole document, which is exactly what those profiles are for.
    issuer_country = invoice.issuer().country_code
    for i, ln in enumerate(invoice.lines if room.lines else [], start=1):
        item = _e(txn, "ram:IncludedSupplyChainTradeLineItem")
        _e(_e(item, "ram:AssociatedDocumentLineDocument"), "ram:LineID", i)

        product = _e(item, "ram:SpecifiedTradeProduct")
        # BT-157, BT-155, BT-156 before the name (formats/en16931.py). The BASIC
        # profile has room for the GTIN only: its schema refuses the others.
        codes = item_codes(ln)
        unit, unit_words = line_unit(ln, issuer_country)
        if codes.standard:
            icd, standard_id = codes.standard
            _e(product, "ram:GlobalID", standard_id, schemeID=icd)
        if codes.seller and room.details:
            _e(product, "ram:SellerAssignedID", codes.seller)
        if codes.buyer and room.details:
            _e(product, "ram:BuyerAssignedID", codes.buyer)
        _e(product, "ram:Name", ln.description)
        if room.details:                       # BG-32, after Name in the D16B sequence
            for name, value in item_attributes(ln, codes, unit_words):
                characteristic = _e(product, "ram:ApplicableProductCharacteristic")
                _e(characteristic, "ram:Description", name)
                _e(characteristic, "ram:Value", value)
            for listed, value in codes.classifications:       # BT-158
                _e(_e(product, "ram:DesignatedProductClassification"), "ram:ClassCode", value,
                   listID=listed)

        quantity, net_price = billed(ln)
        agreement = _e(item, "ram:SpecifiedLineTradeAgreement")
        _e(_e(agreement, "ram:NetPriceProductTradePrice"), "ram:ChargeAmount",
           fmt_price(net_price))

        delivery = _e(item, "ram:SpecifiedLineTradeDelivery")
        _e(delivery, "ram:BilledQuantity", fmt_quantity(quantity, 4), unitCode=unit)

        settlement = _e(item, "ram:SpecifiedLineTradeSettlement")
        tax = _e(settlement, "ram:ApplicableTradeTax")
        _e(tax, "ram:TypeCode", tax_scheme)
        _e(tax, "ram:CategoryCode", _tax_category(ln.vat_rate, ln.nature))
        if ln.vat_rate is not None:
            _e(tax, "ram:RateApplicablePercent", fmt2(ln.vat_rate))
        if ln.period_start or ln.period_end:
            period = _e(settlement, "ram:BillingSpecifiedPeriod")
            if ln.period_start:
                _date(period, "ram:StartDateTime", ln.period_start)
            if ln.period_end:
                _date(period, "ram:EndDateTime", ln.period_end)
        for d in line_allowances(ln):
            # The rules of Factur-X mark CategoryTradeTax as not used here, in
            # every profile, and in BASIC the percentage and its base as well.
            _allowance_charge(settlement, is_charge=d.is_charge, amount=d.amount,
                              reason=d.reason, reason_code=d.reason_code,
                              percent=d.percent if room.details else None,
                              base=d.base if room.details else None)
        _e(_e(settlement, "ram:SpecifiedTradeSettlementLineMonetarySummation"),
           "ram:LineTotalAmount", fmt2(ln.total))

    # ── agreement: who, and against which order/contract ────────────────
    agreement = _e(txn, "ram:ApplicableHeaderTradeAgreement")
    order_ref = next((r for r in invoice.references if r.kind == "order"), None)
    # In Francia BT-10 è il codice del servizio che riceve: col numero della fattura al suo posto Chorus
    # Pro cerca un servizio che non c'è, e scarta il documento.
    spare = None if order_ref or invoice.buyer.country_code == "FR" else invoice.number
    buyer_ref = invoice.buyer_reference or spare
    if buyer_ref:
        _e(agreement, "ram:BuyerReference", buyer_ref)
    _trade_party(agreement, "ram:SellerTradeParty", invoice.seller, tax_scheme, room)
    _trade_party(agreement, "ram:BuyerTradeParty", invoice.buyer, tax_scheme, room)
    if order_ref is not None:
        _e(_e(agreement, "ram:BuyerOrderReferencedDocument"),
           "ram:IssuerAssignedID", order_ref.doc_id)
    contract = first_reference(invoice, "contract")        # BT-12, 0..1
    if contract is not None and room.header:
        _e(_e(agreement, "ram:ContractReferencedDocument"),
           "ram:IssuerAssignedID", contract.doc_id)
    for att in invoice.attachments if room.details else []:
        adr = _e(agreement, "ram:AdditionalReferencedDocument")
        _e(adr, "ram:IssuerAssignedID", att.filename)
        _e(adr, "ram:TypeCode", "916")          # related document
        if att.description:
            _e(adr, "ram:Name", att.description)
        import base64

        _e(adr, "ram:AttachmentBinaryObject",
           base64.b64encode(att.content).decode("ascii"),
           mimeCode=att.mime, filename=att.filename)

    # ── delivery ────────────────────────────────────────────────────────
    delivery = _e(txn, "ram:ApplicableHeaderTradeDelivery")
    despatch = first_reference(invoice, "ddt")             # BT-16, 0..1
    if despatch is not None and room.header:
        dd = _e(delivery, "ram:DespatchAdviceReferencedDocument")
        _e(dd, "ram:IssuerAssignedID", despatch.doc_id)

    # ── settlement: money ───────────────────────────────────────────────
    stl = _e(txn, "ram:ApplicableHeaderTradeSettlement")
    if room.header:
        _e(stl, "ram:PaymentReference", invoice.number)
    _e(stl, "ram:InvoiceCurrencyCode", cur)
    # The bollo virtuale is not a charge to the buyer: the CIUS-IT marks it with
    # a charge of zero (BR-IT-DC-480), an allowance coded 95 on a credit note.
    # Up to 0.12.0 it was a 2.00 charge in "O", in every total. See ubl.py.
    mark = en16931_stamp_duty_mark(invoice)
    if room.header:
        _settlement_details(stl, invoice, room=room, mark=mark, tax_scheme=tax_scheme)

    # BT-106/109/110/112: the totals a receiver reconciles against.
    lines_total = invoice.lines_total()
    allowance_total = invoice.allowance_total()
    charge_total = q2(
        invoice.charge_total()
        + sum((f.amount for f in invoice.funds), Decimal("0"))
    )

    mon = _e(stl, "ram:SpecifiedTradeSettlementHeaderMonetarySummation")
    if room.header:
        _e(mon, "ram:LineTotalAmount", fmt2(lines_total))
        # BR-CO-11/12: stated whenever the document has an allowance or a charge,
        # even of zero, as with the bollo mark alone.
        if charge_total or (mark is not None and mark[0]):
            _e(mon, "ram:ChargeTotalAmount", fmt2(charge_total))
        if allowance_total or (mark is not None and not mark[0]):
            _e(mon, "ram:AllowanceTotalAmount", fmt2(allowance_total))
    _e(mon, "ram:TaxBasisTotalAmount",
       fmt2(lines_total - allowance_total + charge_total))
    _e(mon, "ram:TaxTotalAmount", fmt2(invoice.tax_total()), currencyID=cur)
    if rounding is not None and room.details:
        _e(mon, "ram:RoundingAmount", fmt2(rounding))
    # BT-112 is TaxBasisTotal + TaxTotal (BR-CO-15): the rounding is not in it.
    # It enters the amount due (BT-115 = BT-112 − BT-113 + BT-114, BR-CO-16),
    # which is the document total. Up to 0.12.0 the grand total carried the
    # rounding too: a document whose own arithmetic did not add up.
    _e(mon, "ram:GrandTotalAmount",
       fmt2(q2(invoice.total_document() - (rounding or Decimal("0")))))
    _e(mon, "ram:DuePayableAmount", fmt2(invoice.total_document()))

    for ref in (r for r in invoice.references if r.kind == "invoice" and room.header):
        ird = _e(stl, "ram:InvoiceReferencedDocument")
        _e(ird, "ram:IssuerAssignedID", ref.doc_id)
        if ref.date:
            _date(ird, "ram:FormattedIssueDateTime", ref.date, wrapper="qdt:DateTimeString")

    return serialize(root, _NS)


class CiiRenderer(InvoiceRenderer):
    """EN 16931 in UN/CEFACT CII syntax — Factur-X, ZUGFeRD, Chorus Pro.

    ``profile`` names a Factur-X level from :data:`FACTURX_PROFILES`;
    ``guideline`` sets the identifier outright when you need one not listed.
    """

    standard = "cii"

    def __init__(self, *, guideline: str | None = None, profile: str = "en16931",
                 tax_scheme: str = "VAT", customization: str | None = None,
                 process: str | None = None, notes: Mapping[str, str] | None = None):
        if customization and not guideline:
            # `renderer_for_country` speaks "customization" for both syntaxes;
            # in CII that value is the guideline id, so accept it under either
            # name rather than silently ignoring a caller's CIUS choice.
            guideline = customization
        if guideline is None:
            try:
                guideline = FACTURX_PROFILES[profile]
            except KeyError:
                raise ValueError(
                    f"profilo Factur-X sconosciuto: {profile!r}. "
                    f"Disponibili: {', '.join(FACTURX_PROFILES)}"
                ) from None
        self.guideline = guideline
        self.tax_scheme = tax_scheme
        self.process = process
        self.notes = dict(notes or {})

    def render(self, invoice: Invoice) -> RenderedDocument:
        xml = build_cii_xml(invoice, guideline=self.guideline,
                            tax_scheme=self.tax_scheme, process=self.process, notes=self.notes)
        filename = safe_filename(
            invoice.seller.country_code,
            invoice.seller.normalized_vat() or invoice.seller.tax_code,
            invoice.number,
            suffix="-cii.xml",
        )
        return RenderedDocument("cii", xml, "application/xml", filename)
