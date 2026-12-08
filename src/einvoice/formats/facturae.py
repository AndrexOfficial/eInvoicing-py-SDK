"""Facturae 3.2.2 renderer (Spain: FACe for the public sector, and B2B).

Facturae is the Spanish national invoice syntax. It is what FACe — the
general entry point of the State administration — reads, and one of the four
syntaxes the B2B e-invoicing regulation admits (Real Decreto 238/2026, art.
7.1: UBL, CII, EDIFACT and Facturae). It is **not** EN 16931 UBL: a Spanish
public body receiving a Peppol BIS document from FACe's European channel gets
a different file from the one this module writes.

Sources (read on 2026-12-08):

* the schema, ``Facturaev3_2_2.xml`` (vendored in ``tests/schemas/facturae``),
  https://www.facturae.gob.es/formato/Paginas/version-3-2.aspx — element order,
  code lists (``ReasonCodeType``, ``TaxTypeCodeType``, ``UnitOfMeasureType`` …)
  and lengths come from there, not from memory;
* «Esquema castellano v3.2.x» (documentation updated 06/06/2017) on the same
  page — the arithmetic of the totals: ``TotalGrossAmountBeforeTaxes =
  TotalGrossAmount − TotalGeneralDiscounts + TotalGeneralSurcharges``,
  ``TotalTaxOutputs`` = all the ``TaxAmount`` **and** equivalence surcharges,
  ``InvoiceTotal = TotalGrossAmountBeforeTaxes + TotalTaxOutputs −
  TotalTaxesWithheld``; a credit transfer needs the IBAN; the corrected invoice's
  number and date are mandatory with ``CorrectionMethod`` 01 and 02;
* FACe, «Manual Nuevo SOAP FACe Proveedores» v1.0.0 §3 — the DIR3 units go in
  ``BuyerParty/AdministrativeCentres`` with ``RoleTypeCode`` 01 (oficina
  contable), 02 (órgano gestor), 03 (unidad tramitadora), all three mandatory,
  04 (órgano proponente) optional; FACe accepts one invoice per file (error
  codes 419/420);
* Ley 37/1992 (IVA), art. 161 (BOE, consolidated text) — the equivalence
  surcharge rates: 5,2 % in general, 1,4 % on the art. 91.uno rate, 0,50 % on
  the art. 91.dos rate, 1,75 % on tobacco.

What a Spanish invoice needs and the neutral :class:`~einvoice.models.Invoice`
does not carry — the series, the DIR3 units, the corrective data, the
equivalence surcharge, the base of the IRPF withholding — travels in
:class:`FacturaeDetails`. The model stays the same for every country; the
Spanish facts sit next to it, as the Polish ones do in ``KsefDetails``.

The output is **not signed**. FACe requires an XAdES-EPES signature with the
Facturae policy: :func:`einvoice.xades.sign_facturae` adds it (extra
``[xades]``).

Credit notes keep the package's invariant — amounts POSITIVE in the model, the
direction carried by the document type — and become negative here, because a
*factura rectificativa por diferencias* states the differences with their sign.
A full replacement (``CorrectionMethod`` 01) is written as the new invoice, with
positive amounts.
"""
from __future__ import annotations

import base64
import calendar
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from xml.etree import ElementTree as ET

from ..countries import EU_COUNTRIES
from ..enums import PaymentMeans, VatNature
from ..errors import RenderError, ValidationError
from ..models import Address, Invoice, LineItem, Party
from ..money import D, fmt2, fmt_price, q2
from ..naming import safe_filename
from .base import InvoiceRenderer, RenderedDocument, require_invoice, xml_text

__all__ = [
    "FACTURAE_NS", "FACTURAE_321_NS", "FACTURAE_32_NS", "FACTURAE_VERSION",
    "AdministrativeCentre", "FacturaeCorrection", "FacturaeDetails",
    "FacturaeRenderer", "build_facturae_xml", "facturae_totals",
    "CORRECTION_REASONS", "CORRECTION_METHODS", "EQUIVALENCE_SURCHARGE_RATES",
    "ROLE_ACCOUNTING_OFFICE", "ROLE_MANAGING_BODY", "ROLE_PROCESSING_UNIT",
    "ROLE_PROPOSING_BODY", "COUNTRY_ALPHA3", "FacturaeTotals", "month_period",
]

#: Namespace of the root element, version 3.2.2. Only ``Facturae`` itself is
#: qualified: the schema leaves ``elementFormDefault`` unqualified, so every
#: child is written without a namespace.
FACTURAE_NS = "http://www.facturae.gob.es/formato/Versiones/Facturaev3_2_2.xml"
#: The two earlier versions FACe still accepts, read by the parser.
FACTURAE_321_NS = "http://www.facturae.es/Facturae/2014/v3.2.1/Facturae"
FACTURAE_32_NS = "http://www.facturae.es/Facturae/2009/v3.2/Facturae"
FACTURAE_VERSION = "3.2.2"
DS_NS = "http://www.w3.org/2000/09/xmldsig#"

ET.register_namespace("fe", FACTURAE_NS)
ET.register_namespace("ds", DS_NS)

#: ``RoleTypeCode`` of the DIR3 units, as FACe names them.
ROLE_ACCOUNTING_OFFICE = "01"   # Fiscal → Oficina contable (mandatory for FACe)
ROLE_MANAGING_BODY = "02"       # Receptor → Órgano gestor (mandatory)
ROLE_PROCESSING_UNIT = "03"     # Pagador → Unidad tramitadora (mandatory)
ROLE_PROPOSING_BODY = "04"      # Comprador → Órgano proponente (optional)
_ROLES = frozenset({f"{n:02d}" for n in range(1, 10)})
_FACE_ROLES = (ROLE_ACCOUNTING_OFFICE, ROLE_MANAGING_BODY, ROLE_PROCESSING_UNIT)

#: ``ReasonCode`` → ``ReasonDescription``, exactly as the two enumerations of
#: the 3.2.2 schema spell them (the descriptions are a closed list too: a
#: description with different spacing is a schema error). 01–16 are the
#: errors of RD 1496/2003 (now RD 1619/2012), 80–85 the cases of art. 80 of
#: the VAT law.
CORRECTION_REASONS: dict[str, str] = {
    "01": "Número de la factura",
    "02": "Serie de la factura",
    "03": "Fecha expedición",
    "04": "Nombre y apellidos/Razón Social-Emisor",
    "05": "Nombre y apellidos/Razón Social-Receptor",
    "06": "Identificación fiscal Emisor/obligado",
    "07": "Identificación fiscal Receptor",
    "08": "Domicilio Emisor/Obligado",
    "09": "Domicilio Receptor",
    "10": "Detalle Operación",
    "11": "Porcentaje impositivo a aplicar",
    "12": "Cuota tributaria a aplicar",
    "13": "Fecha/Periodo a aplicar",
    "14": "Clase de factura",
    "15": "Literales legales",
    "16": "Base imponible",
    "80": "Cálculo de cuotas repercutidas",
    "81": "Cálculo de cuotas retenidas",
    "82": "Base imponible modificada por devolución de envases / embalajes",
    "83": "Base imponible modificada por descuentos y bonificaciones",
    "84": "Base imponible modificada por resolución firme, judicial o administrativa",
    "85": "Base imponible modificada cuotas repercutidas no satisfechas. Auto de "
          "declaración de concurso",
}

