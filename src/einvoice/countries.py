"""Country profiles — rules, tax ids, VAT rates and e-invoicing regimes.

One :class:`CountryProfile` per supported country ties together everything that
varies by jurisdiction:

* the **default rendering standard** for a domestic seller (``fatturapa`` for
  Italy, ``ubl`` — Peppol BIS Billing 3.0 — everywhere else);
* the **tax scheme** the renderer stamps (``VAT`` in the EU/UK/CH, ``STT`` —
  UN/ECE 5153 state sales tax — in the US);
* **tax-id validation**, with a real check digit wherever one exists (see
  :mod:`einvoice.taxid`);
* the **known VAT rates**, so an implausible rate can be flagged before the
  document leaves;
* the **e-invoicing regime** (:class:`EInvoicingRegime`): which network, which
  CIUS, whether B2G/B2B is mandatory, and whether a *national* syntax exists
  that UBL does not satisfy;
* the **country-specific invoice rules** — the Italian ones (RegimeFiscale,
  Natura, CodiceDestinatario, CAP) apply only to Italian sellers, so the same
  neutral :class:`~einvoice.models.Invoice` validates cleanly for a German,
  British, Swiss or American seller.

Coverage: the 27 EU member states, the United Kingdom, Switzerland and the
United States. ``profile_for()`` falls back to a permissive generic profile for
anything else, so the engine never hard-fails on an unlisted country.

    from einvoice import profile_for, renderer_for_country

    profile_for("DE").validate_tax_id("DE136695976")   # True (check digit)
    profile_for("CH").regime.network                   # "peppol"
    renderer_for_country("US")                         # UblRenderer(tax_scheme="STT")
    renderer_for_country("DE", b2g=True)               # XRechnung CIUS

**On the regulatory data.** Mandates and deadlines move — they are policy, not
arithmetic. Everything in :class:`EInvoicingRegime` is dated by
:data:`MANDATES_VERIFIED_AS_OF` and is *operational guidance, not legal advice*:
check the national tax authority before relying on a date. The mechanical parts
of this module (tax ids, rates, CIUS identifiers, rendering rules) do not go
stale the same way.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

from .deadlines import IMMEDIATE_INVOICE_DAYS
from .errors import ValidationError
from .rates import COUNTRY_RATES, ProductCategory, categories_for, rate_for, rates_for
from .taxid import ascii_code, normalize_tax_id, validate_tax_id_full, validation_level

if TYPE_CHECKING:  # pragma: no cover
    from .formats.base import InvoiceRenderer
    from .models import Advisory, Invoice

__all__ = [
    "CountryProfile", "EInvoicingRegime", "FiscalRules", "EU_OSS_THRESHOLD",
    "COUNTRY_PROFILES", "EU_COUNTRIES",
    "profile_for", "renderer_for_country", "validate_tax_id",
    "XRECHNUNG_CUSTOMIZATION", "PEPPOL_CUSTOMIZATION", "NLCIUS_CUSTOMIZATION",
    "CIUS_RO_CUSTOMIZATION", "MANDATES_VERIFIED_AS_OF", "supported_countries",
]

#: When the regulatory fields in this module were last reviewed. Surfaced by
#: the CLI (``einvoice countries``) so nobody mistakes stale policy for fact.
#: The EU states were read on the «2026 eInvoicing Country Factsheets» of the
#: European Commission (updated September–October 2026), and on national law or
#: the tax authority's site where a note names it. The addresses are in
#: ``docs/COUNTRIES.md``.
MANDATES_VERIFIED_AS_OF = date(2026, 12, 26)

# ── CIUS / customization identifiers ────────────────────────────────────────
# The CustomizationID is what tells a receiver which rule set the document
# claims to follow. Sending Peppol BIS to a receiver expecting XRechnung is a
# rejection, not a warning, so these strings are load-bearing.

#: Peppol BIS Billing 3.0 — the EU default.
PEPPOL_CUSTOMIZATION = (
    "urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0"
)
#: XRechnung 3.0 CIUS — German public sector.
XRECHNUNG_CUSTOMIZATION = (
    "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0"
)
#: NLCIUS — Dutch public sector.
NLCIUS_CUSTOMIZATION = (
    "urn:cen.eu:en16931:2017#compliant#urn:fdc:nen.nl:nlcius:v1.0"
)
#: CIUS-RO — Romanian e-Factura.
CIUS_RO_CUSTOMIZATION = (
    "urn:cen.eu:en16931:2017#compliant#urn:efactura.mfinante.ro:CIUS-RO:1.0.1"
)

#: ISO 3166-1 alpha-2 codes of the 27 EU member states.
EU_COUNTRIES = frozenset({
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR",
    "HU", "IE", "IT", "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK",
    "SI", "ES", "SE",
})

# Structural VAT-number patterns (VIES formats), WITHOUT the country prefix.
# Used only where no check-digit algorithm is registered — see einvoice.taxid.
_VAT_PATTERNS: dict[str, str] = {
    "AT": r"U\d{8}", "BE": r"[01]\d{9}", "BG": r"\d{9,10}", "HR": r"\d{11}",
    "CY": r"\d{8}[A-Z]", "CZ": r"\d{8,10}", "DK": r"\d{8}", "EE": r"\d{9}",
    "FI": r"\d{8}", "FR": r"[A-HJ-NP-Z0-9]{2}\d{9}", "DE": r"\d{9}",
    "GR": r"\d{9}", "HU": r"\d{8}", "IE": r"\d{7}[A-W][A-I]?|\d[A-Z+*]\d{5}[A-W]",
    "IT": r"\d{11}", "LV": r"\d{11}", "LT": r"\d{9}(\d{3})?", "LU": r"\d{8}",
    "MT": r"\d{8}", "NL": r"\d{9}B\d{2}", "PL": r"\d{10}", "PT": r"\d{9}",
    "RO": r"\d{2,10}", "SK": r"\d{10}", "SI": r"\d{8}",
    "ES": r"[A-Z0-9]\d{7}[A-Z0-9]", "SE": r"\d{12}",
    "GB": r"\d{9}(\d{3})?|GD\d{3}|HA\d{3}",
    "CH": r"CHE\d{9}",
    "US": r"\d{2}-?\d{7}",
}

_COUNTRY_NAMES = {
    "AT": "Österreich", "BE": "Belgique/België", "BG": "България",
    "HR": "Hrvatska", "CY": "Κύπρος", "CZ": "Česko", "DK": "Danmark",
    "EE": "Eesti", "FI": "Suomi", "FR": "France", "DE": "Deutschland",
    "GR": "Ελλάδα", "HU": "Magyarország", "IE": "Ireland", "IT": "Italia",
    "LV": "Latvija", "LT": "Lietuva", "LU": "Luxembourg", "MT": "Malta",
    "NL": "Nederland", "PL": "Polska", "PT": "Portugal", "RO": "România",
    "SK": "Slovensko", "SI": "Slovenija", "ES": "España", "SE": "Sverige",
    "GB": "United Kingdom", "CH": "Schweiz/Suisse/Svizzera",
    "US": "United States",
}

#: Rates in force per country, derived from the one table that also knows what
#: each rate applies to (:mod:`einvoice.rates`). Kept as a derived view rather
#: than a second hand-maintained list — two tables of tax rates drift, and the
#: one that drifts is always the one nobody is looking at.
_VAT_RATES: dict[str, tuple[str, ...]] = {
    code: tuple(str(entry.rate) for entry in entries)
    for code, entries in COUNTRY_RATES.items()
    if entries
}


@dataclass(frozen=True)
class FiscalRules:
    """The non-rate obligations that shape how an invoice is issued and kept.

    These are the questions that come up once the XML is correct: how long must
    it be kept, by when must it be issued, when may a simplified invoice be used.
    Like :class:`EInvoicingRegime` this is **operational guidance, not legal
    advice**, dated by :data:`MANDATES_VERIFIED_AS_OF` — and like it, a value
    this module cannot state is ``None`` rather than a plausible number.
    """

    #: Years the issuer must retain the invoice (conservazione / Aufbewahrung).
    retention_years: int | None = None
    #: Ceiling below which a simplified invoice may be issued, in the country's
    #: currency. ``None`` where the country has no such regime.
    simplified_invoice_threshold: Decimal | None = None
    #: Days from the taxable event within which the invoice must be issued.
    issue_deadline_days: int | None = None
    #: Whether domestic reverse charge applies in specific sectors.
    domestic_reverse_charge: bool = False
    #: Free-text notes on anything a caller should know before issuing here.
    notes: str = ""


#: EU-wide, not per country: the distance-selling threshold above which a seller
#: must charge the customer's rate (or register for OSS). It is a *combined*
#: turnover across all member states, which is the part people get wrong.
EU_OSS_THRESHOLD = Decimal("10000")

#: The rules per country. Absent entries fall back to a permissive default.
_FISCAL_RULES: dict[str, FiscalRules] = {
    "IT": FiscalRules(
        retention_years=10, simplified_invoice_threshold=Decimal("400"),
        issue_deadline_days=IMMEDIATE_INVOICE_DAYS, domestic_reverse_charge=True,
        notes="Fattura immediata entro 12 giorni; differita entro il 15 del mese "
              "successivo (TD24). Conservazione a norma decennale. Reverse charge "
              "interno per edilizia, rottami, elettronica (Natura N6.x)."),
    "DE": FiscalRules(
        retention_years=8, simplified_invoice_threshold=Decimal("250"),
        issue_deadline_days=180, domestic_reverse_charge=True,
        notes="Kleinbetragsrechnung fino a 250 €. Rechnung entro 6 mesi. "
              "Conservazione 8 anni dal 2025 (§ 14b UStG), prima 10. "
              "§13b UStG per costruzioni e alcuni beni."),
    "FR": FiscalRules(
        retention_years=10, simplified_invoice_threshold=Decimal("150"),
        domestic_reverse_charge=True,
        notes="Autoliquidation nel settore edile. Conservazione 10 anni "
              "(6 anni ai fini fiscali, 10 ai fini commerciali)."),
    "ES": FiscalRules(
        retention_years=4, simplified_invoice_threshold=Decimal("400"),
        domestic_reverse_charge=True,
        notes="Factura simplificada fino a 400 € (3.000 € in alcuni settori). "
              "Prescrizione fiscale quadriennale."),
    "NL": FiscalRules(retention_years=7, simplified_invoice_threshold=Decimal("100"),
                      notes="Bewaarplicht 7 anni (10 per gli immobili)."),
    "BE": FiscalRules(retention_years=10, notes="Conservazione decennale."),
    "AT": FiscalRules(retention_years=7, simplified_invoice_threshold=Decimal("400"),
                      notes="Kleinbetragsrechnung fino a 400 €."),
    "PT": FiscalRules(retention_years=10, issue_deadline_days=5,
                      notes="Fattura entro 5 giorni lavorativi. Servono ATCUD e "
                           "codice QR; SAF-T (PT) mensile."),
    "IE": FiscalRules(retention_years=6, domestic_reverse_charge=True,
                      notes="Reverse charge in edilizia (RCT)."),
    "GB": FiscalRules(retention_years=6, simplified_invoice_threshold=Decimal("250"),
                      domestic_reverse_charge=True,
                      notes="Simplified invoice fino a 250 £. Domestic reverse "
                           "charge per l'edilizia dal 2021. MTD per i registri IVA."),
    "CH": FiscalRules(retention_years=10,
                      notes="Aufbewahrungspflicht decennale (OR 958f). Nessuna "
                           "cessione intracomunitaria: le vendite verso l'UE sono "
                           "esportazioni e gli acquisti importazioni."),
    "SE": FiscalRules(retention_years=7, simplified_invoice_threshold=Decimal("4000"),
                      notes="Soglia in SEK."),
    "DK": FiscalRules(retention_years=5, notes="Bogføringsloven: 5 anni."),
    "FI": FiscalRules(retention_years=6, simplified_invoice_threshold=Decimal("400")),
    "PL": FiscalRules(retention_years=5, domestic_reverse_charge=True,
                      notes="Conservazione 5 anni dalla fine dell'anno fiscale."),
    "CZ": FiscalRules(retention_years=10, simplified_invoice_threshold=Decimal("10000"),
                      notes="Soglia in CZK."),
    "HU": FiscalRules(retention_years=8,
                      notes="Reporting NAV RTIR in tempo reale, separato dalla fattura."),
    "RO": FiscalRules(retention_years=10,
                      notes="e-Factura obbligatoria; trasmissione entro 5 giorni "
                            "lavorativi dall'emissione (OUG 120/2021 art. 10 c. 7, "
                            "modificata dalla OUG 89/2025, dal 2026-01-01)."),
    "GR": FiscalRules(retention_years=5, notes="Reporting myDATA obbligatorio."),
    "SI": FiscalRules(retention_years=10),
    "SK": FiscalRules(retention_years=10),
    "HR": FiscalRules(retention_years=11),
    "BG": FiscalRules(retention_years=10),
    "LT": FiscalRules(retention_years=10),
    "LV": FiscalRules(retention_years=5),
    "EE": FiscalRules(retention_years=7),
    "LU": FiscalRules(retention_years=10),
    "CY": FiscalRules(retention_years=6),
    "MT": FiscalRules(retention_years=6),
    "US": FiscalRules(
        retention_years=None,
        notes="Nessun obbligo federale di conservazione delle fatture: le regole "
              "sono statali e variano. La sales tax si determina per riga in base "
              "al nexus e alla giurisdizione di destinazione."),
}

_DEFAULT_FISCAL_RULES = FiscalRules()


@dataclass(frozen=True)
class EInvoicingRegime:
    """What a jurisdiction requires, and over which network.

    Dated by :data:`MANDATES_VERIFIED_AS_OF`. Operational guidance for choosing
    a format and a channel — **not legal advice**, and mandates move.
    """

    #: ``peppol`` | ``sdi`` | ``ksef`` | ``chorus`` | ``facturae`` | ``efactura``
    #: | ``mydata`` | ``rtir`` | ``none``. The dominant national channel.
    network: str = "peppol"
    #: ``mandatory`` | ``voluntary`` | ``none``. The obligation of the
    #: **supplier**: every EU contracting authority must accept an EN 16931
    #: invoice anyway (Directive 2014/55/EU, art. 7).
    b2g: str = "voluntary"
    #: ``mandatory`` | ``phased`` | ``voluntary`` | ``none``. What the law asks
    #: today; an obligation that starts later is in :attr:`notes`.
    b2b: str = "voluntary"
    #: CustomizationID a domestic document should declare, when it differs from
    #: plain Peppol BIS.
    customization: str | None = None
    #: A national syntax that UBL does **not** satisfy. When set, this package
    #: renders a valid EN 16931 document but the country needs something else
    #: for the domestic mandate — say so rather than implying coverage.
    national_format: str | None = None
    #: Free-text operational note (deadlines, thresholds, gotchas).
    notes: str = ""
    #: Renderer key a public-sector buyer takes when it is a national syntax
    #: rather than a CIUS of UBL — ``"facturae"`` for Spain, where FACe reads
    #: Facturae. :func:`renderer_for_country` picks it with ``b2g=True``.
    b2g_standard: str | None = None

    @property
    def covered_by_this_package(self) -> bool:
        """True when our renderers produce what the country's channel accepts."""
        return self.national_format is None


