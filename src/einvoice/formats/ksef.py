"""KSeF FA(3) renderer — the Polish structured invoice (e-Faktura).

Poland does not take EN 16931 for its domestic mandate. Since 1 February 2026
(sellers above 200 million PLN of 2024 sales) and 1 April 2026 (everyone else)
an invoice between businesses is issued **in KSeF**, the Ministry of Finance's
system, and the only document KSeF accepts for it is the national schema
**FA(3)** — namespace ``http://crd.gov.pl/wzor/2025/06/25/13775/``, form code
``FA (3)`` version ``1-0E``. A valid UBL invoice sent there is not an invoice.

    from einvoice.formats.ksef import KsefDetails, build_ksef_xml

    xml = build_ksef_xml(invoice)                       # an ordinary sale
    xml = build_ksef_xml(credit_note, details=KsefDetails(
        ksef_numbers={"FV/2026/001": "5265877635-20260302-0100001AF629-AF"},
        correction_reason="zwrot towaru"))

Sources, all verified on 08/12/2026:

* the schema ``schemat_FA(3)_v1-0E.xsd`` published by the Ministry on the
  Central Repository of Document Templates, http://crd.gov.pl/wzor/2025/06/25/13775/schemat.xsd
  (byte-identical to the copy in the official repository
  https://github.com/CIRFMF/ksef-docs, ``faktury/schemy/FA``);
* «Broszura informacyjna dotycząca struktury logicznej FA(3)» and its English
  edition «Information sheet on the FA(3) logical structure» (August 2026),
  https://ksef.podatki.gov.pl/pliki-do-pobrania-ksef-20/;
* the Ministry's sample files «Przykładowe pliki dla struktury logicznej
  e-Faktury FA(3)», same page.

**What the neutral model cannot say, and where it goes instead.** The
:class:`~einvoice.models.Invoice` has no field for the KSeF number of the
invoice a correction refers to, for the Polish rate codes that are not a
percentage (``np I``, ``np II``), for the order behind an advance invoice, or
for the «metoda kasowa» annotation. Those live in :class:`KsefDetails`, passed
to the renderer — never guessed from Italian codes that only resemble them.

**Signs.** The package keeps a credit note's amounts positive: the document
type gives the direction. FA(3) does the opposite on purpose — a corrective
invoice carries *differences* («kwota różnicy», art. 106j ust. 2 pkt 5 of the
VAT act), so a reduction is written with negative amounts. The renderer turns
one convention into the other, and the reader turns it back.

**Out of scope, refused rather than approximated** (``RenderError`` with the
reason): the final invoice after advances (ROZ) and the corrections of advance
and final invoices (KOR_ZAL, KOR_ROZ); the margin schemes; the taxi lump sum
(rates 4 and 3); the OSS procedure; withholding, pension fund, stamp duty and
rounding, which are Italian blocks with no FA(3) element; local-government
units and VAT groups (``JST``/``GV`` are always «2»). Logistics data
(``TransportDetails``) and binary attachments are not written: FA(3) has no
place for a file, and its transport block is a different code list.
"""
from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from xml.etree import ElementTree as ET

from .._xml import parse_untrusted, serialize
from ..enums import DocumentType, PaymentMeans, VatNature
from ..errors import RenderError
from ..models import Address, Invoice, LineItem, Party
from ..money import D, fmt2, fmt_price, q2, q6
from ..naming import safe_filename
from .base import InvoiceRenderer, RenderedDocument, require_invoice, xml_text
from .en16931 import item_codes

__all__ = [
    "FA3_NAMESPACE", "FA3_FORM_CODE", "KSEF_RATE_CODES", "KsefDetails",
    "KsefRenderer", "build_ksef_xml", "ksef_rate_code", "ksef_number_is_valid",
    "ksef_invoice_hash", "ksef_verification_url", "KSEF_QR_HOSTS",
]

#: Namespace of FA(3) («wzór» 13775 of 25/06/2025, CRWDE).
FA3_NAMESPACE = "http://crd.gov.pl/wzor/2025/06/25/13775/"
#: ``formCode`` of an online session for FA(3), as the KSeF 2.0 API lists it
#: (``POST /sessions/online``, OpenAPI 2.10/2.11, 08/12/2026).
FA3_FORM_CODE = {"systemCode": "FA (3)", "schemaVersion": "1-0E", "value": "FA"}


#: Every value of ``P_12`` (``TStawkaPodatku``) this renderer writes, with what
#: it means in the schema's own words. Not written: ``4`` and ``3`` (the taxi
#: lump sum of ``P_13_4``, not covered) and the OSS rates of ``P_12_XII``.
KSEF_RATE_CODES: dict[str, str] = {
    "23": "stawka podstawowa 23%",
    "22": "stawka podstawowa 22%",
    "8": "stawka obniżona 8%",
    "7": "stawka obniżona 7%",
    "5": "stawka obniżona 5%",
    "0 KR": "0% w kraju (z wyłączeniem WDT i eksportu)",
    "0 WDT": "0% wewnątrzwspólnotowa dostawa towarów",
    "0 EX": "0% eksport towarów",
    "zw": "zwolnione od podatku",
    "oo": "odwrotne obciążenie (krajowe)",
    "np I": "niepodlegające opodatkowaniu poza terytorium kraju",
    "np II": "usługi z art. 100 ust. 1 pkt 4 ustawy",
}