#: ``CorrectionMethod`` → ``CorrectionMethodDescription`` (same schema).
CORRECTION_METHODS: dict[str, str] = {
    "01": "Rectificación íntegra",
    "02": "Rectificación por diferencias",
    "03": "Rectificación por descuento por volumen de operaciones durante un periodo",
    "04": "Autorizadas por la Agencia Tributaria",
}

#: Methods whose amounts are *differences*: a credit note written with them
#: carries negative amounts. 01 restates the invoice in full, 04 is whatever
#: the authorisation says — both keep the amounts as given.
_DIFFERENCE_METHODS = frozenset({"02", "03"})

#: Equivalence surcharge (recargo de equivalencia) by VAT rate — art. 161 Ley
#: 37/1992 (5,2 % general, 1,4 % on the reduced rate of art. 91.uno, 0,50 % on
#: the super-reduced rate of art. 91.dos), read on the BOE consolidated text on
#: 2026-12-08. The 1,75 % for tobacco sits on a 21 % line too, so it cannot be
#: told apart by the rate: pass it in :attr:`FacturaeDetails.surcharge_rates`.
EQUIVALENCE_SURCHARGE_RATES: dict[Decimal, Decimal] = {
    Decimal("21"): Decimal("5.2"),
    Decimal("10"): Decimal("1.4"),
    Decimal("4"): Decimal("0.5"),
}

#: ISO 3166-1 alpha-2 → alpha-3, restricted to the codes the 3.2.2
#: ``CountryType`` enumeration lists (Facturae writes alpha-3 only).
#: Generated from the schema and checked against ISO data on 2026-12-08.
COUNTRY_ALPHA3: dict[str, str] = {
    "AD": "AND", "AE": "ARE", "AF": "AFG", "AG": "ATG", "AI": "AIA", "AL": "ALB", "AM": "ARM",
    "AO": "AGO", "AR": "ARG", "AS": "ASM", "AT": "AUT", "AU": "AUS", "AW": "ABW", "AZ": "AZE",
    "BA": "BIH", "BB": "BRB", "BD": "BGD", "BE": "BEL", "BF": "BFA", "BG": "BGR", "BH": "BHR",
    "BI": "BDI", "BJ": "BEN", "BM": "BMU", "BN": "BRN", "BO": "BOL", "BR": "BRA", "BS": "BHS",
    "BT": "BTN", "BW": "BWA", "BY": "BLR", "BZ": "BLZ", "CA": "CAN", "CF": "CAF", "CG": "COG",
    "CH": "CHE", "CI": "CIV", "CK": "COK", "CL": "CHL", "CM": "CMR", "CN": "CHN", "CO": "COL",
    "CR": "CRI", "CU": "CUB", "CV": "CPV", "CX": "CXR", "CY": "CYP", "CZ": "CZE", "DE": "DEU",
    "DJ": "DJI", "DK": "DNK", "DM": "DMA", "DO": "DOM", "DZ": "DZA", "EC": "ECU", "EE": "EST",
    "EG": "EGY", "EH": "ESH", "ER": "ERI", "ES": "ESP", "ET": "ETH", "FI": "FIN", "FJ": "FJI",
    "FK": "FLK", "FM": "FSM", "FO": "FRO", "FR": "FRA", "GA": "GAB", "GB": "GBR", "GD": "GRD",
    "GE": "GEO", "GF": "GUF", "GH": "GHA", "GI": "GIB", "GL": "GRL", "GM": "GMB", "GN": "GIN",
    "GP": "GLP", "GQ": "GNQ", "GR": "GRC", "GT": "GTM", "GU": "GUM", "GW": "GNB", "GY": "GUY",
    "HK": "HKG", "HN": "HND", "HR": "HRV", "HT": "HTI", "HU": "HUN", "ID": "IDN", "IE": "IRL",
    "IL": "ISR", "IN": "IND", "IQ": "IRQ", "IR": "IRN", "IS": "ISL", "IT": "ITA", "JM": "JAM",
    "JO": "JOR", "JP": "JPN", "KE": "KEN", "KG": "KGZ", "KH": "KHM", "KI": "KIR", "KM": "COM",
    "KN": "KNA", "KP": "PRK", "KR": "KOR", "KW": "KWT", "KY": "CYM", "KZ": "KAZ", "LA": "LAO",
    "LB": "LBN", "LC": "LCA", "LI": "LIE", "LK": "LKA", "LR": "LBR", "LS": "LSO", "LT": "LTU",
    "LU": "LUX", "LV": "LVA", "LY": "LBY", "MA": "MAR", "MC": "MCO", "MD": "MDA", "MG": "MDG",
    "MH": "MHL", "MK": "MKD", "ML": "MLI", "MM": "MMR", "MN": "MNG", "MO": "MAC", "MP": "MNP",
    "MQ": "MTQ", "MR": "MRT", "MS": "MSR", "MT": "MLT", "MU": "MUS", "MV": "MDV", "MW": "MWI",
    "MX": "MEX", "MY": "MYS", "MZ": "MOZ", "NA": "NAM", "NC": "NCL", "NE": "NER", "NF": "NFK",
    "NG": "NGA", "NI": "NIC", "NL": "NLD", "NO": "NOR", "NP": "NPL", "NR": "NRU", "NU": "NIU",
    "NZ": "NZL", "OM": "OMN", "PA": "PAN", "PE": "PER", "PF": "PYF", "PG": "PNG", "PH": "PHL",
    "PK": "PAK", "PL": "POL", "PM": "SPM", "PN": "PCN", "PR": "PRI", "PS": "PSE", "PT": "PRT",
    "PW": "PLW", "PY": "PRY", "QA": "QAT", "RE": "REU", "RO": "ROU", "RS": "SRB", "RU": "RUS",
    "RW": "RWA", "SA": "SAU", "SB": "SLB", "SC": "SYC", "SD": "SDN", "SE": "SWE", "SG": "SGP",
    "SH": "SHN", "SI": "SVN", "SK": "SVK", "SL": "SLE", "SM": "SMR", "SN": "SEN", "SO": "SOM",
    "SR": "SUR", "ST": "STP", "SV": "SLV", "SY": "SYR", "SZ": "SWZ", "TC": "TCA", "TD": "TCD",
    "TG": "TGO", "TH": "THA", "TJ": "TJK", "TK": "TKL", "TL": "TLS", "TM": "TKM", "TN": "TUN",
    "TO": "TON", "TR": "TUR", "TT": "TTO", "TV": "TUV", "TW": "TWN", "TZ": "TZA", "UA": "UKR",
    "UG": "UGA", "US": "USA", "UY": "URY", "UZ": "UZB", "VA": "VAT", "VC": "VCT", "VE": "VEN",
    "VG": "VGB", "VI": "VIR", "VN": "VNM", "VU": "VUT", "WF": "WLF", "WS": "WSM", "YE": "YEM",
    "YT": "MYT", "ZA": "ZAF", "ZM": "ZMB", "ZW": "ZWE",
}