@dataclass(frozen=True)
class CountryProfile:
    """Un paese: formato e rete delle fatture, partita IVA, aliquote, obblighi.

    Si ottiene con :func:`profile_for`. Un paese senza regole scritte qui riceve un
    profilo generico, che produce comunque un documento EN 16931.
    """

    code: str
    name: str
    default_standard: str = "ubl"       # renderer key for a domestic seller
    tax_scheme: str = "VAT"             # UN/ECE 5153 (VAT | GST | STT | …)
    tax_id_label: str = "VAT"           # what the tax id is called locally
    tax_id_pattern: str | None = None   # structural fallback, no country prefix
    eu_member: bool = False
    currency_hint: str = "EUR"          # informative only, never enforced
    vat_rates: tuple[str, ...] = ()     # advisory, see _VAT_RATES
    regime: EInvoicingRegime = field(default_factory=EInvoicingRegime)
    fiscal_rules: FiscalRules = field(default_factory=FiscalRules)
    notes: str = ""
    #: Whether an invoice issued here must identify its BUYER fiscally. True
    #: for Italy (SdI discards a file with neither IdFiscaleIVA nor
    #: CodiceFiscale, 00417); false elsewhere, where a sale to a consumer
    #: carries a name and an address and nothing more.
    buyer_tax_id_required: bool = False

    # ── tax-id ─────────────────────────────────────────────────────────

    def validate_tax_id(self, value: str | None) -> bool:
        """Validate the tax id — check digit where one exists, else structure.

        Accepts printed forms: prefixes, spaces, dots and the Swiss ``MWST``
        suffix are normalized away first.
        """
        if not value:
            return False
        return validate_tax_id_full(self.code, value, pattern=self.tax_id_pattern)

    @property
    def tax_id_validation(self) -> str:
        """``"checksum"`` or ``"structural"`` — how strong the check above is."""
        return validation_level(self.code)

    def normalize_tax_id(self, value: str | None) -> str:
        """The bare identifier, decoration and country prefix removed."""
        return normalize_tax_id(self.code, value)

    # ── VAT rates ──────────────────────────────────────────────────────

    @property
    def rates(self) -> tuple:
        """Every rate in force here, with what each one covers."""
        return rates_for(self.code)

    def rate_for(self, category: ProductCategory):
        """The rate this country applies to a category, or ``None`` if unmapped.

        ``None`` is a real answer, not a failure: national reduced-rate law turns
        on distinctions an invoice does not carry, and a plausible-looking guess
        in a tax table is worse than a blank.
        """
        return rate_for(self.code, category)

    def rate_categories(self) -> dict:
        """Every category this module can state a rate for, in this country."""
        return categories_for(self.code)

    def is_known_vat_rate(self, rate) -> bool:
        """Whether ``rate`` is one this country actually uses.

        Advisory. An unknown rate is far more often a typo than a genuine
        special regime, but genuine special regimes exist — so this informs
        :meth:`~einvoice.models.Invoice.check`, never :meth:`validate`.
        """
        if not self.vat_rates:
            return True
        return Decimal(str(rate)).normalize() in {
            Decimal(r).normalize() for r in self.vat_rates
        }

    # ── invoice rules ──────────────────────────────────────────────────

    def validate_invoice(self, invoice: Invoice) -> None:
        """Country-specific checks for a document issued in this country. Base:
        a valid seller tax id when one is given, and *some* fiscal identifier.

        The seller's number is checked against THIS country's rules only when
        the seller is from here. A document the buyer issues (a TD17 for a
        German supplier's services) runs on the Italian profile with a German
        seller, and SdI does not validate a foreign identifier at all — up to
        28 characters, «su cui il SdI non effettua controlli di validità»
        (FAQ Agenzia delle Entrate, operazioni transfrontaliere).
        """
        seller_id = invoice.seller.vat_number or invoice.seller.tax_code
        own_seller = (invoice.seller.country_code or "").upper() == self.code
        if (invoice.seller.vat_number and own_seller
                and not self.validate_tax_id(invoice.seller.vat_number)):
            raise ValidationError(
                f"Cedente/Prestatore: {self.tax_id_label} non valida per {self.code}"
            )
        if seller_id is None:
            raise ValidationError("Cedente/Prestatore: identificativo fiscale mancante")

    def coded_advisories(self, invoice: Invoice) -> list[Advisory]:
        """Findings with a code of their own, for rules a caller may want to
        silence one by one (the plain :meth:`advisories` all come out as
        ``"country"``). None by default."""
        return []

    def advisories(self, invoice: Invoice) -> list[str]:
        """Non-fatal findings for :meth:`~einvoice.models.Invoice.check`."""
        out: list[str] = []
        for number, ln in enumerate(invoice.lines, start=1):
            if not self.is_known_vat_rate(ln.vat_rate):
                out.append(
                    f"Riga {number}: aliquota {ln.vat_rate}% non è fra quelle "
                    f"note per {self.code} ({', '.join(self.vat_rates)}) — "
                    "verificare che non sia un errore di battitura"
                )
        if self.code == "RO":
            # CIUS-RO wants the county as an ISO 3166-2:RO code, and for
            # Bucharest the sector as the city. It is the most common reason a
            # structurally valid invoice comes back «nok» from e-Factura.
            for role, party in (("Cedente/Prestatore", invoice.seller),
                                ("Cessionario/Committente", invoice.buyer)):
                address = party.address
                if address is None or address.country != "RO":
                    continue
                county = (address.province or "").upper()
                if not (county.startswith("RO-") and 4 <= len(county) <= 5):
                    out.append(
                        f"{role}: per e-Factura l'indirizzo romeno deve indicare il "
                        "județ col codice ISO 3166-2 (es. RO-CJ, RO-B) in Address.province")
                elif county == "RO-B" and not address.city.upper().replace(" ", "").startswith(
                        "SECTOR"):
                    out.append(
                        f"{role}: per Bucarest (RO-B) e-Factura vuole il settore come "
                        "città: SECTOR1 … SECTOR6")
        if invoice.buyer.vat_number and not profile_for(
            invoice.buyer.country_code
        ).validate_tax_id(invoice.buyer.vat_number):
            out.append(
                "Cessionario/Committente: la partita IVA non supera la validazione per "
                f"{invoice.buyer.country_code}"
            )
        return out