#: ``P_12`` → the ``P_13_x``/``P_14_x`` pair its amounts are summed into.
#: «aktualnie 23% albo 22%» → 1, «8% albo 7%» → 2, «5%» → 3 (XSD annotations).
_TAXED_FIELD = {"23": "1", "22": "1", "8": "2", "7": "2", "5": "3"}
_UNTAXED_FIELD = {
    "0 KR": "P_13_6_1", "0 WDT": "P_13_6_2", "0 EX": "P_13_6_3", "zw": "P_13_7",
    "np I": "P_13_8", "np II": "P_13_9", "oo": "P_13_10",
}

#: ``TFormaPlatnosci``: 1 gotówka, 2 karta, 3 bon, 4 czek, 5 kredyt,
#: 6 przelew, 7 mobilna. Only the exact matches are mapped; every other
#: ``PaymentMeans`` goes out as «inna forma płatności» carrying its own code,
#: so it comes back unchanged.
_PAYMENT_FORM = {
    PaymentMeans.CASH: "1", PaymentMeans.CARD: "2", PaymentMeans.CHEQUE: "4",
    PaymentMeans.BANKERS_DRAFT: "4", PaymentMeans.BANK_TRANSFER: "6",
}

#: Document types and the ``RodzajFaktury`` they become.
_KIND = {
    DocumentType.INVOICE: "VAT", DocumentType.FEE: "VAT",
    DocumentType.DEFERRED_INVOICE: "VAT", DocumentType.DEFERRED_INVOICE_TRIANGULAR: "VAT",
    DocumentType.ADVANCE: "ZAL", DocumentType.ADVANCE_FEE: "ZAL",
    DocumentType.CREDIT_NOTE: "KOR", DocumentType.DEBIT_NOTE: "KOR",
    # The brochure: a correction of a simplified invoice is marked «KOR».
    DocumentType.SIMPLIFIED_CREDIT_NOTE: "KOR", DocumentType.SIMPLIFIED_DEBIT_NOTE: "KOR",
    DocumentType.SIMPLIFIED_INVOICE: "UPR",
}

#: Ceiling of the simplified invoice, art. 106e ust. 5 pkt 3 of the VAT act as
#: the brochure states it: «nie przekracza 450,00 zł lub równowartości 100 euro».
UPR_LIMIT = {"PLN": Decimal("450"), "EUR": Decimal("100")}

_KSEF_NUMBER = re.compile(
    r"([1-9]((\d[1-9])|([1-9]\d))\d{7}|M\d{9}|[A-Z]{3}\d{7})-(20[2-9][0-9]|2[1-9][0-9]{2}|[3-9][0-9]{3})"
    r"(0[1-9]|1[0-2])(0[1-9]|[1-2][0-9]|3[0-1])-([0-9A-F]{6})-?([0-9A-F]{6})-([0-9A-F]{2})")
_NIP = re.compile(r"[1-9]((\d[1-9])|([1-9]\d))\d{7}")
_BIC = re.compile(r"[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?")

#: Hosts of the verification links (KOD I/KOD II), per environment
#: («Kody weryfikujące QR», CIRFMF/ksef-docs ``kody-qr.md``, 08/12/2026).
KSEF_QR_HOSTS = {
    "test": "https://qr-test.ksef.mf.gov.pl",
    "demo": "https://qr-demo.ksef.mf.gov.pl",
    "prod": "https://qr.ksef.mf.gov.pl",
}


@dataclass
class KsefDetails:
    """What FA(3) asks for and the neutral :class:`Invoice` cannot carry.

    Everything is optional: an ordinary domestic sale needs none of it.
    """

    #: ``DataWytworzeniaFa``. Defaults to now (UTC). Fix it when the same
    #: invoice must render to the same bytes — the file hash is what KOD I and
    #: the KSeF duplicate check are computed on.
    created_at: datetime | None = None
    #: ``SystemInfo``: the name of the invoicing software.
    system_info: str | None = None
    #: Invoice number → its KSeF number, for the invoices a correction refers
    #: to. An invoice of the reference list missing here is written as issued
    #: outside KSeF (``NrKSeFN``): correct for documents from before the
    #: mandate, wrong for anything KSeF numbered.
    ksef_numbers: dict[str, str] = field(default_factory=dict)
    #: ``PrzyczynaKorekty``: why the correction is issued.
    correction_reason: str | None = None
    #: ``TypKorekty``: 1 effect at the date of the original, 2 at the date of
    #: the correction, 3 another date.
    correction_type: int | None = None
    #: ``P_16`` «metoda kasowa» (art. 19a ust. 5 pkt 1 / art. 21 ust. 1).
    cash_accounting: bool = False
    #: ``P_17`` «samofakturowanie»: the buyer issues the invoice (art. 106d).
    self_billing: bool = False
    #: Złoty per unit of the invoice currency, required when the invoice is not
    #: in PLN: the VAT must also be stated in złoty (art. 106e ust. 11), the
    #: ``P_14_xW`` fields. Written on every line as ``KursWaluty``.
    exchange_rate: Decimal | None = None
    #: 1-based line number → ``P_12`` code, where the line's rate and nature do
    #: not decide it on their own (``np I``/``np II``, or to force one).
    rate_codes: dict[int, str] = field(default_factory=dict)
    #: The order an advance invoice (ZAL) is paid against: ``Zamowienie``,
    #: mandatory for an advance by art. 106f ust. 1 pkt 4.
    order_lines: list[LineItem] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.exchange_rate is not None:
            self.exchange_rate = D(self.exchange_rate)