#: UN/ECE Rec. 20 code → Facturae ``UnitOfMeasure``. The pairing is the
#: schema's own: each enumeration value is documented as e.g. «Kilogramos-KGM».
#: A unit not in this table is simply not written (the element is optional);
#: "Unidades" (01) carries no code in the schema and stands for C62.
UNIT_CODES: dict[str, str] = {
    "C62": "01", "HUR": "02", "KGM": "03", "LTR": "04", "BX": "06", "DS": "07",
    "BA": "08", "JY": "09", "BG": "10", "CO": "11", "BO": "12", "CI": "13",
    "CLT": "15", "CMT": "16", "BI": "17", "CS": "19", "DJ": "20", "GRM": "21",
    "KMT": "22", "CA": "23", "BH": "24", "MTR": "25", "MMT": "26", "PK": "28",
    "RO": "30", "EN": "31", "TB": "32", "MTQ": "33", "SEC": "34", "WTT": "35",
    "KWH": "36",
}

#: ``ModalitaPagamento`` → Facturae ``PaymentMeans`` (01–19). Exact where the
#: two lists name the same thing (cash, cheque, banker's draft, credit
#: transfer, card, direct debit); the nearest Spanish means otherwise. PagoPA
#: and the «quietanza erario» have no Spanish counterpart and are not written
#: (no installment rather than a wrong one). The reverse direction returns the
#: first code listed for each value — see ``docs/PARSING.md``.
PAYMENT_MEANS: dict[PaymentMeans, str] = {
    PaymentMeans.CASH: "01",                      # Al contado
    PaymentMeans.SEPA_DD: "02",                   # Recibo domiciliado
    PaymentMeans.RIBA: "03",                      # Recibo
    PaymentMeans.BANK_TRANSFER: "04",             # Transferencia
    PaymentMeans.PROMISSORY_NOTE: "09",           # Pagaré a la orden
    PaymentMeans.CHEQUE: "11",                    # Cheque
    PaymentMeans.WITHHELD_ON_SUMS: "14",          # Compensación
    PaymentMeans.POSTAL_BULLETIN: "15",           # Giro postal
    PaymentMeans.BANKERS_DRAFT: "17",             # Cheque bancario
    PaymentMeans.CARD: "19",                      # Pago mediante tarjeta
    PaymentMeans.CASH_AT_TREASURY: "01",
    PaymentMeans.BANK_BULLETIN: "03",
    PaymentMeans.RID: "02",
    PaymentMeans.RID_UTILITIES: "02",
    PaymentMeans.RID_FAST: "02",
    PaymentMeans.MAV: "03",
    PaymentMeans.SPECIAL_ACCOUNT_TRANSFER: "04",
    PaymentMeans.BANK_DOMICILIATION: "02",
    PaymentMeans.POSTAL_DOMICILIATION: "02",
    PaymentMeans.SEPA_DD_CORE: "02",
    PaymentMeans.SEPA_DD_B2B: "02",
}

#: Attachment MIME types → ``AttachmentFormat`` (the schema's closed list).
_ATTACHMENT_FORMATS = {
    "application/xml": "xml", "text/xml": "xml", "application/msword": "doc",
    "image/gif": "gif", "application/rtf": "rtf", "text/rtf": "rtf",
    "application/pdf": "pdf", "application/vnd.ms-excel": "xls",
    "image/jpeg": "jpg", "image/bmp": "bmp", "image/tiff": "tiff",
    "text/html": "html",
}

#: Natures that mean «not subject» (SpecialTaxableEventCode 02); every other
#: zero-rate nature except reverse charge and VAT paid elsewhere is «subject
#: and exempt» (01).
_NOT_SUBJECT = frozenset({"N1", "N2.1", "N2.2"})

#: What a zero-rated line says when the caller gave no reason of its own. The
#: ``VatNature`` default reasons cite Italian law (DPR 633/72), which is wrong
#: on a Spanish document; these only restate the code in Spanish. The reverse
#: charge phrase is the mention art. 6.1.m) RD 1619/2012 asks for.
EVENT_REASONS = {"01": "Operación sujeta y exenta", "02": "Operación no sujeta"}
REVERSE_CHARGE_REASON = "Inversión del sujeto pasivo"

#: ``LanguageCodeType`` of the 3.2.2 schema.
_LANGUAGES = frozenset({
    "ar", "be", "bg", "ca", "cs", "da", "de", "el", "en", "es", "et", "eu", "fi",
    "fr", "ga", "gl", "hr", "hu", "is", "it", "lv", "lt", "mk", "mt", "nl", "no",
    "pl", "pt", "ro", "ru", "sk", "sl", "sq", "sr", "sv", "tr", "uk",
})

#: ``TaxTypeCode`` of the taxes this module writes as the output tax: IVA,
#: IPSI (Ceuta and Melilla), IGIC (Canary Islands).
_OUTPUT_TAXES = frozenset({"01", "02", "03"})


@dataclass(frozen=True)
class AdministrativeCentre:
    """One DIR3 unit of the buyer (``AdministrativeCentre``).

    ``address`` is the unit's own address when you have it from the DIR3
    directory; without it the buyer's address is written, which is what the
    schema needs (an address is mandatory) and what FACe does not check — it
    validates the codes and their relationship (errors 409–413).
    """

    code: str
    role: str
    name: str | None = None
    address: Address | None = None
    description: str | None = None


@dataclass(frozen=True)
class FacturaeCorrection:
    """What a *factura rectificativa* must say about itself (``Corrective``).

    ``reason`` is a :data:`CORRECTION_REASONS` code, ``method`` a
    :data:`CORRECTION_METHODS` code. ``period_start``/``period_end`` are the
    «período natural» in which the corrected invoice produced its tax effects:
    a month or a quarter depending on how the seller files, which is why it is
    asked for and never guessed. The corrected invoice itself comes from the
    invoice's ``DocumentReference(kind="invoice")``.
    """

    reason: str
    period_start: date
    period_end: date
    method: str = "02"
    additional_reason: str | None = None

    @property
    def reason_description(self) -> str:
        return CORRECTION_REASONS[self.reason]

    @property
    def method_description(self) -> str:
        return CORRECTION_METHODS[self.method]