class _ItalyProfile(CountryProfile):
    """Italy — FatturaPA/SdI rules (kept out of the neutral model)."""

    def validate_invoice(self, invoice: Invoice) -> None:
        from .enums import REGIMI_FISCALI, TransmissionFormat

        super().validate_invoice(invoice)
        if invoice.seller.vat_number is None:
            raise ValidationError("Cedente/Prestatore: la P.IVA è obbligatoria")
        if invoice.seller.tax_regime not in REGIMI_FISCALI:
            raise ValidationError(
                f"Cedente/Prestatore: RegimeFiscale '{invoice.seller.tax_regime}' non valido"
            )
        code, _ = invoice.resolved_recipient()
        if invoice.transmission_format is TransmissionFormat.PA and len(code) != 6:
            raise ValidationError(
                f"FPA12: CodiceDestinatario '{code}' deve essere di 6 caratteri"
            )
        if invoice.transmission_format is TransmissionFormat.PRIVATE and len(code) != 7:
            raise ValidationError(
                f"FPR12: CodiceDestinatario '{code}' deve essere di 7 caratteri"
            )
        if invoice.document_type.is_simplified:
            self._validate_simplified(invoice)
        for role, party in (("Cedente/Prestatore", invoice.seller),
                            ("Cessionario/Committente", invoice.buyer)):
            a = party.address
            if a and a.country == "IT" and not re.fullmatch("[0-9]{5}", ascii_code(a.postcode)):
                raise ValidationError(f"{role}: CAP non valido (5 cifre)")
        doc_type = invoice.document_type.value
        for number, ln in enumerate(invoice.lines, start=1):
            if ln.vat_rate == 0 and ln.nature is None:
                raise ValidationError(f"Riga {number}: aliquota 0 richiede una Natura IVA")
            # 00401: TD16 is the one exception — the buyer integrating a
            # reverse-charge invoice repeats the supplier's N6 code beside
            # the rate it applies (Guida alla compilazione v1.10, TD16).
            if ln.vat_rate > 0 and ln.nature is not None and doc_type != "TD16":
                raise ValidationError(
                    f"Riga {number}: Natura e aliquota > 0 sono mutuamente esclusive "
                    "(SdI scarta con codice 00401; solo il TD16 le ammette insieme)"
                )
            self._check_percentage(ln.vat_rate, f"Riga {number}")
        self._validate_funds(invoice)
        self._validate_sdi_content(invoice)

    @staticmethod
    def _check_percentage(rate: Decimal, where: str) -> None:
        """00424: «il 10% si esprime come 10.00 e non come 0.10»."""
        if Decimal("0") < rate < Decimal("1"):
            raise ValidationError(
                f"{where}: aliquota {rate} non espressa in percentuale (il 10% si scrive "
                "10, non 0.10: SdI scarta con codice 00424)")

    def _validate_funds(self, invoice: Invoice) -> None:
        """The pension-fund block has the line's rules of its own (00413, 00414,
        00415, 00424), and the model's defaults — rate 0, no nature — are
        exactly the combination SdI refuses."""
        for fund in invoice.funds:
            where = f"Cassa previdenziale {fund.kind}"
            if fund.vat_rate == 0 and fund.nature is None:
                raise ValidationError(
                    f"{where}: aliquota IVA 0 senza Natura (SdI scarta con codice 00413). "
                    "Indicare vat_rate o la natura del contributo")
            if fund.vat_rate > 0 and fund.nature is not None:
                raise ValidationError(
                    f"{where}: Natura con aliquota IVA {fund.vat_rate} (SdI scarta con codice "
                    "00414)")
            self._check_percentage(fund.vat_rate, where)
            if fund.withheld and not invoice.withholdings:
                raise ValidationError(
                    f"{where}: contributo soggetto a ritenuta senza il blocco della ritenuta "
                    "d'acconto (SdI scarta con codice 00415)")

    @staticmethod
    def _natures(invoice: Invoice) -> list:
        """Every ``Natura`` the document will carry: lines, funds, and the
        allowance lines that take their bucket's."""
        found = [ln.nature for ln in invoice.lines if ln.nature is not None]
        found += [f.nature for f in invoice.funds if f.nature is not None]
        found += [n for n in (invoice.allowance_bucket(ac)[1]
                              for ac in invoice.allowances_charges) if n is not None]
        return found

    def coded_advisories(self, invoice: Invoice) -> list[Advisory]:
        """The Italian findings that carry a code of their own: dichiarazione
        d'intento, imposta di bollo, note di variazione (art. 26) and the
        integrations. See :mod:`einvoice.intent`, :mod:`einvoice.stamp_duty`,
        :mod:`einvoice.variations`, :mod:`einvoice.integrations`."""
        from .integrations import integration_advisories
        from .intent import intent_advisories
        from .stamp_duty import stamp_duty_advisories
        from .variations import variation_advisories

        out: list[Advisory] = []
        for collect in (intent_advisories, stamp_duty_advisories, variation_advisories,
                        integration_advisories):
            out.extend(collect(invoice))
        out.extend(self._legal_reference_advisories(invoice))
        return out

    #: The laws the testi unici replace from 1 January 2027, as they are written
    #: in a reference («DPR 633/72», «D.P.R. 26 ottobre 1972, n. 633», «L.
    #: 190/2014»): the pattern, the name for the message, where the rule is now.
    _REPEALED_LAWS = (
        (re.compile(r"\b(?:633|642)\s*/\s*(?:19)?72\b|\bn\.\s*(?:633|642)\b"),
         "il DPR 633/72 o 642/72", "IVA: D.Lgs. 10/2026; bollo: D.Lgs. 123/2025"),
        (re.compile(r"\b331\s*/\s*(?:19)?93\b|\b41\s*/\s*(?:19)?95\b"),
         "il DL 331/93 o il DL 41/95", "IVA: D.Lgs. 10/2026"),
        (re.compile(r"\b190\s*/\s*(?:20)?14\b|\bn\.\s*190\b"),
         "la L. 190/2014 (regime forfetario)", "redditi: D.Lgs. 117/2026, artt. 232-243"),
    )
    _TESTO_UNICO = re.compile(
        r"\b(?:10|117)\s*/\s*2026\b|\b123\s*/\s*2025\b|testo unico", re.I)

    def _legal_reference_advisories(self, invoice: Invoice) -> list[Advisory]:
        """``legal_reference_repealed``: a reference the caller wrote that cites
        a law of :attr:`_REPEALED_LAWS` on a document dated from 1 January 2027.

        They are repealed from that day (D.Lgs. 10/2026, art. 170; D.Lgs.
        123/2025, art. 204; D.Lgs. 117/2026, art. 376) and the testi unici apply
        (art. 171; art. 205; art. 377). The
        package's own default texts follow the date by themselves; a text a
        host stored — «Esente art. 10 n. 18 DPR 633/72» — is written as it is,
        and this is the reminder. Never blocking: SdI does not read the text,
        and «ex art. 10 DPR 633/72» beside the new article is a legitimate way
        to write it (the Agenzia's own schema 1.2.4 does so).
        """
        from .enums import TESTO_UNICO_IVA_FROM
        from .formats.fatturapa import _same_text
        from .models import Advisory

        if invoice.date < TESTO_UNICO_IVA_FROM:
            return []
        out: list[Advisory] = []
        seen: set[str] = set()
        for number, ln in enumerate(invoice.lines, start=1):
            text = (ln.exemption_reason or "").strip()
            # The package's own default is rewritten by the renderer itself.
            if (not text or text in seen or ln.nature is None
                    or _same_text(text, ln.nature.default_exemption_reason)):
                continue
            seen.add(text)
            law = next((law for law in self._REPEALED_LAWS if law[0].search(text)), None)
            if law is not None and not self._TESTO_UNICO.search(text):
                out.append(Advisory(
                    "legal_reference_repealed",
                    f"Riga {number}: il riferimento normativo (exemption_reason) cita "
                    f"{law[1]}, i cui articoli sono abrogati dal "
                    f"{TESTO_UNICO_IVA_FROM:%d/%m/%Y} e ripresi dai testi unici ({law[2]}). "
                    "Ogni articolo del testo unico indica nel titolo la norma che riprende; "
                    "lasciando vuoto exemption_reason il pacchetto scrive "
                    f"{ln.nature.testo_unico_reason!r}."))
        return out

    #: TipoDocumento for which SdI refuses a seller equal to the buyer (00471,
    #: specifiche tecniche 1.9: TD29 and the simplified invoice TD07 included).
    _SELF_BILLING_FORBIDDEN = frozenset({
        "TD01", "TD02", "TD03", "TD06", "TD07", "TD16", "TD17", "TD18", "TD19",
        "TD20", "TD24", "TD25", "TD28", "TD29",
    })
    #: …and those where the seller MUST be the buyer (00472): the taxpayer
    #: invoicing itself for exceeding its plafond, or for self-consumption.
    _SELF_BILLING_REQUIRED = frozenset({"TD21", "TD27"})
    #: Types that are always about a FOREIGN supplier (00473): an Italian
    #: seller on one of these is the wrong document type, not a wrong seller.
    _FOREIGN_SELLER_ONLY = frozenset({"TD17", "TD18", "TD19", "TD28"})
    #: Types where the buyer's VAT number is mandatory (00475).
    _BUYER_VAT_REQUIRED = frozenset({
        "TD16", "TD17", "TD18", "TD19", "TD20", "TD22", "TD23", "TD28", "TD29",
    })

    #: The cap of the simplified invoice (art. 21-bis DPR 633/72, from 2027
    #: art. 73 D.Lgs. 10/2026; DM 10 May 2019 raised it from 100 to 400 euro),
    #: VAT included.
    SIMPLIFIED_LIMIT = Decimal("400")
    #: Regimes the cap does not apply to (SdI check 00460): forfettario and
    #: the cross-border franchise regime. The specifiche 1.10 keep exactly
    #: these two in 00460 («RF19 … o in regime transfrontaliero di Franchigia
    #: IVA (RF20 …)»): RF21, the forfetario of the third sector, is capped
    #: like every other regime (Allegato A v1.10, Appendice 1, read 08/12/2026).
    _SIMPLIFIED_UNCAPPED = frozenset({"RF19", "RF20"})

    def _validate_simplified(self, invoice: Invoice) -> None:
        """What the simplified invoice (schema FSM10) can and cannot say.

        It is a short document on purpose: a description, an amount with the
        VAT inside, who bought. Everything the ordinary invoice adds —
        withholding, pension fund, payment terms, transport — has no element
        to go in, and writing a simplified invoice that silently drops them
        would be issuing a different document from the one asked for.
        """
        from .enums import TransmissionFormat

        doc_type = invoice.document_type.value
        if invoice.transmission_format is TransmissionFormat.PA:
            raise ValidationError(
                f"{doc_type}: la fattura semplificata non si emette verso la pubblica "
                "amministrazione (il formato FSM10 è solo fra privati)")
        managed = [ln for ln in invoice.lines if ln.management_data]
        for label, present in (("ritenuta d'acconto", invoice.withholdings),
                               ("cassa previdenziale", invoice.funds),
                               ("dati di trasporto", invoice.transport),
                               ("AltriDatiGestionali (dichiarazione d'intento, bollo non "
                                "dovuto, documento commerciale…)", managed)):
            if present:
                raise ValidationError(
                    f"{doc_type}: la fattura semplificata non prevede {label} — "
                    "emettere una fattura ordinaria")
        rectifies = [r for r in invoice.references if r.kind == "invoice"]
        if invoice.document_type.corrects_an_earlier_document:
            if len(rectifies) != 1 or rectifies[0].date is None:
                raise ValidationError(
                    f"{doc_type}: una nota semplificata rettifica UNA fattura, di cui "
                    "servono numero e data (DatiFatturaRettificata)")
        elif (invoice.total_document() > self.SIMPLIFIED_LIMIT
                and not any(r.date is not None for r in rectifies)
                and invoice.seller.tax_regime not in self._SIMPLIFIED_UNCAPPED):
            raise ValidationError(
                f"{doc_type}: totale {invoice.total_document()} oltre il limite di "
                f"{self.SIMPLIFIED_LIMIT} euro della fattura semplificata (SdI scarta "
                "con codice 00460) — emettere una fattura ordinaria")

    def _validate_sdi_content(self, invoice: Invoice) -> None:
        """The SdI content checks this package can reproduce before sending.

        Each one is a *scarto* — a rejected file — with its code from the
        official list («Elenco controlli», 2.1), so failing here costs a
        form error instead of a round trip to SdI and a notice days later.
        """
        # 2.1.1.4 <Numero>: String20 (Basic Latin), and 00425 — at least one
        # digit. A number like "FT-A" is a legal-looking string SdI refuses.
        number = invoice.number
        if len(number) > 20 or not all(" " <= ch <= "~" for ch in number):
            raise ValidationError(
                f"Numero documento '{number}': FatturaPA ammette al massimo 20 "
                "caratteri ASCII stampabili")
        if not any(ch.isdigit() for ch in number):
            raise ValidationError(
                f"Numero documento '{number}': deve contenere almeno una cifra "
                "(SdI scarta con codice 00425)")
        for ref in invoice.references:
            doc_id = ref.doc_id or ""
            if not doc_id or len(doc_id) > 20 or not all(" " <= ch <= "~" for ch in doc_id):
                raise ValidationError(
                    f"Riferimento {ref.kind} '{doc_id}': l'identificativo deve essere "
                    "di 1–20 caratteri ASCII stampabili")
            if ref.kind == "ddt" and ref.date is None:
                raise ValidationError(
                    f"DDT '{doc_id}': manca la data (DataDDT è obbligatoria in FatturaPA)")
            # 00418: the document may not be dated before an invoice it links
            # to — the classic shape is a credit note dated the day before the
            # invoice it corrects.
            if ref.kind == "invoice" and ref.date is not None and invoice.date < ref.date:
                raise ValidationError(
                    f"Documento del {invoice.date:%d/%m/%Y} anteriore alla fattura "
                    f"collegata '{doc_id}' del {ref.date:%d/%m/%Y} (SdI scarta con "
                    "codice 00418)")
        # 00471: for these types seller and buyer cannot be the same taxpayer.
        if (invoice.document_type.value in self._SELF_BILLING_FORBIDDEN
                and invoice.seller.vat_number and invoice.buyer.vat_number
                and invoice.seller.country_code == invoice.buyer.country_code
                and invoice.seller.normalized_vat() == invoice.buyer.normalized_vat()):
            raise ValidationError(
                f"Cedente e cessionario hanno la stessa partita IVA: per "
                f"{invoice.document_type.value} SdI scarta con codice 00471")
        doc_type = invoice.document_type.value
        # 00472: the mirror image — these two types are self-invoices.
        if doc_type in self._SELF_BILLING_REQUIRED and not (
                invoice.buyer.vat_number
                and invoice.seller.country_code == invoice.buyer.country_code
                and invoice.seller.normalized_vat() == invoice.buyer.normalized_vat()):
            raise ValidationError(
                f"{doc_type}: cedente e cessionario devono essere lo stesso soggetto "
                "(SdI scarta con codice 00472)")
        # 00473: TD17/18/19/28 integrate a FOREIGN supplier's invoice, TD29
        # reports an Italian one. Since the buyer-issued types run on the
        # buyer's profile this sees foreign sellers too.
        seller_country = (invoice.seller.country_code or "").upper()
        if doc_type in self._FOREIGN_SELLER_ONLY and seller_country == "IT":
            raise ValidationError(
                f"{doc_type}: il cedente non può essere italiano — è il documento con "
                "cui il cessionario italiano integra la fattura di un fornitore estero "
                "(SdI scarta con codice 00473)")
        if doc_type == "TD29" and seller_country != "IT":
            raise ValidationError(
                "TD29: la comunicazione per omessa o irregolare fatturazione riguarda un "
                "cedente italiano (SdI scarta con codice 00473)")
        # 00420: reverse charge and split payment exclude each other.
        if invoice.resolved_exigibility() == "S":
            reverse = [n.value for n in self._natures(invoice) if n.value.startswith("N6")]
            if reverse:
                raise ValidationError(
                    f"Inversione contabile ({', '.join(sorted(set(reverse)))}) con scissione dei "
                    "pagamenti: i due regimi non stanno insieme (SdI scarta con codice 00420)")
        code, pec = invoice.resolved_recipient()
        # 00313: «XXXXXXX» only for a buyer identified by a non-Italian VAT id.
        # A foreign consumer needs an identifier in vat_number all the same
        # (SdI does not check it: any code of up to 28 characters).
        if code == "XXXXXXX" and not (
                invoice.buyer.vat_number and (invoice.buyer.country_code or "IT") != "IT"):
            raise ValidationError(
                "CodiceDestinatario XXXXXXX: il cessionario deve avere un identificativo "
                "fiscale estero in vat_number (IdPaese diverso da IT). Per un consumatore "
                "estero indicare comunque un suo identificativo: SdI non lo verifica "
                "(SdI scarta con codice 00313)")
        # 00330: the PEC boxes of SdI itself cannot be a recipient.
        if pec and pec.strip().lower().rsplit("@", 1)[-1] == "pec.fatturapa.it":
            raise ValidationError(
                "PECDestinatario: è una casella del Sistema di Interscambio "
                "(sdixx@pec.fatturapa.it), non un destinatario (SdI scarta con codice 00330)")
        # 00474: an autofattura per splafonamento exists to add VAT.
        if doc_type == "TD21" and any(ln.vat_rate == 0 for ln in invoice.lines):
            raise ValidationError(
                "TD21: non sono ammesse righe con aliquota zero (SdI scarta con "
                "codice 00474)")
        # 00475: no VAT number, no document of these types.
        if doc_type in self._BUYER_VAT_REQUIRED and not invoice.buyer.vat_number:
            raise ValidationError(
                f"{doc_type}: la partita IVA del cessionario è obbligatoria (SdI "
                "scarta con codice 00475)")


