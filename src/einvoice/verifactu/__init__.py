"""VERI*FACTU — Spanish billing records, their hash chain, the QR and the AEAT
submission.

    from einvoice.verifactu import (
        SoftwareInfo, record_for_invoice, build_submission, qr_url_for,
    )

    software = SoftwareInfo(producer_name="Mi Empresa SL", producer_nif="B12345674",
                            name="MiTPV", system_id="MT", version="1.0",
                            installation_number="LOCAL-001")
    record = record_for_invoice(invoice, software=software, previous=last_link,
                                generated_at=datetime.now().astimezone())
    xml = build_submission([record], taxpayer_name=..., taxpayer_nif=...)
    store(record.link)                 # the next record chains to this one
    url = qr_url_for(record)           # printed as a QR on the invoice

The modules: :mod:`.records` (the records and the fingerprint),
:mod:`.submission` (the message, the answer, flow control), :mod:`.qr` (the
code). Sending is :class:`einvoice.transport.verifactu.VerifactuTransport`.

**Scope.** The VERI*FACTU mode only: records sent to the AEAT as they are
generated. The «NO VERI*FACTU» mode — records kept locally, signed with XAdES,
with an event log and anomaly detection — is not implemented; a system built
on this package declares ``TipoUsoPosibleSoloVerifactu = S``. The AEAT FAQ for
developers (v1.3, 04/12/2025) confirms that a «solo VERI*FACTU» system needs no
event log.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ..enums import VatNature
from ..errors import ValidationError
from ..formats.base import InvoiceRenderer, RenderedDocument, require_invoice
from ..models import Invoice, Party
from ..money import q2
from ..naming import safe_filename
from .qr import (
    QR_BASE_URLS,
    QR_ERROR_LEVEL,
    QR_HEADER,
    VERIFACTU_LEGEND,
    VERIFIABLE_LEGEND,
    QrUnavailable,
    qr_png,
    qr_svg,
    qr_url,
    qr_url_for,
)
from .records import (
    CORRECTION_TYPES,
    EXEMPTIONS,
    ID_TYPES,
    INVOICE_TYPES,
    MACRODATA_THRESHOLD,
    OPERATION_QUALIFICATIONS,
    REGIMES_IVA,
    TAXES,
    VERIFACTU_START,
    CancellationRecord,
    Chain,
    Counterparty,
    ForeignId,
    InvoiceId,
    InvoiceRecord,
    PreviousRecord,
    SoftwareInfo,
    TaxLine,
    amount_text,
    cancellation_record,
    fingerprint,
    fingerprint_input,
    invoice_record,
)
from .submission import (
    DEFAULT_WAIT_SECONDS,
    ENDPOINTS,
    ERRORS_ACCEPTED,
    ERRORS_NOT_TO_AMEND,
    ERRORS_REJECTING_RECORD,
    ERRORS_REJECTING_SUBMISSION,
    MAX_RECORDS,
    FlowControl,
    RecordOutcome,
    SubmissionResponse,
    VerifactuFault,
    build_submission,
    error_category,
    parse_response,
    soap_envelope,
)

__all__ = [
    # records
    "InvoiceId", "ForeignId", "Counterparty", "SoftwareInfo", "TaxLine", "PreviousRecord",
    "InvoiceRecord", "CancellationRecord", "Chain", "invoice_record", "cancellation_record",
    "record_for_invoice", "breakdown_for_invoice", "recipient_for", "fingerprint",
    "fingerprint_input", "amount_text",
    "INVOICE_TYPES", "CORRECTION_TYPES", "TAXES", "REGIMES_IVA", "OPERATION_QUALIFICATIONS",
    "EXEMPTIONS", "ID_TYPES", "VERIFACTU_START", "MACRODATA_THRESHOLD",
    # submission
    "build_submission", "soap_envelope", "parse_response", "SubmissionResponse",
    "RecordOutcome", "VerifactuFault", "FlowControl", "error_category", "ENDPOINTS",
    "MAX_RECORDS", "DEFAULT_WAIT_SECONDS", "ERRORS_REJECTING_SUBMISSION",
    "ERRORS_REJECTING_RECORD", "ERRORS_ACCEPTED", "ERRORS_NOT_TO_AMEND",
    # qr
    "qr_url", "qr_url_for", "qr_svg", "qr_png", "QR_BASE_URLS", "QR_HEADER",
    "VERIFACTU_LEGEND", "VERIFIABLE_LEGEND", "QR_ERROR_LEVEL", "QrUnavailable",
    # renderer
    "VerifactuRenderer",
]

#: Italian ``Natura`` of a zero-rated line → (ClaveRegimen, qualification or
#: exemption). The articles line up because both laws transpose Directive
#: 2006/112/EC: N4 (art. 10 DPR 633/72, exemptions) → E1 (art. 20 LIVA);
#: N3.1 exports → E2 (art. 21) under regime 02 «Exportación» (validations
#: 15.5: E2 and E3 are refused with regime 01); N3.4 operations treated as
#: exports → E3 (art. 22); N3.2 intra-community supplies → E5 (art. 25); the
#: other N3 → E6; N1 and N2.2 (not subject) → N1; N2.1 (not subject by
#: territoriality, artt. 7–7-septies) → N2; N6.x reverse charge → S2. N5
#: (margin scheme) and N7 (VAT paid in another member state) depend on facts
#: the invoice does not carry: pass an explicit ``breakdown`` for them.
_NATURE_CODES: dict[str, tuple[str, str]] = {
    "N4": ("01", "E1"), "N3.1": ("02", "E2"), "N3.4": ("02", "E3"), "N3.2": ("01", "E5"),
    "N3.3": ("01", "E6"), "N3.5": ("01", "E6"), "N3.6": ("01", "E6"),
    "N1": ("01", "N1"), "N2.2": ("01", "N1"), "N2.1": ("01", "N2"),
}


def breakdown_for_invoice(
    invoice: Invoice,
    *,
    tax: str = "01",
    regime: str = "01",
    surcharge_rates: dict[Decimal, Decimal] | None = None,
    sign: Decimal = Decimal("1"),
) -> list[TaxLine]:
    """The ``Desglose`` of an invoice, one line per VAT bucket of
    :meth:`Invoice.vat_summary`.

    ``surcharge_rates`` maps a VAT rate to its equivalence surcharge (see
    :data:`einvoice.formats.facturae.EQUIVALENCE_SURCHARGE_RATES`); ``sign``
    is −1 for a credit note by differences.
    """
    lines: list[TaxLine] = []
    for vs in invoice.vat_summary():
        base = sign * vs.taxable
        nature: VatNature | None = vs.nature
        if vs.vat_rate > 0 or nature is None:
            sr = (surcharge_rates or {}).get(vs.vat_rate) if vs.vat_rate > 0 else None
            lines.append(TaxLine(
                base=base, rate=vs.vat_rate, amount=sign * vs.tax, tax=tax, regime=regime,
                surcharge_rate=sr,
                surcharge_amount=None if sr is None else sign * q2(vs.taxable * sr / Decimal("100")),
            ))
            continue
        code = nature.value
        if code.startswith("N6"):
            lines.append(TaxLine(base=base, rate=Decimal("0"), amount=Decimal("0"), tax=tax,
                                 regime=regime, operation="S2"))
            continue
        mapped = _NATURE_CODES.get(code)
        if mapped is None:
            raise ValidationError(
                f"VERI*FACTU: la natura {code} non ha una corrispondenza certa nelle liste "
                "AEAT (regime del margine, IVA assolta in un altro Stato): passare il "
                "Desglose esplicito (breakdown=[TaxLine(...)])")
        line_regime, value = mapped
        if value.startswith("E"):
            lines.append(TaxLine(base=base, tax=tax, regime=line_regime, exemption=value))
        else:
            lines.append(TaxLine(base=base, tax=tax, regime=line_regime, operation=value))
    return lines


def recipient_for(party: Party) -> Counterparty:
    """The ``IDDestinatario`` of a buyer: the NIF for a Spanish party, the VAT
    number (IDType 02, with its prefix) for one in another member state, the
    identifier of the country of residence (IDType 04) elsewhere."""
    from ..countries import EU_COUNTRIES

    name = party.display_name()
    country = (party.country_code or "").upper()
    if country == "ES":
        nif = party.normalized_vat() or (party.tax_code or "").strip().upper()
        if not nif:
            raise ValidationError(f"VERI*FACTU: il destinatario '{name}' non ha un NIF")
        return Counterparty(name=name, nif=nif)
    if party.vat_number and country in EU_COUNTRIES:
        return Counterparty(name=name, foreign=ForeignId(
            "02", party.tax_company_id() or party.normalized_vat(), country))
    ident = party.normalized_vat() or (party.tax_code or "").strip()
    if not ident:
        raise ValidationError(f"VERI*FACTU: il destinatario '{name}' non ha un identificativo")
    return Counterparty(name=name, foreign=ForeignId("04", ident, country or None))


def _description(invoice: Invoice) -> str:
    text = (invoice.causale or "").strip()
    if not text:
        text = "; ".join(ln.description.strip() for ln in invoice.lines if ln.description.strip())
    return text if len(text) <= 500 else text[:499] + "…"


def record_for_invoice(
    invoice: Invoice,
    *,
    software: SoftwareInfo,
    previous: PreviousRecord | None,
    generated_at: datetime,
    number: str | None = None,
    invoice_type: str | None = None,
    correction_type: str | None = None,
    description: str | None = None,
    breakdown: list[TaxLine] | None = None,
    recipients: list[Counterparty] | None = None,
    tax: str = "01",
    regime: str = "01",
    surcharge_rates: dict[Decimal, Decimal] | None = None,
    operation_date: date | None = None,
    corrected_base: Decimal | None = None,
    corrected_tax: Decimal | None = None,
    corrected_surcharge: Decimal | None = None,
    **options: Any,
) -> InvoiceRecord:
    """The registration record of an :class:`~einvoice.models.Invoice`.

    Derived, and overridable field by field:

    * ``number`` — ``NumSerieFactura``, the series and number as printed on
      the invoice (default :attr:`Invoice.number`);
    * ``invoice_type`` — F1, or F2 for a simplified invoice. A correction has
      no default: R1, R2, R3 or R4 depend on *why* the invoice is corrected
      (art. 80 LIVA), which the model does not know; a simplified one is R5;
    * ``correction_type`` — ``"I"`` (differences): a credit note's amounts are
      written negative, the model's positive amounts carrying the direction in
      the document type. ``"S"`` (substitution) wants ``corrected_base`` and
      ``corrected_tax`` of the invoice it replaces;
    * the breakdown from :func:`breakdown_for_invoice` (``tax``, ``regime``,
      ``surcharge_rates``), the recipients from :func:`recipient_for`, the
      corrected invoices from the ``DocumentReference(kind="invoice")``.

    A withholding (IRPF) is not part of the record: the AEAT FAQ says so, and
    ``ImporteTotal`` is the invoice total before it.
    """
    require_invoice(invoice, "VERI*FACTU")
    invoice.validate()
    seller = invoice.seller
    nif = seller.normalized_vat() or (seller.tax_code or "").strip().upper()
    iid = InvoiceId(nif, number or invoice.number, invoice.date)
    dt = invoice.document_type
    if invoice_type is None:
        if dt.corrects_an_earlier_document:
            if not dt.is_simplified:
                raise ValidationError(
                    "VERI*FACTU: per una rettificativa indicare invoice_type R1, R2, R3 o R4 "
                    "(dipende dal motivo, art. 80 LIVA; R5 per le semplificate)")
            invoice_type = "R5"
        else:
            invoice_type = "F2" if dt.is_simplified else "F1"
    if invoice_type.startswith("R") and correction_type is None:
        correction_type = "I"
    sign = Decimal("-1") if (dt.is_credit_note and correction_type == "I") else Decimal("1")
    lines = breakdown if breakdown is not None else breakdown_for_invoice(
        invoice, tax=tax, regime=regime, surcharge_rates=surcharge_rates, sign=sign)
    if recipients is None:
        recipients = [] if invoice_type in ("F2", "R5") else [recipient_for(invoice.buyer)]
    corrected: list[InvoiceId] = []
    if invoice_type.startswith("R"):
        for ref in invoice.references:
            if ref.kind != "invoice":
                continue
            if ref.date is None:
                raise ValidationError(
                    f"VERI*FACTU: la fattura rettificata '{ref.doc_id}' vuole la sua data")
            corrected.append(InvoiceId(nif, ref.doc_id, ref.date))
    return invoice_record(
        iid, issuer_name=seller.display_name(), invoice_type=invoice_type,
        description=description or _description(invoice), breakdown=lines, previous=previous,
        software=software, generated_at=generated_at, recipients=recipients,
        correction_type=correction_type, corrected=corrected, operation_date=operation_date,
        corrected_base=corrected_base, corrected_tax=corrected_tax,
        corrected_surcharge=corrected_surcharge, **options,
    )


class VerifactuRenderer(InvoiceRenderer):
    """The registration message of one invoice, for code that drives every
    channel through ``render`` → ``transmit``.

    Unlike a document renderer it needs the chain: ``previous`` and the
    :class:`SoftwareInfo`. After :meth:`render`, :attr:`last_record` holds the
    record that was written — store its ``link`` before rendering the next one.
    """

    standard = "verifactu"

    def __init__(self, *, software: SoftwareInfo, previous: PreviousRecord | None,
                 taxpayer_name: str | None = None, generated_at: datetime | None = None,
                 **record_options: Any):
        self.software = software
        self.previous = previous
        self.taxpayer_name = taxpayer_name
        self.generated_at = generated_at
        self.record_options = record_options
        self.last_record: InvoiceRecord | None = None

    def render(self, invoice: Invoice) -> RenderedDocument:
        when = self.generated_at or datetime.now().astimezone()
        record = record_for_invoice(invoice, software=self.software, previous=self.previous,
                                    generated_at=when, **self.record_options)
        xml = build_submission(
            [record], taxpayer_name=self.taxpayer_name or record.issuer_name,
            taxpayer_nif=record.invoice.issuer_nif)
        self.last_record = record
        self.previous = record.link
        filename = safe_filename("ES", record.invoice.issuer_nif, record.invoice.number,
                                 suffix="-verifactu.xml")
        return RenderedDocument("verifactu", xml, "application/xml", filename)