@dataclass
class FacturaeDetails:
    """The Spanish facts of one invoice that the neutral model does not carry.

    * ``series`` — ``InvoiceSeriesCode``. Spanish numbering is series + number;
      the number stays in :attr:`Invoice.number`.
    * ``centres`` — the DIR3 units of a public buyer. FACe wants three
      (:meth:`for_face` builds them).
    * ``correction`` — required on a credit or debit note.
    * ``equivalence_surcharge`` — the buyer is a retailer under the recargo de
      equivalencia: every taxed line gets the surcharge of its VAT rate
      (:data:`EQUIVALENCE_SURCHARGE_RATES`, or ``surcharge_rates`` to override,
      e.g. ``{Decimal("21"): Decimal("1.75")}`` for tobacco).
    * ``tax_type`` — the output tax: ``"01"`` IVA, ``"02"`` IPSI, ``"03"`` IGIC.
    * ``withholding_base`` — the base of the IRPF withheld (the invoice's
      ``withholdings``); the taxable total when omitted.
    * ``withholding_tax_type`` — ``"04"`` IRPF unless told otherwise.
    * ``file_reference`` — ``FileReference``, the procurement file number
      (expediente) a public buyer quotes.
    * ``seller_person_type`` / ``buyer_person_type`` — ``"F"`` natural person,
      ``"J"`` legal person. By default a party with first and last name and no
      company name is ``F``, anything else ``J``: a sole trader invoicing under
      a trade name has to say ``"F"`` here (FACe refuses the mismatch, 421).
    """

    series: str | None = None
    centres: list[AdministrativeCentre] = field(default_factory=list)
    correction: FacturaeCorrection | None = None
    equivalence_surcharge: bool = False
    surcharge_rates: dict[Decimal, Decimal] = field(default_factory=dict)
    tax_type: str = "01"
    withholding_base: Decimal | None = None
    withholding_tax_type: str = "04"
    file_reference: str | None = None
    language: str = "es"
    legal_literals: list[str] = field(default_factory=list)
    seller_person_type: str | None = None
    buyer_person_type: str | None = None
    operation_date: date | None = None

    def __post_init__(self) -> None:
        self.surcharge_rates = {D(k): D(v) for k, v in self.surcharge_rates.items()}
        if self.withholding_base is not None:
            self.withholding_base = D(self.withholding_base)

    @classmethod
    def for_face(cls, *, accounting_office: str, managing_body: str, processing_unit: str,
                 proposing_body: str | None = None, **kwargs) -> FacturaeDetails:
        """Details for an invoice to a public body through FACe: the three
        mandatory DIR3 units (and the optional proposing body)."""
        centres = [
            AdministrativeCentre(code=accounting_office, role=ROLE_ACCOUNTING_OFFICE),
            AdministrativeCentre(code=managing_body, role=ROLE_MANAGING_BODY),
            AdministrativeCentre(code=processing_unit, role=ROLE_PROCESSING_UNIT),
        ]
        if proposing_body:
            centres.append(AdministrativeCentre(code=proposing_body, role=ROLE_PROPOSING_BODY))
        return cls(centres=centres, **kwargs)

    def surcharge_for(self, rate: Decimal) -> Decimal | None:
        """The equivalence surcharge of a VAT rate, ``None`` when none applies.

        :raises ValidationError: the regime is on and the rate has no statutory
            surcharge this module knows (pass it in ``surcharge_rates``).
        """
        if not self.equivalence_surcharge or rate <= 0:
            return None
        # Decimal hashes by value: 21, 21.0 and 21.00 are the same key.
        found = self.surcharge_rates.get(D(rate)) or EQUIVALENCE_SURCHARGE_RATES.get(D(rate))
        if found is None:
            raise ValidationError(
                f"Recargo de equivalencia: nessuna aliquota di legge per l'IVA al {rate}% "
                "(art. 161 Ley 37/1992 la fissa per 21, 10 e 4): indicarla in "
                "FacturaeDetails.surcharge_rates")
        return found


@dataclass(frozen=True)
class FacturaeTotals:
    """The Facturae arithmetic of one invoice, as written in ``InvoiceTotals``.

    Differs from :meth:`Invoice.total_document` in two ways, both deliberate:
    the equivalence surcharge is a tax the model does not know, and Facturae's
    ``InvoiceTotal`` is already net of the withholding.
    """

    gross: Decimal                 # TotalGrossAmount
    general_discounts: Decimal     # TotalGeneralDiscounts
    general_surcharges: Decimal    # TotalGeneralSurcharges
    before_taxes: Decimal          # TotalGrossAmountBeforeTaxes
    tax_outputs: Decimal           # TotalTaxOutputs (VAT + surcharge)
    surcharge: Decimal             # the equivalence surcharge inside tax_outputs
    taxes_withheld: Decimal        # TotalTaxesWithheld
    invoice_total: Decimal         # InvoiceTotal
    outstanding: Decimal           # TotalOutstandingAmount
    executable: Decimal            # TotalExecutableAmount


@dataclass(frozen=True)
class _TaxRow:
    rate: Decimal
    base: Decimal
    amount: Decimal
    surcharge_rate: Decimal | None
    surcharge_amount: Decimal | None


def _sign(invoice: Invoice, details: FacturaeDetails) -> Decimal:
    """−1 for a credit note written as differences, +1 otherwise."""
    correction = details.correction
    if (invoice.document_type.is_credit_note and correction is not None
            and correction.method in _DIFFERENCE_METHODS):
        return Decimal("-1")
    return Decimal("1")


def _tax_rows(invoice: Invoice, details: FacturaeDetails) -> list[_TaxRow]:
    rows: list[_TaxRow] = []
    for vs in invoice.vat_summary():
        sr = details.surcharge_for(vs.vat_rate)
        rows.append(_TaxRow(
            rate=vs.vat_rate, base=vs.taxable, amount=vs.tax, surcharge_rate=sr,
            surcharge_amount=q2(vs.taxable * sr / Decimal("100")) if sr is not None else None,
        ))
    return rows


def facturae_totals(invoice: Invoice, details: FacturaeDetails | None = None) -> FacturaeTotals:
    """The totals the Facturae file of ``invoice`` will declare (unsigned: a
    credit note's differences come back negative, as they are written)."""
    details = details or FacturaeDetails()
    sign = _sign(invoice, details)
    rows = _tax_rows(invoice, details)
    surcharge = q2(sum((r.surcharge_amount or Decimal("0") for r in rows), Decimal("0")))
    tax_outputs = q2(sum((r.amount for r in rows), Decimal("0")) + surcharge)
    discounts, charges = invoice.allowance_total(), invoice.charge_total()
    gross = invoice.lines_total()
    before = q2(gross - discounts + charges)
    withheld = invoice.withholding_total()
    total = q2(before + tax_outputs - withheld)
    return FacturaeTotals(
        gross=sign * gross, general_discounts=sign * discounts,
        general_surcharges=sign * charges, before_taxes=sign * before,
        tax_outputs=sign * tax_outputs, surcharge=sign * surcharge,
        taxes_withheld=sign * withheld, invoice_total=sign * total,
        outstanding=sign * total, executable=sign * total,
    )


# ── small writers ──────────────────────────────────────────────────────────


def _el(parent: ET.Element, tag: str, text: str | None = None) -> ET.Element:
    el = ET.SubElement(parent, tag)
    if text is not None:
        el.text = xml_text(text)
    return el