# ── small writers ──────────────────────────────────────────────────────────


def _q(name: str) -> str:
    """A qualified name, for reading a parsed FA(3) file."""
    return f"{{{FA3_NAMESPACE}}}{name}"


def _el(parent: ET.Element, name: str, text: str | None = None, **attrib: str) -> ET.Element:
    node = ET.SubElement(parent, name, attrib)
    if text is not None:
        node.text = xml_text(text)
    return node


def _amount(value: Decimal) -> str:
    """``TKwotowy``: two decimals, never a negative zero."""
    return fmt2(q2(value) + Decimal("0"))


def _quantity(value: Decimal) -> str:
    """``TIlosci``: up to six decimals, no exponent."""
    text = f"{q6(value).normalize():f}"
    return "0" if text in ("-0", "0") else text


def _price(value: Decimal) -> str:
    return fmt_price(D(value) + Decimal("0"))


def _text(value: str | None, *, field_name: str, max_len: int = 256) -> str:
    """A ``TZnakowy`` value: collapsed whitespace, length checked, never cut.

    Cutting a buyer's name or a line description to fit would issue a different
    document from the one asked for; refusing names the field instead.
    """
    cleaned = " ".join((value or "").split())
    if not cleaned:
        raise RenderError(f"FA(3): {field_name} vuoto")
    if len(cleaned) > max_len:
        raise RenderError(
            f"FA(3): {field_name} supera {max_len} caratteri ({len(cleaned)}): accorciarlo "
            "nel dato di partenza, il renderer non tronca")
    return cleaned


def _rate_text(rate: Decimal) -> str:
    return f"{D(rate).normalize():f}"


# ── rate codes ─────────────────────────────────────────────────────────────


def ksef_rate_code(line: LineItem, *, override: str | None = None, where: str = "Riga") -> str:
    """The ``P_12`` value of one line.

    Derived only where the neutral model leaves no doubt:

    * a positive rate without a nature → the rate itself (``23``, ``8``, ``5``,
      and ``22``/``7`` for corrections of invoices from before 2011);
    * rate 0 without a nature → ``0 KR`` (zero rate in the country);
    * ``N3.2`` intra-community supply → ``0 WDT``; ``N3.1`` export → ``0 EX``;
    * ``N4`` exempt → ``zw``; ``N6.x`` reverse charge → ``oo``.

    Everything else needs ``override`` (``KsefDetails.rate_codes``): ``N2.x``,
    ``N1`` and ``N7`` are «outside the scope of VAT», which Poland splits into
    ``np I`` and ``np II`` by a criterion — art. 100 ust. 1 pkt 4, services to
    an EU taxable person — that the Italian code does not record.

    ``where`` opens the message of an error («Riga 3»).

    :raises RenderError: no code can be stated.
    """
    rate = D(line.vat_rate)
    if override is not None:
        if override not in KSEF_RATE_CODES:
            raise RenderError(
                f"{where}: codice KSeF '{override}' sconosciuto. "
                f"Ammessi: {', '.join(KSEF_RATE_CODES)}")
        if override in _TAXED_FIELD and D(override) != rate:
            raise RenderError(
                f"{where}: il codice '{override}' non corrisponde "
                f"all'aliquota {rate}%")
        if override not in _TAXED_FIELD and rate != 0:
            raise RenderError(
                f"{where}: il codice '{override}' vuole aliquota 0, "
                f"la riga ha {rate}%")
        return override
    nature = line.nature
    if nature is None:
        if rate == 0:
            return "0 KR"
        code = _rate_text(rate)
        if code not in _TAXED_FIELD:
            raise RenderError(
                f"{where}: aliquota {rate}% non prevista da FA(3) per "
                "una vendita nazionale (23, 8, 5; 22 e 7 per le rettifiche). Le aliquote "
                "4 e 3 del forfait dei taxi e quelle OSS non sono coperte")
        return code
    if rate != 0:
        raise RenderError(
            f"{where}: natura {nature.value} con aliquota {rate}%")
    if nature is VatNature.NOT_TAXABLE:
        return "0 WDT"
    if nature is VatNature.NOT_TAXABLE_EXPORT:
        return "0 EX"
    if nature is VatNature.EXEMPT:
        return "zw"
    if nature.value.startswith("N6"):
        return "oo"
    raise RenderError(
        f"{where}: la natura {nature.value} non dice quale codice KSeF "
        "usare (np I, np II, …). Indicarlo in KsefDetails.rate_codes per questa riga")


# ── the KSeF number and the verification link ─────────────────────────────