class _NoVatNatureProfile(CountryProfile):
    """A jurisdiction with no Italian-style ``Natura`` code list.

    Shared by the US (sales tax) and Switzerland (MWST): both have zero-rated
    and exempt supplies, but neither has anything the FatturaPA ``Natura``
    codes describe, so letting one through would silently produce a document
    asserting an Italian VAT regime that does not exist there.
    """

    def validate_invoice(self, invoice: Invoice) -> None:
        super().validate_invoice(invoice)
        for number, ln in enumerate(invoice.lines, start=1):
            if ln.nature is not None:
                raise ValidationError(
                    f"Riga {number}: le Nature IVA italiane non si applicano "
                    f"a un venditore {self.code} (usare aliquota 0 per le righe esenti)"
                )


class _PolandProfile(CountryProfile):
    """Poland — documents go to KSeF as FA(3) (:mod:`einvoice.formats.ksef`).

    One finding of its own. The split-payment mechanism («mechanizm podzielonej
    płatności», annotation ``P_18A``) is mandatory on an invoice above 15 000
    PLN that covers goods or services of annex 15 of the VAT act (XSD FA(3),
    annotation of ``P_18A``). Whether a line is in annex 15 is not something
    an invoice records, so this is a question, never an error: an invoice above
    the threshold without ``split_payment`` gets a rilievo.
    """

    #: «przekracza kwotę 15 000 zł» — strictly above.
    SPLIT_PAYMENT_THRESHOLD = Decimal("15000")

    def coded_advisories(self, invoice: Invoice) -> list[Advisory]:
        from .models import Advisory

        out = list(super().coded_advisories(invoice))
        if (invoice.currency or "").upper() == "PLN" and not invoice.split_payment \
                and invoice.total_document() > self.SPLIT_PAYMENT_THRESHOLD:
            out.append(Advisory(
                "pl_split_payment",
                f"Fattura di {invoice.total_document()} PLN: oltre 15.000 PLN, se riguarda "
                "beni o servizi dell'allegato 15 della legge IVA polacca serve il "
                "meccanismo di pagamento diviso (Invoice.split_payment=True, campo P_18A)."))
        return out