def _txt(value: str | None, max_len: int, where: str, *, min_len: int = 1) -> str:
    """A text field within the schema's length, or a :class:`ValidationError`
    naming it — truncating would put different data in the file."""
    text = (value or "").strip()
    if len(text) < min_len:
        raise ValidationError(f"Facturae: {where} mancante")
    if len(text) > max_len:
        raise ValidationError(
            f"Facturae: {where} '{text[:40]}…' supera i {max_len} caratteri dello schema")
    return text


def _amount(parent: ET.Element, tag: str, value: Decimal) -> None:
    """An ``AmountType`` (``TotalAmount`` inside), two decimals."""
    _el(_el(parent, tag), "TotalAmount", fmt2(value))


def _dec8(value: Decimal) -> str:
    """``DoubleUpToEightDecimalType``: the value with the precision it carries,
    two decimals minimum, eight maximum."""
    quantized = D(value).quantize(Decimal("0.00000001")).normalize()
    exponent = quantized.as_tuple().exponent
    decimals = -int(exponent) if isinstance(exponent, int) else 2
    return f"{quantized:.{max(2, min(decimals, 8))}f}"


def _quantity(value: Decimal) -> str:
    """``Quantity`` is an ``xs:double``: the plain decimal, no exponent."""
    text = format(D(value).normalize(), "f")
    return text if text not in ("-0", "") else "0"


def _alpha3(country: str, where: str) -> str:
    code = COUNTRY_ALPHA3.get((country or "").upper())
    if code is None:
        raise ValidationError(f"Facturae: {where}: paese '{country}' non previsto da CountryType")
    return code


def _person_type(party: Party, override: str | None, where: str) -> str:
    if override is not None:
        if override not in ("F", "J"):
            raise ValidationError(f"Facturae: {where}: PersonTypeCode '{override}' (F o J)")
        return override
    return "F" if (not party.name and party.first_name and party.last_name) else "J"


def _residence(party: Party) -> str:
    country = (party.country_code or "").upper()
    if country == "ES":
        return "R"
    return "U" if country in EU_COUNTRIES else "E"


def _tax_id(party: Party, other: Party, where: str) -> str:
    """``TaxIdentificationNumber``: the bare NIF, prefixed with the country
    only in an intra-community operation (both parties in the EU, in different
    member states), as the Facturae documentation requires."""
    if party.vat_number:
        intra = (party.country_code in EU_COUNTRIES and other.country_code in EU_COUNTRIES
                 and party.country_code != other.country_code)
        value = party.tax_company_id() if intra else party.normalized_vat()
    else:
        value = (party.tax_code or "").strip().upper()
    return _txt(value, 30, f"{where}: identificativo fiscale", min_len=3)


def _address(parent: ET.Element, a: Address, where: str) -> None:
    if (a.country or "").upper() == "ES":
        block = _el(parent, "AddressInSpain")
        _el(block, "Address", _txt(a.street, 80, f"{where}: indirizzo"))
        postcode = (a.postcode or "").strip()
        if not (len(postcode) == 5 and postcode.isdigit()):
            raise ValidationError(f"Facturae: {where}: codice postale '{postcode}' (5 cifre)")
        _el(block, "PostCode", postcode)
        _el(block, "Town", _txt(a.city, 50, f"{where}: località"))
        _el(block, "Province", _txt(a.province, 20, f"{where}: provincia (obbligatoria in Spagna)"))
        _el(block, "CountryCode", "ESP")
        return
    block = _el(parent, "OverseasAddress")
    _el(block, "Address", _txt(a.street, 80, f"{where}: indirizzo"))
    town = " ".join(p for p in ((a.postcode or "").strip(), (a.city or "").strip()) if p)
    _el(block, "PostCodeAndTown", _txt(town, 50, f"{where}: CAP e località"))
    # Province is mandatory even abroad; a country without provinces gets
    # the town, and the parser reads «province == town» back as no province.
    _el(block, "Province", _txt(a.province or a.city, 20, f"{where}: provincia"))
    _el(block, "CountryCode", _alpha3(a.country, where))


def _contact(parent: ET.Element, party: Party, where: str) -> None:
    mail = party.email or party.pec
    if not (mail or party.phone or party.contact_name):
        return
    block = _el(parent, "ContactDetails")
    if party.phone:
        _el(block, "Telephone", _txt(party.phone, 15, f"{where}: telefono"))
    if mail:
        _el(block, "ElectronicMail", _txt(mail, 60, f"{where}: email"))
    if party.contact_name:
        _el(block, "ContactPersons", _txt(party.contact_name, 40, f"{where}: referente"))


def _party(parent: ET.Element, tag: str, party: Party, other: Party, *, person_type: str | None,
           centres: list[AdministrativeCentre], where: str) -> None:
    node = _el(parent, tag)
    tid = _el(node, "TaxIdentification")
    kind = _person_type(party, person_type, where)
    _el(tid, "PersonTypeCode", kind)
    _el(tid, "ResidenceTypeCode", _residence(party))
    _el(tid, "TaxIdentificationNumber", _tax_id(party, other, where))
    address = party.postal_address
    if centres:
        block = _el(node, "AdministrativeCentres")
        for centre in centres:
            c = _el(block, "AdministrativeCentre")
            _el(c, "CentreCode", _txt(centre.code, 10, f"{where}: codice DIR3"))
            _el(c, "RoleTypeCode", centre.role)
            if centre.name:
                _el(c, "Name", _txt(centre.name, 40, f"{where}: nome dell'unità DIR3"))
            _address(c, centre.address or address, f"{where}: unità {centre.code}")
            if centre.description:
                _el(c, "CentreDescription", _txt(centre.description, 2500,
                                                 f"{where}: descrizione dell'unità"))
    if kind == "F":
        if not (party.first_name and party.last_name):
            raise ValidationError(
                f"Facturae: {where}: una persona fisica vuole nome e cognome "
                "(Party.first_name, Party.last_name)")
        ind = _el(node, "Individual")
        _el(ind, "Name", _txt(party.first_name, 40, f"{where}: nome"))
        _el(ind, "FirstSurname", _txt(party.last_name, 40, f"{where}: cognome"))
        _address(ind, address, where)
        _contact(ind, party, where)
        return
    legal = _el(node, "LegalEntity")
    _el(legal, "CorporateName", _txt(party.display_name(), 80, f"{where}: ragione sociale"))
    if party.registration_number:
        reg = _el(legal, "RegistrationData")
        _el(reg, "AdditionalRegistrationData",
            _txt(party.registration_number, 20, f"{where}: dati di iscrizione"))
    _address(legal, address, where)
    _contact(legal, party, where)


def _refuse_italian_blocks(invoice: Invoice) -> None:
    """What Facturae has no element for, refused instead of dropped.

    Dropping the stamp duty or a pension-fund contribution would change the
    total the buyer is asked to pay; dropping the rounding would make the
    declared total disagree with the lines. Each one is an Italian concept
    whose presence on a Spanish document is itself the error.
    """
    for label, present in (("imposta di bollo", invoice.stamp_duty),
                           ("cassa previdenziale", invoice.funds),
                           ("arrotondamento", invoice.rounding),
                           ("scissione dei pagamenti", invoice.split_payment)):
        if present:
            raise RenderError(
                f"Facturae: '{label}' è un istituto italiano senza elemento nel formato "
                "spagnolo: toglierlo dal documento prima di emetterlo in Facturae")