def _crc8(data: bytes) -> int:
    """CRC-8, polynomial 0x07, initial value 0x00 («Numer KSeF – struktura i
    walidacja», CIRFMF/ksef-docs ``faktury/numer-ksef.md``)."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def ksef_number_is_valid(number: str | None) -> bool:
    """Whether ``number`` is a KSeF 2.0 number with the right checksum.

    35 characters, ``NIP-YYYYMMDD-XXXXXXXXXXXX-CC``, where ``CC`` is the CRC-8
    of the first 32. Anchored on the Ministry's own example
    ``5265877635-20250826-0100001AF629-AF``.
    """
    if not number or len(number) != 35 or not _KSEF_NUMBER.fullmatch(number):
        return False
    return f"{_crc8(number[:32].encode('ascii')):02X}" == number[33:]


def ksef_invoice_hash(xml: bytes) -> str:
    """SHA-256 of the invoice file, Base64URL without padding — the
    «wyróżnik pliku faktury» of the verification links."""
    return base64.urlsafe_b64encode(hashlib.sha256(xml).digest()).decode("ascii").rstrip("=")


def ksef_verification_url(xml: bytes, *, environment: str = "prod") -> str:
    """KOD I: the link that lets anyone check an invoice is in KSeF.

    ``{host}/invoice/{seller NIP}/{P_1 as DD-MM-RRRR}/{hash}``, read from the
    file itself so it cannot disagree with what was sent. The QR image is not
    drawn here (no imaging dependency in the core): any ISO/IEC 18004 encoder
    turns this string into it. Under the code goes the KSeF number once known,
    the word «OFFLINE» before («Kody weryfikujące QR», 21/08/2025).
    """
    host = KSEF_QR_HOSTS.get(environment)
    if host is None:
        raise RenderError(f"Ambiente KSeF sconosciuto: {environment!r} (test, demo, prod)")
    try:
        root = parse_untrusted(xml)
    except ET.ParseError as exc:
        raise RenderError(f"KOD I: XML non valido: {exc}") from exc
    nip = root.findtext(f"{_q('Podmiot1')}/{_q('DaneIdentyfikacyjne')}/{_q('NIP')}")
    issued = root.findtext(f"{_q('Fa')}/{_q('P_1')}")
    if not nip or not issued:
        raise RenderError("KOD I: il file non è una fattura FA(3) (mancano NIP o P_1)")
    day = date.fromisoformat(issued)
    return f"{host}/invoice/{nip}/{day:%d-%m-%Y}/{ksef_invoice_hash(xml)}"


# ── parties ────────────────────────────────────────────────────────────────


def _address(parent: ET.Element, name: str, address: Address) -> None:
    block = _el(parent, name)
    _el(block, "KodKraju", (address.country or "PL").upper())
    _el(block, "AdresL1", _text(address.street, field_name=f"{name}: via", max_len=512))
    second = " ".join(p for p in (address.postcode, address.city) if p and p.strip())
    if second.strip():
        _el(block, "AdresL2", _text(second, field_name=f"{name}: CAP e città", max_len=512))


def _contacts(parent: ET.Element, party: Party, role: str) -> None:
    if not (party.email or party.phone):
        return
    block = _el(parent, "DaneKontaktowe")
    if party.email:
        email = _text(party.email, field_name=f"{role}: email", max_len=255)
        local, _, domain = email.partition("@")
        if not (local and domain):
            raise RenderError(f"FA(3): {role}: email non valida")
        _el(block, "Email", email)
    if party.phone:
        _el(block, "Telefon", _text(party.phone, field_name=f"{role}: telefono", max_len=16))


def _seller(root: ET.Element, invoice: Invoice, prefix: bool) -> None:
    seller = invoice.seller
    nip = seller.normalized_vat() if seller.country_code.upper() == "PL" else ""
    if not _NIP.fullmatch(nip or ""):
        raise RenderError(
            "FA(3): il venditore (Podmiot1) deve avere un NIP polacco di 10 cifre; "
            f"quello indicato non lo è (paese {seller.country_code})")
    block = _el(root, "Podmiot1")
    if prefix:
        # «PrefiksPodatnika» — the seller's EU VAT prefix, shown where the
        # buyer is identified for intra-community purposes.
        _el(block, "PrefiksPodatnika", "PL")
    ids = _el(block, "DaneIdentyfikacyjne")
    _el(ids, "NIP", nip)
    _el(ids, "Nazwa", _text(seller.display_name(), field_name="Podmiot1: nome", max_len=512))
    _address(block, "Adres", seller.postal_address)
    _contacts(block, seller, "Podmiot1")


def _eu_prefix(country: str) -> str:
    return "EL" if country == "GR" else country


def _buyer(root: ET.Element, invoice: Invoice, *, simplified: bool) -> bool:
    """Podmiot2. Returns whether the buyer is identified by an EU VAT number."""
    from ..countries import EU_COUNTRIES

    buyer = invoice.buyer
    block = _el(root, "Podmiot2")
    ids = _el(block, "DaneIdentyfikacyjne")
    country = (buyer.country_code or "PL").upper()
    vat = buyer.normalized_vat() if buyer.vat_number else ""
    eu_vat = False
    if vat and country == "PL":
        if not _NIP.fullmatch(vat):
            raise RenderError("FA(3): NIP dell'acquirente non valido (10 cifre)")
        _el(ids, "NIP", vat)
    elif vat and (country in EU_COUNTRIES or country == "XI"):
        _el(ids, "KodUE", _eu_prefix(country))
        _el(ids, "NrVatUE", vat)
        eu_vat = True
    elif vat:
        _el(ids, "KodKraju", country)
        _el(ids, "NrID", _text(vat, field_name="Podmiot2: identificativo fiscale", max_len=50))
    else:
        if simplified:
            raise RenderError(
                "FA(3) UPR: la fattura semplificata indica il NIP dell'acquirente "
                "(art. 106e ust. 5 pkt 3)")
        # A consumer: «BrakID» = 1 (brochure, example 4).
        _el(ids, "BrakID", "1")
    if not simplified or buyer.name or buyer.first_name:
        _el(ids, "Nazwa", _text(buyer.display_name(), field_name="Podmiot2: nome", max_len=512))
    if buyer.address is not None:
        _address(block, "Adres", buyer.address)
    _contacts(block, buyer, "Podmiot2")
    _el(block, "JST", "2")
    _el(block, "GV", "2")
    return eu_vat


# ── the invoice ────────────────────────────────────────────────────────────


@dataclass
class _Row:
    """A line as FA(3) will carry it: the model's lines, then the document
    allowances and charges, each at the rate bucket the totals put it in."""

    line: LineItem
    code: str


def _rows(invoice: Invoice, details: KsefDetails) -> list[_Row]:
    rows = [
        _Row(line, ksef_rate_code(line, override=details.rate_codes.get(number),
                                  where=f"Riga {number}"))
        for number, line in enumerate(invoice.lines, start=1)
    ]
    for ac in invoice.allowances_charges:
        rate, nature = invoice.allowance_bucket(ac)
        reason = ac.reason or ("Obciążenie" if ac.is_charge else "Rabat")
        line = LineItem(reason, Decimal("1"), ac.signed, rate, nature=nature)
        # The bucket's code is the one of the lines already in it, so an
        # allowance never lands in a different P_13_x from its own lines.
        same = next((r.code for r in rows if r.line.vat_rate == rate and r.line.nature == nature),
                    None)
        rows.append(_Row(line, same or ksef_rate_code(
            line, where="Sconto o maggiorazione di documento")))
    return rows


def _refuse_italian_blocks(invoice: Invoice) -> None:
    for label, present in (("ritenuta d'acconto", invoice.withholdings),
                           ("cassa previdenziale", invoice.funds),
                           ("imposta di bollo", invoice.stamp_duty),
                           ("arrotondamento", invoice.rounding)):
        if present:
            raise RenderError(
                f"FA(3): {label} non ha un elemento nel formato polacco; togliere il "
                "blocco o emettere il documento in un altro formato")


def build_ksef_xml(invoice: Invoice, *, details: KsefDetails | None = None) -> bytes:
    """The FA(3) XML of ``invoice``. See the module docstring for the sources.

    :raises RenderError: the document cannot be expressed in FA(3) without
        inventing something (the message names what is missing).
    """
    require_invoice(invoice, "ksef")
    details = details or KsefDetails()
    kind = _KIND.get(invoice.document_type)
    if kind is None:
        raise RenderError(
            f"FA(3): il tipo {invoice.document_type.value} è un documento italiano senza "
            "equivalente polacco (integrazioni, autofatture, estrazioni da deposito)")
    _refuse_italian_blocks(invoice)
    currency = (invoice.currency or "PLN").upper()
    if currency != "PLN" and details.exchange_rate is None:
        raise RenderError(
            f"FA(3): fattura in {currency}: serve il cambio in złoty (KsefDetails."
            "exchange_rate) per l'IVA in PLN dei campi P_14_xW (art. 106e ust. 11)")
    rate = details.exchange_rate if currency != "PLN" else None
    sign = Decimal("-1") if invoice.document_type.is_credit_note else Decimal("1")
    rows = _rows(invoice, details)

    root = ET.Element("Faktura")
    header = _el(root, "Naglowek")
    _el(header, "KodFormularza", "FA", kodSystemowy="FA (3)", wersjaSchemy="1-0E")
    _el(header, "WariantFormularza", "3")
    created = details.created_at or datetime.now(UTC)
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    _el(header, "DataWytworzeniaFa", created.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    if details.system_info:
        _el(header, "SystemInfo", _text(details.system_info, field_name="SystemInfo"))

    # Podmiot1 is written before the buyer is known to be an EU business, so
    # the prefix is decided from the party itself.
    from ..countries import EU_COUNTRIES
    buyer_country = (invoice.buyer.country_code or "").upper()
    eu_buyer = bool(invoice.buyer.vat_number) and buyer_country != "PL" and (
        buyer_country in EU_COUNTRIES or buyer_country == "XI")
    _seller(root, invoice, prefix=eu_buyer)
    _buyer(root, invoice, simplified=kind == "UPR")

    fa = _el(root, "Fa")
    _el(fa, "KodWaluty", currency)
    _el(fa, "P_1", invoice.date.isoformat())
    _el(fa, "P_2", _text(invoice.number, field_name="numero (P_2)"))
    for ref in (r for r in invoice.references if r.kind == "ddt"):
        _el(fa, "WZ", _text(ref.doc_id, field_name="WZ"))
    _delivery_date(fa, invoice)

    # ── totals per rate: P_13_x / P_14_x ───────────────────────────────
    net: dict[str, Decimal] = {}
    tax: dict[str, Decimal] = {}
    for row in rows:
        net[row.code] = net.get(row.code, Decimal("0")) + row.line.total
    for code, amount in net.items():
        net[code] = q2(amount)
        tax[code] = q2(net[code] * D(code) / Decimal("100")) if code in _TAXED_FIELD else Decimal("0")
    for slot in ("1", "2", "3"):
        codes = [c for c in net if _TAXED_FIELD.get(c) == slot]
        if not codes:
            continue
        base = sum((net[c] for c in codes), Decimal("0")) * sign
        vat = sum((tax[c] for c in codes), Decimal("0")) * sign
        _el(fa, f"P_13_{slot}", _amount(base))
        _el(fa, f"P_14_{slot}", _amount(vat))
        if rate is not None:
            _el(fa, f"P_14_{slot}W", _amount(q2(vat * rate)))
    for code, field_name in sorted(_UNTAXED_FIELD.items(), key=lambda kv: _FIELD_ORDER.index(kv[1])):
        if code in net:
            _el(fa, field_name, _amount(net[code] * sign))
    total = q2(sum(net.values(), Decimal("0")) + sum(tax.values(), Decimal("0")))
    if total != invoice.total_document():
        raise RenderError(  # pragma: no cover — a guard on the arithmetic above
            f"FA(3): P_15 {total} diverso dal totale del documento {invoice.total_document()}")
    _el(fa, "P_15", _amount(total * sign))

    _annotations(fa, invoice, rows, details)
    _el(fa, "RodzajFaktury", kind)
    if kind == "KOR":
        _correction(fa, invoice, details)
    _free_text(fa, invoice)
    for number, row in enumerate(rows, start=1):
        _line(fa, number, row, sign, rate)
    _payment(fa, invoice)
    _transaction_terms(fa, invoice)
    if kind == "ZAL":
        _order(fa, invoice, details)
    _footer(root, invoice)

    if kind == "UPR":
        limit = UPR_LIMIT.get(currency)
        if limit is None or total > limit:
            raise RenderError(
                f"FA(3) UPR: la fattura semplificata non supera 450 PLN o 100 EUR; "
                f"questa vale {total} {currency}")

    return serialize(root, {"": FA3_NAMESPACE})


_FIELD_ORDER = ["P_13_6_1", "P_13_6_2", "P_13_6_3", "P_13_7", "P_13_8", "P_13_9",
                "P_13_10", "P_13_11"]


def _delivery_date(fa: ET.Element, invoice: Invoice) -> None:
    """``P_6`` (one date for every line) or ``OkresFa`` (one period)."""
    starts = {ln.period_start for ln in invoice.lines}
    ends = {ln.period_end for ln in invoice.lines}
    if len(starts) != 1 or len(ends) != 1:
        return
    start, end = next(iter(starts)), next(iter(ends))
    if start is None or end is None:
        return
    if start == end:
        _el(fa, "P_6", start.isoformat())
    else:
        period = _el(fa, "OkresFa")
        _el(period, "P_6_Od", start.isoformat())
        _el(period, "P_6_Do", end.isoformat())


def _annotations(fa: ET.Element, invoice: Invoice, rows: list[_Row], details: KsefDetails) -> None:
    """``Adnotacje``: every flag is mandatory, «1» yes and «2» no."""
    block = _el(fa, "Adnotacje")
    codes = {r.code for r in rows}
    _el(block, "P_16", "1" if details.cash_accounting else "2")
    _el(block, "P_17", "1" if details.self_billing else "2")
    # «odwrotne obciążenie»: the buyer settles the VAT — domestic reverse
    # charge (oo) and the art. 100 ust. 1 pkt 4 services (np II) alike
    # (art. 106e ust. 1 pkt 18).
    _el(block, "P_18", "1" if codes & {"oo", "np II"} else "2")
    # «mechanizm podzielonej płatności»: the same neutral flag the Italian
    # renderer reads as «scissione dei pagamenti».
    _el(block, "P_18A", "1" if invoice.split_payment else "2")
    exemption = _el(block, "Zwolnienie")
    if "zw" in codes:
        reasons: list[str] = []
        for row in rows:
            reason = (row.line.exemption_reason or "").strip()
            if row.code == "zw" and reason and reason not in reasons:
                reasons.append(reason)
        if not reasons:
            raise RenderError(
                "FA(3): righe esenti (zw) senza base giuridica dell'esenzione: indicarla in "
                "LineItem.exemption_reason, per esempio 'art. 43 ust. 1 pkt 32 ustawy o VAT'")
        _el(exemption, "P_19", "1")
        _el(exemption, "P_19A", _text("; ".join(reasons), field_name="P_19A"))
    else:
        _el(exemption, "P_19N", "1")
    transport = _el(block, "NoweSrodkiTransportu")
    _el(transport, "P_22N", "1")
    _el(block, "P_23", "2")
    margin = _el(block, "PMarzy")
    _el(margin, "P_PMarzyN", "1")


def _correction(fa: ET.Element, invoice: Invoice, details: KsefDetails) -> None:
    corrected = [r for r in invoice.references if r.kind == "invoice"]
    if not corrected:
        raise RenderError(
            "FA(3) KOR: una fattura correttiva indica la fattura che corregge "
            "(DocumentReference(kind='invoice', doc_id=…, date=…))")
    if details.correction_reason:
        _el(fa, "PrzyczynaKorekty", _text(details.correction_reason, field_name="PrzyczynaKorekty"))
    if details.correction_type is not None:
        if details.correction_type not in (1, 2, 3):
            raise RenderError("FA(3): TypKorekty vale 1, 2 o 3")
        _el(fa, "TypKorekty", str(details.correction_type))
    for ref in corrected:
        if ref.date is None:
            raise RenderError(
                f"FA(3) KOR: manca la data della fattura corretta '{ref.doc_id}' "
                "(DataWystFaKorygowanej è obbligatoria)")
        block = _el(fa, "DaneFaKorygowanej")
        _el(block, "DataWystFaKorygowanej", ref.date.isoformat())
        _el(block, "NrFaKorygowanej", _text(ref.doc_id, field_name="NrFaKorygowanej"))
        number = details.ksef_numbers.get(ref.doc_id)
        if number:
            if not _KSEF_NUMBER.fullmatch(number):
                raise RenderError(f"FA(3): numero KSeF '{number}' non ben formato")
            _el(block, "NrKSeF", "1")
            _el(block, "NrKSeFFaKorygowanej", number)
        else:
            _el(block, "NrKSeFN", "1")


#: ``DodatkowyOpis`` keys for the two free texts of the model.
NOTE_KEY = "Uwagi"
PAYMENT_TERMS_KEY = "Warunki płatności"


def _chunks(text: str, size: int = 256) -> list[str]:
    """Words packed into pieces of at most ``size`` characters.

    Cut between words, never inside one: the reader joins the pieces with a
    space, and a cut inside a word would come back as two. ``Wartosc`` is an
    ``xsd:token``, so runs of whitespace collapse to one space anyway.
    """
    pieces: list[str] = []
    current = ""
    for word in text.split():
        if len(word) > size:
            raise RenderError(f"FA(3): una parola di {len(word)} caratteri non entra in "
                              f"DodatkowyOpis (al massimo {size})")
        candidate = f"{current} {word}" if current else word
        if len(candidate) > size:
            pieces.append(current)
            candidate = word
        current = candidate
    if current:
        pieces.append(current)
    return pieces


def _free_text(fa: ET.Element, invoice: Invoice) -> None:
    """``causale`` and ``payment_terms_note`` as key/value notes, cut in
    pieces of 256 characters (the reader joins them back)."""
    for key, value in ((NOTE_KEY, invoice.causale), (PAYMENT_TERMS_KEY, invoice.payment_terms_note)):
        for piece in _chunks(value or ""):
            note = _el(fa, "DodatkowyOpis")
            _el(note, "Klucz", key)
            _el(note, "Wartosc", piece)


def _line(fa: ET.Element, number: int, row: _Row, sign: Decimal,
          rate: Decimal | None) -> None:
    line = row.line
    block = _el(fa, "FaWiersz")
    _el(block, "NrWierszaFa", str(number))
    if line.period_start is not None and line.period_start == line.period_end and \
            not _uniform_period(fa):
        _el(block, "P_6A", line.period_start.isoformat())
    _el(block, "P_7", _text(line.description, field_name=f"riga {number}: descrizione", max_len=512))
    codes = item_codes(line)
    if codes.seller:
        _el(block, "Indeks", _text(codes.seller, field_name=f"riga {number}: codice", max_len=50))
    if codes.gtin:
        _el(block, "GTIN", _text(codes.gtin, field_name=f"riga {number}: GTIN", max_len=20))
    if line.unit_of_measure:
        _el(block, "P_8A", _text(line.unit_of_measure, field_name=f"riga {number}: unità"))
    _el(block, "P_8B", _quantity(line.quantity))
    adjustment = sum((d.signed for d in line.discounts), Decimal("0"))
    per_unit = -adjustment / line.quantity if adjustment and line.quantity else Decimal("0")
    if adjustment and q6(per_unit) * line.quantity == -adjustment:
        # «opusty lub obniżki cen» PER UNIT, as the Ministry's sample 4 shows
        # (20 × (1000 − 100) = 18000): the line's discounts net of its charges.
        _el(block, "P_9A", _price(line.unit_price * sign))
        _el(block, "P_10", _price(q6(per_unit) * sign))
    elif adjustment and line.quantity:
        # A discount that does not divide into the quantity goes into the net
        # unit price, which P_10's own definition allows («o ile nie zostały
        # one uwzględnione w cenie jednostkowej netto»).
        _el(block, "P_9A", _price(q6(line.total / line.quantity) * sign))
    else:
        _el(block, "P_9A", _price(line.unit_price * sign))
    _el(block, "P_11", _amount(line.total * sign))
    _el(block, "P_12", row.code)
    if rate is not None:
        _el(block, "KursWaluty", _quantity(rate))


def _uniform_period(fa: ET.Element) -> bool:
    return fa.find("P_6") is not None or fa.find("OkresFa") is not None


def _payment(fa: ET.Element, invoice: Invoice) -> None:
    if not invoice.payments:
        return
    means = {p.means for p in invoice.payments}
    if len(means) > 1:
        raise RenderError(
            "FA(3): una sola forma di pagamento per fattura (FormaPlatnosci); i pagamenti "
            f"indicano {', '.join(sorted(m.value for m in means))}")
    block = _el(fa, "Platnosc")
    for payment in invoice.payments:
        if payment.due_date is not None:
            term = _el(block, "TerminPlatnosci")
            _el(term, "Termin", payment.due_date.isoformat())
    means_code = next(iter(means))
    form = _PAYMENT_FORM.get(means_code)
    if form:
        _el(block, "FormaPlatnosci", form)
    else:
        _el(block, "PlatnoscInna", "1")
        _el(block, "OpisPlatnosci", means_code.value)
    seen: set[str] = set()
    for payment in invoice.payments:
        account = payment.account
        if account is None:
            continue
        iban = "".join(account.iban.split()).upper()
        if iban in seen:
            continue
        seen.add(iban)
        if not 10 <= len(iban) <= 34:
            raise RenderError(f"FA(3): conto di {len(iban)} caratteri, fuori lunghezza (10–34)")
        bank = _el(block, "RachunekBankowy")
        _el(bank, "NrRB", iban)
        if account.bic:
            bic = account.bic.strip().upper()
            if not _BIC.fullmatch(bic):
                raise RenderError("FA(3): BIC non valido (8 o 11 caratteri)")
            _el(bank, "SWIFT", bic)
        if account.bank_name:
            _el(bank, "NazwaBanku", _text(account.bank_name, field_name="NazwaBanku"))


def _transaction_terms(fa: ET.Element, invoice: Invoice) -> None:
    contracts = [r for r in invoice.references if r.kind == "contract"]
    orders = [r for r in invoice.references if r.kind == "order"]
    incoterm = invoice.transport.incoterm if invoice.transport else None
    if not (contracts or orders or incoterm):
        return
    block = _el(fa, "WarunkiTransakcji")
    for tag, date_tag, number_tag, refs in (("Umowy", "DataUmowy", "NrUmowy", contracts),
                                            ("Zamowienia", "DataZamowienia", "NrZamowienia", orders)):
        for ref in refs:
            item = _el(block, tag)
            if ref.date is not None:
                _el(item, date_tag, ref.date.isoformat())
            _el(item, number_tag, _text(ref.doc_id, field_name=number_tag))
    if incoterm:
        _el(block, "WarunkiDostawy", incoterm)


def _order(fa: ET.Element, invoice: Invoice, details: KsefDetails) -> None:
    """``Zamowienie`` of an advance invoice: the order's lines and gross value."""
    if not details.order_lines:
        raise RenderError(
            "FA(3) ZAL: una fattura d'acconto indica l'ordine o il contratto (valore e "
            "righe, art. 106f ust. 1 pkt 4): passarli in KsefDetails.order_lines")
    block = _el(fa, "Zamowienie")
    gross = Decimal("0")
    rows: list[tuple[LineItem, str, Decimal]] = []
    for number, line in enumerate(details.order_lines, start=1):
        code = ksef_rate_code(line, where=f"Riga d'ordine {number}")
        vat = q2(line.total * D(code) / Decimal("100")) if code in _TAXED_FIELD else Decimal("0")
        gross += line.total + vat
        rows.append((line, code, vat))
    _el(block, "WartoscZamowienia", _amount(gross))
    for number, (line, code, vat) in enumerate(rows, start=1):
        item = _el(block, "ZamowienieWiersz")
        _el(item, "NrWierszaZam", str(number))
        _el(item, "P_7Z", _text(line.description, field_name=f"ordine {number}: descrizione",
                                max_len=512))
        codes = item_codes(line)
        if codes.seller:
            _el(item, "IndeksZ", _text(codes.seller, field_name="IndeksZ", max_len=50))
        if codes.gtin:
            _el(item, "GTINZ", _text(codes.gtin, field_name="GTINZ", max_len=20))
        if line.unit_of_measure:
            _el(item, "P_8AZ", _text(line.unit_of_measure, field_name="P_8AZ"))
        _el(item, "P_8BZ", _quantity(line.quantity))
        _el(item, "P_9AZ", _price(line.unit_price))
        _el(item, "P_11NettoZ", _amount(line.total))
        _el(item, "P_11VatZ", _amount(vat))
        _el(item, "P_12Z", code)


def _footer(root: ET.Element, invoice: Invoice) -> None:
    """``Stopka/Rejestry``: the seller's KRS (10 digits) or REGON (9 or 14)."""
    number = "".join((invoice.seller.registration_number or "").split())
    if not number.isdigit() or len(number) not in (9, 10, 14):
        return
    footer = _el(root, "Stopka")
    registers = _el(footer, "Rejestry")
    _el(registers, "KRS" if len(number) == 10 else "REGON", number)


class KsefRenderer(InvoiceRenderer):
    """Renderer for :func:`~einvoice.formats.base.get_renderer` (``"ksef"``).

    ``details`` is per document: build one renderer per invoice when it
    carries KSeF numbers or rate codes, or pass ``None`` for an ordinary sale.
    """

    standard = "ksef"

    def __init__(self, *, details: KsefDetails | None = None):
        self.details = details

    def render(self, invoice: Invoice) -> RenderedDocument:
        xml = build_ksef_xml(invoice, details=self.details)
        return RenderedDocument(
            standard="ksef", content=xml, mime="application/xml",
            filename=safe_filename("FA3", invoice.seller.normalized_vat(), invoice.number),
        )