# What the VAT identifier is actually called in each country, in the local
# vocabulary an operator will recognise on their own paperwork. A field
# labelled "VAT" everywhere is not wrong so much as useless: a German looking
# for where to type their USt-IdNr. should not have to guess that "VAT" means
# that. Where a country's own usage is a pair (Belgium is bilingual, Portugal
# distinguishes individuals from companies), both are given.
_TAX_ID_LABELS: dict[str, str] = {
    "AT": "UID-Nr.",
    "BE": "BTW-nr. / N° TVA",
    "BG": "ДДС номер",
    "CY": "ΦΠΑ / VAT No.",
    "CZ": "DIČ",
    "DE": "USt-IdNr.",
    "DK": "CVR-nr.",
    "EE": "KMKR number",
    "ES": "NIF / CIF",
    "FI": "ALV-numero",
    "FR": "N° TVA",
    "GR": "ΑΦΜ",
    "HR": "OIB / PDV ID",
    "HU": "Adószám",
    "IE": "VAT No.",
    "LT": "PVM kodas",
    "LU": "N° TVA",
    "LV": "PVN numurs",
    "MT": "VAT No.",
    "NL": "Btw-nummer",
    "PL": "NIP",
    "PT": "NIF / NIPC",
    "RO": "CUI / CIF",
    "SE": "Momsreg.nr.",
    "SI": "ID za DDV",
    "SK": "IČ DPH",
}