def _validate(invoice: Invoice, details: FacturaeDetails) -> None:
    if invoice.currency != "EUR":
        raise ValidationError(
            "Facturae: questa versione scrive solo fatture in EUR (una valuta diversa "
            "richiede il controvalore in euro di ogni importo, art. 10.1 RD 1496/2003)")
    if details.language not in _LANGUAGES:
        raise ValidationError(f"Facturae: lingua '{details.language}' non prevista dallo schema")
    if details.tax_type not in _OUTPUT_TAXES:
        raise ValidationError(
            f"Facturae: imposta '{details.tax_type}' (01 IVA, 02 IPSI, 03 IGIC)")
    _txt(invoice.number, 20, "numero della fattura")
    if details.series is not None:
        _txt(details.series, 20, "serie della fattura")
    roles = {c.role for c in details.centres}
    for centre in details.centres:
        if centre.role not in _ROLES:
            raise ValidationError(f"Facturae: RoleTypeCode '{centre.role}' (01–09)")
    if details.centres and not set(_FACE_ROLES) <= roles:
        missing = ", ".join(r for r in _FACE_ROLES if r not in roles)
        raise ValidationError(
            "Facturae: unità DIR3 incomplete, FACe vuole oficina contable (01), órgano "
            f"gestor (02) e unidad tramitadora (03); mancano: {missing}")
    corrects = invoice.document_type.corrects_an_earlier_document
    correction = details.correction
    if corrects and correction is None:
        raise ValidationError(
            "Facturae: una fattura rettificativa vuole FacturaeDetails.correction "
            "(motivo, metodo e periodo d'imposta della fattura rettificata)")
    if correction is not None:
        if not corrects:
            raise ValidationError(
                "Facturae: dati di rettifica su un documento che non è una nota di "
                "credito o di debito")
        if correction.reason not in CORRECTION_REASONS:
            raise ValidationError(f"Facturae: ReasonCode '{correction.reason}' non previsto")
        if correction.method not in CORRECTION_METHODS:
            raise ValidationError(
                f"Facturae: CorrectionMethod '{correction.method}' non previsto")
        if correction.period_end < correction.period_start:
            raise ValidationError("Facturae: periodo d'imposta con fine anteriore all'inizio")
        corrected = next((r for r in invoice.references if r.kind == "invoice"), None)
        if correction.method in ("01", "02") and (corrected is None or corrected.date is None):
            raise ValidationError(
                "Facturae: con CorrectionMethod 01 o 02 servono numero e data della fattura "
                "rettificata (DocumentReference(kind='invoice', doc_id=…, date=…))")
    for p in invoice.payments:
        means = PAYMENT_MEANS.get(p.means)
        if means == "04" and not (p.account and p.account.iban):
            raise ValidationError(
                "Facturae: un bonifico (PaymentMeans 04) vuole l'IBAN del conto da "
                "accreditare (FACe scarta con codice 426)")
    if len(invoice.payments) > 1 and any(p.amount is None for p in invoice.payments):
        raise ValidationError(
            "Facturae: con più scadenze ogni Payment deve dire il proprio importo")
    if invoice.withholdings:
        base = details.withholding_base if details.withholding_base is not None \
            else invoice.taxable_total()
        for w in invoice.withholdings:
            expected = q2(base * w.rate / Decimal("100"))
            if q2(w.amount) != expected:
                raise ValidationError(
                    f"Facturae: ritenuta di {w.amount} al {w.rate}% su una base di {base} "
                    f"dovrebbe essere {expected}: indicare la base giusta in "
                    "FacturaeDetails.withholding_base")
    for att in invoice.attachments:
        if (att.mime or "").lower() not in _ATTACHMENT_FORMATS:
            raise ValidationError(
                f"Facturae: allegato '{att.filename}' di tipo {att.mime}: lo schema ammette "
                "xml, doc, gif, rtf, pdf, xls, jpg, bmp, tiff, html")


# ── the document ───────────────────────────────────────────────────────────


def _nature_event(line: LineItem) -> tuple[str, str] | None:
    """``SpecialTaxableEvent`` of a zero-rated line: 01 subject and exempt, 02
    not subject. Reverse charge and VAT paid in another member state have no
    code of their own and are written as a plain zero rate (their reason goes
    in the line's additional information).

    Without a reason from the caller the text states that the operation is
    exempt (or not subject), which art. 6.1.j) RD 1619/2012 accepts in place of
    the article: «o indicación de que la operación está exenta».
    """
    nature: VatNature | None = line.nature
    if nature is None or line.vat_rate != 0:
        return None
    code = nature.value
    if code.startswith("N6") or code == "N7":
        return None
    event = "02" if code in _NOT_SUBJECT else "01"
    return event, (line.exemption_reason or EVENT_REASONS[event])


def _line_note(line: LineItem) -> str | None:
    """``AdditionalLineItemInformation`` of a zero-rated line with no event code:
    the reverse-charge mention, or the caller's reason."""
    if line.vat_rate != 0 or _nature_event(line) is not None:
        return None
    if line.exemption_reason:
        return line.exemption_reason
    if line.nature is not None and line.nature.value.startswith("N6"):
        return REVERSE_CHARGE_REASON
    return None


def _line(items: ET.Element, ln: LineItem, number: int, invoice: Invoice,
          details: FacturaeDetails, sign: Decimal) -> None:
    node = _el(items, "InvoiceLine")
    for ref in invoice.references:
        if ref.kind != "ddt":
            continue
        if ref.line_numbers and number not in ref.line_numbers:
            continue
        notes = node.find("DeliveryNotesReferences")
        if notes is None:
            notes = _el(node, "DeliveryNotesReferences")
        dn = _el(notes, "DeliveryNote")
        _el(dn, "DeliveryNoteNumber", _txt(ref.doc_id, 30, "numero dell'albarán"))
        if ref.date:
            _el(dn, "DeliveryNoteDate", ref.date.isoformat())
    _el(node, "ItemDescription", _txt(ln.description, 2500, f"riga {number}: descrizione"))
    _el(node, "Quantity", _quantity(sign * ln.quantity))
    unit = UNIT_CODES.get((ln.unit_of_measure or "").upper())
    if unit:
        _el(node, "UnitOfMeasure", unit)
    _el(node, "UnitPriceWithoutTax", fmt_price(ln.unit_price))
    _el(node, "TotalCost", _dec8(sign * ln.unit_price * ln.quantity))
    discounts = [d for d in ln.discounts if not d.is_charge]
    charges = [d for d in ln.discounts if d.is_charge]
    if discounts:
        block = _el(node, "DiscountsAndRebates")
        for d in discounts:
            item = _el(block, "Discount")
            _el(item, "DiscountReason", _txt(d.reason or "Descuento", 2500, "motivo dello sconto"))
            _el(item, "DiscountAmount", _dec8(sign * d.amount))
    if charges:
        block = _el(node, "Charges")
        for d in charges:
            item = _el(block, "Charge")
            _el(item, "ChargeReason", _txt(d.reason or "Cargo", 2500, "motivo del cargo"))
            _el(item, "ChargeAmount", _dec8(sign * d.amount))
    _el(node, "GrossAmount", fmt2(sign * ln.total))
    taxes = _el(node, "TaxesOutputs")
    tax = _el(taxes, "Tax")
    _el(tax, "TaxTypeCode", details.tax_type)
    _el(tax, "TaxRate", fmt2(ln.vat_rate))
    _amount(tax, "TaxableBase", sign * ln.total)
    _amount(tax, "TaxAmount", sign * q2(ln.total * ln.vat_rate / Decimal("100")))
    sr = details.surcharge_for(ln.vat_rate)
    if sr is not None:
        _el(tax, "EquivalenceSurcharge", fmt2(sr))
        _amount(tax, "EquivalenceSurchargeAmount", sign * q2(ln.total * sr / Decimal("100")))
    if ln.period_start and ln.period_end:
        period = _el(node, "LineItemPeriod")
        _el(period, "StartDate", ln.period_start.isoformat())
        _el(period, "EndDate", ln.period_end.isoformat())
    elif ln.period_start or ln.period_end:
        day = ln.period_start or ln.period_end
        assert day is not None
        _el(node, "TransactionDate", day.isoformat())
    event = _nature_event(ln)
    note = _line_note(ln)
    if note is not None:
        _el(node, "AdditionalLineItemInformation",
            _txt(f"{details.tax_type} {note}", 2500, f"riga {number}: motivo"))
    if event is not None:
        code, reason = event
        special = _el(node, "SpecialTaxableEvent")
        _el(special, "SpecialTaxableEventCode", code)
        # The reason opens with the tax code it refers to, as the
        # documentation asks (the element is per line, not per tax).
        _el(special, "SpecialTaxableEventReason",
            _txt(f"{details.tax_type} {reason}", 2500, f"riga {number}: motivo"))
    if ln.article_code:
        _el(node, "ArticleCode", _txt(ln.article_code, 20, f"riga {number}: codice articolo"))


def _installments(parent: ET.Element, invoice: Invoice, total: Decimal) -> None:
    """``PaymentDetails``. Not written on a credit note by differences: its
    total is negative, and a negative installment asks nobody to pay anything —
    the refund is a separate movement of money (see docs/PARSING.md)."""
    payments = [p for p in invoice.payments if PAYMENT_MEANS.get(p.means)]
    if not payments or total < 0:
        return
    block = _el(parent, "PaymentDetails")
    for p in payments:
        inst = _el(block, "Installment")
        # A payment without a due date is due on the document date: Facturae
        # has no installment without one (see docs/PARSING.md).
        _el(inst, "InstallmentDueDate", (p.due_date or invoice.date).isoformat())
        amount = p.amount if p.amount is not None else total
        _el(inst, "InstallmentAmount", fmt2(amount))
        _el(inst, "PaymentMeans", PAYMENT_MEANS[p.means])
        if p.account and p.account.iban:
            acc = _el(inst, "AccountToBeCredited")
            _el(acc, "IBAN", _txt(p.account.iban.replace(" ", ""), 34, "IBAN", min_len=5))
            if p.account.bic:
                bic = p.account.bic.replace(" ", "").upper()
                if len(bic) == 8:
                    bic += "XXX"   # the schema's BICType is exactly 11 characters
                if len(bic) != 11:
                    raise ValidationError(f"Facturae: BIC '{p.account.bic}' (8 o 11 caratteri)")
                _el(acc, "BIC", bic)