def _accepted_only(notes: str = "", network: str = "peppol") -> EInvoicingRegime:
    """Where the public sector must accept the invoice and nobody must send it."""
    text = ("B2G: le amministrazioni devono accettare la fattura EN 16931, chi vende "
            "non è obbligato a mandarla.")
    return EInvoicingRegime(network=network, b2g="voluntary", notes=f"{text} {notes}".strip())


def _eu(code: str, currency: str = "EUR", *, regime: EInvoicingRegime | None = None,
        **kw) -> CountryProfile:
    return CountryProfile(
        code=code, name=_COUNTRY_NAMES[code], default_standard="ubl",
        tax_scheme="VAT", tax_id_label=_TAX_ID_LABELS.get(code, "VAT"),
        tax_id_pattern=_VAT_PATTERNS[code],
        eu_member=True, currency_hint=currency, vat_rates=_VAT_RATES[code],
        regime=regime or EInvoicingRegime(b2g="mandatory"),
        fiscal_rules=_FISCAL_RULES.get(code, _DEFAULT_FISCAL_RULES),
        **kw,
    )


COUNTRY_PROFILES: dict[str, CountryProfile] = {
    # ── Italy — FatturaPA is the domestic default ──────────────────────
    "IT": _ItalyProfile(
        code="IT", name=_COUNTRY_NAMES["IT"], default_standard="fatturapa",
        tax_scheme="VAT", tax_id_label="P.IVA", tax_id_pattern=_VAT_PATTERNS["IT"],
        eu_member=True, vat_rates=_VAT_RATES["IT"],
        fiscal_rules=_FISCAL_RULES["IT"],
        buyer_tax_id_required=True,
        regime=EInvoicingRegime(
            network="sdi", b2g="mandatory", b2b="mandatory",
            notes="SdI obbligatorio B2B e B2G; dal 2024 anche per i forfettari. "
                  "Peppol BIS resta usabile per l'estero. L'autorizzazione del "
                  "Consiglio UE all'obbligo vale fino al 2027-12-31 (decisione "
                  "(UE) 2024/3150).",
        ),
        notes="FatturaPA/SdI obbligatoria; UBL per Peppol B2G/estero.",
    ),

    # ── EU-27 ─────────────────────────────────────────────────────────
    "AT": _eu("AT", regime=EInvoicingRegime(
        b2g="mandatory", notes="B2G obbligatorio verso l'amministrazione federale. "
                               "B2B volontario.")),
    "BE": _eu("BE", regime=EInvoicingRegime(
        b2g="mandatory", b2b="mandatory",
        notes="B2B obbligatorio dal 2026-01-01 via Peppol fra soggetti IVA "
              "(legge del 6 febbraio 2024).")),
    "BG": _eu("BG", regime=_accepted_only(
        "B2B volontario: una legge è in preparazione, con il sistema nazionale "
        "previsto entro la fine del 2029. Euro dal 2026-01-01.")),
    "HR": _eu("HR", regime=EInvoicingRegime(
        b2g="mandatory", b2b="mandatory",
        national_format="EN 16931 con le estensioni croate (specifica eRačun)",
        notes="Fiskalizacija 2.0 (Zakon o fiskalizaciji, NN 89/25): dal 2026-01-01 "
              "i soggetti IVA emettono e ricevono eRačun fra imprese; gli altri "
              "ricevono dal 2026 ed emettono dal 2027-01-01. Il documento è EN "
              "16931 con le estensioni croate, che questo pacchetto non scrive: "
              "un access point non accetta un eRačun che ne è privo. "
              "(Verificato sul sito della Porezna uprava il 2026-12-04.)")),
    "CY": _eu("CY", regime=_accepted_only()),
    "CZ": _eu("CZ", "CZK", regime=_accepted_only()),
    "DK": _eu("DK", "DKK", regime=EInvoicingRegime(
        b2g="mandatory", notes="B2G via NemHandel/Peppol; obblighi di "
                               "contabilità digitale in fasi (bogføringsloven). "
                               "OIOUBL esce entro il 2029 a favore di NemHandel "
                               "BIS 4, basato su Peppol.")),
    "EE": _eu("EE", regime=EInvoicingRegime(
        b2g="mandatory",
        notes="Decide chi compra: dal luglio 2025 chi è registrato nel registro "
              "delle imprese come destinatario di fatture elettroniche ha diritto a "
              "riceverle in EN 16931, amministrazione o impresa che sia.")),
    "FI": _eu("FI", regime=EInvoicingRegime(
        b2g="mandatory",
        notes="B2B volontario, ma un'impresa sopra 10.000 € di fatturato può "
              "pretendere la fattura elettronica dai fornitori (legge 241/2019).")),
    "FR": _eu("FR", regime=EInvoicingRegime(
        network="chorus", b2g="mandatory", b2b="phased",
        notes="B2G via Chorus Pro. B2B fra soggetti IVA francesi: dal 2026-09-01 "
              "ricezione per tutti ed emissione per grandi e medie imprese, dal "
              "2027-09-01 emissione anche per piccole e micro (loi 2023-1322, art. "
              "91), attraverso una piattaforma autorizzata («plateforme agréée»). "
              "Formati ammessi: Factur-X (CII), UBL, CII — vedi il renderer 'cii'.")),
    "DE": _eu("DE", regime=EInvoicingRegime(
        b2g="mandatory", b2b="phased", customization=XRECHNUNG_CUSTOMIZATION,
        notes="B2G: XRechnung obbligatoria. B2B: ricezione obbligatoria dal "
              "2025-01-01. Emissione (§ 27 Abs. 38 UStG): carta e altri formati "
              "ammessi per le operazioni fino al 2026-12-31; per quelle del 2027 "
              "solo a chi nell'anno prima non ha superato 800.000 € di fatturato, "
              "o con un EDI concordato; dal 2028-01-01 obbligo per tutti. XRechnung "
              "e ZUGFeRD/Factur-X (CII) sono entrambi ammessi.")),
    "GR": _eu("GR", regime=EInvoicingRegime(
        network="mydata", b2g="mandatory", b2b="mandatory",
        notes="B2B obbligatorio fra imprese greche e verso Paesi terzi: dal "
              "2026-03-02 per chi supera 1 milione di euro di ricavi, dal 2026-10-01 "
              "per gli altri (scheda della Commissione; fonti secondarie riportano "
              "un rinvio della seconda fase al 2026-11-02, da controllare su "
              "aade.gr). Passa da un fornitore certificato, che trasmette a myDATA: "
              "questo pacchetto non lo fa. Prefisso VIES 'EL' gestito "
              "automaticamente.")),
    "HU": _eu("HU", "HUF", regime=EInvoicingRegime(
        network="rtir", b2g="voluntary", b2b="voluntary",
        notes="Nessun obbligo generale di e-invoice (sì per elettricità e gas); le "
              "amministrazioni devono accettarla. Reporting NAV RTIR in tempo "
              "reale obbligatorio: è un adempimento separato da questo pacchetto.")),
    "IE": _eu("IE", regime=_accepted_only(
        "B2B fra imprese irlandesi, in programma: dal 2028-11-01 ricezione per tutti "
        "ed emissione per le grandi imprese; dal 2029-11-01 gli scambi UE.")),
    "LV": _eu("LV", regime=EInvoicingRegime(
        b2g="mandatory",
        notes="B2G obbligatorio dal 2025-01-01. B2B obbligatorio dal 2028-01-01 "
              "(legge sulla contabilità, modifiche del 5 giugno 2025).")),
    "LT": _eu("LT", regime=EInvoicingRegime(
        b2g="mandatory", notes="B2G obbligatorio, via SABIS. B2B volontario; "
                               "l'obbligo è previsto per il 2028-01-01.")),
    "LU": _eu("LU", regime=EInvoicingRegime(
        b2g="mandatory",
        notes="B2G obbligatorio. B2B in arrivo: ricezione per tutti dal 2028-01-01, "
              "emissione dal 2028-07-01 (grandi e medie) e dal 2029-01-01 (gli "
              "altri).")),
    "MT": _eu("MT", regime=_accepted_only()),
    "NL": _eu("NL", regime=EInvoicingRegime(
        b2g="mandatory", customization=NLCIUS_CUSTOMIZATION,
        notes="B2G: NLCIUS via Peppol (Digipoort prende la UBL-OHNL). B2B volontario; l'11 settembre "
              "2026 il governo ha annunciato l'obbligo dal 2030-07-01.")),
    # Polonia: il documento è FA(3) e va a KSeF (renderer "ksef", trasporto
    # "ksef"). Regole e fonti in docs/KSEF.md.
    "PL": _PolandProfile(**{**vars(_eu("PL", "PLN", regime=EInvoicingRegime(
        network="ksef", b2g="mandatory", b2b="mandatory",
        notes="KSeF 2.0 obbligatorio dal 2026-02-01 per chi nel 2024 ha superato "
              "200 mln PLN di vendite (IVA compresa), dal 2026-04-01 per tutti gli "
              "altri; fino al 2026-12-31 chi nel mese fattura non oltre 10.000 PLN "
              "lordi può ancora farlo fuori da KSeF, e le fatture emesse con il "
              "registratore di cassa restano fuori fino alla stessa data. Ricezione "
              "via KSeF dal 2026-02-01. Fuori dall'obbligo: le fatture ai "
              "consumatori (B2C, facoltative in KSeF) e i soggetti esteri senza "
              "stabile organizzazione in Polonia. Sanzioni dal 2028-01-01. Dal "
              "2027-01-01 il numero KSeF va indicato nei pagamenti fra soggetti "
              "IVA. Modi offline24, offline (indisponibilità annunciata) "
              "e di emergenza: la fattura FA(3) si invia dopo, con i codici QR "
              "KOD I e KOD II. Questo pacchetto scrive FA(3) e lo invia (renderer e "
              "trasporto 'ksef'). (Verificato sulla legge IVA polacca il "
              "2026-12-26; docs/KSEF.md.)"))), "default_standard": "ksef"}),
    "PT": _eu("PT", regime=EInvoicingRegime(
        b2g="mandatory",
        notes="B2G obbligatorio per le grandi imprese; per PMI e microimprese dal "
              "2027-01-01 secondo la legge in vigore (il bilancio 2027 votato a "
              "novembre lo sposterebbe di un anno: controllare la pubblicazione). "
              "Servono anche ATCUD + QR code e SAF-T (PT): adempimenti nazionali "
              "fuori dal perimetro di questo pacchetto.")),
    "RO": _eu("RO", "RON", regime=EInvoicingRegime(
        network="efactura", b2g="mandatory", b2b="mandatory",
        customization=CIUS_RO_CUSTOMIZATION,
        notes="e-Factura obbligatoria B2G, B2B e B2C; CIUS-RO su UBL, trasmissione "
              "via il sistema ANAF entro 5 giorni lavorativi dall'emissione.")),
    "SK": _eu("SK", regime=EInvoicingRegime(
        b2g="mandatory", b2b="mandatory",
        notes="Dal 2027-01-01 obbligatoria per le operazioni interne fra soggetti "
              "IVA e verso la PA (§ 85o della legge 222/2004, introdotto dalla "
              "385/2025): EN 16931/Peppol BIS 3 attraverso un fornitore certificato. "
              "Fuori le fatture semplificate fino a 400 € e le operazioni esenti; "
              "gli scambi UE dal 2030-07-01. (FAQ di Finančná správa del "
              "2026-11-20.)")),
    "SI": _eu("SI", regime=EInvoicingRegime(
        b2g="mandatory",
        notes="B2G obbligatorio dal 2015. B2B obbligatorio dal 2028-01-01 (legge "
              "sullo scambio delle fatture elettroniche, ZIERDED, dicembre 2025).")),
    "ES": _eu("ES", regime=EInvoicingRegime(
        network="facturae", b2g="mandatory", b2b="phased", b2g_standard="facturae",
        notes="B2G: Facturae 3.2.x firmata XAdES verso FACe (Ley 25/2013, art. 4 e "
              "5); renderer_for_country('ES', b2g=True) la scrive, einvoice.xades "
              "la firma. B2B: Real Decreto 238/2026, obbligatoria 12 mesi dopo "
              "l'entrata in vigore dell'Orden HAC/1028/2026 (6/10/2026) per chi ha "
              "superato 8 milioni di volume d'affari, 24 mesi per gli altri: dal "
              "6/10/2027 e dal 6/10/2028; sintassi UBL, CII, EDIFACT o Facturae, "
              "copia UBL alla solución pública dell'AEAT col profilo AEAT, che "
              "questo pacchetto non scrive. VERI*FACTU (RD 1007/2023, modificato "
              "dal RDL 43/2026, convalidato dal Congresso il 22/12/2026): sistemi "
              "adeguati entro il 6/10/2028, vedi "
              "einvoice.verifactu. Fuori perimetro: SII, TicketBAI (Paesi Baschi) "
              "e Navarra. (Verificato su BOE, AEAT e facturae.gob.es il "
              "2026-12-08; docs/SPAIN.md.)")),
    "SE": _eu("SE", "SEK", regime=EInvoicingRegime(
        b2g="mandatory",
        notes="B2G obbligatorio dal 2019 (legge 2018:1277). B2B volontario: "
              "un'inchiesta del governo ne riferisce entro il 2027-11-30.")),

    # ── United Kingdom ────────────────────────────────────────────────
    "GB": CountryProfile(
        code="GB", name=_COUNTRY_NAMES["GB"], default_standard="ubl",
        tax_scheme="VAT", tax_id_label="VAT Reg. No.",
        tax_id_pattern=_VAT_PATTERNS["GB"], currency_hint="GBP",
        vat_rates=_VAT_RATES["GB"],
        fiscal_rules=_FISCAL_RULES["GB"],
        regime=EInvoicingRegime(
            b2g="voluntary", b2b="voluntary",
            notes="Nessun obbligo oggi. Dal 2029-04-01 le fatture IVA fra soggetti "
                  "registrati, PA compresa, saranno elettroniche su Peppol; i "
                  "requisiti sono attesi fra ottobre 2027 e aprile 2028 (HMRC, "
                  "roadmap del 28 ottobre 2026). Making Tax Digital riguarda i "
                  "registri IVA, non il formato della fattura. Peppol (EAS 9932) "
                  "è usato dal NHS e da parte del settore pubblico."),
        notes="UBL EN 16931 per l'interscambio; obbligo nazionale dal 2029-04-01.",
    ),

    # ── Switzerland ───────────────────────────────────────────────────
    "CH": _NoVatNatureProfile(
        code="CH", name=_COUNTRY_NAMES["CH"], default_standard="ubl",
        tax_scheme="VAT", tax_id_label="MWST/UID",
        tax_id_pattern=_VAT_PATTERNS["CH"], currency_hint="CHF",
        vat_rates=_VAT_RATES["CH"],
        fiscal_rules=_FISCAL_RULES["CH"],
        regime=EInvoicingRegime(
            network="peppol", b2g="mandatory", b2b="voluntary",
            notes="B2G: e-fattura obbligatoria verso l'amministrazione federale "
                  "sopra CHF 5'000. B2B volontario, in pratica via Peppol o i "
                  "circuiti eBill. Il QR-bill è lo standard di PAGAMENTO "
                  "domestico e resta separato dalla fattura elettronica."),
        notes="Non UE: nessuna cessione intracomunitaria, IVA all'importazione "
              "per i beni. UID CHE = P.IVA e numero di registro di commercio; "
              "EAS Peppol 0183.",
    ),

    # ── United States ─────────────────────────────────────────────────
    "US": _NoVatNatureProfile(
        code="US", name=_COUNTRY_NAMES["US"], default_standard="ubl",
        tax_scheme="STT", tax_id_label="EIN",
        tax_id_pattern=_VAT_PATTERNS["US"], currency_hint="USD",
        fiscal_rules=_FISCAL_RULES["US"],
        regime=EInvoicingRegime(
            network="peppol", b2g="voluntary", b2b="voluntary",
            notes="Nessun mandato federale. La rete di interscambio è "
                  "DBNAlliance (Peppol-like). L'imposta è sales tax "
                  "state/local: si dichiara per riga, non c'è un'IVA federale."),
        notes="UBL EN 16931-style con sales tax (UN/ECE 5153 'STT').",
    ),
}

# No currency hint: a country we have no profile for is a country whose usual
# currency we do not know, and claiming EUR made ``check()`` warn about a
# perfectly ordinary USD invoice.
_GENERIC = CountryProfile(code="", name="Generic", default_standard="ubl",
                          currency_hint="")


def supported_countries() -> list[str]:
    """ISO codes with a dedicated profile, sorted."""
    return sorted(COUNTRY_PROFILES)


def profile_for(country_code: str | None) -> CountryProfile:
    """The profile for an ISO 3166-1 alpha-2 code (permissive fallback)."""
    return COUNTRY_PROFILES.get((country_code or "").upper(), _GENERIC)


def validate_tax_id(country_code: str, value: str | None) -> bool:
    """La partita IVA ha la forma giusta per il paese, e la cifra di controllo dove è
    nota. Non dice se esiste: quello lo sa VIES."""

    return profile_for(country_code).validate_tax_id(value)


def renderer_for_country(
    country_code: str,
    *,
    xrechnung: bool = False,
    b2g: bool = False,
    standard: str | None = None,
    **kwargs,
) -> InvoiceRenderer:
    """The right renderer for a seller in ``country_code``.

    Italy → FatturaPA; everyone else → UBL (Peppol BIS 3.0) carrying the
    profile's tax scheme.

    ``b2g=True`` selects the country's public-sector CIUS when it has one —
    XRechnung for Germany, NLCIUS for the Netherlands — because sending plain
    Peppol BIS to a receiver expecting a CIUS is a rejection, not a warning.
    Where the CIUS is mandatory between businesses as well (CIUS-RO for
    Romania) it is selected always. ``xrechnung=True`` is kept as an explicit
    override. ``standard`` forces a renderer outright (e.g. ``"cii"`` for
    Factur-X / Chorus Pro). Where the public sector reads a national syntax
    instead of a CIUS — Facturae through FACe in Spain — ``b2g=True`` selects
    it (:attr:`EInvoicingRegime.b2g_standard`).
    """
    from .formats.base import get_renderer

    profile = profile_for(country_code)
    chosen = (standard or (profile.regime.b2g_standard if b2g else None)
              or profile.default_standard)

    if chosen in ("fatturapa", "facturae"):
        # National syntaxes: no CustomizationID, no tax-scheme override.
        return get_renderer(chosen, **kwargs)

    if xrechnung:
        kwargs.setdefault("customization", XRECHNUNG_CUSTOMIZATION)
    elif (b2g or profile.regime.b2b == "mandatory") and profile.regime.customization:
        # Where the national CIUS is mandatory between businesses too — Romania:
        # e-Factura takes CIUS-RO for B2B exactly as for B2G — it is not a
        # public-sector option but the only document the channel accepts. Asking
        # for it only with ``b2g=True`` produced, by default, a Romanian invoice
        # ANAF refuses.
        kwargs.setdefault("customization", profile.regime.customization)
    if profile.tax_scheme != "VAT":
        kwargs.setdefault("tax_scheme", profile.tax_scheme)
    return get_renderer(chosen, **kwargs)