def build_facturae_xml(invoice: Invoice, details: FacturaeDetails | None = None) -> bytes:
    """The Facturae 3.2.2 file of one invoice (``Modality`` I: FACe accepts one
    invoice per file). Unsigned — see :func:`einvoice.xades.sign_facturae`.

    :raises ValidationError: the invoice is incomplete for Facturae.
    :raises RenderError: the invoice carries an Italian-only block.
    """
    require_invoice(invoice, "Facturae")
    details = details or FacturaeDetails()
    invoice.validate()
    _refuse_italian_blocks(invoice)
    _validate(invoice, details)

    sign = _sign(invoice, details)
    totals = facturae_totals(invoice, details)
    rows = _tax_rows(invoice, details)
    seller, buyer = invoice.seller, invoice.buyer

    root = ET.Element(f"{{{FACTURAE_NS}}}Facturae")
    header = _el(root, "FileHeader")
    _el(header, "SchemaVersion", FACTURAE_VERSION)
    _el(header, "Modality", "I")
    _el(header, "InvoiceIssuerType", "RE" if invoice.issued_by_buyer else "EM")
    batch = _el(header, "Batch")
    issuer = buyer if invoice.issued_by_buyer else seller
    batch_id = "".join(p for p in (_tax_id(issuer, seller if issuer is buyer else buyer, "emittente"),
                                   invoice.number, details.series or "") if p)
    _el(batch, "BatchIdentifier", _txt(batch_id, 70, "identificativo del lotto"))
    _el(batch, "InvoicesCount", "1")
    _amount(batch, "TotalInvoicesAmount", totals.invoice_total)
    _amount(batch, "TotalOutstandingAmount", totals.outstanding)
    _amount(batch, "TotalExecutableAmount", totals.executable)
    _el(batch, "InvoiceCurrencyCode", invoice.currency)

    parties = _el(root, "Parties")
    _party(parties, "SellerParty", seller, buyer, person_type=details.seller_person_type,
           centres=[], where="Emisor")
    _party(parties, "BuyerParty", buyer, seller, person_type=details.buyer_person_type,
           centres=details.centres, where="Receptor")

    inv = _el(_el(root, "Invoices"), "Invoice")
    ih = _el(inv, "InvoiceHeader")
    _el(ih, "InvoiceNumber", invoice.number)
    if details.series:
        _el(ih, "InvoiceSeriesCode", details.series)
    _el(ih, "InvoiceDocumentType", "FA" if invoice.document_type.is_simplified else "FC")
    corrects = invoice.document_type.corrects_an_earlier_document
    _el(ih, "InvoiceClass", "OR" if corrects else "OO")
    if details.correction is not None:
        c = details.correction
        corrected = next((r for r in invoice.references if r.kind == "invoice"), None)
        cor = _el(ih, "Corrective")
        if corrected is not None:
            _el(cor, "InvoiceNumber", _txt(corrected.doc_id, 20, "numero della fattura rettificata"))
        _el(cor, "ReasonCode", c.reason)
        _el(cor, "ReasonDescription", c.reason_description)
        period = _el(cor, "TaxPeriod")
        _el(period, "StartDate", c.period_start.isoformat())
        _el(period, "EndDate", c.period_end.isoformat())
        _el(cor, "CorrectionMethod", c.method)
        _el(cor, "CorrectionMethodDescription", c.method_description)
        if c.additional_reason:
            _el(cor, "AdditionalReasonDescription",
                _txt(c.additional_reason, 2500, "motivo della rettifica"))
        if corrected is not None and corrected.date is not None:
            _el(cor, "InvoiceIssueDate", corrected.date.isoformat())

    issue = _el(inv, "InvoiceIssueData")
    _el(issue, "IssueDate", invoice.date.isoformat())
    if details.operation_date and details.operation_date != invoice.date:
        _el(issue, "OperationDate", details.operation_date.isoformat())
    _el(issue, "InvoiceCurrencyCode", invoice.currency)
    _el(issue, "TaxCurrencyCode", "EUR")
    _el(issue, "LanguageName", details.language)
    if invoice.causale:
        _el(issue, "InvoiceDescription", _txt(invoice.causale, 2500, "descrizione"))
    order = next((r for r in invoice.references if r.kind == "order"), None)
    if order is not None:
        _el(issue, "ReceiverTransactionReference", _txt(order.doc_id, 20, "riferimento d'ordine"))
    if details.file_reference:
        _el(issue, "FileReference", _txt(details.file_reference, 20, "numero di expediente"))
    contract = next((r for r in invoice.references if r.kind == "contract"), None)
    if contract is not None:
        _el(issue, "ReceiverContractReference", _txt(contract.doc_id, 20, "riferimento di contratto"))

    outputs = _el(inv, "TaxesOutputs")
    for row in rows:
        tax = _el(outputs, "Tax")
        _el(tax, "TaxTypeCode", details.tax_type)
        _el(tax, "TaxRate", fmt2(row.rate))
        _amount(tax, "TaxableBase", sign * row.base)
        _amount(tax, "TaxAmount", sign * row.amount)
        if row.surcharge_rate is not None and row.surcharge_amount is not None:
            _el(tax, "EquivalenceSurcharge", fmt2(row.surcharge_rate))
            _amount(tax, "EquivalenceSurchargeAmount", sign * row.surcharge_amount)

    if invoice.withholdings:
        withheld = _el(inv, "TaxesWithheld")
        base = details.withholding_base if details.withholding_base is not None \
            else invoice.taxable_total()
        for w in invoice.withholdings:
            tax = _el(withheld, "Tax")
            _el(tax, "TaxTypeCode", details.withholding_tax_type)
            _el(tax, "TaxRate", fmt2(w.rate))
            _amount(tax, "TaxableBase", sign * base)
            _amount(tax, "TaxAmount", sign * w.amount)

    tot = _el(inv, "InvoiceTotals")
    _el(tot, "TotalGrossAmount", fmt2(totals.gross))
    discounts = [ac for ac in invoice.allowances_charges if not ac.is_charge]
    charges = [ac for ac in invoice.allowances_charges if ac.is_charge]
    if discounts:
        block = _el(tot, "GeneralDiscounts")
        for ac in discounts:
            item = _el(block, "Discount")
            _el(item, "DiscountReason", _txt(ac.reason or "Descuento", 2500, "motivo dello sconto"))
            _el(item, "DiscountAmount", _dec8(sign * ac.amount))
    if charges:
        block = _el(tot, "GeneralSurcharges")
        for ac in charges:
            item = _el(block, "Charge")
            _el(item, "ChargeReason", _txt(ac.reason or "Cargo", 2500, "motivo del cargo"))
            _el(item, "ChargeAmount", _dec8(sign * ac.amount))
    if discounts:
        _el(tot, "TotalGeneralDiscounts", fmt2(totals.general_discounts))
    if charges:
        _el(tot, "TotalGeneralSurcharges", fmt2(totals.general_surcharges))
    _el(tot, "TotalGrossAmountBeforeTaxes", fmt2(totals.before_taxes))
    _el(tot, "TotalTaxOutputs", fmt2(totals.tax_outputs))
    _el(tot, "TotalTaxesWithheld", fmt2(totals.taxes_withheld))
    _el(tot, "InvoiceTotal", fmt2(totals.invoice_total))
    _el(tot, "TotalOutstandingAmount", fmt2(totals.outstanding))
    _el(tot, "TotalExecutableAmount", fmt2(totals.executable))

    items = _el(inv, "Items")
    for number, ln in enumerate(invoice.lines, start=1):
        _line(items, ln, number, invoice, details, sign)

    _installments(inv, invoice, totals.invoice_total)

    if details.legal_literals:
        literals = _el(inv, "LegalLiterals")
        for text in details.legal_literals:
            _el(literals, "LegalReference", _txt(text, 250, "dicitura di legge"))

    related = next((r for r in invoice.references if r.kind == "invoice"), None)
    extra_related = related if (related is not None and not corrects) else None
    if extra_related is not None or invoice.attachments or invoice.payment_terms_note:
        add = _el(inv, "AdditionalData")
        if extra_related is not None:
            _el(add, "RelatedInvoice", _txt(extra_related.doc_id, 40, "fattura collegata"))
        if invoice.attachments:
            docs = _el(add, "RelatedDocuments")
            for att in invoice.attachments:
                a = _el(docs, "Attachment")
                _el(a, "AttachmentFormat", _ATTACHMENT_FORMATS[att.mime.lower()])
                _el(a, "AttachmentEncoding", "BASE64")
                if att.description:
                    _el(a, "AttachmentDescription", _txt(att.description, 2500, "descrizione allegato"))
                _el(a, "AttachmentData", base64.b64encode(att.content).decode("ascii"))
        if invoice.payment_terms_note:
            _el(add, "InvoiceAdditionalInformation",
                _txt(invoice.payment_terms_note, 2500, "note di pagamento"))

    ET.indent(root)
    return ET.tostring(root, encoding="UTF-8", xml_declaration=True)


def month_period(day: date) -> tuple[date, date]:
    """The calendar month containing ``day`` — a convenience for
    :class:`FacturaeCorrection` when the seller files monthly. Never applied by
    default: a quarterly filer's period is the quarter."""
    last = calendar.monthrange(day.year, day.month)[1]
    return date(day.year, day.month, 1), date(day.year, day.month, last)


class FacturaeRenderer(InvoiceRenderer):
    """Renderer for :func:`~einvoice.formats.base.get_renderer` (``"facturae"``).

    ``details`` applies to every invoice rendered with this instance; build
    one per invoice when series, DIR3 units or corrections change.
    """

    standard = "facturae"

    def __init__(self, *, details: FacturaeDetails | None = None):
        self.details = details

    def render(self, invoice: Invoice) -> RenderedDocument:
        xml = build_facturae_xml(invoice, self.details)
        details = self.details or FacturaeDetails()
        filename = safe_filename(
            invoice.seller.country_code,
            invoice.seller.normalized_vat() or invoice.seller.tax_code,
            details.series, invoice.number, suffix="-facturae.xml",
        )
        return RenderedDocument("facturae", xml, "application/xml", filename)
